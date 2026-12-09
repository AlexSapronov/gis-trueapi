import asyncio
import subprocess
import sys
import pytest


def test_test_env_refuses_live_and_integrations(monkeypatch):
    from config import Settings
    monkeypatch.setenv('GIS_ENV', 'test')
    monkeypatch.setenv('GIS_MODE', 'live')
    with pytest.raises(ValueError):
        Settings()
    monkeypatch.setenv('GIS_MODE', 'mock')
    monkeypatch.setenv('ACCOUNTING_EXPORT_ENABLED', '1')
    with pytest.raises(ValueError):
        Settings()


def test_seed_idempotency_and_no_network(tmp_path, monkeypatch):
    import httpx
    from config import settings
    monkeypatch.setattr(settings, 'environment', 'test')
    monkeypatch.setattr(settings, 'mode', 'mock')
    monkeypatch.setattr(settings, 'warehouse_db', tmp_path / 'warehouse.sqlite3')
    monkeypatch.setattr(settings, 'tokens_file', tmp_path / 'tokens.json')
    monkeypatch.setattr(settings, 'accounting_export_enabled', False)
    async def no_network(*args, **kwargs):
        raise AssertionError('External network attempted')
    monkeypatch.setattr(httpx.AsyncClient, 'send', no_network)
    from home_test_seed import seed
    first = seed()
    assert seed() == first
    assert len(first) > 50
    from warehouse_store import WarehouseStore
    from service import build_service
    from warehouse_service import add_warehouse_scan, check_document, select_split_source
    store = WarehouseStore(settings.warehouse_db)
    service = build_service()
    async def exercise():
        doc = first[2]
        for raw in doc['codes']:
            result = await add_warehouse_scan(store, service, doc['document_id'], raw)
            assert not result.get('rejected'), result
        await check_document(store, service, doc['document_id'])
        # Real demo division state machine, fake signer, unchanged warehouse gates.
        from warehouse_division.backend import DivisionBackend
        from home_test_mock import install_demo_signer
        division = DivisionBackend(store, service.tokens, 'mock')
        install_demo_signer(division)
        service.division = division
        await division.initialize()
        split = next(d for d in first if d['number']=='TEST-GTD-SPLIT')
        key=split['document_id']; raw=split['codes'][0]
        assert not (await add_warehouse_scan(store,service,key,raw)).get('rejected')
        current=await check_document(store,service,key)
        selection=current['split_selection']
        assert selection
        await select_split_source(store,service,key,raw,selection['id'],current['version'])
        for _ in range(10):
            await division.advance_once()
            current=await check_document(store,service,key)
            if current['split_rescan_allowed']:break
        assert current['split_rescan_allowed'], current['splits']
        import json
        row=division.store.one('SELECT expected_codes FROM division_auto_split_batches WHERE id=?',
                               (current['splits'][0]['external_batch_id'],))
        for item in json.loads(row['expected_codes']):
            assert not (await add_warehouse_scan(store,service,key,item['code'])).get('rejected')
        current=store.get(key)
        if current['status']=='active':
            current=await check_document(store,service,key)
        assert current['can_complete'] or current['status']=='completed'
        await division.aclose()
        await service.aclose()
    asyncio.run(exercise())
    assert len(store.get(first[2]['document_id'])['scans']) == 2
