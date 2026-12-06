"""Administrator PN approval, physical unmarked counts and guarded dispatch."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright,expect

ROOT=Path(__file__).resolve().parents[1]
FOREIGN='04630750320507';GTIN='04640638345218'
raw='01'+FOREIGN+'21INTRODUCEDQ100A\x1d91EE12\x1d92ABCDcrypto+/='

with tempfile.TemporaryDirectory(prefix='warehouse-readiness-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'readiness-test',
         'WAREHOUSE_DB':str(folder/'state.db'),'TOKENS_FILE':str(folder/'tokens.json')}
    boot='''import sys,json
sys.path.insert(0,'tests')
import main
from test_warehouse import document,GTIN
from warehouse_excel import make_xlsx
main.svc.tokens.set('0000000001','mock')
config=main.warehouse.application_settings()
main.warehouse.update_settings(config['revision'],{**config['values'],'report_issues':False,'return_to_warehouse':False})
main.warehouse.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
doc=document(main.warehouse,rows=[['PART',GTIN,100],['BOLT','',2]])
extra=document(main.warehouse,quantity=50)
from pathlib import Path
Path(TEST_FILE).write_text(json.dumps({'main':doc['id'],'override':extra['id']}))
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('TEST_FILE',repr(str(folder/'id'))).replace('TEST_PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            try:urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        ids=json.loads((folder/'id').read_text());key=ids['main']
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--no-sandbox'])
            context=browser.new_context(viewport={'width':390,'height':844});errors=[]
            worker=context.new_page();worker.on('pageerror',lambda error:errors.append(str(error)))
            worker.goto(base+'/warehouse?kind=shipment&doc='+key)
            expect(worker.locator('#report-issue')).not_to_be_visible()
            assert worker.locator('#warehouse-operator').count()==0
            assert worker.locator('#login').count()==0
            worker.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',raw)
            worker.locator('#wh-scan').press('Enter')
            expect(worker.locator('#retry-pending')).to_be_visible()
            expect(worker.locator('#scan-feedback')).to_contain_text('утвердить ответственный')
            expect(worker.locator('#pn-confirm-dialog')).not_to_be_visible()
            assert context.request.post(base+'/api/admin/session',data={'key':'readiness-test'}).ok
            admin=context.new_page();admin.on('pageerror',lambda error:errors.append(str(error)))
            admin.goto(base+'/admin?kind=shipment&doc='+key)
            admin.locator('#shipment-pn-approval summary').click()
            admin.locator('#approval-gtin').fill(FOREIGN)
            admin.locator('#approval-target').select_option(GTIN)
            admin.locator('#pn-approval-form button').click()
            expect(admin.locator('#approved-pn-bindings')).to_contain_text(FOREIGN)
            worker.locator('#retry-pending').click()
            expect(worker.locator('#unmarked-confirmation')).to_be_visible(timeout=15000)
            expect(worker.locator('#hide-packed-document')).to_be_disabled()
            expect(worker.locator('#worker-quantity')).to_have_text('100 / 100 шт.')
            assert worker.evaluate('document.documentElement.scrollWidth <= innerWidth')
            if os.getenv('WAREHOUSE_SCREENSHOT_DIR'):
                preview=Path(os.environ['WAREHOUSE_SCREENSHOT_DIR']);preview.mkdir(parents=True,exist_ok=True)
                worker.screenshot(path=str(preview/'warehouse-unmarked.png'),full_page=True)
            worker.locator('[data-unmarked]').fill('1')
            worker.locator('#unmarked-form button').click()
            expect(worker.locator('#scan-feedback')).to_contain_text('должно совпасть с планом')
            expect(worker.locator('#hide-packed-document')).to_be_disabled()
            worker.locator('[data-unmarked]').fill('2')
            worker.locator('#unmarked-form button').click()
            expect(worker.locator('#hide-packed-document')).to_be_enabled()
            worker.locator('#hide-packed-document').click()
            expect(worker.locator('#document-list')).to_be_visible()
            expect(admin.locator('#mark-shipped')).to_be_enabled(timeout=10000)
            admin.on('dialog',lambda dialog:dialog.accept())
            admin.locator('#mark-shipped').click()
            expect(admin.locator('#document-list')).to_be_visible()
            saved=context.request.get(base+'/api/admin/warehouse/documents/'+key).json()
            assert saved['shipped_at'] and saved['unmarked_confirmed_version']==saved['version']
            assert saved['scans'][0]['confirmed_pn']=='PART'
            admin.goto(base+'/admin?kind=shipment&doc='+ids['override'])
            expect(admin.locator('#mark-shipped')).to_be_disabled()
            admin.locator('#shipment-override summary').click()
            admin.locator('#shipment-override-reason').fill('Груз фактически выдан по бумажной накладной')
            admin.locator('#shipment-override-form button').click()
            expect(admin.locator('#document-list')).to_be_visible()
            factual=context.request.get(base+'/api/admin/warehouse/documents/'+ids['override']).json()
            assert factual['shipped_at'] and factual['result'] is None and factual['status']=='active'
            assert not errors,errors
            browser.close()
    finally:
        server.terminate();server.wait(timeout=10)
print('Warehouse readiness browser regression passed')
