"""Invoice-level atomicity, saved FIFO provenance and repeatable XLSX enrichment."""
from decimal import Decimal
import io
import json

import openpyxl
import pytest
from fastapi.testclient import TestClient

import main
from invoice_excel import enrich_invoices, document_codes
from shipment_bulk import import_bulk
from test_shipment_bulk import excel, row, gtd_book
from test_warehouse import store, svc, code, ORG
from warehouse_excel import make_xlsx, scan_data
from warehouse_service import check_document

HEAD = [None, 'Number', 'FromINN', 'ToINN', 'GoodId', 'GoodName', 'Amount', 'Price', 'Declaration', 'GoodsItemTotal']


def source(*rows):
    return make_xlsx({'Лист1': [HEAD, *[[None, number, org, buyer, good, 'PN', qty, .01, dt, total]
        for number, good, qty, dt, org, buyer, total in rows]]})


def load(content):
    return openpyxl.load_workbook(io.BytesIO(content))


def table(content):
    book = load(content)
    return list(book.worksheets[0].values), list(book['Проблемы'].values)


def imported(store, invoice=1, number='BUH-1', qty=100, dt='DT-1'):
    values = row(invoice=invoice, quantity=qty)
    report = import_bulk(store, excel(values), gtd_book([number, values[1], qty, dt, values[-2], values[-1]]))
    return report['results'][0]['document_id'], [number, values[1], qty, dt, values[-2], values[-1], .99]


async def ready(store, svc, document_id, quantities=(40, 60)):
    for index, qty in enumerate(quantities):
        store.add_scan(document_id, scan_data(code(f'INTRODUCEDQ{qty}X{index}{document_id[:3]}')))
    result = await check_document(store, svc, document_id)
    assert result['warehouse_state'] == 'packing_ready', result['result']
    return result


@pytest.mark.asyncio
async def test_split_amounts_totals_types_and_repeated_file_are_stable(store, svc):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id)
    content = source(values)
    book = load(content)
    book.active['F2'] = '=literal product'
    book.active['F2'].data_type = 's'
    book.active['F2'].number_format = '@'
    stream = io.BytesIO(); book.save(stream)
    before = store.get(doc_id)
    filled = enrich_invoices(store, stream.getvalue())
    rows, problems = table(filled)
    assert len(rows) == 3 and len(problems) == 1
    assert rows[0][-1] == 'КИ' and [x[6] for x in rows[1:]] == [40, 60]
    assert sum(Decimal(str(x[9])) for x in rows[1:]) == Decimal('.99')
    assert all(x[7] == .01 for x in rows[1:])
    assert all(x[-1].startswith('01') and '21' in x[-1] for x in rows[1:])
    assert len({x[-1] for x in rows[1:]}) == 2
    assert load(filled).active['F2'].data_type == 's'
    assert load(filled).active['F3'].number_format == '@'
    assert table(enrich_invoices(store, filled)) == (rows, problems)
    assert store.get(doc_id)['version'] == before['version']
    assert store.get(doc_id)['revision'] == before['revision']


@pytest.mark.asyncio
async def test_second_upload_fills_newly_ready_invoice_and_refreshes_problems(store, svc):
    first, a = imported(store)
    second, b = imported(store, 2, 'BUH-2')
    await ready(store, svc, first)
    output = enrich_invoices(store, source(a, b))
    rows, problems = table(output)
    assert len(rows) == 4 and rows[-1][-1] is None and len(problems) == 2
    assert 'Можно паковать' in problems[1][-1]
    repeated_rows, repeated_problems = table(enrich_invoices(store, output))
    assert repeated_rows == rows
    assert problems[1][1] == 3 and repeated_problems[1][1] == 4
    assert problems[1][2:] == repeated_problems[1][2:]
    await ready(store, svc, second)
    final, problems = table(enrich_invoices(store, output))
    assert len(final) == 5 and len(problems) == 1
    assert final[1:3] == rows[1:3]
    assert all(x[-1] for x in final[1:])
    assert load(enrich_invoices(store, output)).sheetnames == ['Лист1', 'Проблемы']


