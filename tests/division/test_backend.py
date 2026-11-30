import asyncio
import base64
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient

import main
from tokens import FileTokenStore
from warehouse_store import WarehouseStore
from warehouse_division.backend import DivisionBackend
from warehouse_division.errors import DivisionError
from warehouse_division.codes import parse
from .helpers import organization
from .live_fixture import LiveFixture, SOURCE, NEW

CODE='0104640638345218215DEMO000000000000000\x1d93dGVz'
THUMB='A'*40
SIGNATURE=base64.b64encode(b'x'*80).decode()


def signed(job):
    return SimpleNamespace(**{key:job[key] for key in ('id','lease','sha256')},signature=SIGNATURE)


@pytest.mark.asyncio
@pytest.mark.parametrize('before_print',[False,True])
@pytest.mark.parametrize('parts',[[99],[30,20,10]])
async def test_local_cycle_uses_one_db_and_recovers_after_restart(tmp_path,monkeypatch,before_print,parts):
    warehouse=WarehouseStore(tmp_path/'warehouse.sqlite3')
    tokens=FileTokenStore(tmp_path/'tokens.json')
    backend=DivisionBackend(warehouse,tokens,'mock')
    async def forbidden(*args,**kwargs):raise AssertionError('No HTTP service may be called in demo mode')
    monkeypatch.setattr(httpx.AsyncClient,'request',forbidden)
    request_id=str(uuid4())
    batch=await backend.create(CODE,parts,request_id,before_print)
    assert batch['state']=='ordering'
    assert (await backend.create(CODE,parts,request_id,before_print))['id']==batch['id']
    with pytest.raises(DivisionError):await backend.create(CODE,parts,str(uuid4()),before_print)
    backend=DivisionBackend(warehouse,tokens,'mock')
    for _ in parts:
        job=backend.signer_next(THUMB)
        assert job['id'].startswith('division:') and job['kind']=='order' and job['detached']
        await backend.signer_result(signed(job))
        with pytest.raises(ValueError):await backend.signer_result(signed(job))
    ready=await backend.status(batch['id'])
    assert ready['state']==('reporting' if before_print else 'ready_to_rescan')
    if before_print:
        with pytest.raises(DivisionError):await backend.labels(batch['id'])
        await backend.signer_result(signed(backend.signer_next(THUMB)))
        ready=await backend.status(batch['id'])
        assert ready['state']=='ready_to_rescan'
    assert (await backend.labels(batch['id'])).startswith(b'%PDF')
    result=await backend.confirm(batch['id'],[item['cis'] for item in ready['expected_codes']])
    if not before_print:
        assert result['state']=='reporting'
        await backend.signer_result(signed(backend.signer_next(THUMB)))
    result=await backend.status(batch['id'])
    assert result['state']=='done'
    assert backend.signer_next(THUMB) is None
    assert backend.store.one('SELECT count(*) n FROM division_operations')['n']==len(parts)
    assert backend.store.one('SELECT count(*) n FROM division_receipts')['n']==1
    assert backend.store.path==warehouse.path


