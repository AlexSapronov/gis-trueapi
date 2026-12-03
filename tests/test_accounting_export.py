"""Accounting contract: complete ownership inventory, stable deltas and scan history."""
import asyncio
import csv
from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import zipfile
import xml.etree.ElementTree as ET

import httpx
import pytest
from fastapi.testclient import TestClient

import accounting_export as module
from accounting_export import AccountingExporter, code38, collect, xml_bytes
from accounting_trueapi import ExportError, InventoryClient, read_inventory_archive
from warehouse_division.db import Store as DivisionStore
from test_warehouse import store, svc, document, GTIN, ORG, code
from warehouse_excel import scan_data

NOW = datetime(2026, 12, 3, 10, tzinfo=timezone.utc)


def ki(serial='A', gtin=GTIN):
    return '01' + gtin + '21' + serial.ljust(20, 'x')


def scan(store, doc, cis=None, days=0, quantity=None, status='INTRODUCED'):
    cis = cis or ki()
    entry = store.add_scan(doc['id'], scan_data(cis + '\x1d93abcd'))['scan']
    when = (NOW - timedelta(days=days)).isoformat()
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_scans SET scanned_at=? WHERE id=?', (when, entry['id']))
        c.execute('UPDATE warehouse_events SET details=json_set(details,\'$.scanned_at\',?) WHERE json_extract(details,\'$.id\')=?', (when, entry['id']))
        c.execute('INSERT INTO warehouse_scan_verifications VALUES(?,?,?)', (entry['id'], json.dumps({
            'quantity': quantity, 'status': status, 'api': {'raw_api': {'status': status, 'quantityInPack': quantity}}}), when))
    return entry


def invoice(store, doc, invoice_id='8356430'):
    with store.connection(True) as c:
        c.execute('INSERT INTO warehouse_shipment_sources VALUES(?,?,?)', (doc['org_inn'], invoice_id, doc['id']))


class Api:
    def __init__(self):
        self.infos = {}
        self.products = []
        self.short = {}
        self.requests = []

    async def info(self, codes, token):
        self.requests.append((codes, token))
        return [{'cisInfo': {'requestedCis': c, 'gtin': c[2:16], **self.infos.get(c, {'status': 'INTRODUCED', 'ownerInn': ORG})}} for c in reversed(codes)]

    async def short_info(self, codes, token):
        return [{'result': {'requestedCis': c, 'gtin': c[2:16], 'specialAttributes': {'approvementDocument': self.short.get(c, {})}}} for c in reversed(codes)]

    async def product_info(self, gtins, token):
        return self.products


class Owned:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.requests = []

    async def owned(self, inn, token, groups):
        self.requests.append((inn, token, groups))
        return self.rows


@pytest.mark.parametrize('value', [ki(), ki()[2:16] + ki()[18:], ki() + '\x1d93abcd'])
def test_code_is_exact_gs1_38_without_crypto(value):
    assert code38(value) == ki()
    assert len(code38(value)) == 38


@pytest.mark.parametrize('value', ['123', code('INTRODUCEDQ100'), ki()[:-1]])
def test_code_never_pads_or_truncates_serial(value):
    with pytest.raises(ExportError):
        code38(value)


