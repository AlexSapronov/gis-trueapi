"""Exercise the worker page through the Android bridge with a real mock server."""
import json
import os
from pathlib import Path
from uuid import uuid4
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='warehouse-terminal-') as directory:
    folder = Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'GIS_MODE': 'mock', 'ADMIN_KEY': 'discovery-test',
           'WAREHOUSE_DB': str(folder/'state.db'), 'TOKENS_FILE': str(folder/'tokens.json')}
    boot = '''import sys,json
sys.path.insert(0,'tests')
import main
from test_warehouse import document,ORG
main.svc.tokens.set(ORG,'mock')
config=main.warehouse.application_settings()
main.warehouse.update_settings(config['revision'],{**config['values'],'report_issues':False,'return_to_warehouse':False})
target=document(main.warehouse,quantity=200)
from pathlib import Path
Path(TEST_FILE).write_text(json.dumps({'target':target['id']}))
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('TEST_FILE', repr(str(folder/'fixture.json'))).replace('TEST_PORT', str(port))
    server = subprocess.Popen([sys.executable, '-c', boot], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(base+'/api/status', timeout=1)
                break
            except OSError:
                time.sleep(.1)
        else:
            raise AssertionError('GIS did not start')
        data = json.loads((folder/'fixture.json').read_text())
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=['--no-sandbox'])
            page = browser.new_page(viewport={'width': 320, 'height': 540})
            page.set_default_timeout(5000)
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.add_init_script('''window.packets=[];
                window.WarehouseHost={postMessage(text){packets.push(JSON.parse(text));}};
                window.nativeEvent=m=>WarehouseHost.onmessage({data:JSON.stringify({...m,v:1})});
                window.latest=type=>packets.filter(p=>p.type===type).at(-1)?.data;
                localStorage.setItem('gis_theme','dark');''')
            url = base+'/warehouse?kind=shipment&doc='+data['target']
            def emit(event, **fields):
                page.evaluate('m=>nativeEvent(m)',dict(type=event, **fields))
            def screenshot(name):
                if os.getenv('WAREHOUSE_SCREENSHOT_DIR'):
                    folder=Path(os.environ['WAREHOUSE_SCREENSHOT_DIR'])
                    folder.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(folder/(name+'.png')))
            def open_task():
                page.goto(url)
                page.wait_for_function("!!latest('lookup-ready')")
                emit('hello',device='pilot',liveCheck=True)
                page.wait_for_function("latest('context')?.allowed")
                expect(page.locator('#document')).to_be_visible()
            open_task()
            assert page.evaluate("latest('presentation').dark")
            assert page.evaluate("latest('context').document.mobile_live_check")
            assert page.evaluate("document.documentElement.scrollWidth<=innerWidth")
            page.wait_for_function("document.querySelector('#scanner-state').textContent==='Сканируйте КМ'")
            screenshot('ready')
            page.locator('#worker-device-settings summary').click()
            box=page.locator('#check-on-scan')
            expect(box).to_be_checked()
            box.uncheck()
            page.wait_for_function("latest('context').document.mobile_live_check===false")
            open_task()
            expect(box).not_to_be_checked()
            page.locator('#worker-device-settings summary').click()
            box.check()
            page.wait_for_function("latest('context').document.mobile_live_check")
            screenshot('settings')
            page.evaluate('window.scrollTo(0,0)')
            doc=data['target']
            result=page.locator('.scan-screen:visible')
            emit('reading',document=doc,id='1')
            expect(result).to_contain_text('Проверяем')
            assert page.evaluate("latest('presentation').full")
            emit('result',document='another',id='1',state='verified')
            expect(result).to_contain_text('Проверяем')
            emit('result',document=doc,id='1',state='verified',body={'validated':True,'scan':{'gtin':'04640638345218'},'mobile':{'quantity':60}})
            expect(result).to_contain_text('Проверено')
            expect(result).to_contain_text('PN-1')
            expect(result).to_contain_text('60 шт.')
            assert result.bounding_box()==dict(x=0,y=0,width=320,height=540)
            screenshot('verified')
            emit('reading',document=doc,id='2')
            emit('result',document=doc,id='2',state='saved',body={'scan':{}})
            expect(result).to_contain_text('ждёт проверки')
            emit('result',document=doc,id='3',state='duplicate',body={'scan':{'confirmed_pn':'AB-21'},'mobile':{'quantity':60}})
            expect(result).to_contain_text('Повтор')
            page.wait_for_function("!latest('context').allowed")
            screenshot('repeat')
            result.locator('button').click()
            page.wait_for_function("latest('context').allowed")
            assert not page.evaluate("latest('presentation').full")
            emit('queue',document=doc,rows=[dict(id='4',state='pending',error='timeout',attempts=1)])
            expect(result).to_contain_text('Нет подтверждения')
            expect(page.locator('#check')).to_be_disabled()
            result.locator('button').click()
            emit('queue',document=doc,rows=[])
            page.wait_for_function("latest('context').allowed")
            snapshot=page.request.get(base+'/api/warehouse/documents/'+doc).json()
            caps=page.request.get(base+'/api/warehouse/mobile/capabilities').json()
            response=page.request.post(base+'/api/warehouse/mobile/scans',headers={'X-Warehouse-Device':'pilot'},
                data=dict(protocol=1,instance_id=caps['instance_id'],request_id=str(uuid4()),document_id=doc,
                          operation='shipment',version=snapshot['version'],revision=snapshot['revision'],live_check=True,code='bad'))
            assert response.json().get('rejected'),response.text()
            emit('result',document=doc,id='5',state='rejected',body=response.json())
            expect(page.locator('#isolation-dialog')).to_be_visible()
            expect(page.locator('#isolation-message')).not_to_contain_text('serial')
            expect(result).to_have_count(0)
            screenshot('isolation')
            expect(page.locator('#isolation-acknowledge')).to_be_disabled()
            page.locator('#isolation-confirm').check()
            page.locator('#isolation-acknowledge').click()
            expect(page.locator('#isolation-dialog')).to_be_hidden()
            page.wait_for_function("latest('context').allowed")
            page.locator('#theme-btn').click()
            page.wait_for_function("!latest('presentation').dark")
            screenshot('light')
            assert not errors,errors
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
print('Terminal scan feedback passed')
