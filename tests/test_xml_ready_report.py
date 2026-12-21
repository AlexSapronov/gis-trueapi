"""The second tab is an accounting work queue, never an import-success list."""
import copy
import io

import openpyxl
import pytest
from fastapi.testclient import TestClient

import main
from shipment_bulk import import_bulk
from shipment_report import current_report, export_report, ready_for_xml, report_sheets
from test_shipment_bulk import row, excel, gtd_book
from test_warehouse import store, svc, code
from warehouse_excel import scan_data, make_xlsx
from warehouse_service import check_document


def imported(store, invoice=1, number='BUH-1', document_date='2026-12-01', **sides):
    values=row(invoice=invoice,quantity=100,number='TASK'+str(invoice),**sides)
    report=import_bulk(store,excel(values),gtd_book([number,values[1],100,'DT-1',values[-2],values[-1]]))
    item=report['results'][0]
    with store.connection(True) as connection:
        connection.execute('UPDATE warehouse_documents SET date=? WHERE id=?',(document_date,item['document_id']))
    return report['report_url'].rsplit('/',1)[1],item['document_id']


async def finish(store,svc,document_id,serial=None):
    store.add_scan(document_id,scan_data(code(serial or 'INTRODUCEDQ100X'+document_id[:5])))
    checked=await check_document(store,svc,document_id)
    assert checked['can_complete'],checked['result']
    return store.complete(document_id)


def queue(store,report_id):
    return report_sheets(current_report(store,report_id))['Готовы к XML УПД'][1:]


@pytest.mark.asyncio
async def test_live_queue_follows_packing_readiness_and_preserves_import_snapshot(store,svc):
    report_id,doc_id=imported(store)
    saved=store.get_bulk_report(report_id)
    original_tabs=report_sheets(saved)
    assert queue(store,report_id)==[]
    store.add_scan(doc_id,scan_data(code()))
    assert queue(store,report_id)==[]
    checked=await check_document(store,svc,doc_id)
    assert checked['can_complete'] and len(queue(store,report_id))==1
    store.complete(doc_id)
    rows=queue(store,report_id)
    assert len(rows)==1 and rows[0][:3]==['BUH-1','TASK1','1']
    assert rows[0][-2:]==['DT-1',100]
    fresh=current_report(store,report_id)
    assert fresh['results']==saved['results'] and fresh['counts']==saved['counts']
    assert store.get_bulk_report(report_id)==saved
    sheets=report_sheets(fresh)
    assert sheets['Уточнить действия с КМ']==original_tabs['Уточнить действия с КМ']
    assert sheets['Ожидают бухнакладных']==original_tabs['Ожидают бухнакладных']
    book=openpyxl.load_workbook(io.BytesIO(export_report(fresh)))
    assert book.worksheets[1].title=='Готовы к XML УПД' and book.worksheets[1].max_row==2


@pytest.mark.asyncio
@pytest.mark.parametrize('day,expected',[('2026-11-30',False),('2026-12-01',True),('2026-12-02',True)])
async def test_cutoff_uses_warehouse_document_date(store,svc,day,expected):
    report_id,doc_id=imported(store,document_date=day)
    await finish(store,svc,doc_id)
    assert bool(queue(store,report_id)) is expected


@pytest.mark.asyncio
async def test_successful_xml_fill_and_review_do_not_remove_unshipped_task(store,svc):
    report_id,doc_id=imported(store);doc=await finish(store,svc,doc_id)
    upload=store.upd_create(doc,b'<XML/>')
    assert queue(store,report_id) # Upload alone is not filling.
    store.upd_finish(doc_id,upload,None,None,{'ready':False},{})
    assert queue(store,report_id) # A review/proposal is not filling either.
    store.upd_finish(doc_id,upload,b'<XML>codes</XML>','filled.xml',[],{})
    assert len(queue(store,report_id))==1
    store.upd_finish(doc_id,upload,None,None,{'ready':False},{})
    assert len(queue(store,report_id))==1