@pytest.mark.asyncio
async def test_full_inventory_includes_unscanned_owned_and_supplier_scans_api_wins(store, svc):
    d = document(store); invoice(store, d)
    supplier = ki('supplier'); owned = ki('owned'); applied = ki('applied')
    scan(store, d, supplier, quantity=99)
    scan(store, d, applied, quantity=50)
    api = Api(); svc.client = api
    api.infos[supplier] = {'status': 'INTRODUCED', 'ownerInn': '7770000000', 'quantityInPack': 12}
    api.infos[applied] = {'status': 'APPLIED', 'quantityInPack': 50}
    api.infos[owned] = {'status': 'INTRODUCED', 'ownerInn': ORG}
    api.products = [{'gtin': GTIN, 'model': 'PN&<>"'}]
    api.short[supplier] = {'declarationRegNumber': '10000000/010126/000001'}
    bulk = Owned([{'requestedCis': owned}])
    inventory, scans, warnings = await collect(store, svc, [ORG], [28], inventory_client=bulk, now=NOW)
    assert {r['Code'] for r in inventory} == {supplier, owned}
    rows = {r['Code']: r for r in inventory}
    assert rows[supplier]['QuantityInPack'] == 12
    assert rows[owned]['QuantityInPack'] == 1
    assert rows[supplier]['DeclarationNumber'] == '10000000/010126/000001'
    assert rows[supplier]['PN'] == 'PN&<>"'
    assert {r['InvoiceId'] for r in scans} == {'8356430'}
    assert {r['Code']: r['QuantityInPack'] for r in scans}[supplier] == 12
    assert all('ГТД' in w for w in warnings)
    assert bulk.requests == [(ORG, 'token1', [28])]


@pytest.mark.asyncio
async def test_recent_scans_include_removed_codes_completed_hidden_docs_and_distinct_invoice_ids(store, svc):
    d = document(store); invoice(store, d)
    e = scan(store, d, ki('same'), quantity=20)
    store.delete_scan(d['id'], e['id'])
    d2 = document(store); invoice(store, d2, '8378056')
    scan(store, d2, ki('same'), days=3, quantity=20)
    scan(store, d2, ki('old'), days=3.001)
    scan(store, d2, ki('future'), days=-.1)
    with store.connection(True) as c:
        c.execute("UPDATE warehouse_documents SET status='completed',shipped_at=?,worker_hidden_at=?", (NOW.isoformat(), NOW.isoformat()))
    svc.client = Api()
    inventory, scans, warnings = await collect(store, svc, [ORG], [28], inventory_client=Owned(), now=NOW)
    assert scans == [dict(Code=ki('same'), QuantityInPack=20, InvoiceId='8356430'),
                     dict(Code=ki('same'), QuantityInPack=20, InvoiceId='8378056')]
    assert len(inventory) == 3  # file one is not restricted to the three-day window


@pytest.mark.asyncio
async def test_receipt_scan_is_excluded_from_scans_but_retained_in_inventory(store, svc):
    d = document(store, 'receipt')
    scan(store, d, ki('receipt'))
    svc.client = Api()
    inventory, scans, warnings = await collect(store, svc, [ORG], [28], inventory_client=Owned(), now=NOW)
    assert scans == []
    assert {row['Code'] for row in inventory} == {ki('receipt')}
    assert not any('InvoiceId' in w for w in warnings)


@pytest.mark.asyncio
async def test_split_child_inherits_original_import_declaration_recursively(store, svc):
    DivisionStore(store.path)
    root, middle, child = ki('root'), ki('middle'), ki('child')
    with store.connection(True) as c:
        for source in (root, middle):
            c.execute('INSERT INTO division_sources VALUES(?,?,?,?,?,?)', (source, source + '\x1d93abcd', GTIN, ORG, 'PN', 100))
        for index, (source, new) in enumerate(((root, middle), (middle, child))):
            c.execute('''INSERT INTO division_operations(id,request_id,fingerprint,source,inn,quantity,pn,state,new_code,created,updated)
                VALUES(?,?,?,?,?,?,?,?,?,?,?)''', (str(index), str(index), 'f', source, ORG, 30, 'PN', 'done', new+'\x1d93abcd', NOW.isoformat(), NOW.isoformat()))
    d = document(store); invoice(store, d); scan(store, d, child)
    api = Api(); svc.client = api
    api.short[root] = {'declarationRegNumber': 'ROOT-GTD'}
    inventory, _, _ = await collect(store, svc, [ORG], [28], inventory_client=Owned(), now=NOW)
    assert inventory == [dict(Code=child, QuantityInPack=1, DeclarationNumber='ROOT-GTD', GTIN=GTIN, PN='PN-1')]
    assert {c for request, _ in api.requests for c in request} == {root, middle, child}


