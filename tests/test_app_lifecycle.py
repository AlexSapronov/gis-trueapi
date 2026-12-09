"""Real registrations, normal shutdown and partially started applications."""
from collections import Counter
from types import SimpleNamespace

import pytest
import main


def test_unique_http_registrations():
    from fastapi.testclient import TestClient
    # FastAPI resolves included routers when building its middleware stack.
    with TestClient(main.app) as client:
        assert client.get('/api/status').status_code == 200
    schema = main.app.openapi()
    # Also inspect included router source routes (OpenAPI alone overwrites duplicates).
    def walk(routes):
        for route in routes:
            if hasattr(route, 'original_router'):
                yield from walk(route.original_router.routes)
            else:
                yield route
    routes = list(walk(main.app.routes))
    pairs = Counter((method, r.path) for r in routes for method in getattr(r, 'methods', ()))
    assert all(n == 1 for n in pairs.values()), pairs
    assert sum(getattr(r, 'path', None) == '/static' for r in routes) == 1
    assert '/api/warehouse/documents' in schema['paths']
    assert not main.app.router.on_startup and not main.app.router.on_shutdown


@pytest.mark.parametrize('fail_at', [None, 0, 1, 2, 3])
async def test_lifespan_cleans_up_partial_start(monkeypatch, fail_at):
    events = []
    def component(index):
        def start():
            events.append(('start', index))
            if index == fail_at:
                raise RuntimeError('start failed')
        async def close():
            events.append(('close', index))
        return SimpleNamespace(start=start, close=close, aclose=close)
    for i, name in enumerate(('division','warehouse_coordinator','accounting_exporter','paper_withdrawals')):
        monkeypatch.setattr(main, name, component(i))
    monkeypatch.setattr(main, 'svc', component(-1))
    async def run():
        async with main.lifespan(main.app):
            events.append(('serve', None))
    if fail_at is None:
        await run()
        started = 4
    else:
        with pytest.raises(RuntimeError, match='start failed'):
            await run()
        started = fail_at + 1
    assert [i for event, i in events if event == 'start'] == list(range(started))
    assert [i for event, i in events if event == 'close'] == list(reversed(range(started))) + [-1]


@pytest.mark.parametrize('fail_recovery', [False, True])
async def test_recovery_is_awaited_before_start_and_failures_close_resources(monkeypatch, fail_recovery):
    events = []
    def component(index):
        async def initialize():
            import asyncio
            await asyncio.sleep(0)
            events.append(('initialize', index))
            if fail_recovery and index == 1:
                raise RuntimeError('recovery failed')
        def start():
            assert ('initialize', index) in events
            events.append(('start', index))
        async def close():
            events.append(('close', index))
        return SimpleNamespace(initialize=initialize, start=start, close=close, aclose=close)
    for i, name in enumerate(('division','warehouse_coordinator','accounting_exporter','paper_withdrawals')):
        monkeypatch.setattr(main, name, component(i))
    monkeypatch.setattr(main, 'svc', component(-1))
    async def run():
        async with main.lifespan(main.app):
            assert events == [(event, i) for i in range(4) for event in ('initialize','start')]
    if fail_recovery:
        with pytest.raises(RuntimeError, match='recovery failed'):
            await run()
        assert [i for event, i in events if event == 'start'] == [0]
        assert [i for event, i in events if event == 'close'] == [1, 0, -1]
    else:
        await run()
