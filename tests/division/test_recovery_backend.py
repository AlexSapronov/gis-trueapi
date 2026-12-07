import json
from uuid import uuid4
import pytest
from tokens import FileTokenStore
from warehouse_store import WarehouseStore
from warehouse_division.backend import DivisionBackend
from warehouse_division.clients import RemoteError
from .test_backend import CODE, THUMB, signed


@pytest.fixture
def backend(tmp_path):
    return DivisionBackend(WarehouseStore(tmp_path/'warehouse.sqlite3'), FileTokenStore(tmp_path/'tokens.json'), 'mock')


async def test_failed_batch_retries_existing_emission_through_signer(backend):
    batch = await backend.create(CODE, [30], str(uuid4()), True)
    await backend.signer_result(signed(backend.signer_next(THUMB)))
    await backend.status(batch['id'])
    report = backend.signer_next(THUMB)
    await backend.signer_result(signed(report))
    original = backend.service.gateway.oms
    async def reject(inn, path, *args, **kwargs):
        if path.endswith('/report/info'): return {'reportStatus':'FAILED'}
        if path.endswith('/receipt'):
            return {'results':[{'resultDocId':args[0]['resultDocId'],'state':'FAILED','code':1090,'message':'УОТ'}]}
        return await original(inn, path, *args, **kwargs)
    backend.service.gateway.oms = reject
    assert (await backend.status(batch['id']))['state'] == 'failed'
    from test_warehouse import document
    from warehouse_excel import scan_data
    doc = document(backend.warehouse)
    scan = backend.warehouse.add_scan(doc['id'],scan_data(CODE))['scan']
    backend.warehouse.create_split(doc['id'],scan['id'],str(uuid4()),[30],
                                   {'id':batch['id'],'state':'failed'})
    job_id = report['id'].removeprefix('division:')
    item = next(j for j in backend.jobs()['jobs'] if j['id']==job_id)
    assert item['can_retry'] and item['receipt_available'] and item['remote_status']=='FAILED'
    await backend.retry_report(job_id)
    assert backend.warehouse.get(doc['id'])['splits'][0]['state']=='reporting'
    assert backend.store.one("SELECT count(*) n FROM division_jobs WHERE kind='order'")['n']==1
    replacement = backend.signer_next(THUMB)
    assert replacement['kind']=='report' and replacement['id']!=report['id']
    backend.service.gateway.oms = original
    await backend.signer_result(signed(replacement))
    assert (await backend.status(batch['id']))['state']=='ready_to_rescan'
    assert backend.service.job(job_id)['state']=='rejected'


async def test_cancel_rejected_batch_frees_source(backend):
    batch = await backend.create(CODE,[30],str(uuid4()))
    job = backend.signer_next(THUMB)
    async def reject(*args, **kwargs): raise RemoteError('Заказ отклонён')
    backend.service.gateway.oms = reject
    await backend.signer_result(signed(job))
    await backend.status(batch['id'])
    await backend.cancel_order(job['id'].removeprefix('division:'))
    assert backend.store.one('SELECT state FROM division_auto_split_batches WHERE id=?',(batch['id'],))['state']=='cancelled'
    assert (await backend.service.scan(CODE))['reserved']==0
    assert (await backend.create(CODE,[30],str(uuid4())))['state']=='ordering'


async def test_orphan_queue_continues_after_error(backend):
    with backend.store.transaction() as db:
        ids=[backend.service._insert_job(db,'report','7700000000',None,'{}') for _ in range(2)]
        db.execute("UPDATE division_jobs SET state='accepted'")
    checked=[]
    async def poll(job_id):
        checked.append(job_id)
        if job_id==ids[0]: raise RemoteError('Первый отчёт недоступен')
    backend.service.poll_report=poll
    await backend.advance_once()
    assert checked==ids


async def test_cancel_releases_warehouse_lock_with_audit_and_restart(backend):
    from test_warehouse import document
    from warehouse_excel import scan_data
    doc = document(backend.warehouse)
    scan = backend.warehouse.add_scan(doc['id'], scan_data(CODE))['scan']
    request_id = str(uuid4())
    batch = await backend.create(CODE,[30],request_id)
    backend.warehouse.create_split(doc['id'],scan['id'],request_id,[30],batch)
    job = backend.signer_next(THUMB)
    async def reject(*args, **kwargs): raise RemoteError('Заказ отклонён')
    backend.service.gateway.oms = reject
    await backend.signer_result(signed(job))
    # Simulate a crash after the operation is cancelled, before batch cleanup.
    backend.service.cancel(job['id'].removeprefix('division:'))
    recovered = DivisionBackend(backend.warehouse, None, 'mock')
    await recovered.advance_once()
    assert recovered.store.one('SELECT count(*) n FROM warehouse_splits')['n']==0
    assert recovered.store.one("SELECT count(*) n FROM warehouse_events WHERE action='gtd_split_cancelled'")['n']==1
    assert recovered.warehouse.get(doc['id'])['version'] > doc['version']
