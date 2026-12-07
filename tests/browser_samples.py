"""Sample imports, explicit batch submission, queue cancellation and task navigation."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='sample-browser-') as directory:
    folder = Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0));port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'GIS_MODE':'mock', 'ADMIN_KEY':'sample-browser-key',
           'WAREHOUSE_DB':str(folder/'warehouse.db'), 'TOKENS_FILE':str(folder/'tokens.json')}
    boot = """import sys,asyncio
sys.path.insert(0,'tests')
import main,uvicorn
from test_warehouse import ORG
from test_shipment_bulk import row,excel
from shipment_bulk import import_bulk
from test_xml_ready_report import finish
main.svc.tokens.set(ORG,'mock-token')
first=import_bulk(main.warehouse,excel(row(recipient=None)),samples=True)['results'][0]['document_id']
asyncio.run(finish(main.warehouse,main.svc,first))
main.paper_withdrawals.enabled_getter=lambda:True
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT',str(port))
    server = subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        sys.path.insert(0,str(ROOT/'tests'));sys.path.insert(0,str(ROOT))
        from test_shipment_bulk import row,excel
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--no-sandbox'],executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context=browser.new_context(viewport={'width':1440,'height':1000})
            assert context.request.post(base+'/api/admin/session',data={'key':'sample-browser-key'}).ok
            page=context.new_page();errors=[];page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(base+'/admin?section=samples')
            expect(page.locator('#samples-panel')).to_be_visible()
            expect(page.locator('#samples-rows tr')).to_have_count(1)
            checkbox=page.locator('#samples-rows input[type=checkbox]').first
            expect(checkbox).to_be_enabled();checkbox.check()
            page.on('dialog',lambda dialog:dialog.accept())
            page.locator('#samples-submit').click()
            expect(page.locator('#samples-rows')).to_contain_text('Ожидает подписи')
            expect(page.locator('#samples-rows input')).to_be_disabled()
            page.get_by_role('button',name='Отменить до отправки').click()
            expect(page.locator('#samples-rows')).to_contain_text('Отменён')
            expect(page.locator('#samples-rows input')).to_be_enabled()
            page.locator('#samples-file').set_input_files({'name':'samples.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':excel(row(invoice=2,recipient=None))})
            page.locator('#samples-import-form button').click()
            expect(page.locator('#samples-rows tr')).to_have_count(2)
            expect(page.locator('#samples-import-result')).to_contain_text('Задание создано')
            expect(page.locator('#samples-rows tr').filter(has_text='INV-2').locator('input')).to_be_disabled()
            page.get_by_role('link',name='INV-1',exact=True).click()
            expect(page.locator('#document')).to_be_visible()
            expect(page.locator('#paper-withdrawal')).to_be_hidden()
            expect(page.locator('#upd-panel')).to_be_hidden()
            page.goto(base+'/admin?section=samples')
            page.set_viewport_size({'width':390,'height':844})
            expect(page.locator('#samples-panel')).to_be_visible()
            expect(page.locator('#samples-rows tr')).to_have_count(2)
            assert not errors,errors
            browser.close()
    finally:server.terminate();server.wait(timeout=10)
print('sample browser scenarios passed')
