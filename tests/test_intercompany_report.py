from datetime import date, datetime
import io

import openpyxl
import pytest
from fastapi.testclient import TestClient

import main
from intercompany_report import build_report, export_report
from test_warehouse import store
from warehouse_store import WarehouseError


def seed(store, doc_id, org='111', shipped='2026-12-01T10:00:00+00:00',
         mode='sale', deleted=None, state='ready', items=None, rows=None):
    if items is None:
        items = [('1', 'gtin', '000PN', 100)]
    if rows is None:
        rows = [('1', 'gtin', 60, 'DT1'), ('1', 'gtin', 40, 'DT2')]
    with store.connection(True) as db:
        db.execute("""INSERT INTO warehouse_documents
            (id,kind,number,date,org_inn,org_name,recipient_name,recipient_inn,strict_owner,
             created_at,updated_at,shipped_at,shipment_mode,deleted_at,gtd_state)
             VALUES (?,'shipment',?,'2026-11-01',?,'Org','Buyer','222',0,
                     '2026-11-01','2026-11-01',?,?,?,?)""",
                   (doc_id, doc_id, org, shipped, mode, deleted, state))
        db.executemany('INSERT INTO warehouse_shipment_items VALUES (?,?,?,?,?)',
                       [(doc_id, *item) for item in items])
        db.executemany('INSERT INTO warehouse_gtd_rows VALUES (?,?,?,?,?,?,?,?)',
                       [(doc_id, i, *row, 'Sheet', i) for i, row in enumerate(rows, 1)])


DAY = date(2026, 12, 1)


def test_period_sender_grouping_and_exclusions(store):
    seed(store, 'a', shipped='2026-11-30T21:00:00+00:00')
    seed(store, 'b', shipped='2026-12-01T20:59:59+00:00')
    seed(store, 'next', shipped='2026-12-01T21:00:00+00:00')
    seed(store, 'previous', shipped='2026-11-30T20:59:59+00:00')
    seed(store, 'other', org='333')
    seed(store, 'unshipped', shipped=None)
    seed(store, 'samples', mode='samples')
    seed(store, 'deleted', deleted='2026-12-02')
    result = build_report(store, '111', DAY, DAY)
    assert result['rows'] == [['000PN', 120, 'DT1', '1'], ['000PN', 80, 'DT2', '1']]
    assert result['documents'] == 2 and result['quantity'] == 200
    assert {row[1] for row in result['detail']} == {'a','b'}
    assert not result['problems']
    assert build_report(store, '333', DAY, DAY)['quantity'] == 100
    with pytest.raises(WarehouseError):
        build_report(store, '111', date(2026, 12, 2), DAY)


def test_daily_summary_and_exact_mark_timestamp(store):
    seed(store, 'a', shipped='2026-11-30T21:00:00+00:00')
    seed(store, 'b', shipped='2026-12-01T10:15:42+00:00')
    seed(store, 'c', shipped='2026-12-01T21:00:00+00:00')
    end = date(2026, 12, 2)
    report = build_report(store, '111', DAY, end)
    assert report['rows'] == [['000PN', 180, 'DT1', '1'], ['000PN', 120, 'DT2', '1']]
    assert report['daily'] == [
        ['000PN', 120, 'DT1', '2026-12-01', '1'], ['000PN', 80, 'DT2', '2026-12-01', '1'],
        ['000PN', 60, 'DT1', '2026-12-02', '1'], ['000PN', 40, 'DT2', '2026-12-02', '1']]
    wb = openpyxl.load_workbook(io.BytesIO(export_report(report, '111', DAY, end)))
    assert wb['Сводная по дням']['D2'].value == datetime(2026, 12, 1)
    assert wb['Сводная по дням']['D4'].value == datetime(2026, 12, 2)
    assert wb['Отгрузки']['A2'].value == datetime(2026, 12, 1)
    assert wb['Отгрузки']['H2'].value == datetime(2026, 12, 1)
    assert wb['Отгрузки']['H4'].value == datetime(2026, 12, 1, 13, 15, 42)
    assert wb['Отгрузки']['H6'].value == datetime(2026, 12, 2)


def test_missing_or_mismatched_gtd_is_not_guessed(store):
    seed(store, 'bad', items=[('1','gtin','A',100), ('2','','B',10)],
         rows=[('1','gtin',99,'DT1'), ('3','gtin','1','DT2')])
    seed(store, 'legacy', items=[], rows=[])
    seed(store, 'ok', items=[('4','gtin','=literal',3)], rows=[('4','gtin',3,'001/02')])
    report = build_report(store, '111', DAY, DAY)
    assert report['rows'] == [['=literal', 3, '001/02', '4']]
    assert report['documents'] == 2 and report['included_documents'] == 1
    assert len(report['problems']) == 3
    workbook = openpyxl.load_workbook(io.BytesIO(export_report(report, '111', DAY, DAY)))
    assert list(workbook['Сводная'].values) == [('PN','Количество, шт.','ГТД','GoodId'), ('=literal',3,'001/02','4')]
    assert workbook['Сводная']['A2'].data_type == 's'
    assert workbook['Сводная']['C2'].data_type == 's'
    assert workbook['Проблемы'].max_row == 4


