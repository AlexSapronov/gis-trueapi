"""Warehouse states are quantity-based; ready shipments require explicit warehouse dismissal."""
import asyncio
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

import main
import warehouse_status
from shipment_bulk import import_bulk
from test_shipment_bulk import row, excel, gtd_book, gtd_row
from test_warehouse import store, svc, document, code
from test_split_document_lock import reserved
from warehouse_excel import scan_data, make_xlsx
from warehouse_coordinator import WarehouseCoordinator
from warehouse_service import check_document
from warehouse_store import WarehouseStore, WarehouseError


def choose_action(store, inn='1234567890', action='Передача КМ'):
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[inn,action]]}),'policies.xlsx')


def bulk(store, quantity=100, invoice=1, gtd=None):
    value=row(invoice=invoice,quantity=quantity)
    report=import_bulk(store,excel(value),gtd_book(*gtd) if gtd is not None else None)
    return report['results'][0]['document_id'],value


def coordinator(store,svc):
    return WarehouseCoordinator(lambda:store,lambda:svc,quiet_seconds=0,poll_seconds=0)


@pytest.mark.asyncio
async def test_full_scans_wait_for_invoice_then_become_packing_ready_automatically(store,svc):
    doc_id,value=bulk(store)
    worker=coordinator(store,svc)
    assert store.get(doc_id)['warehouse_state']=='collecting'
    store.add_scan(doc_id,scan_data(code()))
    await worker.process(doc_id)
    waiting=store.get(doc_id)
    assert waiting['warehouse_state']=='waiting_invoice'
    assert waiting['warehouse_status']=='Ожидает бух. накладной'
    assert store.list()[0]['warehouse_state']=='waiting_invoice'
    import_bulk(store,excel(value),gtd_book(gtd_row(value)))
    await worker.process(doc_id)
    ready=store.get(doc_id)
    assert ready['status']=='completed' and ready['warehouse_state']=='packing_ready'
    assert ready['warehouse_status']=='Можно паковать'
    assert [d['id'] for d in store.list(warehouse_state='packing_ready')]==[doc_id]
    assert not store.list(warehouse_state='waiting_invoice')


@pytest.mark.asyncio
async def test_quantity_not_number_of_scans_controls_waiting_status_and_errors_are_not_ready(store,svc):
    doc_id,_=bulk(store)
    worker=coordinator(store,svc)
    store.add_scan(doc_id,scan_data(code('INTRODUCEDQ40')))
    await worker.process(doc_id)
    assert store.get(doc_id)['warehouse_state']=='collecting'
    store.add_scan(doc_id,scan_data(code('INTRODUCEDQ60')))
    await worker.process(doc_id)
    assert store.get(doc_id)['warehouse_state']=='waiting_invoice'
    bad_id,_=bulk(store,invoice=2)
    store.add_scan(bad_id,scan_data(code('EMITTEDQ100')))
    await worker.process(bad_id)
    assert store.get(bad_id)['warehouse_state']=='needs_check'


@pytest.mark.asyncio
async def test_gtd_arrival_requests_employee_source_selection_without_ordering_codes(store,svc):
    doc_id,value=bulk(store,400)
    worker=coordinator(store,svc)
    store.add_scan(doc_id,scan_data(code('INTRODUCEDQ400')))
    await worker.process(doc_id)
    assert store.get(doc_id)['warehouse_state']=='waiting_invoice'
    class Forbidden:
        enabled=True
        async def create(self,*args,**kwargs):raise AssertionError('Employee must choose the source first')
    svc.division=Forbidden()
    import_bulk(store,excel(value),gtd_book(gtd_row(value,300,'D1'),gtd_row(value,100,'D2')))
    await worker.process(doc_id)
    selected=store.get(doc_id)
    assert selected['warehouse_state']=='split_required'
    assert selected['warehouse_status']=='Требуется разбивка кодов'
    assert selected['split_selection'] and not selected['splits']


@pytest.mark.asyncio
async def test_coordinator_refreshes_pending_split_even_with_no_active_scans(store,svc):
    doc,original,new,source,payload=reserved(store,'ordering')
    assert not doc['scans']
    assert doc['warehouse_state']=='waiting_codes'
    class Client:
        enabled=True
        async def status(self,batch_id):return {**payload,'state':'ready_to_rescan'}
    svc.division=Client()
    worker=coordinator(store,svc)
    await worker.tick()
    assert doc['id'] in worker.running
    await asyncio.gather(*worker.running.values())
    assert store.get(doc['id'])['warehouse_state']=='rescan_codes'
    await worker.close()


