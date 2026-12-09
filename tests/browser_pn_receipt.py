"""PN-only domestic receipt import, first GTIN choice, auto binding and completion."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from urllib.parse import urlparse, parse_qs
from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from warehouse_excel import make_xlsx
GTIN='04640638345218'

def code(serial):return '01'+GTIN+'21'+serial+'\x1d91EE12\x1d92ABCDcrypto+/='

with tempfile.TemporaryDirectory(prefix='pn-receipt-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'pn-browser-admin','WAREHOUSE_DB':str(folder/'warehouse.sqlite3'),
         'TOKENS_FILE':str(folder/'tokens.json')}
    boot="""from config import settings
from tokens import FileTokenStore
FileTokenStore(settings.tokens_file).set('0000000001','mock-token')
import main,uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),args=['--no-sandbox'])
            context=browser.new_context(viewport={'width':390,'height':844})
            assert context.request.post(base+'/api/admin/session',data={'key':'pn-browser-admin'}).ok
            page=context.new_page();errors=[];page.on('pageerror',lambda error:(errors.append(str(error)),print('PN browser JavaScript error:',error,flush=True)))
            page.goto(base+'/admin?kind=receipt')
            page.locator('#new-document').click()
            page.locator('#receipt-mode').select_option('pn')
            page.locator('#import-org').select_option('0000000001')
            page.locator('#import-number').evaluate('(input)=>input.value="RF-BROWSER"')
            page.locator('#import-date').evaluate('(input)=>input.value="2026-12-02"')
            page.locator('#import-file').set_input_files({'name':'pn.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'buffer':make_xlsx({'Товары':[['PN','Кол-во'],['PN-LOCAL',100]]})})
            page.locator('#import-form button[type=submit]').click()
            expect(page.locator('#doc-title')).to_contain_text('RF-BROWSER')
            expect(page.locator('#notice')).to_have_text('Документ загружен')
            expect(page.locator('#lines')).to_contain_text('PN-LOCAL')
            page.reload()
            expect(page.locator('#lines')).to_contain_text('PN-LOCAL')
            expect(page.locator('#notice')).to_be_empty()
            key=parse_qs(urlparse(page.url).query)['doc'][0]
            page.locator('#start').click()
            # Both draft and active PN receipts display 'К приёмке'. Await the
            # actual transition before navigating away from the POST /start.
            expect(page.locator('#start')).not_to_be_visible()
            expect(page.locator('#doc-badge')).to_have_text('К приёмке')
            page.goto(base+'/warehouse?kind=receipt&doc='+key)
            expect(page.locator('#wh-scan')).to_be_enabled()
            try:
                expect(page.locator('#check-on-scan')).to_be_checked()
            except AssertionError:
                saved=context.request.get(base+'/api/admin/warehouse/documents/'+key).json()
                print('PN initial state:',{k:saved.get(k) for k in ('id','receipt_mode','status','check_on_scan','receipt_state')},'errors:',errors,flush=True)
                raise
            expect(page.locator('#check-on-scan')).to_be_disabled()
            expect(page.locator('#warehouse-stage')).to_have_text('К приёмке')
            page.locator('#receipt-requires-scanning').check()
            expect(page.locator('#warehouse-stage')).to_have_text('Требуется сканирование')
            page.reload()
            expect(page.locator('#receipt-requires-scanning')).to_be_checked()
            expect(page.locator('#warehouse-stage')).to_have_text('Требуется сканирование')
            page.locator('#receipt-requires-scanning').uncheck()
            expect(page.locator('#warehouse-stage')).to_have_text('К приёмке')
            page.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',code('INTRODUCEDQ40A'))
            page.locator('#wh-scan').press('Enter')
            expect(page.locator('#pn-confirm-dialog')).to_be_visible()
            expect(page.locator('#pn-confirm-line option')).to_have_count(2)
            page.locator('#pn-confirm-line').select_option(index=1)
            page.locator('#pn-confirm-accept').click()
            expect(page.locator('#doc-count')).to_contain_text('Считано: 1 КМ')
            expect(page.locator('#warehouse-stage')).to_have_text('В работе')
            page.locator('#receipt-requires-scanning').check()
            expect(page.locator('#warehouse-stage')).to_have_text('Требуется сканирование')
            page.locator('#receipt-requires-scanning').uncheck()
            expect(page.locator('#warehouse-stage')).to_have_text('В работе')
            page.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',code('INTRODUCEDQ60B'))
            page.locator('#wh-scan').press('Enter')
            expect(page.locator('#doc-count')).to_contain_text('Считано: 2 КМ')
            expect(page.locator('#pn-confirm-dialog')).not_to_be_visible()
            page.locator('#composition-details').evaluate('(element)=>element.open=true')
            expect(page.locator('#lines')).to_contain_text('PN-LOCAL')
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.locator('#check').click()
            expect(page.locator('#complete-dialog')).to_be_visible()
            page.locator('#complete-confirm').click()
            expect(page.locator('#document-list')).to_be_visible()
            saved=context.request.get(base+'/api/admin/warehouse/documents/'+key).json()
            assert saved['status']=='completed' and len(saved['scans'])==2 and len(saved['pn_bindings'])==1
            assert saved['receipt_state']=='receipt_completed' and not saved['receipt_requires_scanning']
            assert [r['actual'] for r in saved['result']['rows']]==[100]
            assert not errors,errors
            browser.close()
        print('PN receipt browser regression passed')
    finally:server.terminate();server.wait(timeout=10)
