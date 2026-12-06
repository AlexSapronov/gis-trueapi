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
async def test_unmarked_goods_need_independent_physical_confirmation(store,svc):
    buyer_policy(store)
    doc=document(store,rows=[['PN-1',GTIN,100],['BOLT','',2]])
    add(store,doc)
    await check_document(store,svc,doc['id'])
    current=store.complete(doc['id'])
    assert current['unmarked_pending'] and not current['packing_allowed'] and not current['shipping_allowed']
    with pytest.raises(WarehouseError):store.hide_packed_from_worker(doc['id'],current['version'],current['revision'])
    line=next(line for line in current['lines'] if not line['gtin'])
    with pytest.raises(WarehouseError):store.confirm_unmarked(doc['id'],current['version'],current['revision'],{line['line_id']:1})
    ready=store.confirm_unmarked(doc['id'],current['version'],current['revision'],{line['line_id']:2})
    assert ready['packing_allowed'] and ready['shipping_allowed']
    assert store.set_shipped(doc['id'],ready['version'],ready['revision'],True)['shipped_at']


def test_normal_shipping_blocks_unchecked_but_explicit_exception_is_audited(store):
    doc=document(store)
    with pytest.raises(WarehouseError) as error:store.set_shipped(doc['id'],doc['version'],doc['revision'],True)
    assert error.value.code=='shipment_not_ready'
    reason='Груз фактически выдан по бумажной накладной'
    shipped=store.set_shipped(doc['id'],doc['version'],doc['revision'],True,override_reason=reason)
    assert shipped['shipped_at'] and shipped['status']=='active' and shipped['result'] is None
    with store.connection() as c:
        import json
        event=c.execute("SELECT details FROM warehouse_events WHERE document_id=? AND action='shipped'",(doc['id'],)).fetchone()
    assert json.loads(event['details'])['override_reason']==reason


@pytest.mark.asyncio
async def test_foreign_gtin_needs_admin_approval_then_scans_without_worker_override(clients,store,svc):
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
async def test_changes_invalidate_unmarked_confirmation(store,svc):
    buyer_policy(store)
    doc=document(store,rows=[['PN-1',GTIN,100],['BOLT','',2]])
    add(store,doc);await check_document(store,svc,doc['id'])
    current=store.complete(doc['id']);line=next(line for line in current['lines'] if not line['gtin'])
    confirmed=store.confirm_unmarked(doc['id'],current['version'],current['revision'],{line['line_id']:2})
    assert confirmed['packing_allowed'] and confirmed['unmarked_confirmed_at']
    reopened=store.start(doc['id'],reopen=True)
    assert reopened['unmarked_pending'] and not reopened['packing_allowed']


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
