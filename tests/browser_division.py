"""GIS browser regression: OMS auth through shared signer and durable isolation."""
import base64
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from uuid import uuid4

from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
THUMB='A'*40
with tempfile.TemporaryDirectory(prefix='gis-division-browser-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'division-browser-admin',
         'WAREHOUSE_DB':str(folder/'warehouse.sqlite3'),'TOKENS_FILE':str(folder/'tokens.json'),
         'GIS_SIGNER_TOKEN':'browser-signer','GIS_SIGNER_THUMBPRINT':THUMB,'DIVISION_TEST_DIR':directory}
    boot="""import os,sys
from pathlib import Path
sys.path.insert(0,'tests')
from config import settings
from tokens import FileTokenStore
FileTokenStore(settings.tokens_file).set('0000000001','mock-token')
import main
from test_warehouse import document
path=Path(os.environ['DIVISION_TEST_DIR'])/'document.txt'
path.write_text(document(main.warehouse)['id'])
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=PORT,log_level='warning')
""".replace('PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        doc_id=(folder/'document.txt').read_text()
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),args=['--no-sandbox'])
            context=browser.new_context()
            errors=[]
            admin=context.new_page();admin.on('pageerror',lambda error:errors.append(str(error)))
            assert context.request.post(base+'/api/admin/session',data={'key':'division-browser-admin'}).ok
            admin.goto(base+'/admin?section=token')
            expect(admin.locator('#token-panel')).to_be_visible()
            org=dict(inn='0000000001',name='Тест',template_id=36,oms_id=str(uuid4()),
                     oms_connection=str(uuid4()),true_api_url='https://markirovka.crpt.ru',oms_url='https://suzgrid.crpt.ru')
            admin.locator('#division-settings-form').evaluate('(form)=>form.closest("details").open=true')
            admin.locator('#division-organizations').evaluate('(input,value)=>input.value=value',json.dumps([org]))
            admin.locator('#division-settings-form').evaluate('(form)=>form.requestSubmit()')
            expect(admin.locator('#division-auth')).to_be_enabled()
            admin.locator('#division-auth').click()
            expect(admin.locator('#division-auth-state')).to_contain_text('Ожидаем')
            job=context.request.post(base+'/api/signer/next',headers={'Authorization':'Bearer browser-signer'}).json()
            assert job['kind']=='auth_oms' and job['id'].startswith('division:')
            signed={**{key:job[key] for key in ('id','lease','sha256')},'thumbprint':THUMB,
                    'signature':base64.b64encode(b'x'*80).decode()}
            assert context.request.post(base+'/api/signer/result',headers={'Authorization':'Bearer browser-signer'},data=signed).ok
            expect(admin.locator('#division-auth-state')).to_contain_text('Доступ СУЗ обновлён',timeout=10000)
            admin.locator('#division-reports-panel > summary').click()
            expect(admin.locator('#division-reports-list')).to_contain_text('Заказов и отчётов пока нет.')
            admin.locator('#division-reports-reload').click()
            assert context.request.get(base+'/api/admin/warehouse/division/reports').ok
            worker=context.new_page();worker.on('pageerror',lambda error:errors.append(str(error)))
            worker.goto(base+'/warehouse?kind=shipment&doc='+doc_id)
            expect(worker.locator('#check-on-scan')).not_to_be_checked()
            assert context.request.post(base+'/api/warehouse/documents/'+doc_id+'/scan-settings',data={'enabled':True}).status==403
            snapshot=context.request.get(base+'/api/warehouse/documents/'+doc_id).json()
            response=context.request.post(base+'/api/admin/warehouse/documents/'+doc_id+'/scan-settings',headers={'X-Admin-Request':'1'},data={'enabled':True,'version':snapshot['version'],'revision':snapshot['revision']})
            assert response.ok,response.text()
            expect(worker.locator('#check-on-scan')).to_be_disabled()
            expect(worker.locator('#check-on-scan')).to_be_checked(timeout=10000)
            worker.locator('#wh-scan').evaluate('(input)=>input.value="garbage"')
            worker.locator('#wh-scan').press('Enter')
            expect(worker.locator('#isolation-dialog')).to_be_visible()
            assert not context.request.get(base+'/api/warehouse/documents/'+doc_id).json()['scans']
            worker.reload()
            expect(worker.locator('#isolation-dialog')).to_be_visible()
            expect(worker.locator('#isolation-acknowledge')).to_be_disabled()
            worker.locator('#isolation-confirm').check()
            worker.locator('#isolation-acknowledge').click()
            expect(worker.locator('#isolation-dialog')).not_to_be_visible()
            raw='010464063834521821INTRODUCEDQ100\x1d91EE12\x1d92ABCDcrypto+/='
            worker.locator('#wh-scan').evaluate('(input,value)=>input.value=value',raw)
            worker.locator('#wh-scan').press('Enter')
            expect(worker.locator('#doc-count')).to_contain_text('Считано: 1 КМ')
            assert context.request.get(base+'/api/warehouse/documents/'+doc_id).json()['scans'][0]['validation']
            assert not errors,errors
            browser.close()
        print('GIS division browser regression passed')
    finally:
        server.terminate();server.wait(timeout=10)
