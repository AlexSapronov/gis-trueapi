"""Paper withdrawal is explicit, uses accounting parties/prices and never replays POST."""
import base64
from datetime import datetime
import io
import json
from types import SimpleNamespace
from uuid import uuid4

import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient

import main
from paper_withdrawal import PaperWithdrawals
from shipment_bulk import import_bulk
from test_shipment_bulk import row, excel
from test_warehouse import store, svc
from test_xml_ready_report import finish
from warehouse_excel import make_xlsx
from warehouse_gtd import parse_gtd_file
from warehouse_store import WarehouseError


def accounting(values, *, number='PAPER-1', document_date=datetime(2026,12,1),price=51.24):
    return make_xlsx({'ГТД': [[None,'Number','FromINN','ToINN','Date','GoodId','Amount','Price','Declaration','CurrencyCode','IsReturn'],
        [None,number,values[-2],values[-1],document_date,values[1],values[3],price,'DT-1',643,0]]})


async def setup_ready(store,svc, *, invoice=1, recipient='1234567890', price=51.24):
    values = row(invoice=invoice,quantity=100,number='WH-'+str(invoice),recipient=recipient)
    report=import_bulk(store,excel(values),accounting(values,price=price))
    doc_id=report['results'][0]['document_id']
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[values[-1],'Вывод']]}),'policy.xlsx')
    await finish(store,svc,doc_id)
    backend=PaperWithdrawals(lambda:store,lambda:svc)
    doc=store.get(doc_id)
    backend.configure(doc_id,True,doc['version'],doc['revision'])
    return backend,doc_id,values


async def queue(backend,doc_id):
    model=backend.view(doc_id)
    return await backend.prepare(doc_id,model['version'],model['revision'],'PRODUCTION_USE',model['preview']['sha256'])


def result(job):
    return SimpleNamespace(id=job['id'],lease=job['lease'],sha256=job['sha256'],signature=base64.b64encode(b'S'*128).decode())


def test_accounting_metadata_date_price_formula_and_legacy_fields():
    values=row(quantity=100)
    parsed=parse_gtd_file(accounting(values,price='51,24'))[0]
    assert parsed['document_date']=='2026-12-01' and parsed['unit_price']=='51.24'
    assert parsed['from_inn']==values[-2] and parsed['to_inn']==values[-1]
    book=openpyxl.load_workbook(io.BytesIO(accounting(values)))
    book.active['H2']='=1+1'; out=io.BytesIO();book.save(out)
    assert 'формул' in parse_gtd_file(out.getvalue())[0]['withdrawal_error']