@pytest.mark.asyncio
async def test_invoice_across_two_tasks_is_never_partially_filled(store, svc):
    a, first = imported(store)
    values = first.copy(); values[2] = 200
    # The full shared invoice covers both assignments, including the first 100 already reserved.
    b = import_bulk(store, excel(row(invoice=2)), gtd_book(values[:6]))['results'][0]['document_id']
    await ready(store, svc, a)
    rows, problems = table(enrich_invoices(store, source(values)))
    assert len(rows) == 2 and rows[1][-1] is None and len(problems) == 2
    await ready(store, svc, b)
    rows, problems = table(enrich_invoices(store, source(values)))
    assert len(rows) == 5 and len(problems) == 1
    assert sum(x[6] for x in rows[1:]) == 200


@pytest.mark.asyncio
@pytest.mark.parametrize('change', ['qty', 'dt', 'good', 'duplicate', 'foreign', 'wrong_existing_qty'])
async def test_mismatches_preserve_whole_invoice_and_report(store, svc, change):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id)
    content = source(values)
    if change in ('qty', 'dt', 'good'):
        values[{'qty':2, 'dt':3, 'good':1}[change]] = {'qty':99, 'dt':'OTHER', 'good':999}[change]
        content = source(values)
    else:
        book = load(enrich_invoices(store, content))
        if change == 'duplicate': book.active['K3'] = book.active['K2'].value
        if change == 'foreign': book.active['K3'] = '01' + '0' * 14 + '21FOREIGN'
        if change == 'wrong_existing_qty': book.active['G3'] = 59
        stream = io.BytesIO(); book.save(stream); content = stream.getvalue()
    rows, problems = table(enrich_invoices(store, content))
    original = list(load(content).active.values)
    assert len(problems) > 1
    assert [list(x[:10]) for x in rows] == [list(x[:10]) for x in original]
    assert all(x[-1] is None for x in rows[1:]) if change in ('qty', 'dt', 'good') else rows[1:]==original[1:]


@pytest.mark.asyncio
async def test_fifo_uses_accounting_links_not_names_and_keeps_dts(store, svc):
    values = row(quantity=100, number='WH-OTHER')
    report = import_bulk(store, excel(values), gtd_book(
        ['BUH-ONE',10,40,'DT-A',values[-2],values[-1]],
        ['BUH-ONE',10,60,'DT-B',values[-2],values[-1]]))
    doc_id = report['results'][0]['document_id']
    await ready(store, svc, doc_id)
    a = ['BUH-ONE',10,40,'DT-A',values[-2],values[-1],.4]
    b = ['BUH-ONE',10,60,'DT-B',values[-2],values[-1],.6]
    rows, problems = table(enrich_invoices(store, source(b, a)))
    assert len(problems) == 1
    assert rows[1][1] == 'BUH-ONE' and 'Q60' in rows[1][-1]
    assert rows[2][1] == 'BUH-ONE' and 'Q40' in rows[2][-1]
    assert rows[1][8] == 'DT-B' and rows[2][8] == 'DT-A'


@pytest.mark.asyncio
async def test_reserves_prefilled_ki_after_blank_row_without_duplicate(store, svc):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id)
    book = load(enrich_invoices(store, source(values)))
    book.active['K2'] = None
    stream = io.BytesIO(); book.save(stream)
    rows, problems = table(enrich_invoices(store, stream.getvalue()))
    assert len(rows) == 3 and len(problems) == 1 and rows[1][-1] != rows[2][-1]


@pytest.mark.asyncio
async def test_code_crossing_file_row_boundary_rejects_whole_invoice(store, svc):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id, (100,))
    a = values.copy(); a[2] = 40
    b = values.copy(); b[2] = 60
    rows, problems = table(enrich_invoices(store, source(a,b)))
    assert len(problems) == 3 and all(r[-1] is None for r in rows[1:])
    assert 'границу' in problems[1][-1]