@pytest.mark.asyncio
async def test_successful_upload_history_and_new_upload_do_not_remove_task(store,svc):
    report_id,doc_id=imported(store);doc=await finish(store,svc,doc_id)
    first=store.upd_create(doc,b'<XML/>')
    store.upd_finish(doc_id,first,b'filled','filled.xml',[],{})
    store.upd_create(doc,b'<AnotherXML/>')
    assert len(queue(store,report_id))==1


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[
    {'status':'draft'},{'shipped_at':'2026-12-03T10:00:00Z'},{'checking':True},{'check_current':False},{'deleted_at':'2026-12-01'},
    {'gtd_state':'pending'},{'gtd_state':'invalid'},{'split_locked':True},
    {'splits':[{'state':'ordering'}]},{'splits':[{'state':'reporting'}]},
    {'splits':[{'state':'introducing'}]},{'splits':[{'state':'ready_to_rescan'}]},
    {'splits':[{'state':'failed'}]},{'scan_rejection':{'id':'rejection'}},
    {'open_issues':1},{'pending_returns':1},{'scans':[]},{'date':'invalid'},
])
async def test_no_incomplete_or_blocked_document_is_ready(store,svc,change):
    _,doc_id=imported(store);doc=await finish(store,svc,doc_id)
    assert ready_for_xml(doc)
    assert not ready_for_xml({**doc,**change})


@pytest.mark.asyncio
async def test_result_errors_gtd_mismatch_and_quantity_shortage_are_rejected(store,svc):
    _,doc_id=imported(store);doc=await finish(store,svc,doc_id)
    for mutate in [lambda r:r.update(ok=False), lambda r:r['gtd'].update(ok=False),
                   lambda r:r['rows'][0].update(remaining=1),lambda r:r['codes'][0].update(errors=['ошибка'])]:
        broken=copy.deepcopy(doc);mutate(broken['result'])
        assert not ready_for_xml(broken)


@pytest.mark.asyncio
async def test_shared_accounting_number_lists_each_ready_unshipped_task_across_imports(store,svc):
    first,doc1=imported(store,1,'SHARED')
    task = row(invoice=2, number='TASK2')
    result = import_bulk(store, excel(task), gtd_book(['SHARED',10,200,'DT-1',*task[-2:]]))
    second,doc2=result['report_url'].split('/')[-1],result['results'][0]['document_id']
    with store.connection(True) as db:
        db.execute("UPDATE warehouse_documents SET date='2026-12-01' WHERE id=?", (doc2,))
    other,doc3=imported(store,3,'UNRELATED')
    await finish(store,svc,doc1)
    await finish(store,svc,doc3)
    assert {row[1] for row in queue(store,first)}=={'TASK1','TASK3'}
    await finish(store,svc,doc2)
    assert {row[1] for row in queue(store,first)}=={'TASK1','TASK2','TASK3'}
    assert {row[1] for row in queue(store,second)}=={'TASK1','TASK2','TASK3'}
    doc=store.get(doc2);upload=store.upd_create(doc,b'<XML/>')
    store.upd_finish(doc2,upload,b'filled','filled.xml',[],{})
    assert {row[1] for row in queue(store,first)}=={'TASK1','TASK2','TASK3'}
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    shipped=store.get(doc2)
    store.set_shipped(doc2,shipped['version'],shipped['revision'],True)
    # A partially shipped shared invoice cannot safely be regenerated as a whole.
    assert {line[1] for line in queue(store,other)}=={'TASK3'}


@pytest.mark.asyncio
async def test_accounting_number_is_refreshed_from_latest_successful_import(store,svc):
    old,doc_id=imported(store,1,'OLD')
    await finish(store,svc,doc_id)
    assert queue(store,old)[0][0]=='OLD'
    new,same_id=imported(store,1,'NEW')
    assert doc_id==same_id
    assert queue(store,old)[0][0]=='NEW'
    assert store.get_bulk_report(old)['results'][0]['accounting_links'][0]['number']=='OLD'