@pytest.mark.asyncio
async def test_transferred_to_buyer_is_excluded_but_supplier_retained(store, svc):
    d = document(store); invoice(store, d); scan(store, d)
    api = Api(); svc.client = api
    api.infos[ki()] = {'status': 'INTRODUCED', 'ownerInn': d['recipient_inn']}
    inventory, scans, _ = await collect(store, svc, [ORG], [28], inventory_client=Owned(), now=NOW)
    assert inventory == [] and len(scans) == 1


@pytest.mark.asyncio
async def test_missing_org_token_or_incomplete_api_never_creates_partial_inventory(store, svc):
    with pytest.raises(Exception):
        await collect(store, svc, [ORG, '9999999999'], [28], inventory_client=Owned(), now=NOW)
    d = document(store); invoice(store, d); scan(store, d)
    api = Api(); svc.client = api
    async def incomplete(*args): return []
    api.info = incomplete
    with pytest.raises(ExportError, match='неполные'):
        await collect(store, svc, [ORG], [28], inventory_client=Owned(), now=NOW)


def rows(quantity=100, code=None):
    return [dict(Code=code or ki(), QuantityInPack=quantity, DeclarationNumber='DT&<>', GTIN=GTIN, PN='PN&<>')]


def exporter(tmp_path, store, svc, **options):
    return AccountingExporter(lambda: store, lambda: svc, tmp_path/'exchange', lambda: [ORG], [28], **options)


@pytest.mark.asyncio
async def test_first_full_then_quantity_only_delta_persisted_after_restart(tmp_path, store, svc, monkeypatch):
    current = rows()
    async def collect_fake(*args, **kwargs): return current, [], []
    monkeypatch.setattr(module, 'collect', collect_fake)
    e = exporter(tmp_path, store, svc)
    assert await e.run()
    first = e.status()['runs'][0]
    root = ET.parse(e.file(first['id'], 'inventory.xml')).getroot()
    assert root.attrib['Mode'] == 'full' and root.find('Item/PN').text == 'PN&<>'
    e = exporter(tmp_path, store, svc)
    assert await e.run()
    second = e.status()['runs'][0]
    assert not second['full'] and second['inventory_count'] == 0
    current[0]['PN'] = 'updated metadata only'
    assert await e.run() and e.status()['runs'][0]['inventory_count'] == 0
    current[0]['QuantityInPack'] = 40
    current.append(rows(60, ki('child'))[0])
    assert await e.run()
    last = e.status()['runs'][0]
    assert last['inventory_count'] == 2
    assert (e.folder/'latest').resolve() == (e.folder/last['id']).resolve()
    for run in e.status()['runs']:
        a = ET.parse(e.file(run['id'], 'inventory.xml')).getroot()
        b = ET.parse(e.file(run['id'], 'scans.xml')).getroot()
        assert a.attrib['RunId'] == b.attrib['RunId'] == run['id']
        assert set(p.name for p in (e.folder/run['id']).iterdir()) == {module.xml_filename(name, run['created_at']) for name in module.FILES}


@pytest.mark.asyncio
async def test_failed_api_does_not_consume_first_full_or_delta_checkpoint(tmp_path, store, svc, monkeypatch):
    async def bad(*args, **kwargs): raise OSError('API unavailable')
    monkeypatch.setattr(module, 'collect', bad)
    e = exporter(tmp_path, store, svc)
    assert not await e.run()
    assert e.status()['runs'] == [] and 'API unavailable' in e.status()['error']
    async def good(*args, **kwargs): return rows(), [], []
    monkeypatch.setattr(module, 'collect', good)
    assert await e.run() and e.status()['runs'][0]['full']
    last = e.status()['runs'][0]['id']
    monkeypatch.setattr(module, 'collect', bad)
    assert not await e.run() and e.status()['runs'][0]['id'] == last
    monkeypatch.setattr(module, 'collect', good)
    assert await e.run() and e.status()['runs'][0]['inventory_count'] == 0