@pytest.mark.asyncio
async def test_ready_status_survives_moscow_midnight_until_worker_dismisses(store,svc,monkeypatch):
    doc=document(store);store.add_scan(doc['id'],scan_data(code()))
    await check_document(store,svc,doc['id'])
    store.complete(doc['id'],ready_at='2026-12-01T20:59:00+00:00',automatic=True)
    monkeypatch.setattr(warehouse_status,'utc_now',lambda:datetime(2026,12,1,20,59,59,tzinfo=timezone.utc))
    assert [d['id'] for d in store.list()]==[doc['id']]
    assert store.get(doc['id'])['warehouse_visible']
    monkeypatch.setattr(warehouse_status,'utc_now',lambda:datetime(2026,12,1,21,0,0,tzinfo=timezone.utc))
    assert [d['id'] for d in store.list()]==[doc['id']]
    assert store.get(doc['id'])['warehouse_visible']
    historical=store.list(admin=True,status='completed')[0]
    assert historical['id']==doc['id'] and not historical['archived_at']
    assert historical['scan_count']==1


@pytest.mark.asyncio
async def test_unchanged_reimport_does_not_reset_explicit_worker_dismissal(store,svc,monkeypatch):
    choose_action(store)
    doc_id,value=bulk(store,gtd=[gtd_row(row())])
    store.add_scan(doc_id,scan_data(code()))
    await check_document(store,svc,doc_id)
    ready=store.complete(doc_id,ready_at='2026-11-30T09:00:00+00:00',automatic=True)
    result=import_bulk(store,excel(value),gtd_book(gtd_row(value)))
    assert result['counts']['unchanged']==1
    assert store.get(doc_id)['completed_at']==ready['completed_at']
    store.hide_packed_from_worker(doc_id,ready['version'],ready['revision'])
    import_bulk(store,excel(value),gtd_book(gtd_row(value)))
    assert store.get(doc_id)['worker_hidden_at']
    monkeypatch.setattr(warehouse_status,'utc_now',lambda:datetime(2026,12,1,10,tzinfo=timezone.utc))
    assert not store.list()


@pytest.mark.asyncio
async def test_changed_gtd_reopens_ready_document_and_requests_new_split(store,svc):
    doc_id,value=bulk(store,gtd=[gtd_row(row())])
    store.add_scan(doc_id,scan_data(code()))
    worker=coordinator(store,svc);await worker.process(doc_id)
    assert store.get(doc_id)['status']=='completed'
    import_bulk(store,excel(value),gtd_book(gtd_row(value,60,'D1'),gtd_row(value,40,'D2')))
    changed=store.get(doc_id)
    assert changed['status']=='active' and not changed['completed_at']
    await worker.process(doc_id)
    assert store.get(doc_id)['warehouse_state']=='split_required'


@pytest.mark.asyncio
async def test_waiting_documents_do_not_recheck_every_tick_or_starve_new_work(store,svc):
    worker=coordinator(store,svc)
    checked=[];scan=svc.scan_batch
    async def tracked(*args,**kwargs):checked.append(1);return await scan(*args,**kwargs)
    svc.scan_batch=tracked
    for invoice in range(1,9):
        doc_id,_=bulk(store,invoice=invoice)
        store.add_scan(doc_id,scan_data(code('INTRODUCEDQ100X'+str(invoice))))
        await worker.process(doc_id)
    assert len(checked)==8
    new_id,_=bulk(store,invoice=10)
    store.add_scan(new_id,scan_data(code()))
    await worker.tick()
    assert new_id in worker.running
    await asyncio.gather(*worker.running.values())
    assert len(checked)==9
    assert store.get(new_id)['warehouse_state']=='waiting_invoice'
    await worker.close()


@pytest.mark.asyncio
async def test_old_successful_check_is_completed_with_original_ready_time_without_new_api_calls(store,svc,monkeypatch):
    doc=document(store);store.add_scan(doc['id'],scan_data(code()))
    await check_document(store,svc,doc['id'])
    with store.connection(True) as connection:
        connection.execute('UPDATE warehouse_documents SET result_at=? WHERE id=?',('2026-11-30T09:00:00+00:00',doc['id']))
    async def forbidden(*args,**kwargs):raise AssertionError('Existing successful check is sufficient')
    svc.scan_batch=forbidden
    await coordinator(store,svc).process(doc['id'])
    assert store.get(doc['id'])['completed_at']=='2026-11-30T09:00:00+00:00'
    monkeypatch.setattr(warehouse_status,'utc_now',lambda:datetime(2026,12,1,10,tzinfo=timezone.utc))
    assert [d['id'] for d in store.list()]==[doc['id']]


