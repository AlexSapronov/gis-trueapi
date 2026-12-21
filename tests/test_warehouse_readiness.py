import asyncio
from datetime import datetime,timezone

import pytest

from test_warehouse import store,svc,clients,document,code,GTIN,ORG,add
from warehouse_excel import make_xlsx
from warehouse_service import check_document,add_warehouse_scan
from warehouse_store import WarehouseError
import warehouse_store


def buyer_policy(store):
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')


@pytest.mark.asyncio
@pytest.mark.parametrize('completed',[False,True])
@pytest.mark.parametrize('customer',['unknown','clarify'])
async def test_checked_mixed_shipment_needs_policy_for_handoff_and_shipping(store,svc,completed,customer):
    if customer=='clarify':
        store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Уточнить']]}),'buyers.xlsx')
    doc=document(store,rows=[['PN-1',GTIN,100],['BOLT','',2]])
    add(store,doc)
    current=await check_document(store,svc,doc['id'])
    if completed:current=store.complete(doc['id'])
    assert not current['packing_allowed'] and not current['shipping_allowed']
    assert current['marking_policy']['action']=='clarify'
    assert current['warehouse_status']=='Можно паковать'
    with pytest.raises(WarehouseError,match='Уточните у менеджера'):
        store.hide_packed_from_worker(doc['id'],current['version'],current['revision'])
    assert store.get(doc['id'])['warehouse_visible']
    with pytest.raises(WarehouseError,match='Уточните у менеджера'):
        store.set_shipped(doc['id'],current['version'],current['revision'],True)
    with pytest.raises(WarehouseError,match='Уточните у менеджера'):
        store.set_shipped_many([dict(document_id=doc['id'],version=current['version'],revision=current['revision'])])
    assert not store.get(doc['id'])['shipped_at']
    buyer_policy(store)
    ready=store.get(doc['id'])
    assert store.set_shipped(doc['id'],ready['version'],ready['revision'],True)['shipped_at']


def test_unchecked_shipment_is_not_authorized_by_a_reason(clients,store):
    admin,_=clients;doc=document(store)
    response=admin.post('/api/admin/warehouse/documents/'+doc['id']+'/shipped',headers={'X-Admin-Key':'test-admin'},
        json={'version':doc['version'],'revision':doc['revision'],'shipped':True,'override_reason':'Историческая причина не заменяет проверку API'})
    assert response.status_code==409 and response.json()['code']=='shipment_not_ready'
    assert not store.get(doc['id'])['shipped_at']


@pytest.mark.asyncio
async def test_foreign_gtin_needs_admin_approval_then_scans_without_worker_override(clients,store,svc):
    config=store.application_settings()
    store.update_settings(config['revision'],{**config['values'],'worker_confirm_shipment_pn':False})
    admin,worker=clients;doc=document(store,quantity=200)
    actual='04630750320507';raw=code().replace(GTIN,actual)
    path='/api/warehouse/documents/'+doc['id']+'/scans'
    rejected=worker.post(path,json={'code':raw,'document_gtin':GTIN,'pn_confirmed':True})
    assert rejected.status_code==409 and rejected.json()['code']=='pn_approval_required'
    body={'version':doc['version'],'revision':doc['revision'],'gtin':actual,'document_gtin':GTIN}
    endpoint='/api/admin/warehouse/documents/'+doc['id']+'/pn-approval'
    assert worker.post(endpoint,json=body).status_code==403
    approved=admin.post(endpoint,headers={'X-Admin-Key':'test-admin'},json=body)
    assert approved.status_code==200,approved.text
    result=worker.post(path,json={'code':raw})
    assert result.status_code==200,result.text
    scan=store.get(doc['id'])['scans'][0]
    assert scan['gtin']==actual and scan['document_gtin']==GTIN


def test_scan_mode_cannot_be_changed_by_worker(clients,store):
    admin,worker=clients;doc=document(store)
    assert worker.post('/api/warehouse/documents/'+doc['id']+'/scan-settings',json={'enabled':True}).status_code==403
    response=admin.post('/api/admin/warehouse/documents/'+doc['id']+'/scan-settings',headers={'X-Admin-Key':'test-admin'},
        json={'enabled':True,'version':doc['version'],'revision':doc['revision']})
    assert response.status_code==200 and response.json()['check_on_scan']


