import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from test_warehouse import store, document, code, GTIN
from warehouse_excel import scan_data
from warehouse_store import WarehouseError, WarehouseStore
from warehouse_service import refresh_gtd_splits, start_gtd_splits
from warehouse_division.errors import DivisionError


def reserved(store, state='ordering'):
    doc = document(store)
    raw = code('INTRODUCEDQ100'.ljust(20,'X'))
    original = store.add_scan(doc['id'], scan_data(raw))['scan']
    new = code('INTRODUCEDNEWQ30'.ljust(20,'X')) + '\x1d3030'
    source = raw + '\x1d3070'
    expected = [dict(cis=new[:38],quantity=30,role='new'), dict(cis=source[:38],quantity=70,role='source')]
    payload = dict(id='batch-1',state=state,expected_codes=expected)
    doc = store.create_split(doc['id'],original['id'],'request-1',[30],payload)
    return doc, original, new, source, payload


@pytest.mark.parametrize('state', ['ordering','reporting','failed'])
def test_all_scan_and_document_mutations_rejected_when_not_ready(store,state):
    doc, original, new, source, payload = reserved(store,state)
    assert doc['split_locked'] and not doc['split_rescan_allowed']
    attempts = [
        lambda: store.add_scan(doc['id'],scan_data(new)),
        lambda: store.add_scan(doc['id'],scan_data(source)),
        lambda: store.delete_scan(doc['id'],original['id']),
        lambda: store.edit(doc['id'],doc['version'],pns={GTIN:'CHANGED'}),
        lambda: store.delete(doc['id'],doc['version'],doc['revision']),
        lambda: store.start(doc['id'],reopen=True),
        lambda: store.append_codes(doc['id'],{},[],[]),
        lambda: store.complete(doc['id']),
    ]
    for attempt in attempts:
        with pytest.raises(WarehouseError) as exc:
            attempt()
        assert exc.value.code == 'split_document_locked'
    assert not store.get(doc['id'])['scans']


def test_only_expected_full_crypto_rescans_allowed_and_lock_persists_across_clients(store):
    doc, original, new, source, payload = reserved(store,'ready_to_rescan')
    other = WarehouseStore(store.path)
    assert other.get(doc['id'])['split_rescan_allowed']
    for raw in [code('FOREIGN'),new,source]:
        if raw in (new,source):
            other.add_scan(doc['id'],scan_data(raw))
        else:
            with pytest.raises(WarehouseError): other.add_scan(doc['id'],scan_data(raw))
    invalid = {**scan_data(new),'has_crypto':False}
    with pytest.raises(WarehouseError): other.add_scan(doc['id'],invalid)
    assert len(other.get(doc['id'])['scans']) == 2
    with pytest.raises(WarehouseError): other.delete_scan(doc['id'],other.get(doc['id'])['scans'][0]['id'])
    other.update_split(doc['id'],doc['splits'][0]['id'],{**payload,'state':'done'})
    assert other.get(doc['id'])['split_locked']
    with other.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET result=? WHERE id=?',
                  (json.dumps({'codes':[
                    {'cis':scan_data(new)['cis'],'status':'INTRODUCED','quantity':30},
                    {'cis':scan_data(source)['cis'],'status':'INTRODUCED','quantity':70}]}),doc['id']))
    assert not other.get(doc['id'])['split_locked']
    other.add_scan(doc['id'],scan_data(code('NEXT')))


def test_lock_remains_while_done_code_is_still_emitted_in_trueapi(store):
    doc, original, new, source, payload = reserved(store,'ready_to_rescan')
    store.add_scan(doc['id'],scan_data(new))
    store.update_split(doc['id'],doc['splits'][0]['id'],{**payload,'state':'done'})
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET result=? WHERE id=?',
                  (json.dumps({'codes':[{'cis':scan_data(new)['cis'],'status':'EMITTED'}]}),doc['id']))
    assert store.get(doc['id'])['split_locked']
    with pytest.raises(WarehouseError): store.add_scan(doc['id'],scan_data(code('NEXT')))


def test_sync_cannot_replace_lines_or_gtd_while_splitting(store):
    doc, original, new, source, payload = reserved(store)
    header = {k:doc[k] for k in ('kind','number','date','org_inn','org_name','recipient_inn','recipient_name')}
    with store.connection(True) as c:
        c.execute('INSERT INTO warehouse_shipment_sources VALUES (?,?,?)',(doc['org_inn'],'invoice-1',doc['id']))
    with pytest.raises(WarehouseError) as exc:
        store.sync_shipment_invoice('invoice-1',header,doc['lines'],gtd_rows=[],gtd_state='pending')
    assert exc.value.code=='split_document_locked'


@pytest.mark.asyncio
async def test_lock_is_durable_before_network_call_and_timeout_recovers_same_request(store):
    doc=document(store)
    raw=code('INTRODUCEDQ100'.ljust(20,'X'))
    original=store.add_scan(doc['id'],scan_data(raw))['scan']
    attempts=[]
    class Client:
        enabled=True
        async def create(self, raw_code, parts, request_id):
            attempts.append(request_id)
            # Simulate another workstation changing the document while POST is in flight.
            with ThreadPoolExecutor() as pool:
                future=pool.submit(WarehouseStore(store.path).add_scan,doc['id'],scan_data(code('NEXT')))
                with pytest.raises(WarehouseError): future.result()
            if len(attempts)==1:
                raise DivisionError('timeout after remote acceptance')
            return dict(id='recovered-batch',state='ordering',expected_codes=[])
    service=SimpleNamespace(division=Client())
    result={'ok':False,'gtd':{'split_required':[{'scan_id':original['id'],'parts':[30]}]}}
    await start_gtd_splits(store,service,store.get(doc['id']),result)
    saved=WarehouseStore(store.path).get(doc['id'])
    assert saved['split_locked'] and saved['splits'][0]['external_batch_id'] is None
    assert saved['splits'][0]['source_raw_code']==raw
    recovered=await refresh_gtd_splits(store,service,saved)
    assert attempts[0]==attempts[1]
    assert recovered['splits'][0]['external_batch_id']=='recovered-batch'