@pytest.mark.asyncio
async def test_publication_failure_is_retried_without_advancing_baseline(tmp_path, store, svc, monkeypatch):
    async def good(*args, **kwargs): return rows(), [], []
    monkeypatch.setattr(module, 'collect', good)
    e = exporter(tmp_path, store, svc)
    original = module.os.replace
    def fail(source, target):
        if Path(source).name.startswith('.building-'): raise OSError('disk error')
        return original(source, target)
    monkeypatch.setattr(module.os, 'replace', fail)
    assert not await e.run() and not e.status()['runs']
    monkeypatch.setattr(module.os, 'replace', original)
    assert await e.run() and e.status()['runs'][0]['full']


@pytest.mark.asyncio
async def test_restart_recovers_pair_published_before_checkpoint(tmp_path, store, svc, monkeypatch):
    async def good(*args, **kwargs): return rows(), [], []
    monkeypatch.setattr(module, 'collect', good)
    e = exporter(tmp_path, store, svc)
    finish = e._finish
    def fail(*args): raise OSError('crash before checkpoint')
    monkeypatch.setattr(e, '_finish', fail)
    assert not await e.run()
    monkeypatch.setattr(e, '_finish', finish)
    assert await e.run()
    history = e.status()['runs']
    assert len(history) == 2 and history[0]['inventory_count'] == 0 and not history[0]['full']


@pytest.mark.asyncio
async def test_concurrent_instances_cannot_publish_same_delta_twice(tmp_path, store, svc, monkeypatch):
    started, release = asyncio.Event(), asyncio.Event()
    async def slow(*args, **kwargs):
        started.set(); await release.wait(); return rows(), [], []
    monkeypatch.setattr(module, 'collect', slow)
    a, b = exporter(tmp_path, store, svc), exporter(tmp_path, store, svc)
    task = asyncio.create_task(a.run()); await started.wait()
    assert a.running() and b.running()
    assert not await b.run() and not b.trigger()
    release.set(); assert await task
    assert not b.running() and len(b.status()['runs']) == 1


@pytest.mark.asyncio
async def test_status_leave_and_reenter_reexports_code_even_with_same_quantity(tmp_path, store, svc, monkeypatch):
    current = rows()
    async def fake(*args, **kwargs): return current, [], []
    monkeypatch.setattr(module, 'collect', fake)
    e = exporter(tmp_path, store, svc)
    assert await e.run()
    current = []; assert await e.run()
    current = rows(); assert await e.run()
    assert e.status()['runs'][0]['inventory_count'] == 1


def archive_csv(rows=None, delimiter=','):
    stream = io.StringIO(); stream.write('"Filter(participantInn=111)"\n')
    writer = csv.DictWriter(stream, fieldnames=['requestedCis','gtin','status','ownerName'], delimiter=delimiter)
    writer.writeheader(); writer.writerows(rows if rows is not None else [{'requestedCis':ki(),'gtin':GTIN,'status':'INTRODUCED','ownerName':'ООО «Тест»'}])
    target = io.BytesIO()
    with zipfile.ZipFile(target,'w') as archive:
        archive.writestr('inventory.csv', '\ufeff'+stream.getvalue())
    return target.getvalue()


@pytest.mark.parametrize('delimiter', [',', ';'])
def test_inventory_csv_archive_and_empty_inventory(delimiter):
    assert read_inventory_archive(archive_csv(delimiter=delimiter))[0]['requestedCis'] == ki()
    assert read_inventory_archive(archive_csv([])) == []
    with pytest.raises(ExportError): read_inventory_archive(b'bad zip')