@pytest.mark.asyncio
async def test_download_endpoint_uses_current_database_state_and_requires_admin(store,svc,monkeypatch):
    report_id,doc_id=imported(store);await finish(store,svc,doc_id)
    monkeypatch.setattr(main,'warehouse',store)
    monkeypatch.setattr(main.settings,'admin_key','test-admin')
    client=TestClient(main.app)
    url='/api/admin/warehouse/shipment-invoices/reports/'+report_id
    assert client.get(url).status_code==403
    response=client.get(url,headers={'X-Admin-Key':'test-admin'})
    assert response.status_code==200
    assert openpyxl.load_workbook(io.BytesIO(response.content)).worksheets[1].max_row==2
    doc=store.get(doc_id);upload=store.upd_create(doc,b'<XML/>')
    store.upd_finish(doc_id,upload,b'filled','filled.xml',[],{})
    response=client.get(url,headers={'X-Admin-Key':'test-admin'})
    assert response.status_code==200
    assert openpyxl.load_workbook(io.BytesIO(response.content)).worksheets[1].max_row==2
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    shipped=store.get(doc_id)
    store.set_shipped(doc_id,shipped['version'],shipped['revision'],True)
    response=client.get(url,headers={'X-Admin-Key':'test-admin'})
    assert openpyxl.load_workbook(io.BytesIO(response.content)).worksheets[1].max_row==1


@pytest.mark.asyncio
@pytest.mark.parametrize('other_sides',[{'org':'0000000002'},{'recipient':'9876543210'}])
async def test_same_number_for_other_sender_or_recipient_does_not_block_ready_invoice(store,svc,other_sides):
    report_id,doc_id=imported(store,1,'REUSED-NUMBER')
    imported(store,2,'REUSED-NUMBER',**other_sides) # This other company's task stays unscanned.
    await finish(store,svc,doc_id)
    assert len(queue(store,report_id))==1 and queue(store,report_id)[0][1]=='TASK1'


@pytest.mark.asyncio
async def test_all_ready_tasks_are_repeated_in_any_report_until_marked_shipped(store,svc):
    first,doc1=imported(store,1,'BUH-1')
    second,doc2=imported(store,2,'BUH-2')
    doc=await finish(store,svc,doc1)
    await finish(store,svc,doc2)
    upload=store.upd_create(doc,b'<XML/>')
    store.upd_finish(doc1,upload,b'filled','filled.xml',[],{})
    empty=store.save_bulk_report({'results':[]})
    for report_id in (first,second,empty):
        assert {row[2] for row in queue(store,report_id)}=={'1','2'}
        assert queue(store,report_id)==queue(store,report_id)
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[doc['recipient_inn'],'Передача КМ']]}),'policies.xlsx')
    current=store.get(doc1)
    store.hide_packed_from_worker(doc1,current['version'],current['revision'])
    assert {row[2] for row in queue(store,second)}=={'1','2'}
    current=store.get(doc1)
    store.set_shipped(doc1,current['version'],current['revision'],True)
    assert {row[2] for row in queue(store,first)}=={'2'}
    current=store.get(doc1)
    store.set_shipped(doc1,current['version'],current['revision'],False)
    assert {row[2] for row in queue(store,second)}=={'1','2'}


@pytest.mark.asyncio
async def test_warehouse_only_reimport_preserves_accounting_queue_and_handoff(store, svc):
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    report_id, doc_id = imported(store)
    doc = await finish(store, svc, doc_id)
    store.hide_packed_from_worker(doc_id, doc['version'], doc['revision'])
    before = store.get(doc_id)
    expected = store.get_bulk_report(report_id)['results'][0]['accounting_links']
    for _ in range(2):
        result = import_bulk(store, excel(row(number='TASK1')))
        item = result['results'][0]
        assert item['status'] == 'unchanged'
        assert item['accounting_links'] == expected
        assert item['accounting_file_uploaded'] is False
        assert store.get(doc_id) == before
        assert queue(store, result['report_url'].rsplit('/', 1)[1])[0][0] == 'BUH-1'


@pytest.mark.asyncio
async def test_legacy_empty_unchanged_report_recovers_verified_links(store, svc):
    report_id, doc_id = imported(store)
    await finish(store, svc, doc_id)
    old = store.get_bulk_report(report_id)['results'][0]
    legacy = {**old, 'status': 'unchanged', 'accounting_links': []}
    legacy.pop('accounting_file_uploaded', None)
    for _ in range(2):
        last = store.save_bulk_report({'results': [legacy]})
    assert queue(store, last)[0][0] == 'BUH-1'
    assert store.get_bulk_report(last)['results'][0]['accounting_links'] == []
    result = import_bulk(store, excel(row(number='TASK1')))
    assert result['results'][0]['accounting_links'] == old['accounting_links']


