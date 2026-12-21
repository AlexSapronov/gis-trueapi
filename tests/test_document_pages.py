"""Pagination is applied to the final, visible selection; no N+1 reads."""
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
import main
from test_warehouse import store, svc, document, add, ORG, code
from warehouse_service import check_document


def test_constant_query_budget_and_stable_pages(store):
    for _ in range(25):
        document(store)
    statements = []
    original = store.connection
    @contextmanager
    def traced(write=False):
        with original(write) as db:
            db.set_trace_callback(lambda sql: statements.append(sql) if sql.startswith('SELECT') else None)
            yield db
    store.connection = traced
    def page(size, number=1):
        statements.clear()
        result = store.list_page(page_size=size, page=number, summary=True)
        assert len(statements) <= 5
        return result
    assert len(page(1)['documents']) == 1
    assert len(page(25)['documents']) == 25
    expected = [d['id'] for d in store.list()]
    actual = [d['id'] for p in range(1, 5) for d in page(7, p)['documents']]
    assert actual == expected and len(set(actual)) == 25
    assert not page(7, 5)['documents']
    assert page(7)['total'] == 25


async def test_computed_filter_and_visibility_before_pagination(store, svc):
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    ready = document(store)
    add(store, ready)
    await check_document(store, svc, ready['id'])
    completed = store.complete(ready['id'])
    hidden = document(store)
    add(store, hidden, code('INTRODUCEDQ100X'))
    await check_document(store, svc, hidden['id'])
    hidden = store.complete(hidden['id'])
    store.hide_packed_from_worker(hidden['id'], hidden['version'], hidden['revision'])
    for _ in range(10):
        document(store)
    result = store.list_page(warehouse_state='packing_ready', page_size=1, summary=True)
    assert result['total'] == 1
    assert [d['id'] for d in result['documents']] == [completed['id']]
    assert 'result' not in result['documents'][0]
    assert store.get(completed['id'])['result']['codes']
    legacy = store.list_page(warehouse_state='packing_ready', page_size=1)
    assert legacy['documents'][0]['result'] == store.get(completed['id'])['result']


def test_receipt_filter_and_global_sort(store):
    pending = document(store, 'receipt')
    scanning = document(store, 'receipt')
    store.set_receipt_requires_scanning(scanning['id'], True,
        version=scanning['version'], revision=scanning['revision'])
    for _ in range(4):
        document(store, 'receipt')
    assert store.list_page(receipt_state='receipt_needs_scanning', page_size=1)['documents'][0]['id'] == scanning['id']
    with store.connection(True) as db:
        db.execute('UPDATE warehouse_documents SET number=? WHERE id=?', ('A2', pending['id']))
        db.execute('UPDATE warehouse_documents SET number=? WHERE id=?', ('A10', scanning['id']))
    result = store.list_page(sort='number', page_size=1)
    assert result['documents'][0]['number'] == 'A2'
    assert store.list_page(sort='number', page_size=1, page=2)['documents'][0]['number'] == 'A10'


def test_api_page_validation_and_metadata(store, monkeypatch):
    monkeypatch.setattr(main, 'warehouse', store)
    for _ in range(3):
        document(store)
    client = TestClient(main.app)
    data = client.get('/api/warehouse/documents?page=2&page_size=2').json()
    assert (data['total'], data['page'], data['page_size'], data['pages']) == (3, 2, 2, 2)
    assert len(data['documents']) == 1
    for query in ('page_size=201', 'page=0', 'sort=invalid', 'page_size=0'):
        assert client.get('/api/warehouse/documents?' + query).status_code == 422
