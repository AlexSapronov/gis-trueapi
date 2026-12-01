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
from warehouse_excel import scan_data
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
async def test_live_queue_waits_for_completed_successful_check_and_preserves_import_snapshot(store,svc):
    report_id,doc_id=imported(store)
    saved=store.get_bulk_report(report_id)
    original_tabs=report_sheets(saved)
    assert queue(store,report_id)==[]
    store.add_scan(doc_id,scan_data(code()))
    assert queue(store,report_id)==[]
    checked=await check_document(store,svc,doc_id)
    assert checked['can_complete'] and queue(store,report_id)==[]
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
async def test_only_successful_xml_fill_excludes_task_and_audit_survives_later_review(store,svc):
    report_id,doc_id=imported(store);doc=await finish(store,svc,doc_id)
    upload=store.upd_create(doc,b'<XML/>')
    assert queue(store,report_id) # Upload alone is not filling.
    store.upd_finish(doc_id,upload,None,None,{'ready':False},{})
    assert queue(store,report_id) # A review/proposal is not filling either.
    store.upd_finish(doc_id,upload,b'<XML>codes</XML>','filled.xml',[],{})
    assert queue(store,report_id)==[]
    store.upd_finish(doc_id,upload,None,None,{'ready':False},{})
    assert queue(store,report_id)==[] # Historical successful fill still counts.


@pytest.mark.asyncio
async def test_any_successful_upload_excludes_task_even_if_new_upload_is_not_filled(store,svc):
    report_id,doc_id=imported(store);doc=await finish(store,svc,doc_id)
    first=store.upd_create(doc,b'<XML/>')
    store.upd_finish(doc_id,first,b'filled','filled.xml',[],{})
    store.upd_create(doc,b'<AnotherXML/>')
    assert queue(store,report_id)==[]


@pytest.mark.asyncio
@pytest.mark.parametrize('change',[
    {'status':'active'},{'checking':True},{'check_current':False},{'deleted_at':'2026-12-01'},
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
async def test_shared_accounting_number_waits_for_every_task_across_imports(store,svc):
    first,doc1=imported(store,1,'SHARED')
    second,doc2=imported(store,2,'SHARED')
    other,doc3=imported(store,3,'UNRELATED')
    await finish(store,svc,doc1)
    await finish(store,svc,doc3)
    assert queue(store,first)==[]
    await finish(store,svc,doc2)
    assert {row[1] for row in queue(store,first)}=={'TASK1','TASK2'}
    assert {row[1] for row in queue(store,second)}=={'TASK1','TASK2'}
    doc=store.get(doc2);upload=store.upd_create(doc,b'<XML/>')
    store.upd_finish(doc2,upload,b'filled','filled.xml',[],{})
    assert queue(store,first)==[] and queue(store,second)==[]
    assert len(queue(store,other))==1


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
    assert openpyxl.load_workbook(io.BytesIO(response.content)).worksheets[1].max_row==1


@pytest.mark.asyncio
@pytest.mark.parametrize('other_sides',[{'org':'0000000002'},{'recipient':'9876543210'}])
async def test_same_number_for_other_sender_or_recipient_does_not_block_ready_invoice(store,svc,other_sides):
    report_id,doc_id=imported(store,1,'REUSED-NUMBER')
    imported(store,2,'REUSED-NUMBER',**other_sides) # This other company's task stays unscanned.
    await finish(store,svc,doc_id)
    assert len(queue(store,report_id))==1 and queue(store,report_id)[0][1]=='TASK1'