@pytest.mark.asyncio
async def test_receipt_behavior_and_admin_history_are_unchanged(store,svc):
    receipt=document(store,'receipt');store.add_scan(receipt['id'],scan_data(code()))
    worker=coordinator(store,svc);await worker.tick()
    assert not worker.running
    assert store.get(receipt['id'])['status']=='active'
    await check_document(store,svc,receipt['id']);store.complete(receipt['id'])
    assert not store.list(kind='receipt')
    assert len(store.list(admin=True,kind='receipt',status='completed'))==1


@pytest.mark.asyncio
async def test_worker_api_exposes_and_filters_stages(store,svc,monkeypatch):
    doc_id,_=bulk(store);store.add_scan(doc_id,scan_data(code()))
    await coordinator(store,svc).process(doc_id)
    monkeypatch.setattr(main,'warehouse',store)
    client=TestClient(main.app)
    response=client.get('/api/warehouse/documents?warehouse_state=waiting_invoice')
    assert response.status_code==200
    assert response.json()['documents'][0]['warehouse_status']=='Ожидает бух. накладной'
    assert client.get('/api/warehouse/documents?warehouse_state=packing_ready').json()['documents']==[]
    assert client.get('/api/warehouse/documents?warehouse_state=invalid').status_code==422


@pytest.mark.asyncio
async def test_hiding_ready_shipment_from_tsd_does_not_remove_it_from_accounting_queue(store,svc,monkeypatch):
    choose_action(store)
    from shipment_report import current_report, report_sheets
    doc_id,_=bulk(store,gtd=[gtd_row(row())])
    store.add_scan(doc_id,scan_data(code()))
    with store.connection() as connection:
        report_id=connection.execute('SELECT id FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()[0]
    with store.connection(True) as connection:
        connection.execute('UPDATE warehouse_documents SET date=? WHERE id=?',('2026-12-01',doc_id))
    await coordinator(store,svc).process(doc_id)
    with store.connection(True) as connection:
        connection.execute('UPDATE warehouse_documents SET completed_at=? WHERE id=?',('2026-12-01T10:00:00+00:00',doc_id))
    monkeypatch.setattr(warehouse_status,'utc_now',lambda:datetime(2026,12,2,10,tzinfo=timezone.utc))
    ready=store.get(doc_id)
    store.hide_packed_from_worker(doc_id,ready['version'],ready['revision'])
    assert not store.list()
    assert len(report_sheets(current_report(store,report_id))['Готовы к XML УПД'])==2


@pytest.mark.asyncio
async def test_worker_hides_ready_invoice_without_admin_status_or_data_changes(store,svc,monkeypatch):
    choose_action(store)
    doc=document(store);store.add_scan(doc['id'],scan_data(code()))
    await coordinator(store,svc).process(doc['id'])
    before=store.get(doc['id'])
    monkeypatch.setattr(main,'warehouse',store)
    client=TestClient(main.app)
    path='/api/warehouse/documents/'+doc['id']
    assert before['warehouse_status']=='Можно паковать'
    assert client.post(path+'/hide-packed',json={'version':before['version'],'revision':before['revision']}).status_code==200
    after=store.get(doc['id'])
    assert after['worker_hidden_at'] and not after['warehouse_visible']
    for key in ['status','version','revision','updated_at','completed_at','shipped_at','archived_at','deleted_at','scans','result']:
        assert after[key]==before[key]
    assert client.get(path).status_code==404
    assert not store.list()
    assert store.list(admin=True)[0]['id']==doc['id']
    assert store.list(admin=True)[0]['status']==before['status']
    assert WarehouseStore(store.path).get(doc['id'])['worker_hidden_at']
    edited=store.edit(doc['id'],after['version'],pns={after['lines'][0]['gtin']:'PN-UPDATED'})
    assert not edited['worker_hidden_at'] and store.list()[0]['id']==doc['id']
    store.hide_packed_from_worker(doc['id'],edited['version'],edited['revision'])
    store.start(doc['id'],reopen=True)
    assert not store.get(doc['id'])['worker_hidden_at']
    assert store.list()[0]['id']==doc['id']


def test_worker_cannot_hide_unready_invoice_or_receipt(store,svc):
    for kind in ['shipment','receipt']:
        doc=document(store,kind)
        with pytest.raises(WarehouseError):
            store.hide_packed_from_worker(doc['id'],doc['version'],doc['revision'])
        assert not store.get(doc['id'])['worker_hidden_at']


@pytest.mark.asyncio
@pytest.mark.parametrize('action',[None,'Уточнить','Передача КМ','Вывод из оборота'])
async def test_packing_handoff_requires_customer_scenario(store,svc,monkeypatch,action):
    if action:choose_action(store,action=action)
    doc=document(store);store.add_scan(doc['id'],scan_data(code()))
    await coordinator(store,svc).process(doc['id'])
    ready=store.get(doc['id'])
    monkeypatch.setattr(main,'warehouse',store)
    client=TestClient(main.app);path='/api/warehouse/documents/'+doc['id']+'/hide-packed'
    body={'version':ready['version'],'revision':ready['revision']}
    if action in (None,'Уточнить'):
        assert not ready['packing_allowed']
        response=client.post(path,json=body)
        assert response.status_code==409 and response.json()['code']=='marking_action_required'
        blocked=store.get(doc['id'])
        assert blocked['warehouse_visible'] and not blocked['worker_hidden_at']
        assert blocked['scans']==ready['scans']
        choose_action(store)
    assert store.get(doc['id'])['packing_allowed']
    assert client.post(path,json=body).status_code==200
    assert store.get(doc['id'])['worker_hidden_at']


@pytest.mark.asyncio
@pytest.mark.parametrize('variation',['shift','sheet','order','message','without_gtd'])
async def test_equivalent_reimport_keeps_packing_handoff_and_checked_result(store,svc,variation):
    choose_action(store)
    value=row(quantity=100)
    initial=[gtd_row(value,40,'D1'),gtd_row(value,60,'D2')] if variation=='order' else [gtd_row(value)]
    doc_id,_=bulk(store,gtd=initial)
    for serial in (['INTRODUCEDQ40A','INTRODUCEDQ60B'] if variation=='order' else ['INTRODUCEDQ100']):
        store.add_scan(doc_id,scan_data(code(serial)))
    await coordinator(store,svc).process(doc_id)
    ready=store.get(doc_id)
    store.hide_packed_from_worker(doc_id,ready['version'],ready['revision'])
    before=store.get(doc_id)
    header=['Number','GoodId','Amount','Declaration','FromINN','ToINN']
    customs=gtd_book(gtd_row(value))
    if variation=='shift':
        unrelated=gtd_row(row(invoice=99,good=99))
        customs=gtd_book(unrelated,gtd_row(value))
    elif variation=='sheet':
        customs=make_xlsx({'Новая выгрузка ГТД':[header,gtd_row(value)]})
    elif variation=='order':
        customs=gtd_book(*reversed(initial))
    elif variation=='message':
        with store.connection(True) as c:
            c.execute('UPDATE warehouse_documents SET gtd_message=? WHERE id=?',('ГТД загружены',doc_id))
    report=import_bulk(store,excel(value),None if variation=='without_gtd' else customs)
    assert report['results'][0]['status']=='unchanged'
    after=store.get(doc_id)
    for key in ['status','worker_hidden_at','completed_at','version','revision','updated_at','result','result_at','scans','gtd_rows']:
        assert after[key]==before[key],key
    assert not store.list() and store.list(admin=True)[0]['id']==doc_id


@pytest.mark.asyncio
async def test_real_gtd_change_after_handoff_still_reopens_task(store,svc):
    choose_action(store)
    value=row(quantity=100)
    doc_id,_=bulk(store,gtd=[gtd_row(value)])
    store.add_scan(doc_id,scan_data(code()))
    await coordinator(store,svc).process(doc_id)
    ready=store.get(doc_id)
    store.hide_packed_from_worker(doc_id,ready['version'],ready['revision'])
    report=import_bulk(store,excel(value),gtd_book(gtd_row(value,60,'NEW-DT1'),gtd_row(value,40,'NEW-DT2')))
    assert report['results'][0]['status']=='updated'
    after=store.get(doc_id)
    assert after['status']=='active' and not after['worker_hidden_at']
    assert after['scans']==ready['scans'] and store.list()[0]['id']==doc_id


@pytest.mark.asyncio
async def test_gtd_reimport_cannot_modify_archived_shipment(store,svc):
    value=row(quantity=100)
    doc_id,_=bulk(store,gtd=[gtd_row(value)])
    store.add_scan(doc_id,scan_data(code()))
    await coordinator(store,svc).process(doc_id)
    ready=store.get(doc_id)
    archived=store.archive(doc_id,ready['version'],ready['revision'],ready['number'])
    report=import_bulk(store,excel(value),gtd_book(gtd_row(value,declaration='CHANGED-DT')))
    assert report['results'][0]['status']=='error'
    assert 'архив' in report['results'][0]['message']
    assert store.get(doc_id)==archived
    # The same import remains idempotent, and an explicit restore permits changes.
    same=import_bulk(store,excel(value),gtd_book(gtd_row(value)))
    assert same['results'][0]['status']=='unchanged'
    store.unarchive(doc_id,archived['version'],archived['revision'],archived['number'])
    changed=import_bulk(store,excel(value),gtd_book(gtd_row(value,declaration='CHANGED-DT')))
    assert changed['results'][0]['status']=='updated'