@pytest.mark.asyncio
async def test_owner_warning_expiry_invalidates_completed_unshipped_document(store,svc,monkeypatch):
    instant=datetime(2026,12,9,20,59,59,tzinfo=timezone.utc)
    class Clock(datetime):
        @classmethod
        def now(cls,tz=None):return instant.astimezone(tz)
    monkeypatch.setattr(warehouse_store,'datetime',Clock)
    doc=document(store);add(store,doc)
    info=svc.client.info
    async def other_owner(*args):
        result=await info(*args)
        for row in result:row['cisInfo']['ownerInn']='7777777777'
        return result
    svc.client.info=other_owner
    checked=await check_document(store,svc,doc['id'])
    assert checked['can_complete']
    completed=store.complete(doc['id'])
    assert completed['check_current']
    instant=datetime(2026,12,9,21,tzinfo=timezone.utc)
    expired=store.get(doc['id'])
    assert not expired['check_current'] and not expired['packing_allowed']


def test_owner_policy_requires_explicit_timezone_and_can_disable_grace(store):
    from app_settings import ApplicationSettings
    with pytest.raises(ValueError):ApplicationSettings(owner_mismatch_until='2026-12-10T00:00:00')
    current=store.application_settings()
    configured=store.update_settings(current['revision'],{**current['values'],'owner_mismatch_until':''})
    assert configured['values']['owner_mismatch_until']==''


@pytest.mark.asyncio
async def test_failed_recheck_does_not_reauthorize_previous_success(store,svc):
    doc=document(store);add(store,doc)
    assert (await check_document(store,svc,doc['id']))['can_complete']
    async def timeout(*args):raise TimeoutError()
    svc.scan_batch=timeout
    with pytest.raises(TimeoutError):await check_document(store,svc,doc['id'])
    failed=store.get(doc['id'])
    assert failed['result']['ok'] and not failed['check_current'] and not failed['can_complete']


@pytest.mark.asyncio
async def test_stale_marking_check_still_blocks_mixed_shipment(store,svc):
    buyer_policy(store)
    doc=document(store,rows=[['PN-1',GTIN,100],['BOLT','',2]])
    add(store,doc);await check_document(store,svc,doc['id'])
    current=store.complete(doc['id'])
    assert current['packing_allowed']
    reopened=store.start(doc['id'],reopen=True)
    assert not reopened['packing_allowed'] and not reopened['shipping_allowed']
    checked=await check_document(store,svc,doc['id'])
    assert checked['packing_allowed'] and checked['shipping_allowed']


@pytest.mark.asyncio
async def test_legacy_unmarked_confirmation_is_ignored(store,svc):
    buyer_policy(store)
    doc=document(store,rows=[['PN-1',GTIN,100],['BOLT','',2]])
    add(store,doc);await check_document(store,svc,doc['id'])
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET unmarked_confirmed_version=-1,unmarked_confirmed_at=? WHERE id=?',('2099-01-01',doc['id']))
    current=store.get(doc['id'])
    assert current['packing_allowed'] and current['shipping_allowed']
    assert current['packing_ready_at']==current['result_at']


@pytest.mark.asyncio
async def test_disabled_reports_do_not_block_completion_or_dispatch(store,svc):
    from warehouse_coordinator import WarehouseCoordinator
    buyer_policy(store)
    doc=document(store,quantity=200);add(store,doc)
    checked=await check_document(store,svc,doc['id'])
    issue=store.report_issue(doc['id'],checked['version'],checked['result_at'],'Недостача')
    store.return_to_warehouse(doc['id'],issue['id'],'Продолжайте сборку','reply')
    current=store.get(doc['id'])
    store.request_help(doc['id'],current['version'],current['revision'],'other','','old-help')
    values=store.application_settings()
    store.update_settings(values['revision'],{**values['values'],'report_issues':False})
    add(store,doc,code('INTRODUCEDQ100B'))
    coordinator=WarehouseCoordinator(lambda:store,lambda:svc,quiet_seconds=0)
    await coordinator.tick()
    tasks=list(coordinator.running.values())
    assert tasks
    await asyncio.gather(*tasks)
    current=store.get(doc['id'])
    assert current['open_issues']==1 and current['pending_returns']==1
    assert current['status']=='completed' and current['shipping_allowed']
    assert store.list()[0]['workflow_features']=={'reports':False,'returns':False}
    assert store.set_shipped(doc['id'],current['version'],current['revision'],True)['shipped_at']