@pytest.mark.asyncio
@pytest.mark.parametrize('change', [
    {'status': 'updated'}, {'gtd_state': 'pending'}, {'accounting_file_uploaded': True},
    {'recipient_inn': '9999999999'}, {'invoice_id': '999'}, {'number': 'OTHER'},
])
async def test_empty_history_does_not_restore_stale_or_explicitly_replaced_links(store, svc, change):
    report_id, doc_id = imported(store)
    await finish(store, svc, doc_id)
    old = store.get_bulk_report(report_id)['results'][0]
    empty = {**old, 'status': 'unchanged', 'accounting_links': []}
    empty.pop('accounting_file_uploaded', None)
    empty.update(change)
    last = store.save_bulk_report({'results': [empty]})
    assert queue(store, last) == []


@pytest.mark.asyncio
async def test_legacy_fallback_rejects_mismatched_gtd_rows(store, svc):
    report_id, doc_id = imported(store)
    await finish(store, svc, doc_id)
    old = store.get_bulk_report(report_id)['results'][0]
    wrong = {**old, 'accounting_links': [{**old['accounting_links'][0], 'quantity': 99}]}
    last = store.save_bulk_report({'results': [wrong]})
    assert queue(store, last) == []


@pytest.mark.asyncio
@pytest.mark.parametrize('link_recipient,expected', [('808001034', True), ('808001035', False)])
async def test_legacy_recipient_zero_only_with_exact_report_binding(store, svc, link_recipient, expected):
    report_id, doc_id = imported(store, recipient='0808001034')
    await finish(store, svc, doc_id)
    old = store.get_bulk_report(report_id)['results'][0]
    old = {**old, 'accounting_links': [
        {**link, 'to_inn': link_recipient} for link in old['accounting_links']]}
    store.save_bulk_report({'results': [old]})
    empty = {**old, 'status': 'unchanged', 'accounting_links': []}
    empty.pop('accounting_file_uploaded', None)
    last = store.save_bulk_report({'results': [empty]})
    assert bool(queue(store, last)) is expected
    # An unrelated report header must never be treated as an equivalent INN.
    store.save_bulk_report({'results': [{**old, 'recipient_inn': '808001034'}]})
    assert queue(store, last) == []


@pytest.mark.asyncio
async def test_accounting_import_removal_is_authoritative_even_after_warehouse_only_reloads(store, svc):
    from paper_withdrawal import accounting_links
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    old_report, doc_id = imported(store)
    doc = await finish(store, svc, doc_id)
    store.hide_packed_from_worker(doc_id, doc['version'], doc['revision'])
    values = row(number='TASK1')
    # A real accounting workbook is attached, but contains no matching product.
    removed = import_bulk(store, excel(values), gtd_book(
        ['UNRELATED', 999, 100, 'DT-X', values[-2], values[-1]]))
    item = removed['results'][0]
    assert item['accounting_file_uploaded'] is True
    assert item['accounting_links'] == []
    after = store.get(doc_id)
    assert after['gtd_state'] == 'pending'
    assert after['scans'] == doc['scans']
    assert not after['worker_hidden_at']
    assert queue(store, old_report) == []
    with store.connection() as db:
        assert accounting_links(db, after) == []
    repeat = import_bulk(store, excel(values))
    assert repeat['results'][0]['accounting_links'] == []
    assert queue(store, old_report) == []
    restored = import_bulk(store, excel(values), gtd_book(
        ['BUH-NEW', values[1], 100, 'DT-1', values[-2], values[-1]]))
    assert restored['results'][0]['accounting_links'][0]['number'] == 'BUH-NEW'
    checked = await check_document(store, svc, doc_id)
    assert checked['warehouse_state'] == 'packing_ready'
    assert queue(store, old_report)[0][0] == 'BUH-NEW'
    assert store.get(doc_id)['scans'] == doc['scans']