def test_admin_report_requires_authentication(monkeypatch):
    monkeypatch.setattr(main.settings, 'admin_key', 'test-intercompany-key')
    client = TestClient(main.app)
    assert client.get('/admin/intercompany-report', follow_redirects=False).status_code == 303
    path = '/api/admin/intercompany-report.xlsx?org_inn=111&start=2026-12-01&end=2026-12-01'
    assert client.get(path).status_code == 403
    response = client.get('/admin/intercompany-report', headers={'X-Admin-Key':'test-intercompany-key'})
    assert response.status_code == 200 and 'Межфирменные продажи' in response.text


@pytest.mark.parametrize('reverse', [False, True])
def test_upload_preserves_accounting_rows(monkeypatch, reverse):
    from test_shipment_bulk import flarp_excel, row, gtd_row
    from warehouse_excel import make_xlsx

    monkeypatch.setattr(main.settings, 'admin_key', 'test-key')
    client = TestClient(main.app)
    path = '/api/admin/intercompany-report.xlsx'
    assert client.post('/api/admin/session', json={'key': 'test-key'}).status_code == 200
    page = client.get('/admin/intercompany-report')
    assert '/static/intercompany-report.js' in page.text and 'name="gtd_file"' in page.text
    headers = {'X-Admin-Request': '1'}
    a = row(quantity=30)
    b = row(invoice=2, quantity=70)
    c = row(invoice=3, org='333')
    gtd = make_xlsx({'ГТД': [
        ['Number', 'GoodId', 'Amount', 'Declaration', 'FromINN', 'ToINN', 'Date'],
        ['БУХ-1', *gtd_row(a, 50, '001')[1:], '01.12.2026'],
        ['БУХ-2', *gtd_row(a, 50, '002')[1:], '02.12.2026'],
        gtd_row(c, 100, '001')]})
    files = {'file': ('list.xlsx', flarp_excel(b, a, c) if reverse else flarp_excel(a, b, c)), 'gtd_file': ('acc.xlsx', gtd)}
    assert client.post(path, files=files).status_code == 403
    response = client.post(path, files=files, headers=headers)
    assert response.status_code == 200 and response.headers['cache-control'] == 'no-store'
    book = openpyxl.load_workbook(io.BytesIO(response.content))
    assert sorted(list(book['Сводная'].values)[1:]) == sorted([
        ('PN', 50, '001', a[7], '10'), ('PN', 50, '002', a[7], '10'), ('PN', 100, '001', '333', '10')])
    headings, *details = book['Отгрузки'].values
    assert 'InvoiceId' not in headings and 'Накладная' not in headings
    assert len(details) == 3
    assert [r for r in details if r[1] == a[7]] == [
        ('БУХ-1', a[7], a[8], 'PN', 50, '001', '10', datetime(2026, 12, 1), 'ГТД', 2),
        ('БУХ-2', a[7], a[8], 'PN', 50, '002', '10', datetime(2026, 12, 2), 'ГТД', 3)]
    assert book['Проблемы'].max_row == 1
    files['file'] = ('bad.xlsx', b'bad')
    response = client.post(path, files=files, headers=headers)
    assert response.status_code == 422 and 'Не удалось прочитать' in response.json()['detail']


def test_uploaded_discrepancies_excluded_by_party_and_good():
    from test_shipment_bulk import excel, row, gtd_row, gtd_book
    from intercompany_report import export_uploaded_report

    a, b, c = row(), row(invoice=2, good=11), row(invoice=3, good=12)
    data, incomplete = export_uploaded_report(excel(a, b, c), gtd_book(
        gtd_row(a, 99), gtd_row(row(good=11, recipient='other')), gtd_row(c)))
    assert incomplete
    book = openpyxl.load_workbook(io.BytesIO(data))
    assert book['Проблемы'].max_row == 3
    assert list(book['Сводная'].values)[1:] == [('PN', 100, 'DECL-3-12', a[7], '12')]


def test_marked_only_with_same_pn_and_declaration():
    from test_shipment_bulk import excel, row, gtd_row, gtd_book
    from intercompany_report import export_uploaded_report

    a, b = row(), row(good=22, quantity=40)
    plain = row(good=33, gtin='', flag='Нет')
    unknown = row(invoice=2, good=44, flag='??')
    extra = row(invoice=3, good=55)
    ignored = gtd_row(plain)
    ignored[3] = None
    data, incomplete = export_uploaded_report(excel(a,b,plain,unknown), gtd_book(
        gtd_row(a, declaration='DT'), gtd_row(b, declaration='DT'), ignored,
        gtd_row(unknown), gtd_row(extra), gtd_row(row(recipient='other'))))
    book = openpyxl.load_workbook(io.BytesIO(data))
    assert not incomplete
    assert list(book['Сводная'].values)[1:] == [
        ('PN',100,'DT',a[7],'10'), ('PN',40,'DT',a[7],'22')]
    assert book['Сводная по дням'].max_row == book['Отгрузки'].max_row == 3
    assert book['Проблемы'].max_row == 1
    assert dict(book['Параметры'].values)['Накладных с маркировкой'] == 1


def test_plain_only_does_not_create_problems(store):
    from test_shipment_bulk import excel, row, gtd_row, gtd_book
    from intercompany_report import export_uploaded_report

    plain = row(gtin='', flag='Нет')
    data, incomplete = export_uploaded_report(excel(plain), gtd_book(gtd_row(plain)))
    assert not incomplete
    book = openpyxl.load_workbook(io.BytesIO(data))
    assert all(sheet.max_row == 1 for sheet in book.worksheets[:4])
    seed(store, 'plain', items=[('1','','PN',100)], rows=[])
    report = build_report(store, '111', DAY, DAY)
    assert not report['problems'] and not report['documents'] and not report['quantity']
