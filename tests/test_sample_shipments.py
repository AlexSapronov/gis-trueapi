"""Samples are explicit, checked donations and cannot enter the accounting/EDI flow."""
import base64
import json
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from paper_withdrawal import PaperWithdrawals, reconciliation_differences
from sample_shipments import sample_list
from shipment_bulk import import_bulk, parse_bulk
from shipment_report import ready_for_xml
from test_shipment_bulk import row, excel
from test_warehouse import store, svc, code
from test_paper_withdrawal import result
from test_xml_ready_report import finish
from warehouse_excel import make_xlsx
from warehouse_store import WarehouseError
from upd_xml import inspect_xml


def samples(store, *values):
    return import_bulk(store, excel(*(values or [row(recipient=None)])), samples=True)


def test_explicit_import_mixed_lines_and_reimport(store):
    values=row(recipient=None)
    content=excel(values,row(recipient=None,good=11,pn='UNMARKED',gtin='',flag='Нет',quantity=3))
    assert parse_bulk(content)[0]['errors'] # ordinary import still requires the buyer INN
    report=import_bulk(store,content,samples=True)
    assert report['counts']['created']==1
    doc=store.get(report['results'][0]['document_id'])
    assert doc['shipment_mode']=='samples' and doc['recipient_inn']==''
    assert not doc['gtd_required'] and doc['gtd_rows']==[]
    assert len(doc['lines'])==2 and len(doc['shipment_items'])==2
    assert doc['marking_policy']['action']=='withdraw' and not doc['marking_policy']['warning']
    again=import_bulk(store,content,samples=True)
    assert again['counts']['unchanged']==1
    assert store.get(doc['id'])['version']==doc['version']
    normal=import_bulk(store,excel(row()))
    assert normal['counts']['error']==1 and 'Нельзя менять' in normal['results'][0]['message']


def test_only_unmarked_skipped_bad_recipient_rejected_and_columns_optional(store):
    assert samples(store,row(recipient=None,gtin='',flag='Нет'))['counts']['skipped']==1
    assert samples(store,row())['counts']['error']==1
    from shipment_bulk import REQUIRED
    content=make_xlsx({'Лист1': [REQUIRED[:-1],row(recipient=None)[:-1]]})
    assert import_bulk(store,content,samples=True)['counts']['created']==1


@pytest.mark.asyncio
async def test_checked_sample_payload_lifecycle_and_xml_exclusion(store,svc):
    doc_id=samples(store)['results'][0]['document_id']
    backend=PaperWithdrawals(lambda:store,lambda:svc)
    assert backend.view(doc_id)['preview'] is None
    await finish(store,svc,doc_id)
    doc=store.get(doc_id)
    assert doc['warehouse_state']=='packing_ready' and not doc['gtd_required']
    assert not ready_for_xml(doc)
    for fn in (lambda:store.upd_create(doc,b'<XML/>'),lambda:inspect_xml(b'<XML/>',doc,{})):
        with pytest.raises(WarehouseError,match='Образцы'):fn()
    model=backend.view(doc_id)
    assert model['preview']['rows'][0]['price']==0
    assert model['preview']['buyer_inn']==''
    with pytest.raises(WarehouseError,match='только безвозмездная'):
        await backend.prepare(doc_id,doc['version'],doc['revision'],'OWN_USE',model['preview']['sha256'])
    queued=await backend.prepare(doc_id,doc['version'],doc['revision'],'DONATION',model['preview']['sha256'])
    assert queued['job']['state']=='queued'
    again=await backend.prepare(doc_id,doc['version'],doc['revision'],'DONATION',model['preview']['sha256'])
    assert again['job']['id']==queued['job']['id']
    assert samples(store)['counts']['error']==1 # queued documents are locked
    job=backend.signer_next('A'*40)
    body=json.loads(base64.b64decode(job['payload_base64']))
    assert body['action']=='DONATION' and 'buyer_inn' not in body
    assert body['document_number']==doc['number'] and body['document_date']==doc['date']
    assert body['products'][0]['product_cost']==0 and len(body['products'])==1
    assert reconciliation_differences({'number':str(UUID),'senderInn':doc['org_inn'],'type':'LK_RECEIPT','body':body},body,str(UUID))==[]
    remote=str(uuid4());calls=[]
    def api(request):
        calls.append(request.method)
        if request.method=='POST':return httpx.Response(200,json=remote)
        return httpx.Response(200,json=[{'number':remote,'status':'CHECKED_OK'}])
    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http;svc.client._url=lambda path:'https://true.test'+path
        assert (await backend.signer_result(result(job)))['state']=='accepted'
        assert not store.get(doc_id)['shipped_at']
        await backend.poll(queued['job']['id'])
    assert backend.view(doc_id)['job']['state']=='done' and store.get(doc_id)['shipped_at']
    assert calls.count('POST')==1
    assert sample_list(store,backend)['documents'][0]['job']['state']=='done'
    assert samples(store)['counts']['skipped']==1


UUID=uuid4()


