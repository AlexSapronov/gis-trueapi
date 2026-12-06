"""A rejected scan, a disconnected API and tab closure must preserve unsent work."""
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
sys.path.insert(0,str(ROOT))
from warehouse_excel import scan_data


with tempfile.TemporaryDirectory(prefix='warehouse-pending-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'pending-test',
         'WAREHOUSE_DB':str(folder/'warehouse.sqlite3'),'TOKENS_FILE':str(folder/'tokens.json')}
    boot='''import sys,json
sys.path.insert(0,'tests')
from test_warehouse import document,code
import main
main.svc.tokens.set('0000000001','mock')
doc=document(main.warehouse,quantity=300)
main.warehouse.set_check_on_scan(doc['id'],True)
from pathlib import Path
Path(TEST_FILE).write_text(json.dumps({'id':doc['id'],'bad':code('EMITTEDQ100'),'good':code('INTRODUCEDQ100A'),'later':code('INTRODUCEDQ100B')}))
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('TEST_FILE',repr(str(folder/'fixture.json'))).replace('TEST_PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            try:urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        data=json.loads((folder/'fixture.json').read_text())
        url=base+'/warehouse?kind=shipment&doc='+data['id']
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),args=['--no-sandbox'])
            context=browser.new_context(viewport={'width':390,'height':844})
            errors=[]
            def page():
                result=context.new_page()
                result.on('pageerror',lambda error:errors.append(str(error)))
                return result
            def scan(page,raw):
                page.locator('#wh-scan').evaluate('(input,raw)=>input.value=raw',raw)
                page.locator('#wh-scan').press('Enter')
            first=page();held=[]
            first.route('**/api/warehouse/documents/*/scans',lambda route:held.append(route))
            first.goto(url)
            expect(first.locator('#worker-quantity')).to_have_text('0 / 300 шт.')
            expect(first.locator('#worker-org')).to_contain_text('Получатель')
            first.locator('#report-issue').click()
            first.locator('#report-reason').select_option('label')
            first.locator('#report-form button[type=submit], #report-form button:not([type])').first.click()
            expect(first.locator('#report-dialog')).not_to_be_visible()
            scan(first,data['bad']);scan(first,data['good'])
            expect(first.locator('#pending')).to_contain_text('2')
            assert len(held)==1
            held[0].continue_()
            expect(first.locator('#isolation-dialog')).to_be_visible()
            expect(first.locator('#pending')).to_contain_text('1')
            first.close()
            second=page();second.goto(url)
            expect(second.locator('#isolation-dialog')).to_be_visible()
            expect(second.locator('#pending')).to_contain_text('1')
            second.locator('#isolation-confirm').check()
            second.locator('#isolation-acknowledge').click()
            expect(second.locator('#doc-count')).to_contain_text('1 КМ')
            expect(second.locator('#pending')).to_be_empty()
            second.route('**/api/warehouse/documents/*/scans',lambda route:route.fulfill(status=503,content_type='application/json',body=json.dumps({'message':'ЧЗ недоступен','code':'scan_verification_unavailable'})))
            scan(second,data['later'])
            expect(second.locator('#retry-pending')).to_be_visible()
            expect(second.locator('#isolation-dialog')).not_to_be_visible()
            second.close()
            third=page();third.goto(url)
            expect(third.locator('#doc-count')).to_contain_text('2 КМ')
            expect(third.locator('#pending')).to_be_empty()
            expect(third.locator('#worker-quantity')).to_have_text('200 / 300 шт.')
            expect(third.locator('#last-scan')).to_contain_text('PN-1')
            scan(third,data['later'])
            expect(third.locator('#scan-feedback')).to_contain_text('Повторно не учтён')
            expect(third.locator('#duplicate')).not_to_be_visible()
            expect(third.locator('#doc-count')).to_contain_text('2 КМ')
            assert third.evaluate('document.documentElement.scrollWidth <= innerWidth')
            if os.getenv('WAREHOUSE_SCREENSHOT_DIR'):
                preview=Path(os.environ['WAREHOUSE_SCREENSHOT_DIR']);preview.mkdir(parents=True,exist_ok=True)
                third.screenshot(path=str(preview/'warehouse-mobile.png'),full_page=True)
                third.set_viewport_size({'width':1440,'height':1000})
                third.screenshot(path=str(preview/'warehouse-desktop.png'),full_page=True)
            saved=context.request.get(base+'/api/warehouse/documents/'+data['id']).json()
            assert {item['cis'] for item in saved['scans']}=={scan_data(data['good'])['cis'],scan_data(data['later'])['cis']}
            assert not saved['scan_rejection']
            assert context.request.post(base+'/api/admin/session',data={'key':'pending-test'}).ok
            admin=page();admin.goto(base+'/admin?kind=shipment&doc='+data['id'])
            admin.locator('#show-issues').click()
            admin.locator('#issues-list button').first.click()
            expect(admin.locator('#issue-detail')).to_contain_text('Проблема с этикеткой')
            assert not errors,errors
            browser.close()
    finally:
        server.terminate();server.wait(timeout=10)
print('Warehouse pending browser regression passed')
