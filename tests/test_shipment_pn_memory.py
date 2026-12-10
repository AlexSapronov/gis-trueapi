"""A confirmed foreign GTIN is remembered only within the shipment and valid PN."""
import pytest
from test_warehouse import store, svc, clients, document, code, GTIN
from warehouse_excel import scan_data
from warehouse_service import add_warehouse_scan, check_document
from warehouse_store import WarehouseError, WarehouseStore

FOREIGN='04630750320507'


def foreign(serial='INTRODUCEDQ100'):
    return code(serial).replace(GTIN,FOREIGN)


@pytest.mark.asyncio
@pytest.mark.parametrize('immediate',[False,True])
async def test_first_confirmation_is_reused_after_restart_and_for_api_check(store,svc,immediate):
    # The foreign GTIN is external to the document, but its owner is this test org.
    svc.client.our_gtin=FOREIGN
    d=document(store,quantity=300)
    store.set_check_on_scan(d['id'],immediate)
    with pytest.raises(WarehouseError) as error:
        await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100A'))
    assert error.value.code=='gtin_not_in_document'
    assert not store.get(d['id'])['scan_rejection']
    await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100A'),GTIN,True)
    reopened=WarehouseStore(store.path)
    added=await add_warehouse_scan(reopened,svc,d['id'],foreign('INTRODUCEDQ100B'))
    assert not added.get('rejected') and added['scan']['confirmed_pn']=='PN-1'
    assert added['scan']['document_gtin']==GTIN
    checked=await check_document(reopened,svc,d['id'])
    assert checked['result']['rows'][0]['actual']==200
    assert not any(item['errors'] for item in checked['result']['codes'])
    duplicate=await add_warehouse_scan(reopened,svc,d['id'],foreign('INTRODUCEDQ100B'))
    assert duplicate['duplicate'] and len(reopened.get(d['id'])['scans'])==2
    other=document(store,quantity=300)
    with pytest.raises(WarehouseError):
        await add_warehouse_scan(store,svc,other['id'],foreign('INTRODUCEDQ100C'))


@pytest.mark.asyncio
async def test_existing_confirmations_are_adopted_and_changed_pn_is_not_guessed(store,svc):
    d=document(store,quantity=300)
    await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100A'),GTIN,True)
    # Model a document scanned before the binding table existed.
    with store.connection(True) as c:c.execute('DELETE FROM warehouse_shipment_pn_bindings')
    assert (await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100B')))['scan']['document_gtin']==GTIN
    current=store.get(d['id'])
    store.edit(d['id'],current['version'],pns={GTIN:'PN-CHANGED'})
    with pytest.raises(WarehouseError) as error:
        await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100C'))
    assert error.value.code=='gtin_not_in_document'
    chosen=await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100C'),GTIN,True)
    assert chosen['scan']['confirmed_pn']=='PN-CHANGED'


@pytest.mark.asyncio
async def test_deleting_last_foreign_scan_releases_mapping(store,svc):
    d=document(store,quantity=300)
    first=await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100A'),GTIN,True)
    store.delete_scan(d['id'],first['scan']['id'])
    assert store.remembered_shipment_pn(d['id'],FOREIGN) is None
    with pytest.raises(WarehouseError):await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100B'))


@pytest.mark.asyncio
async def test_automatic_target_keeps_immediate_status_and_quantity_checks(store,svc):
    # The foreign GTIN is external to the document, but its owner is this test org.
    svc.client.our_gtin=FOREIGN
    d=document(store,quantity=150);store.set_check_on_scan(d['id'],True)
    await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100A'),GTIN,True)
    rejected=await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100B'))
    assert rejected['rejected'] and len(store.get(d['id'])['scans'])==1
    isolation=store.get(d['id'])['scan_rejection']
    store.acknowledge_isolation(d['id'],isolation['id'],True)
    rejected=await add_warehouse_scan(store,svc,d['id'],foreign('EMITTEDQ50'))
    assert rejected['rejected'] and len(store.get(d['id'])['scans'])==1


def test_remembered_pn_is_shared_between_warehouse_clients(clients,store):
    a,b=clients;d=document(store,quantity=300);path='/api/warehouse/documents/'+d['id']+'/scans'
    assert a.post(path,json={'code':foreign('INTRODUCEDQ100A'),'document_gtin':GTIN,'pn_confirmed':True}).status_code==200
    response=b.post(path,json={'code':foreign('INTRODUCEDQ100B')})
    assert response.status_code==200,response.text
    assert response.json()['scan']['confirmed_pn']=='PN-1'


@pytest.mark.asyncio
async def test_changed_pn_during_api_check_requires_new_confirmation(store,svc,monkeypatch):
    # The foreign GTIN is external to the document, but its owner is this test org.
    svc.client.our_gtin=FOREIGN
    d=document(store,quantity=300);store.set_check_on_scan(d['id'],True)
    await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100A'),GTIN,True)
    original=svc.scan_batch
    async def change_pn(*args):
        results=await original(*args)
        current=store.get(d['id'])
        store.edit(d['id'],current['version'],pns={GTIN:'NEW-PN'})
        return results
    monkeypatch.setattr(svc,'scan_batch',change_pn)
    with pytest.raises(WarehouseError) as error:
        await add_warehouse_scan(store,svc,d['id'],foreign('INTRODUCEDQ100B'))
    assert error.value.code=='gtin_not_in_document'
    assert len(store.get(d['id'])['scans'])==1
