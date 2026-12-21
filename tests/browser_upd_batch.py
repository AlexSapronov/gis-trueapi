"""Bulk XML upload, durable unmarked mapping, ZIP and post-download shipping."""
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import zipfile

from playwright.sync_api import sync_playwright,expect

ROOT=Path(__file__).resolve().parents[1]
sys.path[:0]=[str(ROOT),str(ROOT/'tests')]
from test_upd_batch import content
from upd_xml import parse_xml

with tempfile.TemporaryDirectory(prefix='upd-batch-browser-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'batch-browser',
         'WAREHOUSE_DB':str(folder/'state.db'),'TOKENS_FILE':str(folder/'tokens.json'),'BATCH_BROWSER_DIR':directory}
    boot="""import sys,json,os
from pathlib import Path
sys.path.insert(0,'tests')
import main,uvicorn
from test_upd_batch import completed,link,ORG,DT1,BUYER
from warehouse_excel import make_xlsx
main.warehouse.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Передача КМ']]}),'buyers.xlsx')
from models import Organization
from organizations import registry
registry._orgs[ORG]=Organization(inn=ORG,name='Продавец')
one=completed(main.warehouse,'WH-A');two=completed(main.warehouse,'WH-B')
link(main.warehouse,one,[('BUH1',3,DT1)]);link(main.warehouse,two,[('BUH2',3,DT1)])
Path(os.environ['BATCH_BROWSER_DIR'],'ids.json').write_text(json.dumps([one['id'],two['id']]))
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        ids=json.loads((folder/'ids.json').read_text())
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--no-sandbox'],executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context=browser.new_context(viewport={'width':1440,'height':1000})
            assert context.request.post(base+'/api/admin/session',data={'key':'batch-browser'}).ok
            page=context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            page.goto(base+'/admin?section=upd-batch')
            expect(page.locator('#upd-batch-panel')).to_be_visible()
            page.locator('#upd-batch-files').set_input_files([
                {'name':'first.xml','mimeType':'application/xml','buffer':content('BUH1',unmarked=True)},
                {'name':'second.xml','mimeType':'application/xml','buffer':content('BUH2',unmarked=True)}])
            page.locator('#upd-batch-upload button[type=submit]').click()
            expect(page.locator('[data-batch-file]')).to_have_count(2)
            expect(page.locator('#upd-batch-files')).to_have_value('')
            first=page.locator('[data-batch-file]').nth(0)
            mapping=first.locator('details[data-batch-details="mapping"]')
            mapping.locator('summary').click()
            assert mapping.locator('[data-batch-row="0"]').evaluate('(el) => el.closest("tr").hidden')
            assert not mapping.locator('[data-batch-row="1"]').evaluate('(el) => el.closest("tr").hidden')
            choice=mapping.locator('[data-batch-row="1"] option[value^="pn:"]').first
            assert choice.evaluate('(el) => el.hidden')
            mapping.locator('[data-batch-show-all]').click()
            expect(mapping.locator('[data-batch-row="0"]')).to_be_visible()
            assert not choice.evaluate('(el) => el.hidden')
            expect(mapping.locator('[data-batch-row="1"]')).to_be_visible()
            expect(mapping.locator('[data-batch-show-all]')).to_have_text('Скрыть сопоставленные')
            mapping.locator('[data-batch-show-all]').click()
            expect(mapping.locator('[data-batch-row="0"]')).to_be_hidden()
            expect(mapping.locator('[data-batch-row="1"]')).to_be_visible()
            assert choice.evaluate('(el) => el.hidden')
            first.locator('[data-batch-row="1"]').select_option('unmarked')
            assert first.locator('[data-batch-row="1"]').evaluate('(el) => el.closest("tr").hidden')
            expect(mapping.locator('[data-batch-show-all]')).to_have_text('Показать всё (2 сопоставлено)')
            second=page.locator('[data-batch-file]').nth(1)
            second.locator('details[data-batch-details="mapping"] summary').click()
            second.locator('[data-batch-row="1"]').select_option('unmarked')
            second.locator('details[data-batch-details="documents"] summary').click()
            second.locator('[data-batch-select]').click()
            expect(page.locator('[data-batch-file]').nth(0).locator('[data-batch-row="1"]')).to_have_value('unmarked')
            expect(first.locator('details[data-batch-details="mapping"]')).to_have_attribute('open','')
            expect(second.locator('details[data-batch-details="documents"]')).to_have_attribute('open','')
            expect(second.locator('details[data-batch-details="mapping"]')).to_have_attribute('open','')
            expect(second.locator('[data-batch-row="1"]')).to_have_value('unmarked')
            page.locator('#upd-batch-prepare').click()
            expect(page.locator('#upd-batch-status')).to_contain_text('Готово XML: 2 из 2',timeout=15000)
            assert context.request.get(base+'/api/admin/warehouse/documents/'+ids[0]).json()['shipped_at'] is None
            page.reload()
            expect(page.locator('#upd-batch-download')).to_be_enabled()
            with page.expect_download() as downloaded:page.locator('#upd-batch-download').click()
            archive=zipfile.ZipFile(io.BytesIO(Path(downloaded.value.path()).read_bytes()))
            names=[n for n in archive.namelist() if n.endswith('.xml')]
            assert len(names)==2
            for name in names:
                root=parse_xml(archive.read(name));assert len(root.findall('.//КИЗ'))==2
                bolt=next(r for r in root.findall('.//СведТов') if r.get('НаимТов')=='BOLT')
                assert not bolt.findall('.//КИЗ')
            expect(page.locator('#upd-batch-shipped-dialog')).to_be_visible()
            expect(page.locator('#upd-batch-shipped-list')).to_contain_text('WH-A')
            expect(page.locator('#upd-batch-shipped-list')).to_contain_text('WH-B')
            page.locator('#upd-batch-ship-later').click()
            assert all(not context.request.get(base+'/api/admin/warehouse/documents/'+i).json()['shipped_at'] for i in ids)
            page.reload()
            expect(page.locator('#upd-batch-shipped-dialog')).to_be_visible()
            page.locator('#upd-batch-ship').click()
            expect(page.locator('#upd-batch-status')).to_have_text('Отмечено отгруженными: 2')
            assert all(context.request.get(base+'/api/admin/warehouse/documents/'+i).json()['shipped_at'] for i in ids)
            page.set_viewport_size({'width':390,'height':844})
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert not errors,errors
            browser.close()
        print('Batch XML browser passed: multi-file/mapping/reload/ZIP/explicit shipping/mobile')
    finally:server.terminate();server.wait(timeout=10)