def test_live_protocol_through_existing_gis_signer_endpoints(tmp_path,monkeypatch):
    warehouse=WarehouseStore(tmp_path/'warehouse.sqlite3')
    tokens=FileTokenStore(tmp_path/'tokens.json')
    tokens.set('7700000000','fixture-true-token')
    fixture=LiveFixture()
    def handle(request):
        if request.url.path.endswith('/cises/info') and parse(NEW).cis in request.content.decode():
            return httpx.Response(200,json=[{'cisInfo':{'requestedCis':parse(NEW).cis,
                'ownerInn':fixture.inn,'status':'INTRODUCED' if fixture.quantity==83 else 'EMITTED',
                'quantityInPack':17,'model':'PILOT-PN-100'}}])
        return fixture.handle(request)
    backend=DivisionBackend(warehouse,tokens,'live',httpx.MockTransport(handle))
    asyncio.run(backend.configure([organization()]))
    monkeypatch.setattr(main,'division',backend)
    monkeypatch.setattr(main,'warehouse',warehouse)
    monkeypatch.setattr(main.svc,'division',backend,raising=False)
    monkeypatch.setattr(main.settings,'signer_token','gis-signer')
    monkeypatch.setattr(main.settings,'signer_thumbprint',THUMB)
    monkeypatch.setattr(main.settings,'admin_key','test-admin')
    headers={'Authorization':'Bearer gis-signer'}
    with TestClient(main.app) as client:
        assert client.post('/api/admin/session',json={'key':'test-admin'}).status_code==200
        response=client.post('/api/admin/warehouse/division/auth/7700000000',headers={'X-Admin-Request':'1'})
        assert response.status_code==200,response.text
        def sign_next():
            response=client.post('/api/signer/next',headers=headers)
            assert response.status_code==200,response.text
            job=response.json()
            response=client.post('/api/signer/result',headers=headers,json={
                **{key:job[key] for key in ('id','lease','sha256')},'thumbprint':THUMB,'signature':SIGNATURE})
            assert response.status_code==200,response.text
            return job,response.json()
        auth,result=sign_next()
        assert auth['kind']=='auth_oms' and not auth['detached'] and result['state']=='done'
        batch=client.portal.call(lambda:backend.create(SOURCE,[17],str(uuid4()),True))
        order,_=sign_next();assert order['kind']=='order'
        pending=client.portal.call(backend.status,batch['id'])
        assert pending['state']=='reporting'
        report,_=sign_next();assert report['kind']=='report'
        ready=client.portal.call(backend.status,batch['id'])
        assert ready['state']=='ready_to_rescan',ready
        assert client.portal.call(backend.labels,batch['id']).startswith(b'%PDF')
        done=client.portal.call(backend.confirm,batch['id'],[item['cis'] for item in ready['expected_codes']])
        assert done['state']=='done'
        assert client.post('/api/signer/next',headers=headers).status_code==204
        assert all('127.0.0.1' not in str(call.url) for call in fixture.calls)


@pytest.mark.asyncio
async def test_worker_advances_without_document_polling(tmp_path):
    backend=DivisionBackend(WarehouseStore(tmp_path/'warehouse.sqlite3'),None,'mock')
    batch=await backend.create(CODE,[30],str(uuid4()),True)
    await backend.signer_result(signed(backend.signer_next(THUMB)))
    advanced=asyncio.Event()
    poll=backend.service.poll_order
    async def tracked(op_id):
        result=await poll(op_id);advanced.set();return result
    backend.service.poll_order=tracked
    backend.start()
    try:
        await asyncio.wait_for(advanced.wait(),5)
        # The background worker has prepared the report; no status GET was needed.
        job=backend.signer_next(THUMB)
        assert job and job['kind']=='report'
        await backend.signer_result(signed(job))
        await backend.advance_once()
        row=backend.store.one('SELECT state FROM division_auto_split_batches WHERE id=?',(batch['id'],))
        assert row['state']=='ready_to_rescan'
    finally:await backend.aclose()


def test_admin_configuration_is_protected_and_rejects_malformed_input(tmp_path,monkeypatch):
    backend=DivisionBackend(WarehouseStore(tmp_path/'warehouse.sqlite3'),None,'live')
    monkeypatch.setattr(main.svc,'division',backend,raising=False)
    monkeypatch.setattr(main.settings,'admin_key','test-admin')
    client=TestClient(main.app)
    assert client.get('/api/admin/warehouse/division/settings').status_code==403
    client.post('/api/admin/session',json={'key':'test-admin'})
    assert client.put('/api/admin/warehouse/division/settings',json={'organizations':[]}).status_code==403
    malformed=client.put('/api/admin/warehouse/division/settings',headers={'X-Admin-Request':'1'},json={'organizations':[{}]})
    assert malformed.status_code==409,malformed.text
    org=organization()
    saved=client.put('/api/admin/warehouse/division/settings',headers={'X-Admin-Request':'1'},json={'organizations':[org]})
    assert saved.status_code==200,saved.text
    assert DivisionBackend(backend.warehouse,None,'live').enabled
    assert 'token' not in saved.text