@pytest.mark.asyncio
async def test_official_dispenser_paths_filters_polling_and_archive_download(monkeypatch):
    from trueapi import TrueApiClient
    calls = []
    async def handle(request):
        calls.append(request)
        path = request.url.path
        if request.method == 'POST':
            data = json.loads(request.content)
            assert data['productGroupCode'] == '28' and data['name'] == 'FILTERED_CIS_REPORT'
            assert json.loads(data['params']) == dict(participantInn=ORG, packageType=['UNIT','LEVEL1'],status='INTRODUCED')
            return httpx.Response(200,json={'id':'task','currentStatus':'PREPARATION'})
        if path.endswith('/tasks/task'):
            return httpx.Response(200,json={'id':'task','currentStatus':'COMPLETED'})
        if path.endswith('/results'):
            assert request.url.params['task_ids'] == 'task' and request.url.params['page'] == '0'
            return httpx.Response(200,json={'list':[{'id':'result','taskId':'task','downloadStatus':'SUCCESS','available':'AVAILABLE'}]})
        if path.endswith('/results/result/file'):
            return httpx.Response(200,content=archive_csv())
        raise AssertionError(path)
    async def no_wait(*args): pass
    monkeypatch.setattr('accounting_trueapi.asyncio.sleep', no_wait)
    client = TrueApiClient('https://example.test')
    await client.http.aclose(); client.http=httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        result = await InventoryClient(client).owned(ORG,'test-token',[28])
        assert result[0]['requestedCis'] == ki() and len(calls) == 4
        assert all(r.url.path.startswith('/api/v3/true-api/dispenser/') for r in calls)
        assert all(r.headers['authorization']=='Bearer test-token' for r in calls)
    finally: await client.http.aclose()


def test_admin_routes_require_login_and_csrf_and_validate_download(tmp_path, store, svc, monkeypatch):
    import main
    e = exporter(tmp_path, store, svc)
    monkeypatch.setattr(main,'accounting_exporter',e)
    monkeypatch.setattr(main.settings,'admin_key','accounting-key')
    with TestClient(main.app, raise_server_exceptions=True) as client:
        assert client.get('/api/admin/accounting-export').status_code == 403
        assert client.get('/admin/accounting-export',follow_redirects=False).status_code == 303
        assert client.post('/api/admin/session',json={'key':'accounting-key'}).status_code==200
        assert client.get('/admin/accounting-export').status_code==200
        assert client.get('/api/admin/accounting-export').status_code==200
        assert client.post('/api/admin/accounting-export').status_code==403
        assert client.get('/api/admin/accounting-export/invalid/inventory.xml').status_code==404
        assert client.get('/api/admin/accounting-export/20261203T100000Z-aaaaaaaaaaaa/.state.sqlite3').status_code==404


@pytest.mark.asyncio
async def test_hourly_schedule_survives_restart_and_manual_export(tmp_path, store, svc, monkeypatch):
    clock = [1000000.0]
    monkeypatch.setattr(module.time, 'time', lambda: clock[0])
    async def good(*args, **kwargs): return rows(), [], []
    monkeypatch.setattr(module, 'collect', good)
    e = exporter(tmp_path, store, svc)
    assert await e.tick()
    clock[0] += 3599
    restarted = exporter(tmp_path, store, svc)
    assert not await restarted.tick()
    clock[0] += 1
    assert await restarted.tick()
    assert len(e.status()['runs']) == 2
    clock[0] += 100
    assert await restarted.run()
    clock[0] += 3599
    assert not await e.tick()
    clock[0] += 1
    assert await e.tick()


@pytest.mark.asyncio
async def test_unregistered_code_does_not_block_known_registry_or_disappear_from_scans(store, svc):
    d = document(store); invoice(store, d); scan(store, d)
    api = Api(); svc.client = api
    async def notfound(codes, token):
        return [{'requestedCis':c,'errorCode':'404','errorMessage':'КИ не найден'} for c in codes]
    api.info = notfound
    inventory, scans, warnings = await collect(store, svc, [ORG], [28], inventory_client=Owned(), now=NOW)
    assert inventory == [] and len(scans) == 1
    assert any('не зарегистрирован' in w for w in warnings)


@pytest.mark.asyncio
@pytest.mark.parametrize('bad_quantity', [0,-5,True,'unknown','1.5'])
async def test_invalid_api_quantity_is_not_replaced_with_one(store, svc, bad_quantity):
    d=document(store);invoice(store,d);scan(store,d)
    api=Api();svc.client=api
    api.infos[ki()]={'status':'INTRODUCED','quantityInPack':bad_quantity}
    with pytest.raises(ExportError,match='количество'):
        await collect(store,svc,[ORG],[28],inventory_client=Owned(),now=NOW)


