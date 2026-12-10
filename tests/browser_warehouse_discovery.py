"""A scan without a selected operation discovers tasks and adds only by choice."""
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

ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='warehouse-discovery-') as directory:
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
from test_warehouse import document,code,ORG
main.svc.tokens.set(ORG,'mock')
config=main.warehouse.application_settings()
main.warehouse.update_settings(config['revision'],{**config['values'],'report_issues':False,'return_to_warehouse':False})
target=document(main.warehouse,quantity=200)
for i in range(23):
    d=document(main.warehouse,'receipt' if i%2 else 'shipment')
    with main.warehouse.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET number=? WHERE id=?',(f'DISC-{i:02}',d['id']))
with main.warehouse.connection(True) as c:
    c.execute('UPDATE warehouse_documents SET number=? WHERE id=?',('DISC-TARGET',target['id']))
solo=document(main.warehouse, rows=[['PN-SOLO','04607012345684',100]])
from pathlib import Path
Path(TEST_FILE).write_text(json.dumps({'target':target['id'],'solo':solo['id'],'raw':code('INTRODUCEDQ100Ab"\\\\')}))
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
            page = browser.new_page(viewport={'width': 320, 'height': 640})
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base+'/warehouse?kind=receipt')
            def lookup(raw):
                page.locator('#document-scan').fill(raw)
                page.locator('#document-scan').press('Enter')
            lookup(data['raw'])
            expect(page.locator('#document-scan-feedback')).to_contain_text('активных заданий: 24')
            expect(page.locator('#document')).not_to_be_visible()
            expect(page.locator('[data-found-index]')).to_have_count(20)
            expect(page.locator('#document-list')).not_to_be_visible()
            if os.getenv('WAREHOUSE_SCREENSHOT_DIR'):
                dest = Path(os.environ['WAREHOUSE_SCREENSHOT_DIR'])
                dest.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(dest/'warehouse-tsd-discovery.png'))
            before = page.request.get(base+'/api/warehouse/documents/'+data['target']).json()
            assert before['scans'] == []
            page.locator('[data-lookup-page="2"]').click()
            expect(page.locator('[data-found-index]')).to_have_count(4)
            target = page.locator('[data-found-index]').filter(has_text='DISC-TARGET')
            if not target.count():
                page.locator('[data-lookup-page="1"]').click()
                expect(page.locator('[data-found-index]')).to_have_count(20)
            with page.expect_request('**/api/warehouse/documents/'+data['target']+'/scans') as request:
                page.locator('[data-found-index]').filter(has_text='DISC-TARGET').click()
            assert request.value.post_data_json['code'] == data['raw']
            expect(page.locator('#document')).to_be_visible()
            expect(page.locator('#doc-title')).to_contain_text('DISC-TARGET')
            expect(page.locator('#list-pagination')).not_to_be_visible()
            expect(page.locator('#scan-feedback')).to_contain_text('сохранён')
            after = page.request.get(base+'/api/warehouse/documents/'+data['target']).json()
            assert len(after['scans']) == 1
            assert after['scans'][0]['raw_code'] == data['raw']
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            scan_box = page.locator('#wh-scan').bounding_box()
            assert scan_box and scan_box['y'] < 540, scan_box
            if os.getenv('WAREHOUSE_SCREENSHOT_DIR'):
                dest = Path(os.environ['WAREHOUSE_SCREENSHOT_DIR'])
                dest.mkdir(parents=True, exist_ok=True)
                page.screenshot(path=str(dest/'warehouse-tsd-card.png'), full_page=True)
            page.locator('#back').click()
            lookup('04607012345677')
            expect(page.locator('#document-scan-feedback')).to_contain_text('активных заданий: 0')
            expect(page.locator('#document')).not_to_be_visible()
            page.locator('[data-clear-discovery]').click()
            expect(page.locator('#document-list')).to_be_visible()
            # One candidate still requires a choice. A bare GTIN only opens it.
            lookup('04607012345684')
            expect(page.locator('[data-found-index]')).to_have_count(1)
            expect(page.locator('#document')).not_to_be_visible()
            page.locator('[data-found-index]').click()
            try:
                expect(page.locator('#document')).to_be_visible()
            except AssertionError as error:
                raise AssertionError({'feedback': page.locator('#document-scan-feedback').inner_text(),
                                      'notice': page.locator('#notice').inner_text(), 'errors': errors,
                                      'button': page.locator('[data-found-index]').get_attribute('disabled'),
                                      'solo': page.request.get(base+'/api/warehouse/documents/'+data['solo']).json()}) from error
            assert page.request.get(base+'/api/warehouse/documents/'+data['solo']).json()['scans'] == []
            assert not errors, errors
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
print('Warehouse discovery browser regression passed')
