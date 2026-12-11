"""Independent XML streams and real-world dispenser response variants."""
import asyncio
import io
import json
import zipfile
import xml.etree.ElementTree as ET

import httpx
import pytest

import accounting_export as module
from accounting_export import AccountingExchange, AccountingExporter
from accounting_trueapi import ExportError, InventoryClient, read_inventory_archive
from test_warehouse import store, svc, document, ORG
from test_accounting_export import NOW, ki, rows, scan, invoice, archive_csv


def exchange(tmp_path,store,svc):
    return AccountingExchange(lambda:store,lambda:svc,tmp_path/'exchange',lambda:[ORG],[28],enabled=False)


def test_concurrent_first_access_migrates_legacy_stream_once(tmp_path, store, svc, monkeypatch):
    import sqlite3
    import threading
    import time
    from concurrent.futures import ThreadPoolExecutor

    folder = tmp_path/'legacy-stream'
    folder.mkdir()
    path = folder/'.state.sqlite3'
    with sqlite3.connect(path) as db:
        db.executescript('''CREATE TABLE runs(id TEXT PRIMARY KEY,created_at TEXT NOT NULL,full INTEGER NOT NULL,
            inventory_count INTEGER NOT NULL,scan_count INTEGER NOT NULL,warnings TEXT NOT NULL,
            state TEXT NOT NULL,snapshot TEXT NOT NULL);
            INSERT INTO runs VALUES('legacy','2026-12-09',1,2,3,'[]','completed','{}');''')
    connect = sqlite3.connect

    class DelayedSchemaRead(sqlite3.Connection):
        def execute(self, sql, *args, **kwargs):
            cursor = super().execute(sql, *args, **kwargs)
            if sql == 'PRAGMA table_info(runs)':
                rows = cursor.fetchall()
                if not any(row[1] == 'kind' for row in rows):
                    time.sleep(.05)  # Expose the check/ALTER race across real connections.
                return rows
            return cursor

    monkeypatch.setattr(module.sqlite3, 'connect', lambda *a, **kw: connect(*a, factory=DelayedSchemaRead, **kw))
    barrier = threading.Barrier(4)

    def open_stream(_):
        exporter = AccountingExporter(lambda:store, lambda:svc, folder, lambda:[ORG], [28], enabled=False)
        barrier.wait()
        with exporter.db() as db:
            return dict(db.execute("SELECT * FROM runs WHERE id='legacy'").fetchone())

    with ThreadPoolExecutor(max_workers=4) as pool:
        rows = list(pool.map(open_stream, range(4)))
    assert all(row['kind'] == 'both' and row['inventory_count'] == 2 and row['scan_count'] == 3 for row in rows)