@pytest.mark.asyncio
async def test_latest_links_used_and_historical_codes_not_reused(store, svc):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id)
    with store.connection(True) as db:
        batch=json.loads(db.execute('SELECT report FROM warehouse_bulk_reports').fetchone()[0])
    batch['results'][0]['accounting_links'][0]['number']='RENAMED'
    store.save_bulk_report(batch)
    values[0]='RENAMED'
    rows, problems = table(enrich_invoices(store, source(values)))
    assert len(rows) == 3 and len(problems) == 1
    values[0]='BUH-1'
    rows, problems = table(enrich_invoices(store, source(values)))
    assert len(rows) == 2 and len(problems) == 2


@pytest.mark.asyncio
async def test_unmarked_rows_preserved_and_marked_rows_filled(store, svc):
    values=row(quantity=100)
    report=import_bulk(store, excel(values,row(good=11,pn='NO-MARK',quantity=20,gtin='',flag='Нет')),
        gtd_book(['BUH-1',10,100,'DT-1',values[-2],values[-1]],
                 ['BUH-1',11,20,'-',values[-2],values[-1]]))
    doc_id=report['results'][0]['document_id']
    await ready(store,svc,doc_id)
    content=source(['BUH-1',10,100,'DT-1',values[-2],values[-1],1],
        ['BUH-1',11,20,'-',values[-2],values[-1],2])
    rows,problems=table(enrich_invoices(store,content))
    assert len(problems)==1 and rows[-1][-1] is None and rows[-1][6]==20


def test_upload_auth_page_and_bad_file(monkeypatch, store):
    monkeypatch.setattr(main, 'warehouse', store)
    monkeypatch.setattr(main.settings, 'admin_key', 'invoice-test-key')
    with TestClient(main.app) as client:
        assert client.get('/admin/invoice-excel', follow_redirects=False).status_code == 303
        assert client.post('/api/admin/invoice-excel', files={'file':('x.xlsx',b'bad')}).status_code == 403
        client.post('/api/admin/session',json={'key':'invoice-test-key'})
        page=client.get('/admin/invoice-excel')
        assert page.status_code==200 and 'КИ в Excel' in page.text
        assert client.post('/api/admin/invoice-excel',files={'file':('x.xlsx',b'bad')}).status_code==403
        for filename, content in [('x.csv',b'bad'),('x.xlsx',b'bad')]:
            response=client.post('/api/admin/invoice-excel',headers={'X-Admin-Request':'1'},files={'file':(filename,content)})
            assert response.status_code==422
        values=['NONE',10,1,'DT',ORG,'1234567890',.1]
        response=client.post('/api/admin/invoice-excel',headers={'X-Admin-Request':'1'},files={'file':('x.xlsx',source(values))})
        assert response.status_code==200 and response.headers['cache-control']=='no-store'
        assert len(table(response.content)[1])==2


@pytest.mark.asyncio
@pytest.mark.parametrize('field,value', [
    ('checking', True), ('check_current', False), ('split_locked', True),
    ('deleted_at', '2026-12-06'), ('archived_at', '2026-12-06'),
    ('gtd_state', 'pending'), ('scan_rejection', {'message':'ошибка'}),
    ('open_issues', 1), ('pending_returns', 1),
    ('splits', [{'state':'reporting'}]),
])
async def test_blocked_states_never_release_codes(store, svc, field, value):
    doc_id, _ = imported(store)
    doc = await ready(store,svc,doc_id)
    from paper_withdrawal import accounting_links
    with store.connection() as db:
        links = accounting_links(db,doc)
    doc[field] = value
    from warehouse_store import WarehouseError
    with pytest.raises(WarehouseError):
        document_codes(doc,links)


