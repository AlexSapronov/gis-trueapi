"""Opt-in, local test faults. Never imported in office mode."""
import asyncio
import json
from config import settings
from mockclient import MockTrueApiClient
from trueapi import TrueApiError
from models import ErrorCategory
from local_work import run_local


class HomeTestClient(MockTrueApiClient):
    async def info(self, cises, token):
        if settings.environment != 'test' or not settings.is_mock:
            raise RuntimeError('Home test client outside test environment')
        import os
        path = settings.warehouse_db.parent / 'faults.json'
        if os.getenv('HOME_TEST_FAULTS') == '1' and path.exists():
            faults = json.loads(path.read_text(encoding='utf-8'))
            await asyncio.sleep(min(max(float(faults.get('delay_seconds', 0)), 0), 60))
            if faults.get('unavailable'):
                raise TrueApiError(ErrorCategory.API_UNAVAILABLE, 'ТЕСТ: проверка временно недоступна')
        records = await super().info(cises, token)
        return await run_local(self._division_state, cises, records)

    def _division_state(self, cises, records):
        for cis, record in zip(cises, records):
            # Reconcile demo division results from the same durable database.
            # This branch is exclusive to test/mock, not a warehouse-rule override.
            import sqlite3
            gtin, serial = self._split(cis)
            identity = '01' + gtin + '21' + serial if gtin else ''
            if settings.warehouse_db.exists():
                with sqlite3.connect(settings.warehouse_db) as c:
                    c.row_factory = sqlite3.Row
                    exists = c.execute("SELECT 1 FROM sqlite_master WHERE name='division_operations'").fetchone()
                    if exists:
                        issued = c.execute('SELECT quantity,state,pn FROM division_operations WHERE substr(new_code,1,38)=?', (identity,)).fetchone()
                        if issued:
                            record['cisInfo'].update(quantityInPack=issued['quantity'],
                                status='INTRODUCED' if issued['state']=='done' else 'EMITTED',
                                ownerInn='0000000001', ownerName='ТЕСТ · организация 1')
                        else:
                            done=c.execute("SELECT COALESCE(SUM(quantity),0) FROM division_operations WHERE source=? AND state='done'", (identity,)).fetchone()[0]
                            record['cisInfo']['quantityInPack'] -= done
            if 'WRONGOWNER' in cis:
                record['cisInfo'].update(ownerInn='0000000002', ownerName='ТЕСТ · другой владелец')
        return records


def install_demo_signer(division):
    """Drive existing demo protocol with a non-cryptographic 'demo' signature."""
    if settings.environment != 'test' or not settings.is_mock or division.settings.mode != 'demo':
        raise RuntimeError('Demo signer is restricted to home test/mock/demo')
    advance = division.advance_once
    lock = asyncio.Lock()
    async def advance_test():
        if settings.environment != 'test' or not settings.is_mock or division.settings.mode != 'demo':
            raise RuntimeError('Demo signer outside home test')
        async with lock:
            await advance()
            jobs = await run_local(division.store.all,
                "SELECT id FROM division_jobs WHERE state='prepared' AND kind IN ('order','report')")
            for job in jobs:
                await division.service.submit(job['id'], 'demo')
            await advance()
    division.advance_once = advance_test


def install_http_faults(app):
    """Local-file fault control, explicitly gated; never an unauthenticated API."""
    import os
    if settings.environment != 'test' or not settings.is_mock:
        raise RuntimeError('HTTP faults outside test/mock')
    if os.getenv('HOME_TEST_FAULTS') != '1':
        return
    from fastapi.responses import JSONResponse
    def read_fault():
        path=settings.warehouse_db.parent/'http-faults.json'
        return json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
    @app.middleware('http')
    async def test_http_fault(request, call_next):
        if request.method!='POST' or request.url.path!='/api/warehouse/mobile/scans':
            return await call_next(request)
        fault=await run_local(read_fault)
        await asyncio.sleep(min(max(float(fault.get('delay_seconds',0)),0),60))
        if fault.get('mode')=='before_commit':
            return JSONResponse({'message':'ТЕСТ: нет подтверждения сервера'},status_code=503)
        response=await call_next(request)
        if fault.get('mode')=='after_commit' and response.status_code==200:
            return JSONResponse({'message':'ТЕСТ: ответ после commit потерян'},status_code=503)
        return response

