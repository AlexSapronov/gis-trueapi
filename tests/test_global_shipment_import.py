"""Accounting uploads against durable shipment sources (no production data)."""
import pytest
from fastapi.testclient import TestClient

import main
from models import Organization
from organizations import registry
from shipment_bulk import import_bulk
from shipment_report import report_sheets
from test_repeat_shipments import history, line, task
from test_shipment_bulk import excel, gtd_book, row
from test_warehouse import GTIN, code, store, svc
from test_xml_ready_report import queue
from warehouse_excel import make_xlsx, scan_data
from warehouse_service import check_document


def create(store, *values):
    return import_bulk(store, excel(*values))['results'][0]['document_id']


def test_missing_from_current_warehouse_list(store):
    key = create(store, task(1))
    result = import_bulk(store, excel(row(invoice=2, good=11)), gtd_book(line('A')))
    assert result['warehouse_counts']['created'] == 1
    assert result['accounting_counts']['linked_existing'] == 1
    assert history(store)[key]['accounting_links'][0]['number'] == 'A'
    assert store.get(key)['gtd_state'] == 'ready'
    assert report_sheets(result)['Результаты импорта'][2][2:5] == [
        'Вне списка', 'Привязано вне списка Фларпа', 'A']


@pytest.mark.asyncio
async def test_scanned_9pxth_accounting_only_and_xml(store, svc, monkeypatch):
    sender, recipient = '7805809950', '7724685256'
    gtin, declaration = '04652295797286', '10228020/041226/5304656/1'
    monkeypatch.setitem(registry._orgs, sender, Organization(inn=sender, name='Test'))
    svc.tokens.set(sender, 'mock')
    info = svc.client.info

    async def owned(cises, token):
        records = await info(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = sender
        return records

    monkeypatch.setattr(svc.client, 'info', owned)
    key = create(store, row(invoice=42, number='9PXTH', pn='LTSA-E607TWETAIT', good=675994,
                            quantity=295000, gtin=gtin, org=sender, recipient=recipient))
    with store.connection(True) as db:
        db.execute("UPDATE warehouse_documents SET date='2026-12-14' WHERE id=?", (key,))
    for i in range(59):
        store.add_scan(key, scan_data(code(f'INTRODUCEDQ5000X{i}').replace(GTIN, gtin)))
    before = await check_document(store, svc, key)
    assert before['warehouse_state'] == 'waiting_invoice'
    assert len({s['cis'] for s in before['scans']}) == 59
    book = make_xlsx({'Бух': [
        ['Number','FromINN','ToINN','IsReturn','Date','GoodId','Amount','Declaration','Price','CurrencyCode'],
        ['В004783',sender,recipient,0,'14.12.2026',675994,295000,declaration,'0,058',840]]})
    result = import_bulk(store, gtd_content=book)
    report_id = result['report_url'].split('/')[-1]
    after = store.get(key)
    for field in ('id', 'invoice_id', 'lines', 'shipment_items', 'scans', 'shipped_at'):
        assert after[field] == before[field]
    assert not after['check_current'] and not queue(store, report_id)
    link, = history(store)[key]['accounting_links']
    assert (link['number'], link['good_id'], link['declaration'], link['quantity']) == (
        'В004783', '675994', declaration, 295000)
    assert (link['document_date'], link['unit_price'], link['currency']) == ('2026-12-14','0.058','840')
    checked = await check_document(store, svc, key)
    assert checked['warehouse_state'] == 'packing_ready', checked['result']
    assert queue(store, report_id) == [['В004783', '9PXTH', '42', '', recipient, sender,
                                       '675994', declaration, 295000]]
    import_bulk(store, gtd_content=book)
    assert store.get(key) == checked


@pytest.mark.parametrize('first,second', [(1, 2), (2, 1)])
def test_absent_competitor_blocks_both(store, first, second):
    create(store, task(first))
    report = import_bulk(store, excel(task(second)), gtd_book(line('ONE')))
    assert report['accounting_counts']['ambiguous'] == 2
    assert all(not x['accounting_links'] and x['gtd_state'] == 'invalid' for x in report['results'])


@pytest.mark.parametrize('reverse', [False, True])
def test_global_exact_composition_and_split(store, reverse):
    extra = row(invoice=2, number='TASK2', good=12, quantity=2, gtin='', flag='Нет')
    a, b = [task(1)], [task(2), extra]
    for values in ([b, a] if reverse else [a, b]):
        create(store, *values)
    rows = [line('B'), line('B', 2, good=12), line('A', 40), line('A', 60, 'DT-2')]
    report = import_bulk(store, None, gtd_book(*(rows[::-1] if reverse else rows)))
    assert {x['number']: sorted((l['number'], l['declaration'], l['quantity'])
                                for l in x['accounting_links']) for x in report['results']} == {
        'TASK1': [('A','DT-1',40), ('A','DT-2',60)], 'TASK2': [('B','DT-1',100)]}
    before = history(store)
    import_bulk(store, None, gtd_book(*rows[::-1]))
    assert history(store) == before


@pytest.mark.parametrize('dt', ['DT-1', 'CHANGED'])
def test_owned_invoice_unavailable_even_when_declaration_changes(store, dt):
    first = import_bulk(store, excel(task(1)), gtd_book(line('A')))['results'][0]['document_id']
    before = store.get(first)
    second = create(store, task(2))
    report = import_bulk(store, None, gtd_book(line('A', dt=dt)))
    assert report['accounting_counts']['conflict'] == 1
    assert not history(store)[second]['accounting_links']
    assert store.get(first)['gtd_rows'][0]['declaration'] == dt
    if dt == 'DT-1':
        assert store.get(first) == before
    else:
        assert report['accounting_counts']['corrected'] == 1
    assert 'A' in store.get(second)['gtd_message']


@pytest.mark.parametrize('bad', [line('A', 99), line('A', good=11),
                                 [*line('A')[:-1], '9999999999']])
def test_missing_or_short_never_ready(store, bad):
    key = create(store, task(1))
    import_bulk(store, None, gtd_book(bad))
    doc = store.get(key)
    assert doc['gtd_state'] != 'ready' and not doc['gtd_rows']
    assert 'GoodId 10' in doc['gtd_message']


def test_rollback_after_accounting_write(store, monkeypatch):
    key = create(store, task(1))
    store.add_scan(key, scan_data(code()))
    before, latest = store.get(key), history(store)

    def fail(report):
        assert store.get(key)['gtd_state'] == 'ready'
        raise RuntimeError('failed report')

    monkeypatch.setattr(store, 'save_bulk_report', fail)
    with pytest.raises(RuntimeError, match='failed report'):
        import_bulk(store, None, gtd_book(line('A')))
    assert store.get(key) == before and history(store) == latest


def test_http_accounting_only(store, monkeypatch):
    key = create(store, task(1))
    monkeypatch.setattr(main, 'warehouse', store)
    monkeypatch.setattr(main.settings, 'admin_key', 'bulk-test')
    client = TestClient(main.app, headers={'X-Admin-Key': 'bulk-test'})
    path = '/api/admin/warehouse/shipment-invoices'
    assert client.post(path).status_code == 422
    response = client.post(path, files={'gtd_file': ('a.xlsx', gtd_book(line('A')))})
    assert response.status_code == 200 and store.get(key)['gtd_state'] == 'ready'


def test_exclude_archived_deleted_samples_and_shipped(store):
    for invoice, field in enumerate(('archived_at', 'deleted_at', 'shipped_at'), 1):
        key = create(store, task(invoice))
        with store.connection(True) as db:
            db.execute(f"UPDATE warehouse_documents SET {field}='2026-12-01' WHERE id=?", (key,))
    import_bulk(store, excel(row(invoice=4, recipient=None)), samples=True)
    active = create(store, task(5))
    result = import_bulk(store, None, gtd_book(line('A')))
    assert [r['document_id'] for r in result['results']] == [active]
    assert store.get(active)['gtd_state'] == 'ready'


def test_no_number_or_return_cannot_create_binding(store):
    key = create(store, task(1))
    import_bulk(store, None, gtd_book(line('')))
    assert 'Number' in store.get(key)['gtd_message']
    returns = make_xlsx({'ГТД': [
        ['Number', 'GoodId', 'Amount', 'Declaration', 'FromINN', 'ToINN', 'IsReturn'],
        [*line('RETURN'), 1]]})
    import_bulk(store, None, returns)
    assert not history(store)[key]['accounting_links'] and not store.get(key)['gtd_rows']


@pytest.mark.asyncio
async def test_corrected_accounting_only_invalidates_check_but_keeps_scans(store, svc):
    key = create(store, task(1))
    store.add_scan(key, scan_data(code()))
    import_bulk(store, None, gtd_book(line('A')))
    await check_document(store, svc, key)
    before = store.complete(key)
    import_bulk(store, None, gtd_book(line('A', 40, 'D1'), line('A', 60, 'D2')))
    after = store.get(key)
    assert after['status'] == 'active' and not after['check_current']
    assert after['scans'] == before['scans']
    assert (await check_document(store, svc, key))['warehouse_state'] == 'split_required'


def test_same_invoice_id_for_different_senders(store):
    from test_warehouse import ORG2
    first = create(store, task(1))
    second = create(store, row(invoice=1, org=ORG2))
    other = line('B')
    other[-2] = ORG2
    import_bulk(store, None, gtd_book(line('A'), other))
    latest = history(store)
    assert latest[first]['accounting_links'][0]['number'] == 'A'
    assert latest[second]['accounting_links'][0]['number'] == 'B'