@pytest.mark.asyncio
async def test_scans_export_without_any_api_or_token_and_inventory_failure_is_isolated(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    d=document(store);invoice(store,d);scan(store,d,quantity=42)
    async def unavailable(*args,**kwargs):raise ExportError('ЧЗ недоступен')
    monkeypatch.setattr(module,'collect',unavailable)
    svc._org_token=lambda *a: (_ for _ in ()).throw(AssertionError('Scan export requested a token'))
    e=exchange(tmp_path,store,svc)
    assert not await e.streams['inventory'].run()
    assert await e.streams['scans'].run()
    status=e.status()
    assert 'ЧЗ недоступен' in status['streams']['inventory']['error']
    assert not status['streams']['scans']['error']
    assert len(status['runs'])==1
    run=status['runs'][0]
    assert run['files']==['scans.xml'] and run['kind']=='scans'
    root=ET.parse(e.file(run['id'],'scans.xml')).getroot()
    assert root.find('Item/InvoiceId').text=='8356430'
    assert root.find('Item/QuantityInPack').text=='42'
    assert root.attrib['PeriodFrom'].startswith('2026-11-30')
    with e.streams['inventory'].db() as db:
        assert db.execute('SELECT successful FROM state').fetchone()[0]==0


@pytest.mark.asyncio
async def test_inventory_and_scans_can_run_simultaneously(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    started,release=asyncio.Event(),asyncio.Event()
    async def wait(*args,**kwargs):
        started.set();await release.wait();return rows(),[],[]
    monkeypatch.setattr(module,'collect',wait)
    e=exchange(tmp_path,store,svc)
    task=asyncio.create_task(e.streams['inventory'].run());await started.wait()
    assert e.streams['inventory'].running()
    assert await e.streams['scans'].run()
    assert e.streams['inventory'].running()
    release.set();assert await task
    assert {run['kind'] for run in e.status()['runs']}=={'inventory','scans'}


@pytest.mark.asyncio
async def test_migration_preserves_full_checkpoint_and_old_pair_downloads(tmp_path,store,svc,monkeypatch):
    async def success(*args,**kwargs):return rows(),[],[]
    monkeypatch.setattr(module,'collect',success)
    legacy=AccountingExporter(lambda:store,lambda:svc,tmp_path/'exchange',lambda:[ORG],[28])
    assert await legacy.run()
    old=legacy.status()['runs'][0]
    e=exchange(tmp_path,store,svc)
    assert e.file(old['id'],'inventory.xml').exists() and e.file(old['id'],'scans.xml').exists()
    assert await e.streams['scans'].run()
    assert await e.streams['inventory'].run()
    new=e.streams['inventory'].status()['runs'][0]
    assert not new['full'] and new['inventory_count']==0
    assert new['files']==['inventory.xml']
    assert not (e.file(new['id'],'inventory.xml').parent/'scans.xml').exists()
    assert set(e.status()['streams'])=={'inventory','scans'}


def with_footer(footer):
    raw=archive_csv()
    with zipfile.ZipFile(io.BytesIO(raw)) as archive:text=archive.read('inventory.csv').decode()
    result=io.BytesIO()
    with zipfile.ZipFile(result,'w') as archive:archive.writestr('inventory.csv',text+footer)
    return result.getvalue()


@pytest.mark.parametrize('footer',['errors\n','"errors"\n\n','errors,[]\n','errors\n[]\n'])
def test_empty_errors_footer_is_not_a_marking_code(footer):
    assert read_inventory_archive(with_footer(footer))==read_inventory_archive(archive_csv())


@pytest.mark.parametrize('footer',['errors,INTERNAL_ERROR\n','errors\n"Ошибка формирования"\n'])
def test_nonempty_errors_section_prevents_partial_inventory(footer):
    with pytest.raises(ExportError,match='ЧЗ вернул ошибки'):
        read_inventory_archive(with_footer(footer))


async def dispenser(monkeypatch,listing,content=None):
    from trueapi import TrueApiClient
    calls=[]
    async def no_wait(*args):pass
    monkeypatch.setattr('accounting_trueapi.asyncio.sleep',no_wait)
    async def handle(request):
        calls.append(request)
        if request.method=='POST':return httpx.Response(200,json={'id':'task','currentStatus':'COMPLETED'})
        if request.url.path.endswith('/results'):
            entries=listing(int(request.url.params['page']))
            return httpx.Response(200,json={'list':entries})
        return httpx.Response(200,content=content(request) if content else archive_csv())
    client=TrueApiClient('https://example.test')
    await client.http.aclose();client.http=httpx.AsyncClient(transport=httpx.MockTransport(handle))
    try:result=await InventoryClient(client).owned(ORG,'token',[28])
    finally:await client.http.aclose()
    return result,calls


def ready(identifier,**extra):
    return dict(id=identifier,taskId='task',downloadStatus='SUCCESS',available='AVAILABLE',**extra)


@pytest.mark.asyncio
async def test_duplicate_result_ids_are_downloaded_once(monkeypatch):
    entry=ready('one')
    result,calls=await dispenser(monkeypatch,lambda page:[entry,entry])
    assert len(result)==1
    assert len([r for r in calls if r.url.path.endswith('/file')])==1


@pytest.mark.asyncio
async def test_all_result_files_are_read_instead_of_discarding_partitions(monkeypatch):
    result,calls=await dispenser(monkeypatch,lambda page:[
        ready('old',generationStartDate='2026-12-01T10:00:00Z'),
        ready('new',generationStartDate='2026-12-03T10:00:00Z')])
    assert len(result)==1
    assert {r.url.path for r in calls if r.url.path.endswith('/file')}=={'/api/v3/true-api/dispenser/results/new/file','/api/v3/true-api/dispenser/results/old/file'}


@pytest.mark.asyncio
async def test_identical_snapshots_without_dates_are_deduplicated(monkeypatch):
    result,calls=await dispenser(monkeypatch,lambda page:[ready('one'),ready('two')])
    assert len(result)==1
    assert len([r for r in calls if r.url.path.endswith('/file')])==2


@pytest.mark.asyncio
async def test_result_pagination_does_not_miss_the_requested_task(monkeypatch):
    unrelated=[{**ready(str(i)),'taskId':'other'} for i in range(100)]
    result,calls=await dispenser(monkeypatch,lambda page:unrelated if page==0 else [ready('our-result')])
    assert len(result)==1
    assert [r.url.params['page'] for r in calls if r.url.path.endswith('/results')]==['0','1']


def test_extra_empty_errors_file_is_ignored_only_alongside_inventory():
    target=io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive_csv())) as original:
        main=original.read('inventory.csv')
    with zipfile.ZipFile(target,'w') as archive:
        archive.writestr('inventory.csv',main)
        archive.writestr('errors.csv','errors\n[]')
    assert len(read_inventory_archive(target.getvalue()))==1
    target=io.BytesIO()
    with zipfile.ZipFile(target,'w') as archive:archive.writestr('errors.csv','errors\n[]')
    with pytest.raises(ExportError,match='нет таблицы остатков'):
        read_inventory_archive(target.getvalue())