@pytest.mark.asyncio
async def test_fifo_replays_original_position_of_rescanned_split_codes(store, svc):
    values = row(quantity=100)
    report=import_bulk(store,excel(values),gtd_book(
        ['BUH-ONE',10,40,'DT-A',values[-2],values[-1]],
        ['BUH-ONE',10,60,'DT-B',values[-2],values[-1]]))
    doc_id=report['results'][0]['document_id']
    doc=await ready(store,svc,doc_id)
    from paper_withdrawal import accounting_links
    with store.connection() as db:
        links=accounting_links(db,doc)
    # The 40-piece scan was replaced later; its split source preceded the 60-piece scan.
    doc['scans'][0]['scanned_at']='2026-12-06T12:00:00'
    doc['scans'][1]['scanned_at']='2026-12-06T11:00:00'
    doc['splits']=[dict(state='done',source_scanned_at='2026-12-06T10:00:00',created_at='2026-12-06T11:30:00',
        expected_codes=[{'cis':doc['scans'][0]['cis']}])]
    planned=document_codes(doc,links)
    assert next(v for k,v in planned.items() if k[4]=='DT-A')[0][1]==40
    assert next(v for k,v in planned.items() if k[4]=='DT-B')[0][1]==60


@pytest.mark.asyncio
async def test_atomic_rejection_when_another_product_is_missing(store, svc):
    doc_id, values=imported(store)
    await ready(store,svc,doc_id)
    bad=values.copy();bad[1]=999
    rows,problems=table(enrich_invoices(store,source(values,bad)))
    assert len(problems)==3 and all(r[-1] is None for r in rows[1:])


@pytest.mark.asyncio
async def test_duplicate_ki_across_warehouse_tasks_blocks_both_invoices(store,svc):
    a,first=imported(store)
    b,second=imported(store,2,'BUH-2')
    doc=await ready(store,svc,a,(100,))
    await ready(store,svc,b,(100,))
    with store.connection(True) as db:
        scan=db.execute('SELECT * FROM warehouse_scans WHERE document_id=?',(a,)).fetchone()
        other=db.execute('SELECT id FROM warehouse_scans WHERE document_id=?',(b,)).fetchone()['id']
        db.execute('UPDATE warehouse_scans SET cis=?,full_code=?,raw_code=? WHERE id=?',
            (scan['cis'],scan['full_code'],scan['raw_code'],other))
        result=json.loads(db.execute('SELECT result FROM warehouse_documents WHERE id=?',(b,)).fetchone()['result'])
        result['codes'][0]['cis']=scan['cis']
        db.execute('UPDATE warehouse_documents SET result=? WHERE id=?',(json.dumps(result),b))
    rows,problems=table(enrich_invoices(store,source(first,second)))
    assert len(problems)==3 and all(r[-1] is None for r in rows[1:])


def test_financial_rounding_preserves_even_small_totals():
    from invoice_excel import split_totals
    assert sum(Decimal(str(x)) for x in split_totals(.01,[1,1,1]))==Decimal('.01')


@pytest.mark.asyncio
async def test_warehouse_only_reload_preserves_last_valid_accounting_association(store, svc):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id)
    report = import_bulk(store, excel(row(quantity=100)))
    assert report['results'][0]['accounting_links'][0]['number'] == 'BUH-1'
    assert store.get(doc_id)['warehouse_state'] == 'packing_ready'
    rows, problems = table(enrich_invoices(store, source(values)))
    assert len(rows) == 3 and len(problems) == 1


@pytest.mark.asyncio
async def test_explicit_accounting_removal_never_reuses_previous_excel_links(store, svc):
    doc_id, values = imported(store)
    await ready(store, svc, doc_id)
    with store.connection() as db:
        old = json.loads(db.execute('SELECT report FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()[0])['results'][0]
    # Even if the warehouse check still looks ready, an explicit empty
    # accounting revision must stop all historical lookup.
    store.save_bulk_report({'results': [{**old, 'status': 'unchanged',
        'accounting_file_uploaded': True, 'accounting_links': []}]})
    import_bulk(store, excel(row(quantity=100)))
    rows, problems = table(enrich_invoices(store, source(values)))
    assert len(rows) == 2 and rows[1][-1] is None and len(problems) == 2
