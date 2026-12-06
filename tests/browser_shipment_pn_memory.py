"""One foreign-GTIN confirmation per shipment, across reloads and TSD clients."""
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
GTIN='04640638345218';FOREIGN='04630750320507'

def code(serial):return '01'+FOREIGN+'21'+serial+'\x1d91EE12\x1d92ABCDcrypto+/='

with tempfile.TemporaryDirectory(prefix='shipment-pn-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','WAREHOUSE_DB':str(folder/'warehouse.sqlite3'),
         'TOKENS_FILE':str(folder/'tokens.json'),'PN_MEMORY_DIR':directory}
    boot="""import os,sys,json
from pathlib import Path
sys.path.insert(0,'tests')
from config import settings
from tokens import FileTokenStore
FileTokenStore(settings.tokens_file).set('0000000001','mock-token')
import main
config=main.warehouse.application_settings()
main.warehouse.update_settings(config['revision'],{**config['values'],'worker_confirm_shipment_pn':True})
from test_warehouse import document
ids=[]
for enabled in (False,True):
    doc=document(main.warehouse,quantity=400)
    main.warehouse.set_check_on_scan(doc['id'],enabled)
    ids.append(doc['id'])
Path(os.environ['PN_MEMORY_DIR'],'ids.json').write_text(json.dumps(ids))
import uvicorn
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
            browser=p.chromium.launch(headless=True,args=['--no-sandbox'])
            context=browser.new_context(viewport={'width':390,'height':844});errors=[]
            for index,key in enumerate(ids):
                page=context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
                url=base+'/warehouse?kind=shipment&doc='+key
                page.goto(url)
                expect(page.locator('#wh-scan')).to_be_enabled()
                page.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',code('INTRODUCEDQ100A'+str(index)))
                page.locator('#wh-scan').press('Enter')
                expect(page.locator('#pn-confirm-dialog')).to_be_visible()
                page.locator('#pn-confirm-line').select_option(GTIN)
                page.locator('#pn-confirm-accept').click()
                expect(page.locator('#doc-count')).to_contain_text('1 КМ')
                page.reload()
                expect(page.locator('#wh-scan')).to_be_enabled()
                page.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',code('INTRODUCEDQ100B'+str(index)))
                page.locator('#wh-scan').press('Enter')
                expect(page.locator('#doc-count')).to_contain_text('2 КМ')
                expect(page.locator('#pn-confirm-dialog')).not_to_be_visible()
                second=context.new_page();second.on('pageerror',lambda error:errors.append(str(error)))
                second.goto(url)
                expect(second.locator('#wh-scan')).to_be_enabled()
                second.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',code('INTRODUCEDQ100C'+str(index)))
                second.locator('#wh-scan').press('Enter')
                expect(second.locator('#doc-count')).to_contain_text('3 КМ')
                expect(second.locator('#pn-confirm-dialog')).not_to_be_visible()
                saved=context.request.get(base+'/api/warehouse/documents/'+key).json()
                assert len(saved['scans'])==3
                assert all(scan['document_gtin']==GTIN and scan['confirmed_pn']=='PN-1' for scan in saved['scans'])
                second.close();page.close()
            assert not errors,errors
            browser.close()
        print('Shipment PN memory browser regression passed')
    finally:server.terminate();server.wait(timeout=10)