def test_admin_can_export_scans_after_inventory_failure(tmp_path,store,svc,monkeypatch):
    import main
    from fastapi.testclient import TestClient
    import time
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    d=document(store);invoice(store,d);scan(store,d,quantity=10)
    e=exchange(tmp_path,store,svc)
    monkeypatch.setattr(main,'accounting_exporter',e)
    monkeypatch.setattr(main.settings,'admin_key','exchange-key')
    async def unavailable(*args,**kwargs):raise ExportError('Ошибка ЧЗ')
    monkeypatch.setattr(module,'collect',unavailable)
    with TestClient(main.app) as client:
        client.post('/api/admin/session',json={'key':'exchange-key'})
        headers={'X-Admin-Request':'1'}
        assert client.post('/api/admin/accounting-export?kind=inventory',headers=headers).status_code==202
        assert client.post('/api/admin/accounting-export?kind=scans',headers=headers).status_code==202
        assert client.post('/api/admin/accounting-export?kind=anything',headers=headers).status_code==422
        assert client.post('/api/admin/accounting-export?kind=scans&full=true',headers=headers).status_code==422
        for _ in range(100):
            status=client.get('/api/admin/accounting-export').json()
            if status['runs'] and status['streams']['inventory']['error']:break
            time.sleep(.01)
        else:raise AssertionError(status)
        assert status['streams']['inventory']['error']=='Ошибка ЧЗ'
        assert len(status['runs'])==1 and status['runs'][0]['kind']=='scans'
        run_id=status['runs'][0]['id']
        assert client.get('/api/admin/accounting-export/'+run_id+'/scans.xml').status_code==200
        assert client.get('/api/admin/accounting-export/'+run_id+'/inventory.xml').status_code==404


