import base64
import json
import sys
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.templating import Jinja2Templates
from fastapi.testclient import TestClient

import kitu
from warehouse_repository import WarehouseDatabase


INN = '7805809291'
CI = '010467055390149721' + 'a'*20


def setup_batch(tmp_path, monkeypatch):
    store = NS(connection=WarehouseDatabase(tmp_path/'kitu.sqlite').transaction)
    client = NS(http=NS(post=AsyncMock(), get=AsyncMock()), _url=lambda path: path,
                info=AsyncMock(return_value={CI: {'cisInfo': {'status':'INTRODUCED','ownerInn':INN}}}))
    service = NS(client=client, _org_token=lambda inn:'token')
    settings = NS(admin_key='testkey', signer_token='token', signer_thumbprint='thumb',
                  is_mock=False, environment='production')
    app = FastAPI()
    registry = NS(has=lambda inn: inn == INN, all=lambda: [NS(name='Test',inn=INN)])
    batches = kitu.install_kitu(app, Jinja2Templates(directory='templates'), lambda:store,
                                lambda:service, registry, settings)
    batches.init()
    sheet = NS(nrows=1,ncols=1,col_values=lambda col:[CI])
    monkeypatch.setattr(kitu.xlrd, 'open_workbook', lambda **kw:NS(nsheets=1,sheet_by_index=lambda n:sheet))
    monkeypatch.setitem(sys.modules, 'service', NS(_pair_info_records=lambda data,codes:data))
    monkeypatch.setitem(sys.modules, 'paper_withdrawal',
                        NS(receipt_document_id=lambda r:r.text, same_document_id=lambda a,b:a==b))
    return batches, client, TestClient(app)


@pytest.mark.asyncio
async def test_batch(tmp_path, monkeypatch):
    batches, client, web = setup_batch(tmp_path, monkeypatch)
    assert web.get('/admin/kitu').status_code == 403
    web.headers['X-Admin-Key'] = 'testkey'
    def draft():
        return web.post('/admin/kitu/preview', data={'inn':INN},files={'files':('1.xls',b'x')}).json()['id']
    key = draft()
    assert web.get('/admin/kitu?batch='+key).status_code == 200
    url = '/admin/kitu/'+key
    assert web.post(url+'/send').status_code == 200
    assert web.post(url+'/send').status_code == 409
    assert web.post('/admin/kitu/'+draft()+'/send').status_code == 409
    job = NS(**batches.signer_next('thumb'),signature='signature')
    remote = str(uuid4())
    client.http.post.return_value = NS(status_code=200,text=remote,raise_for_status=lambda:None)
    await batches.signer_result(job)
    with pytest.raises(HTTPException):
        await batches.signer_result(job)
    client.http.post.assert_awaited_once()
    req = client.http.post.await_args.kwargs['json']
    assert req['type']=='AGGREGATION_DOCUMENT' and req['product_document']==job.payload_base64
    assert json.loads(base64.b64decode(job.payload_base64))['aggregationUnits'][0]['sntins']==[CI]
    assert web.get(url+'/labels.pdf').status_code == 409
    client.http.get.return_value = NS(raise_for_status=lambda:None,json=lambda:[dict(status='CHECKED_OK',number=remote)])
    await batches.poll(batches.get(key))
    assert web.get(url+'/labels.pdf').content.startswith(b'%PDF')


@pytest.mark.asyncio
async def test_uncertain(tmp_path, monkeypatch):
    batches, client, _ = setup_batch(tmp_path, monkeypatch)
    raw = [('1.xls',b'x')]
    with pytest.raises(HTTPException):
        kitu.read_files(raw*2,INN)
    key = batches.draft(*kitu.read_files(raw,INN))
    batches.queue(key)
    client.http.post.side_effect = TimeoutError()
    job = NS(**batches.signer_next('thumb'), signature='signature')
    await batches.signer_result(job)
    assert batches.get(key)['state']=='unknown'
    assert not batches.signer_next('thumb')
    with pytest.raises(HTTPException):
        batches.queue(batches.draft(*kitu.read_files(raw,INN)))