@pytest.mark.asyncio
async def test_batch_is_admin_only_and_returns_each_result(store,svc,monkeypatch):
    first=samples(store)['results'][0]['document_id']
    second=samples(store,row(invoice=2,recipient=None))['results'][0]['document_id']
    normal=import_bulk(store,excel(row(invoice=3)))['results'][0]['document_id']
    await finish(store,svc,first)
    backend=PaperWithdrawals(lambda:store,lambda:svc)
    monkeypatch.setattr(main.settings,'admin_key','sample-test-key')
    monkeypatch.setattr(main,'warehouse',store)
    monkeypatch.setattr(main.svc,'paper_withdrawals',backend)
    def selected(document_id):
        d=store.get(document_id);m=backend.view(document_id)
        return dict(document_id=document_id,version=d['version'],revision=d['revision'],preview_sha=(m['preview'] or {}).get('sha256','0'*64))
    with TestClient(main.app) as client:
        assert client.get('/api/admin/warehouse/samples').status_code in (401,403)
        headers={'X-Admin-Key':main.settings.admin_key}
        response=client.post('/api/admin/warehouse/samples/withdraw',headers=headers,json={'documents':[selected(first),selected(second),selected(normal)]})
        assert response.status_code==200,response.text
        rows=response.json()['results']
        assert rows[0]['job']['state']=='queued'
        assert 'error' in rows[1] and 'обычная отгрузка' in rows[2]['error']
        assert len(client.get('/api/admin/warehouse/samples',headers=headers).json()['documents'])==2
        assert client.post('/api/admin/warehouse/samples/withdraw',headers=headers,json={'documents':[selected(first)]*2}).status_code==422


@pytest.mark.asyncio
async def test_stale_preview_and_reimport_preserve_scans(store,svc):
    values=row(recipient=None)
    doc_id=samples(store,values)['results'][0]['document_id']
    await finish(store,svc,doc_id)
    backend=PaperWithdrawals(lambda:store,lambda:svc)
    model=backend.view(doc_id)
    unchanged=samples(store,values)
    assert unchanged['counts']['unchanged']==1 and len(store.get(doc_id)['scans'])==1
    changed=samples(store,row(recipient=None,quantity=200))
    assert changed['counts']['updated']==1 and len(store.get(doc_id)['scans'])==1
    assert not store.get(doc_id)['gtd_required']
    with pytest.raises(WarehouseError):
        await backend.prepare(doc_id,model['version'],model['revision'],'DONATION',model['preview']['sha256'])


@pytest.mark.asyncio
async def test_terminal_chz_rejection_releases_sample_codes_and_unlocks_document(store,svc):
    doc_id=samples(store)['results'][0]['document_id']
    await finish(store,svc,doc_id)
    backend=PaperWithdrawals(lambda:store,lambda:svc)
    model=backend.view(doc_id)
    queued=await backend.prepare(doc_id,model['version'],model['revision'],'DONATION',model['preview']['sha256'])
    remote=str(uuid4())
    with store.connection(True) as db:
        db.execute("UPDATE paper_withdrawals SET state='review',remote_id=?,error=? WHERE id=?",
                   (remote,json.dumps({'status':'CHECKED_NOT_OK'}),queued['job']['id']))
        assert db.execute('SELECT 1 FROM paper_withdrawal_codes LIMIT 1').fetchone()

    def api(request):
        assert request.method=='GET'
        assert request.url.path.endswith('/'+remote+'/info')
        return httpx.Response(200,json=[{'number':remote,'status':'CHECKED_NOT_OK',
            'commonErrors':[{'errorMessage':'01: Не заполнено поле "ИНН покупателя".'}]}])

    async with httpx.AsyncClient(transport=httpx.MockTransport(api)) as http:
        svc.client.http=http
        svc.client._url=lambda path:'https://true.test'+path
        view=await backend.release_rejected(doc_id)

    assert view['job']['state']=='rejected'
    assert view['job']['remote_id']==remote
    assert not store.get(doc_id)['shipped_at']
    with store.connection() as db:
        assert db.execute('SELECT 1 FROM paper_withdrawal_codes LIMIT 1').fetchone() is None
        store._assert_split_unlocked(db,doc_id)
    doc=store.get(doc_id)
    edited=store.edit(doc_id,doc['version'],pns={doc['lines'][0]['gtin']:'PN-REPLACED'},revision=doc['revision'])
    assert edited['lines'][0]['pn']=='PN-REPLACED'


@pytest.mark.asyncio
async def test_review_document_is_not_unlocked_while_chz_status_is_not_terminal(store,svc):
    doc_id=samples(store)['results'][0]['document_id']
    await finish(store,svc,doc_id)
    backend=PaperWithdrawals(lambda:store,lambda:svc)
    model=backend.view(doc_id)
    queued=await backend.prepare(doc_id,model['version'],model['revision'],'DONATION',model['preview']['sha256'])
    remote=str(uuid4())
    with store.connection(True) as db:
        db.execute("UPDATE paper_withdrawals SET state='review',remote_id=? WHERE id=?",(remote,queued['job']['id']))

    async with httpx.AsyncClient(transport=httpx.MockTransport(
        lambda request:httpx.Response(200,json=[{'number':remote,'status':'PROCESSING'}])
    )) as http:
        svc.client.http=http
        svc.client._url=lambda path:'https://true.test'+path
        with pytest.raises(WarehouseError,match='Блокировка сохранена'):
            await backend.release_rejected(doc_id)

    assert backend.view(doc_id)['job']['state']=='review'
    with store.connection() as db:
        with pytest.raises(WarehouseError,match='вывод'):
            store._assert_split_unlocked(db,doc_id)