@pytest.mark.asyncio
async def test_failed_latest_check_keeps_last_known_api_quantity(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    d=document(store);invoice(store,d);entry=scan(store,d,quantity=42)
    with store.connection(True) as c:
        c.execute('INSERT INTO warehouse_checks VALUES(?,?,?,?,?)',('failed-check',d['id'],0,
            '2026-12-03T10:00:01+00:00',json.dumps({'codes':[{'scan_id':entry['id'],'quantity':None,'errors':['API unavailable']}]})))
    e=exchange(tmp_path,store,svc)
    assert await e.streams['scans'].run()
    run=e.status()['runs'][0]
    root=ET.parse(e.file(run['id'],'scans.xml')).getroot()
    assert root.find('Item/QuantityInPack').text=='42'


@pytest.mark.asyncio
async def test_distinct_codes_from_multiple_result_files_are_all_preserved(monkeypatch):
    def content(request):
        name=request.url.path.split('/')[-2]
        return archive_csv([{'requestedCis':ki(name),'gtin':ki()[2:16],'status':'INTRODUCED','ownerName':'Test'}])
    result,_=await dispenser(monkeypatch,lambda page:[ready('part-a'),ready('part-b')],content)
    assert {row['requestedCis'] for row in result}=={ki('part-a'),ki('part-b')}


@pytest.mark.asyncio
async def test_scan_stream_contains_only_shipments_with_original_invoice_id(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    shipment=document(store);invoice(store,shipment,'8356430');scan(store,shipment,ki('outgoing'),quantity=25)
    receipt=document(store,'receipt');invoice(store,receipt,'9999999');scan(store,receipt,ki('incoming'),quantity=50)
    manual_shipment=document(store);scan(store,manual_shipment,ki('no-invoice'),quantity=10)
    e=exchange(tmp_path,store,svc)
    assert await e.streams['scans'].run()
    run=e.status()['runs'][0]
    root=ET.parse(e.file(run['id'],'scans.xml')).getroot()
    assert root.attrib['Count']=='1'
    assert [(item.findtext('InvoiceId'),item.findtext('Code'),item.findtext('QuantityInPack')) for item in root]==[
        ('8356430',ki('outgoing'),'25')]
    assert any('InvoiceId' in warning and ki('no-invoice') in warning for warning in run['warnings'])
    assert all(ki('incoming') not in warning for warning in run['warnings'])


@pytest.mark.asyncio
async def test_receipt_only_stream_is_empty_and_does_not_parse_receipt_codes(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    receipt=document(store,'receipt');entry=scan(store,receipt,ki('receipt'),quantity=50)
    # Even a legacy receipt label with a different serial length cannot break
    # the shipment-only export. It still belongs in the inventory code path.
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_scans SET raw_code=?,full_code=? WHERE id=?',('receipt-legacy','receipt-legacy',entry['id']))
    e=exchange(tmp_path,store,svc)
    assert await e.streams['scans'].run()
    run=e.status()['runs'][0]
    root=ET.parse(e.file(run['id'],'scans.xml')).getroot()
    assert root.attrib['Count']=='0' and not list(root)
    assert run['warnings']==[]


@pytest.mark.parametrize('footer',[
    'errors\n5: Коды маркировки по критериям отбора не найдены\n',
    'errors\n"5: Коды маркировки по критериям отбора не найдены."\n',
    '5: Коды маркировки по критериям отбора не найдены\n',
])
def test_no_codes_notice_is_successful_empty_selection(footer):
    stream=io.BytesIO()
    with zipfile.ZipFile(io.BytesIO(archive_csv([]))) as source:
        text=source.read('inventory.csv').decode()
    with zipfile.ZipFile(stream,'w') as archive:archive.writestr('inventory.csv',text+footer)
    assert read_inventory_archive(stream.getvalue())==[]
    assert len(read_inventory_archive(with_footer(footer)))==1


@pytest.mark.parametrize('footer',[
    'errors\n6: Коды маркировки по критериям отбора не найдены\n',
    'errors\n5: Ошибка доступа к данным\n',
    'errors\n5: Коды маркировки по критериям отбора не найдены,04640638345218\n',
])
def test_only_exact_empty_selection_notice_is_ignored(footer):
    with pytest.raises(ExportError,match='ЧЗ вернул ошибки'):
        read_inventory_archive(with_footer(footer))


@pytest.mark.parametrize('role,prefix',[('inventory.xml','TRS'),('scans.xml','BCIB')])
def test_xml_filename_uses_moscow_minute_and_xml_extension(role,prefix):
    assert module.xml_filename(role,'2026-12-03T10:24:59+00:00')==prefix+'_202612031324.xml'
    assert module.xml_filename(role,'2026-12-03T22:05:00Z')==prefix+'_202612040105.xml'


@pytest.mark.asyncio
async def test_named_files_are_stored_and_downloaded_without_run_prefix(tmp_path,store,svc,monkeypatch):
    import main
    from fastapi.testclient import TestClient
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    async def success(*args,**kwargs):return rows(),[],[]
    monkeypatch.setattr(module,'collect',success)
    e=exchange(tmp_path,store,svc)
    assert await e.streams['inventory'].run()
    assert await e.streams['scans'].run()
    monkeypatch.setattr(main,'accounting_exporter',e)
    monkeypatch.setattr(main.settings,'admin_key','filename-key')
    with TestClient(main.app) as client:
        client.post('/api/admin/session',json={'key':'filename-key'})
        for run in e.status()['runs']:
            role=run['files'][0]
            expected=module.xml_filename(role,run['created_at'])
            assert run['filenames'][role]==expected
            assert e.file(run['id'],role).name==expected
            assert e.file(run['id'],expected).name==expected
            response=client.get('/api/admin/accounting-export/'+run['id']+'/'+role)
            assert response.status_code==200
            assert response.headers['content-disposition']=='attachment; filename="'+expected+'"'
            assert ET.fromstring(response.content).attrib['RunId']==run['id']


@pytest.mark.asyncio
async def test_legacy_named_files_remain_downloadable_after_upgrade(tmp_path,store,svc,monkeypatch):
    async def success(*args,**kwargs):return rows(),[],[]
    monkeypatch.setattr(module,'collect',success)
    e=exchange(tmp_path,store,svc)
    assert await e.streams['inventory'].run()
    run=e.status()['runs'][0]
    path=e.file(run['id'],'inventory.xml')
    path.rename(path.parent/'inventory.xml')
    restarted=exchange(tmp_path,store,svc)
    assert restarted.file(run['id'],'inventory.xml').name=='inventory.xml'
    assert await restarted.streams['inventory'].run()
    assert not restarted.streams['inventory'].status()['runs'][0]['full']


@pytest.mark.asyncio
async def test_manual_full_republishes_all_codes_and_updates_delta_baseline(tmp_path,store,svc,monkeypatch):
    current = rows() + rows(25, ki('second'))
    calls = []
    async def success(*args,**kwargs):
        calls.append(True)
        return current, [], []
    monkeypatch.setattr(module,'collect',success)
    e=exchange(tmp_path,store,svc)
    inventory=e.streams['inventory']
    assert await inventory.run()
    assert await inventory.run()
    current = rows(110) + rows(25, ki('second'))
    before = {r['id'] for r in inventory.status()['runs']}
    assert e.trigger('inventory',force_full=True)
    assert not e.trigger('inventory')
    assert not await inventory.tick()
    assert await inventory.manual_task
    full = next(r for r in inventory.status()['runs'] if r['id'] not in before)
    root=ET.parse(e.file(full['id'],'inventory.xml')).getroot()
    assert full['full'] and full['inventory_count']==2
    assert root.attrib['Mode']=='full' and root.attrib['Count']=='2'
    assert {item.findtext('Code'):int(item.findtext('QuantityInPack')) for item in root} == {ki():110,ki('second'):25}
    before = {r['id'] for r in inventory.status()['runs']}
    restarted=exchange(tmp_path,store,svc)
    assert await restarted.streams['inventory'].run()
    delta = next(r for r in restarted.status()['runs'] if r['id'] not in before)
    assert not delta['full'] and delta['inventory_count']==0
    assert len(calls)==4


@pytest.mark.asyncio
async def test_failed_forced_full_preserves_checkpoint_and_published_files(tmp_path,store,svc,monkeypatch):
    async def success(*args,**kwargs):return rows(),[],[]
    async def unavailable(*args,**kwargs):raise ExportError('ЧЗ недоступен')
    monkeypatch.setattr(module,'collect',success)
    e=exchange(tmp_path,store,svc)
    inventory=e.streams['inventory']
    assert await inventory.run()
    first=inventory.status()['runs'][0]
    path=e.file(first['id'],'inventory.xml')
    original=path.read_bytes()
    monkeypatch.setattr(module,'collect',unavailable)
    assert not await inventory.run(force_full=True)
    assert inventory.status()['error']=='ЧЗ недоступен'
    assert len(inventory.status()['runs'])==1 and path.read_bytes()==original
    monkeypatch.setattr(module,'collect',success)
    assert await inventory.run()
    delta=next(r for r in inventory.status()['runs'] if r['id']!=first['id'])
    assert not delta['full'] and delta['inventory_count']==0


@pytest.mark.asyncio
async def test_bcib_excludes_removed_scans_and_deleted_shipments(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    wrong=document(store);invoice(store,wrong,'111')
    right=document(store);invoice(store,right,'222')
    deleted=document(store);invoice(store,deleted,'333')
    scan_entry=scan(store,wrong,ki('moved'),quantity=100)
    store.delete_scan(wrong['id'],scan_entry['id'])
    scan(store,right,ki('moved'),quantity=25)
    scan(store,deleted,ki('deleted-document'),quantity=50)
    current=store.get(deleted['id'])
    store.delete(deleted['id'],current['version'],current['revision'])
    with store.connection(True) as c:
        c.execute("UPDATE warehouse_documents SET status='completed',shipped_at=?,worker_hidden_at=? WHERE id=?",
                  (NOW.isoformat(),NOW.isoformat(),right['id']))
    e=exchange(tmp_path,store,svc)
    assert await e.streams['scans'].run()
    run=e.status()['runs'][0]
    root=ET.parse(e.file(run['id'],'scans.xml')).getroot()
    assert root.attrib['Count']=='1'
    assert [(x.findtext('InvoiceId'),x.findtext('Code'),x.findtext('QuantityInPack')) for x in root]==[
        ('222',ki('moved'),'25')]


@pytest.mark.asyncio
async def test_bcib_split_source_is_excluded_until_actually_rescanned(tmp_path,store,svc,monkeypatch):
    monkeypatch.setattr(module,'utc_now',lambda:NOW)
    d=document(store);invoice(store,d,'444')
    source=scan(store,d,ki('split-source'),quantity=100)
    store.create_split(d['id'],source['id'],'split-req',[40],
                       {'id':'split-batch','state':'ordering','expected_codes':[]})
    e=exchange(tmp_path,store,svc)
    assert await e.streams['scans'].run()
    run=e.status()['runs'][0]
    root=ET.parse(e.file(run['id'],'scans.xml')).getroot()
    assert root.attrib['Count']=='0'
    split=store.get(d['id'])['splits'][0]
    store.update_split(d['id'],split['id'],{'state':'done','expected_codes':[]})
    scan(store,d,ki('split-source'),quantity=60)
    scan(store,d,ki('split-child'),quantity=40)
    actual,warnings=await module.collect_scans(store,NOW)
    assert {x['Code']:x['QuantityInPack'] for x in actual}=={
        ki('split-source'):60,ki('split-child'):40}
    assert all(x['InvoiceId']=='444' for x in actual) and not warnings


async def test_concurrent_async_triggers_launch_only_one_export(tmp_path, store, svc, monkeypatch):
    exporter = exchange(tmp_path, store, svc).streams['inventory']
    release, started = asyncio.Event(), asyncio.Event()
    calls = []
    async def delayed_run(**kwargs):
        calls.append(kwargs)
        started.set()
        await release.wait()
        return True
    monkeypatch.setattr(exporter, 'run', delayed_run)
    try:
        results = await asyncio.gather(*(exporter.atrigger() for _ in range(8)))
        await asyncio.wait_for(started.wait(), 2)
        assert results.count(True) == 1 and len(calls) == 1
    finally:
        release.set()
        await exporter.close()


@pytest.mark.asyncio
async def test_wall_clock_schedule_daily_full_retry_and_restart(tmp_path, store, svc, monkeypatch):
    from datetime import timedelta
    clock = [NOW.replace(hour=1, minute=39)]
    monkeypatch.setattr(module.time, 'time', lambda: clock[0].timestamp())
    monkeypatch.setattr(module, 'utc_now', lambda: clock[0])
    calls = []
    fail = [False]
    async def collect(*args, **kwargs):
        calls.append(kwargs['strict_external_receipts'])
        if fail[0]:
            raise ExportError('temporary')
        return rows(), [], []
    monkeypatch.setattr(module, 'collect', collect)
    e = exchange(tmp_path, store, svc)
    inv, bcib = e.streams['inventory'], e.streams['scans']
    assert inv.interval == 1200 and bcib.interval == 600
    assert await inv.tick() and not await bcib.tick()
    assert calls == [True]
    clock[0] += timedelta(minutes=1)
    assert not await inv.tick() and not await bcib.tick()
    assert calls == [True]
    clock[0] += timedelta(minutes=10)
    assert not await inv.tick() and not await bcib.tick()
    clock[0] += timedelta(minutes=9)
    assert await inv.run()  # manual delta immediately before 05:00 Moscow
    clock[0] += timedelta(minutes=1)
    fail[0] = True
    restarted = exchange(tmp_path, store, svc)
    inv = restarted.streams['inventory']
    assert not await inv.tick()
    assert calls[-1] is True and inv.status()['error'] == 'temporary'
    assert not await inv.tick()
    clock[0] += timedelta(minutes=20)
    fail[0] = False
    assert await inv.tick()
    assert calls[-1] is True
    assert inv.status()['runs'][0]['full']
    restarted = exchange(tmp_path, store, svc)
    assert not await restarted.streams['inventory'].tick()
    clock[0] += timedelta(minutes=20)
    assert not await restarted.streams['inventory'].tick()
    clock[0] = clock[0].replace(hour=5, minute=0)  # 08:00 Moscow
    assert await restarted.streams['inventory'].tick()
    assert await restarted.streams['scans'].tick()
    assert calls[-1] is False
    assert not restarted.streams['inventory'].status()['runs'][0]['full']
    assert restarted.streams['inventory'].status()['next_full_run_at'] == (
        clock[0].replace(hour=2, minute=0) + timedelta(days=1)).isoformat()


@pytest.mark.asyncio
async def test_declaration_only_change_is_published_and_survives_restart(tmp_path, store, svc, monkeypatch):
    current = rows()
    async def collect(*args, **kwargs):
        return current, [], []
    monkeypatch.setattr(module, 'collect', collect)
    e = exchange(tmp_path, store, svc)
    inv = e.streams['inventory']
    assert await inv.run()
    current[0]['DeclarationNumber'] = 'NEW-GTD'
    before = {r['id'] for r in inv.status()['runs']}
    assert await inv.run()
    run = next(r for r in inv.status()['runs'] if r['id'] not in before)
    assert not run['full'] and run['inventory_count'] == 1
    assert ET.parse(e.file(run['id'], 'inventory.xml')).findtext('Item/DeclarationNumber') == 'NEW-GTD'
    restarted = exchange(tmp_path, store, svc)
    before = {r['id'] for r in restarted.status()['runs']}
    assert await restarted.streams['inventory'].run()
    run = next(r for r in restarted.status()['runs'] if r['id'] not in before)
    assert run['inventory_count'] == 0


@pytest.mark.asyncio
async def test_full_audit_external_receipt_before_and_after_edo(store, svc):
    from test_accounting_export import Api, Owned
    d = document(store, 'receipt')
    accepted, removed = ki('accepted'), ki('removed')
    scan(store, d, accepted, days=8, quantity=99)
    entry = scan(store, d, removed, days=8, quantity=99)
    store.delete_scan(d['id'], entry['id'])
    api = Api()
    svc.client = api
    supplier = '7770000000'
    for code in (accepted, removed):
        api.infos[code] = {'status': 'INTRODUCED', 'ownerInn': supplier, 'quantityInPack': 12}
    api.short[accepted] = {'declarationRegNumber': 'FRESH-GTD'}
    inventory, scans, _ = await module.collect(store, svc, [ORG], [28],
        inventory_client=Owned(), now=NOW, strict_external_receipts=True)
    assert scans == []
    assert len(inventory) == 1
    assert inventory[0]['Code'] == accepted
    assert inventory[0]['QuantityInPack'] == 12
    assert inventory[0]['DeclarationNumber'] == 'FRESH-GTD'
    # A missing fresh quantity cannot silently overwrite the full accounting inventory.
    del api.infos[accepted]['quantityInPack']
    with pytest.raises(ExportError, match='актуальное количество'):
        await module.collect(store, svc, [ORG], [28],
            inventory_client=Owned(), now=NOW, strict_external_receipts=True)
    # EDI transfer: one code, not two copies from scan history and owned inventory.
    api.infos[accepted].update(ownerInn=ORG, quantityInPack=10)
    inventory, _, _ = await module.collect(store, svc, [ORG], [28],
        inventory_client=Owned([{'requestedCis': accepted}]), now=NOW, strict_external_receipts=True)
    assert len(inventory) == 1 and inventory[0]['QuantityInPack'] == 10
    assert inventory[0]['DeclarationNumber'] == 'FRESH-GTD'


@pytest.mark.asyncio
async def test_workday_exports_weekend_full_retry_manual_and_restart(tmp_path, store, svc, monkeypatch):
    from datetime import datetime, timedelta, timezone
    tz = timezone(timedelta(hours=3))
    def moscow(day, hour, minute=0, second=0):
        return datetime(2026, 12, day, hour, minute, second, tzinfo=tz).astimezone(timezone.utc)
    clock = [moscow(11, 17, 40)]  # Friday
    monkeypatch.setattr(module.time, 'time', lambda: clock[0].timestamp())
    monkeypatch.setattr(module, 'utc_now', lambda: clock[0])
    calls = []
    fail = [False]
    async def collect(*args, **kwargs):
        calls.append(kwargs['strict_external_receipts'])
        if fail[0]:
            raise ExportError('temporary')
        return rows(), [], []
    monkeypatch.setattr(module, 'collect', collect)
    e = exchange(tmp_path, store, svc)
    inv, scans = e.streams['inventory'], e.streams['scans']
    assert await inv.tick() and await scans.tick()
    assert calls == [True]
    clock[0] = moscow(11, 17, 50)
    assert not await inv.tick() and await scans.tick()
    clock[0] = moscow(11, 18, 0, 10)
    assert await inv.tick() and await scans.tick()
    assert calls == [True, False]
    clock[0] = moscow(11, 18, 1)
    assert not await inv.tick() and not await scans.tick()
    assert scans.status()['next_run_at'] == moscow(14, 8).isoformat()
    assert inv.status()['next_run_at'] == moscow(12, 5).isoformat()
    clock[0] = moscow(12, 4, 59)
    e = exchange(tmp_path, store, svc)
    inv, scans = e.streams['inventory'], e.streams['scans']
    assert not await inv.tick() and not await scans.tick()
    clock[0] = moscow(12, 5)
    fail[0] = True
    assert not await inv.tick()
    assert calls[-1] is True and inv.status()['error'] == 'temporary'
    assert not await inv.tick()
    assert inv.status()['next_run_at'] == moscow(12, 5, 20).isoformat()
    clock[0] = moscow(12, 5, 20)
    fail[0] = False
    assert await inv.tick() and not await scans.tick()
    assert calls[-1] is True
    clock[0] = moscow(12, 12)
    assert not await inv.tick() and not await scans.tick()
    assert await inv.run() and await scans.run()  # manual overrides
    assert calls[-1] is False
    clock[0] = moscow(13, 5)
    assert await inv.tick() and not await scans.tick()
    assert calls[-1] is True
    clock[0] = moscow(14, 5)
    assert await inv.tick() and not await scans.tick()
    assert calls[-1] is True
    clock[0] = moscow(14, 7, 59)
    assert not await inv.tick() and not await scans.tick()
    assert inv.status()['next_run_at'] == moscow(14, 8).isoformat()
    clock[0] = moscow(14, 8)
    assert await inv.tick() and await scans.tick()
    assert calls[-1] is False
    assert inv.status()['next_run_at'] == moscow(14, 8, 20).isoformat()
    assert scans.status()['next_run_at'] == moscow(14, 8, 10).isoformat()


@pytest.mark.parametrize('day,hour,minute,expected_day,expected_hour,expected_minute', [
    (11, 7, 59, 11, 8, 0),
    (11, 8, 0, 11, 8, 0),
    (11, 18, 0, 11, 18, 0),
    (11, 18, 1, 14, 8, 0),
    (12, 8, 0, 14, 8, 0),
    (13, 17, 0, 14, 8, 0),
    (14, 7, 59, 14, 8, 0),
])
def test_workday_window_with_overdue_attempt(day, hour, minute, expected_day, expected_hour, expected_minute):
    from datetime import datetime, timedelta, timezone
    tz = timezone(timedelta(hours=3))
    now = datetime(2026, 12, day, hour, minute, tzinfo=tz)
    expected = datetime(2026, 12, expected_day, expected_hour, expected_minute, tzinfo=tz)
    assert module.next_workday_export((now - timedelta(days=3)).timestamp(), now.timestamp()) == expected.timestamp()