@pytest.mark.asyncio
async def test_exact_payload_from_accounting_and_shared_signer_lifecycle(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    preview=backend.view(doc_id)['preview']
    assert preview['number']=='PAPER-1' and preview['date']=='2026-12-01'
    assert preview['rows'][0]['price']==5124 and preview['rows'][0]['quantity']==100
    queued=await queue(backend,doc_id)
    assert queued['job']['state']=='queued'
    assert (await queue(backend,doc_id))['job']['id']==queued['job']['id']
    job=backend.signer_next('A'*40)
    assert job['detached'] and job['kind']=='report'
    payload=base64.b64decode(job['payload_base64']);body=json.loads(payload)
    assert body['inn']==values[-2] and body['buyer_inn']==values[-1]
    assert body['document_number']=='PAPER-1' and body['document_date']=='2026-12-01'
    assert body['document_type']=='OTHER' and body['primary_document_custom_name']=='УПД'
    assert body['action']=='PRODUCTION_USE'
    assert body['products'][0]['product_cost']==5124 # no extra VAT or multiplication by pack quantity
    calls=[]; remote=str(uuid4())
    def api(request):
        calls.append(request)
        if request.method=='POST':
            envelope=json.loads(request.content)
            assert envelope['type']=='LK_RECEIPT' and envelope['document_format']=='MANUAL'
            assert base64.b64decode(envelope['product_document'])==payload
            assert request.headers['Authorization']=='Bearer token1'
            assert request.url.params['pg']=='radio'
            return httpx.Response(200,json=remote)
        return httpx.Response(200,json=[{'number':remote,'status':'CHECKED_OK'}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        response=await backend.signer_result(result(job))
        assert response['state']=='accepted'
        with pytest.raises(WarehouseError): await backend.signer_result(result(job))
        await backend.poll(queued['job']['id'])
    assert backend.view(doc_id)['job']['state']=='done'
    assert len([r for r in calls if r.method=='POST'])==1


@pytest.mark.asyncio
@pytest.mark.parametrize('status',[500,400])
async def test_failed_or_uncertain_dispatch_never_automatically_reposts(store,svc,status):
    backend,doc_id,_=await setup_ready(store,svc)
    await queue(backend,doc_id);job=backend.signer_next('A'*40)
    calls=[]
    def api(request): calls.append(request);return httpx.Response(status,json={'error_message':'test error'})
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        await backend.signer_result(result(job))
    assert backend.view(doc_id)['job']['state']==('unknown' if status==500 else 'rejected')
    assert backend.signer_next('A'*40) is None and len(calls)==1
    with pytest.raises(WarehouseError): backend.cancel(doc_id)


@pytest.mark.asyncio
async def test_cancel_before_dispatch_releases_codes_and_invalidates_lease(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    await queue(backend,doc_id);job=backend.signer_next('A'*40)
    backend.cancel(doc_id)
    with pytest.raises(WarehouseError): await backend.signer_result(result(job))
    assert (await queue(backend,doc_id))['job']['state']=='queued'


@pytest.mark.asyncio
async def test_queued_withdrawal_locks_document_edits(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    await queue(backend,doc_id)
    with store.connection() as db:
        with pytest.raises(WarehouseError,match='вывод'):
            store._assert_split_unlocked(db,doc_id)
    doc=store.get(doc_id)
    with pytest.raises(WarehouseError): backend.configure(doc_id,False,doc['version'],doc['revision'])


@pytest.mark.asyncio
async def test_supplier_ownership_does_not_replace_accounting_from_inn(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    original=svc.client.info
    async def supplier(codes,token):
        rows=await original(codes,token)
        for r in rows:r['cisInfo']['ownerInn']='7805809291'
        return rows
    svc.client.info=supplier
    await queue(backend,doc_id)
    payload=json.loads(base64.b64decode(backend.signer_next('A'*40)['payload_base64']))
    assert payload['inn']==values[-2] and payload['inn']!='7805809291'


@pytest.mark.asyncio
async def test_changed_price_invalidates_preview_and_signed_payload(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    model=backend.view(doc_id)
    import_bulk(store,excel(values),accounting(values,price=7.27))
    with pytest.raises(WarehouseError,match='устарел'):
        await backend.prepare(doc_id,model['version'],model['revision'],'PRODUCTION_USE',model['preview']['sha256'])
    await queue(backend,doc_id);job=backend.signer_next('A'*40)
    # Accounting report metadata may change independently from the warehouse version.
    with store.connection(True) as db:
        row=db.execute('SELECT rowid,report FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        report=json.loads(row['report']);report['results'][0]['accounting_links'][0]['unit_price']='9.99'
        db.execute('UPDATE warehouse_bulk_reports SET report=? WHERE rowid=?',(json.dumps(report),row['rowid']))
    assert (await backend.signer_result(result(job)))['state']=='failed'


@pytest.mark.asyncio
@pytest.mark.parametrize('change',['no_edo','policy','not_ready','missing_price','from_inn','several_numbers'])
async def test_ineligible_documents_are_blocked(store,svc,change):
    backend,doc_id,values=await setup_ready(store,svc)
    with store.connection(True) as db:
        if change=='no_edo':db.execute('DELETE FROM paper_document_settings')
        elif change=='policy':db.execute("UPDATE warehouse_marking_policies SET action='transfer'")
        elif change=='not_ready':db.execute("UPDATE warehouse_documents SET gtd_state='pending' WHERE id=?",(doc_id,))
        else:
            row=db.execute('SELECT rowid,report FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()
            report=json.loads(row['report']);links=report['results'][0]['accounting_links']
            if change=='missing_price':links[0].pop('unit_price')
            if change=='from_inn':links[0]['from_inn']='7805809291'
            if change=='several_numbers':links.append({**links[0],'number':'SECOND'})
            db.execute('UPDATE warehouse_bulk_reports SET report=? WHERE rowid=?',(json.dumps(report),row['rowid']))
    model=backend.view(doc_id)
    assert model['preview'] is None and model['message']


@pytest.mark.asyncio
async def test_routes_are_admin_only_and_read_only_until_explicit_submission(store,svc,monkeypatch):
    backend,doc_id,_=await setup_ready(store,svc)
    monkeypatch.setattr(main,'warehouse',store)
    monkeypatch.setattr(main.svc,'paper_withdrawals',backend)
    monkeypatch.setattr(main.settings,'admin_key','paper-test')
    path=f'/api/admin/warehouse/documents/{doc_id}/paper-withdrawal'
    with TestClient(main.app) as client:
        assert client.get(path).status_code==403
        view=client.get(path,headers={'X-Admin-Key':'paper-test'})
        assert view.status_code==200 and view.json()['preview']['inn']==store.get(doc_id)['org_inn']
        assert view.json()['job'] is None


@pytest.mark.asyncio
async def test_uncertain_job_can_only_be_linked_to_an_exact_remote_document(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    queued=await queue(backend,doc_id);job=backend.signer_next('A'*40)
    payload=json.loads(base64.b64decode(job['payload_base64']))
    backend.update(queued['job']['id'],'unknown','Lost response')
    remote=str(uuid4());wrong=True;calls=[]
    def api(request):
        calls.append(request)
        body={**payload,'buyer_inn':'9999999999'} if wrong else payload
        return httpx.Response(200,json=[dict(number=remote,senderInn=payload['inn'],type='LK_RECEIPT',status='CHECKED_OK',body=body)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        with pytest.raises(WarehouseError,match='не совпадает'):
            await backend.reconcile(doc_id,remote)
        assert backend.view(doc_id)['job']['state']=='unknown'
        assert store.get(doc_id)['shipped_at'] is None
        wrong=False
        assert (await backend.reconcile(doc_id,remote))['job']['state']=='done'
        assert store.get(doc_id)['shipped_at']
    assert all(r.method=='GET' for r in calls)


@pytest.mark.asyncio
async def test_policy_change_during_final_code_check_prevents_dispatch(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    await queue(backend,doc_id);job=backend.signer_next('A'*40)
    original=backend.fresh
    async def changed(manifest,inn):
        await original(manifest,inn)
        with store.connection(True) as db:db.execute("UPDATE warehouse_marking_policies SET action='transfer'")
    backend.fresh=changed
    assert (await backend.signer_result(result(job)))['state']=='failed'
    with store.connection() as db:assert db.execute('SELECT count(*) FROM paper_withdrawal_codes').fetchone()[0]==0


@pytest.mark.asyncio
async def test_restart_after_dispatch_never_requeues_unknown_post(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    queued=await queue(backend,doc_id)
    backend.update(queued['job']['id'],'sending')
    backend.start()
    import asyncio
    await asyncio.sleep(.01)
    await backend.aclose()
    assert backend.view(doc_id)['job']['state']=='unknown'
    assert backend.signer_next('A'*40) is None


@pytest.mark.asyncio
async def test_api_status_error_retains_claims_for_manual_review(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    queued=await queue(backend,doc_id);remote=str(uuid4())
    backend.update(queued['job']['id'],'accepted',remote_id=remote)
    def api(request):return httpx.Response(200,json=[dict(number=remote,status='CHECKED_NOT_OK',errors=['One code rejected'])])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        await backend.poll(queued['job']['id'])
    assert backend.view(doc_id)['job']['state']=='review'
    assert (await queue(backend,doc_id))['job']['id']==queued['job']['id']
    with store.connection() as db:assert db.execute('SELECT count(*) FROM paper_withdrawal_codes').fetchone()[0]==1


@pytest.mark.asyncio
async def test_accounting_metadata_reload_does_not_unship_or_reopen_checked_invoice(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    doc=store.get(doc_id)
    store.set_shipped(doc_id,doc['version'],doc['revision'],True)
    before=store.get(doc_id)
    report=import_bulk(store,excel(values),accounting(values,number='NEW-UPD',price=7.27))
    assert report['results'][0]['status']=='skipped'
    assert not report['results'][0]['accounting_metadata_only']
    assert store.get(doc_id)==before
    preview=backend.view(doc_id)['preview']
    assert preview['number']=='PAPER-1' and preview['rows'][0]['price']==5124


@pytest.mark.parametrize('representation',[
    'plain','json-string','value','id','documentId','docId','uuid','consistent-ids',
])
def test_receipt_id_accepts_unambiguous_uuid_response_formats(representation):
    from paper_withdrawal import receipt_document_id
    remote='20731774-2f45-4981-b934-3a87714cbef2'
    if representation=='plain': response=httpx.Response(200,text='  '+remote+'\n')
    elif representation=='json-string': response=httpx.Response(201,json=remote)
    elif representation=='consistent-ids': response=httpx.Response(200,json={'id':remote,'value':remote.upper()})
    else: response=httpx.Response(200,json={representation:remote})
    assert receipt_document_id(response)==remote


@pytest.mark.parametrize('content',[
    '', 'OK', '{}', '[]', '<html>Unavailable</html>',
    '{"id":"20731774-2f45-4981-b934-3a87714cbef2","value":"00000000-0000-0000-0000-000000000001"}',
])
def test_receipt_id_rejects_missing_or_ambiguous_values(content):
    from paper_withdrawal import receipt_document_id
    with pytest.raises(ValueError):receipt_document_id(httpx.Response(200,text=content))


@pytest.mark.asyncio
async def test_plain_text_creation_receipt_is_saved_and_polled_without_resubmitting(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    queued=await queue(backend,doc_id);job=backend.signer_next('A'*40)
    remote='20731774-2f45-4981-b934-3a87714cbef2';calls=[]
    def api(request):
        calls.append(request)
        if request.method=='POST':return httpx.Response(200,text=remote,headers={'Content-Type':'text/plain'})
        return httpx.Response(200,json=[{'number':remote.upper(),'status':'CHECKED_OK'}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        assert (await backend.signer_result(result(job)))['state']=='accepted'
        assert backend.view(doc_id)['job']['remote_id']==remote
        await backend.poll(queued['job']['id'])
        assert (await queue(backend,doc_id))['job']['state']=='done'
    assert sum(r.method=='POST' for r in calls)==1


@pytest.mark.parametrize('day', ['2026-12-04','04.12.2026','2026-12-04T00:00:00'])
def test_reconciliation_normalizes_only_equivalent_dates_and_cis(day):
    from paper_withdrawal import reconciliation_differences
    remote='20731774-2f45-4981-b934-3a87714cbef2'
    cis='0104670553907246215umVqXNTumh:OP+MAtnG'
    original=dict(inn='7805825462',buyer_inn='7802483669',action='PRODUCTION_USE',action_date='2026-12-04',
        document_number='П006404',document_date='2026-12-04',document_type='OTHER',primary_document_custom_name='УПД',
        products=[dict(cis=cis,product_cost=380)])
    body={**original,'action_date':day,'document_date':day,'products':[dict(cis=cis[2:16]+cis[18:],product_cost='380.00')]}
    info=dict(number=remote.upper(),senderInn=original['inn'],type='LK_RECEIPT',body=body)
    assert reconciliation_differences(info,original,remote)==[]
    body['buyer_inn']='7805809291'
    assert 'ИНН покупателя' in reconciliation_differences(info,original,remote)
    body['products'][0]['product_cost']='381.00'
    assert 'КМ или цены' in reconciliation_differences(info,original,remote)
    body['products'][0]['partial_quantity']=1
    assert 'КМ, цены или признак частичного вывода' in reconciliation_differences(info,original,remote)


@pytest.mark.asyncio
@pytest.mark.parametrize('status,errors,expected',[
    ('IN_PROGRESS',None,'accepted'),
    ('CHECKED_OK',['Code rejected'],'accepted'),
    ('CHECKED_NOT_OK',None,'review'),
    ('CHECKED_OK',None,'done'),
])
async def test_only_confirmed_success_marks_shipment_once(store,svc,status,errors,expected):
    backend,doc_id,_=await setup_ready(store,svc)
    queued=await queue(backend,doc_id);job_id=queued['job']['id'];remote=str(uuid4())
    assert store.get(doc_id)['shipped_at'] is None
    backend.update(job_id,'accepted',remote_id=remote)
    assert store.get(doc_id)['shipped_at'] is None
    def api(request):
        assert request.method=='GET'
        return httpx.Response(200,json=[dict(number=remote,status=status,errors=errors)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        await backend.poll(job_id)
        first=store.get(doc_id)
        await backend.poll(job_id)
    assert backend.view(doc_id)['job']['state']==expected
    assert bool(first['shipped_at']) == (expected=='done')
    assert store.get(doc_id)['shipped_at']==first['shipped_at']
    assert store.get(doc_id)['revision']==first['revision']
    with store.connection() as db:
        events=db.execute("SELECT actor FROM warehouse_events WHERE document_id=? AND action='shipped'",(doc_id,)).fetchall()
    assert [r['actor'] for r in events]==(['system'] if expected=='done' else [])


@pytest.mark.asyncio
async def test_confirmed_shipment_rolls_back_together_on_local_failure(store,svc,monkeypatch):
    backend,doc_id,_=await setup_ready(store,svc)
    queued=await queue(backend,doc_id);job_id=queued['job']['id'];remote=str(uuid4())
    backend.update(job_id,'accepted',remote_id=remote)
    original=store._set_shipped
    def fail(*args,**kwargs):
        original(*args,**kwargs)
        raise RuntimeError('Temporary local failure')
    monkeypatch.setattr(store,'_set_shipped',fail)
    with pytest.raises(RuntimeError):backend.complete(job_id,remote)
    assert backend.view(doc_id)['job']['state']=='accepted'
    assert store.get(doc_id)['shipped_at'] is None
    monkeypatch.setattr(store,'_set_shipped',original)
    backend.complete(job_id,remote)
    assert backend.view(doc_id)['job']['state']=='done'
    assert store.get(doc_id)['shipped_at']


@pytest.mark.asyncio
async def test_already_shipped_withdrawal_keeps_original_shipping_date(store,svc):
    backend,doc_id,_=await setup_ready(store,svc)
    doc=store.get(doc_id)
    store.set_shipped(doc_id,doc['version'],doc['revision'],True)
    before=store.get(doc_id)
    queued=await queue(backend,doc_id);remote=str(uuid4())
    backend.update(queued['job']['id'],'accepted',remote_id=remote)
    backend.complete(queued['job']['id'],remote)
    after=store.get(doc_id)
    assert after['shipped_at']==before['shipped_at']
    assert after['revision']==before['revision']

@pytest.mark.asyncio
async def test_legacy_accounting_refresh_without_warehouse_import_and_currency_price(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    with store.connection(True) as db:
        row=db.execute('SELECT rowid,report FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        report=json.loads(row['report'])
        link=report['results'][0]['accounting_links'][0]
        for key in ('document_date','unit_price','currency','is_return','from_inn','to_inn'):
            link.pop(key,None)
        db.execute('UPDATE warehouse_bulk_reports SET report=? WHERE rowid=?',(json.dumps(report),row['rowid']))
    model=backend.view(doc_id)
    assert model['preview'] is None and not model['accounting']['verified']
    book=openpyxl.load_workbook(io.BytesIO(accounting(values,price=0.6987)))
    book.active.cell(2,10,156)
    out=io.BytesIO();book.save(out)
    before=store.get(doc_id)
    model=backend.import_accounting(doc_id,out.getvalue(),model['version'],model['revision'],model['accounting']['sha'])
    assert model['preview'] is None and model['accounting']['verified']
    assert 'Валютный' in model['message']
    assert model['accounting']['rows'][0]['price'] is None
    model=backend.edit_accounting(doc_id,model['version'],model['revision'],model['accounting']['sha'],
                                  'PAPER-1',datetime(2026,12,1).date(),{str(values[1]):'8,90'})
    assert model['preview']['rows'][0]['price']==890
    after=store.get(doc_id)
    assert before['version']==after['version'] and before['revision']==after['revision']
    assert before['scans']==after['scans'] and before['gtd_rows']==after['gtd_rows']
    await queue(backend,doc_id)
    with pytest.raises(WarehouseError):
        backend.edit_accounting(doc_id,model['version'],model['revision'],model['accounting']['sha'],
                                'PAPER-1',datetime(2026,12,1).date(),{str(values[1]):'9.00'})


@pytest.mark.asyncio
async def test_accounting_refresh_refuses_mismatched_number_or_quantity(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    model=backend.view(doc_id)
    args=(model['version'],model['revision'],model['accounting']['sha'])
    with pytest.raises(WarehouseError):
        backend.import_accounting(doc_id,accounting(values,number='OTHER'),*args)
    wrong=list(values);wrong[3]+=1
    with pytest.raises(WarehouseError):
        backend.import_accounting(doc_id,accounting(wrong),*args)
    assert backend.view(doc_id)['preview']==model['preview']
    with pytest.raises(WarehouseError):
        backend.edit_accounting(doc_id,*args,'PAPER-1',datetime(2026,12,1).date(),{str(values[1]):'0.6987'})

@pytest.mark.asyncio
async def test_bulk_recovers_absent_legacy_shipment_with_unique_accounting_row(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    with store.connection(True) as db:
        row=db.execute('SELECT rowid,report FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()
        report=json.loads(row['report'])
        for key in ('document_date','unit_price','currency','is_return','from_inn','to_inn'):
            report['results'][0]['accounting_links'][0].pop(key,None)
        db.execute('UPDATE warehouse_bulk_reports SET report=? WHERE rowid=?',(json.dumps(report),row['rowid']))
    other=list(values);other[0]=2;other[1]=11;other[4]='WH-2'
    before=store.get(doc_id)
    result=import_bulk(store,excel(other),accounting(values))
    assert result['accounting_refreshed']==[before['number']]
    assert backend.view(doc_id)['preview']['rows'][0]['price']==5124
    assert store.get(doc_id)['scans']==before['scans']


@pytest.mark.asyncio
async def test_explicit_price_rub_column_for_foreign_currency(store,svc):
    backend,doc_id,values=await setup_ready(store,svc)
    model=backend.view(doc_id)
    book=openpyxl.load_workbook(io.BytesIO(accounting(values,price=0.6987)))
    book.active.cell(2,10,156)
    book.active.cell(1,12,'PriceRUB');book.active.cell(2,12,8.90)
    out=io.BytesIO();book.save(out)
    model=backend.import_accounting(doc_id,out.getvalue(),model['version'],model['revision'],model['accounting']['sha'])
    assert model['preview']['rows'][0]['price']==890


async def test_cancel_after_accepted_checkpoint_preserves_remote_id_and_blocks_replay(store, svc):
    import asyncio
    import threading
    backend, doc_id, _ = await setup_ready(store, svc)
    await queue(backend, doc_id)
    signed = result(backend.signer_next('A'*40))
    entered, release = threading.Event(), threading.Event()
    remote_id = str(uuid4())
    requests = []
    def respond(request):
        requests.append(request.method)
        return httpx.Response(200, json=remote_id)
    update = backend.update
    def paused_checkpoint(job_id, state, *args, **kwargs):
        update(job_id, state, *args, **kwargs)
        if state == 'accepted':
            entered.set()
            assert release.wait(5)
    backend.update = paused_checkpoint
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
        svc.client.http = http
        svc.client._url = lambda path: 'https://example.test' + path
        task = asyncio.create_task(backend.signer_result(signed))
        try:
            assert await asyncio.to_thread(entered.wait, 5)
            task.cancel()
        finally:
            release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        saved = backend.view(doc_id)['job']
        assert saved['state'] == 'accepted' and saved['remote_id'] == remote_id
        with pytest.raises(WarehouseError):
            await backend.signer_result(signed)
    assert requests == ['POST']


@pytest.mark.asyncio
async def test_belarus_export_preview_and_signer_without_paper_prices(store,svc):
    from paper_withdrawal import reconciliation_differences
    backend,doc_id,values=await setup_ready(store,svc,recipient='123456789',price=None)
    model=backend.view(doc_id)
    assert model['preview'] is None
    assert model['export_previews']['EAS_TRADE_398']['preview'] is None
    p=model['export_previews']['EAS_TRADE_112']['preview']
    assert p['buyer_inn']=='123456789' and p['country']=='Беларусь'
    assert p['rows'][0]['quantity']==100 and p['rows'][0]['price'] is None
    with pytest.raises(WarehouseError):
        await backend.prepare(doc_id,model['version'],model['revision'],'EAS_TRADE_398',p['sha256'])
    with pytest.raises(WarehouseError,match='устарел'):
        await backend.prepare(doc_id,model['version'],model['revision'],'EAS_TRADE_112','0'*64)
    queued=await backend.prepare(doc_id,model['version'],model['revision'],'EAS_TRADE_112',p['sha256'])
    job=backend.signer_next('A'*40)
    body=json.loads(base64.b64decode(job['payload_base64']))
    assert set(body)=={'inn','action','action_date','destination_country_code','importer_id','products'}
    assert body['inn']==values[-2] and body['action']=='EAS_TRADE'
    assert body['destination_country_code']=='112' and body['importer_id']=='123456789'
    assert len(body['products'])==1 and set(body['products'][0])=={'cis'}
    remote=str(uuid4())
    info=dict(number=remote,senderInn=values[-2],type='LK_RECEIPT',body=body)
    assert reconciliation_differences(info,body,remote)==[]
    assert reconciliation_differences({**info,'body':{**body,'destination_country_code':'398'}},body,remote)
    def api(request):
        if request.method=='POST':
            envelope=json.loads(request.content)
            assert envelope['type']=='LK_RECEIPT'
            assert json.loads(base64.b64decode(envelope['product_document']))==body
            return httpx.Response(200,json=remote)
        return httpx.Response(200,json=[{'number':remote,'status':'CHECKED_OK'}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        response=await backend.signer_result(result(job))
        assert response['state']=='accepted'
        await backend.poll(queued['job']['id'])
    assert backend.view(doc_id)['job']['state']=='done'
    assert store.get(doc_id)['shipped_at']
