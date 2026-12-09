"""Slow local work, cancellation, stale writes and restart recovery."""
import asyncio
import threading
import time
from uuid import uuid4

import httpx
import pytest
import main
import warehouse_service
from local_work import run_local
from warehouse_service import check_document
from warehouse_store import WarehouseError, WarehouseStore
from warehouse_division.backend import DivisionBackend
from test_warehouse import store, svc, document, add, code


@pytest.mark.parametrize('cancel', [False, True])
async def test_heavy_check_keeps_health_responsive_and_rejects_stale_results(store, svc, monkeypatch, cancel):
    doc = document(store)
    add(store, doc)
    entered, release = threading.Event(), threading.Event()
    reconcile = warehouse_service.reconcile_gtd_fifo
    def slow(*args):
        entered.set()
        assert release.wait(5)
        return reconcile(*args)
    monkeypatch.setattr(warehouse_service, 'reconcile_gtd_fifo', slow)
    monkeypatch.setattr(main, 'warehouse', store)
    task = asyncio.create_task(check_document(store, svc, doc['id']))
    try:
        assert await asyncio.to_thread(entered.wait, 5)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=main.app), base_url='http://test') as client:
            response = await asyncio.wait_for(client.get('/api/status'), .75)
        assert response.status_code == 200
        if cancel:
            task.cancel()
            await asyncio.sleep(.02)
            assert not task.done()  # The worker/permit/lease remain owned until drained.
            assert store.get(doc['id'])['checking']
        else:
            # A different device changes the version while the old calculation runs.
            await run_local(store.add_scan, doc['id'], warehouse_service.scan_data(code('INTRODUCEDQ101')))
    finally:
        release.set()
    if cancel:
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        checked = await task
        assert not checked['check_current']  # existing API returns a stale, unusable result
        assert not checked['can_complete']
    current = store.get(doc['id'])
    assert not current['checking']
    assert not current['check_current']
    assert current['result_version'] != current['version']


async def test_parallelism_is_bounded_and_cancelled_work_holds_its_permit(caplog):
    lock = threading.Lock()
    release, full = threading.Event(), threading.Event()
    active = maximum = 0
    def work(secret):
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(active, maximum)
            if active == 4:
                full.set()
        assert release.wait(5)
        with lock:
            active -= 1
        return 1
    caplog.set_level('INFO', logger='gis.operations')
    tasks = [asyncio.create_task(run_local(work, 'token-full-KM-and-signature')) for _ in range(8)]
    try:
        assert await asyncio.to_thread(full.wait, 5)
        tasks[0].cancel()
        tasks[0].cancel()  # repeated cancellation still cannot release the permit
        await asyncio.sleep(.03)
        assert not tasks[0].done()
        assert maximum == 4
    finally:
        release.set()
        results = await asyncio.gather(*tasks, return_exceptions=True)
    assert isinstance(results[0], asyncio.CancelledError)
    assert maximum == 4 and active == 0
    assert 'token-full-KM-and-signature' not in caplog.text


async def test_interrupted_division_is_durable_and_not_replayed(tmp_path):
    backend = DivisionBackend(WarehouseStore(tmp_path/'warehouse.db'), None, 'mock')
    raw = '0104640638345218215DEMO000000000000000\x1d93dGVz'
    batch = await backend.create(raw, [30], str(uuid4()), True)
    with backend.store.transaction() as db:
        job = db.execute("SELECT id,target FROM division_jobs WHERE kind='order'").fetchone()
        db.execute("UPDATE division_jobs SET state='sending' WHERE id=?", (job['id'],))
        db.execute("UPDATE division_operations SET state='order_sending' WHERE id=?", (job['target'],))
    restarted = DivisionBackend(WarehouseStore(tmp_path/'warehouse.db'), None, 'mock')
    await run_local(restarted.service.recover_interrupted)
    assert restarted.service.job(job['id'])['state'] == 'unknown'
    assert restarted.service.operation(job['target'])['state'] == 'order_unknown'
    # Idempotent submit of the same job reads the saved outcome, with no gateway POST.
    async def forbidden(*args, **kwargs):
        raise AssertionError('external replay')
    restarted.service.gateway.oms = forbidden
    assert (await restarted.service.submit(job['id'], 'unused'))['state'] == 'unknown'
    assert restarted.signer_next('A'*40) is None


def test_coordinator_attempt_journal_survives_restart(store):
    doc = document(store)
    store.background.begin(doc['id'])
    restarted = WarehouseStore(store.path)
    restarted.background.recover()
    with restarted.connection() as db:
        saved = dict(db.execute('SELECT * FROM warehouse_background_attempts').fetchone())
    assert saved['document_id'] == doc['id'] and saved['state'] == 'interrupted'
    assert saved['attempts'] == 1 and saved['finished_at']
    restarted.background.begin(doc['id'])
    restarted.background.finish(doc['id'], 'failed', 'TimeoutError')
    with restarted.connection() as db:
        saved = dict(db.execute('SELECT * FROM warehouse_background_attempts').fetchone())
    assert saved['attempts'] == 2 and saved['error'] == 'TimeoutError'