@pytest.mark.asyncio
async def test_inventory_has_no_ten_thousand_code_search_limit(store, svc):
    api=Api();svc.client=api
    codes=[ki(str(index)) for index in range(10001)]
    owned=Owned([{'requestedCis':c} for c in codes])
    inventory, scans, _=await collect(store,svc,[ORG],[28],inventory_client=owned,now=NOW)
    assert len(inventory)==10001 and scans==[]
    assert len(api.requests)==11 and all(len(batch)<=1000 for batch,_ in api.requests)


@pytest.mark.asyncio
async def test_multipart_inventory_download_is_complete(monkeypatch):
    from trueapi import TrueApiClient
    async def no_wait(*args): pass
    monkeypatch.setattr('accounting_trueapi.asyncio.sleep',no_wait)
    async def handle(request):
        if request.method=='POST': return httpx.Response(200,json={'id':'task','currentStatus':'COMPLETED'})
        if request.url.path.endswith('/results'):
            return httpx.Response(200,json={'list':[{'id':'result','taskId':'task','available':'AVAILABLE','downloadStatus':'SUCCESS',
                'resultFilePartsSize':2,'resultFileParts':[{'id':'part-1'},{'id':'part-2'}]}]})
        part=request.url.params['resultFilePartId']
        return httpx.Response(200,content=archive_csv([{'requestedCis':ki(part),'gtin':GTIN,'status':'INTRODUCED','ownerName':'Test'}]))
    client=TrueApiClient('https://example.test')
    await client.http.aclose();client.http=httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:
        inventory=await InventoryClient(client).owned(ORG,'token',[28])
        assert {r['requestedCis'] for r in inventory}=={ki('part-1'),ki('part-2')}
    finally:await client.http.aclose()


@pytest.mark.asyncio
@pytest.mark.parametrize('category', ['TOKEN_INVALID', 'UNAUTHORIZED'])
async def test_expired_api_token_is_renewed_once_and_request_retried(store, svc, category):
    from trueapi import TrueApiError
    from models import ErrorCategory
    d=document(store);invoice(store,d);scan(store,d)
    api=Api();svc.client=api
    original=api.info;seen=[]
    async def expired(codes,token):
        seen.append(token)
        if token=='token1': raise TrueApiError(getattr(ErrorCategory,category),'expired',401)
        return await original(codes,token)
    api.info=expired
    renewed=[]
    async def renew(inn):
        renewed.append(inn);svc.tokens.set(inn,'fresh-token');return 'fresh-token'
    inventory,_,_=await collect(store,svc,[ORG],[28],inventory_client=Owned(),now=NOW,auth_refresh=renew)
    assert len(inventory)==1 and renewed==[ORG] and seen==['token1','fresh-token']


@pytest.mark.asyncio
async def test_signer_auth_queue_refresh_and_timeout(store, svc, monkeypatch):
    from accounting_export import refresh_with_signer
    async def challenge(inn): return {'uuid':'challenge','data':'bytes to sign'}
    monkeypatch.setattr(svc,'auth_challenge',challenge)
    async def sign_later():
        for _ in range(100):
            with store.connection() as c:
                job=c.execute("SELECT id FROM gis_signer_jobs WHERE state='queued'").fetchone()
            if job:
                svc.tokens.set(ORG,'renewed-by-signer')
                store.signer_job_finish(job['id'],'done')
                return
            await asyncio.sleep(.001)
        raise AssertionError('No auth job created')
    task=asyncio.create_task(sign_later())
    assert await refresh_with_signer(store,svc,ORG,timeout=1,poll=.001)=='renewed-by-signer'
    await task
    with pytest.raises(ExportError,match='Нет ответа Windows-подписанта'):
        await refresh_with_signer(store,svc,ORG,timeout=0,poll=.001)
    with store.connection() as c:
        assert c.execute("SELECT count(*) FROM gis_signer_jobs WHERE state='queued'").fetchone()[0]==0
