"""A worker can find, scan, recover and hand off a task without employee login."""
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

with tempfile.TemporaryDirectory(prefix='warehouse-flow-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'flow-test',
         'WAREHOUSE_DB':str(folder/'state.db'),'TOKENS_FILE':str(folder/'tokens.json')}
    boot='''import sys,json
sys.path.insert(0,'tests')
import main
from test_warehouse import document,code
from warehouse_excel import make_xlsx
main.warehouse.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
main.svc.tokens.set('0000000001','mock')
config=main.warehouse.application_settings()
main.warehouse.update_settings(config['revision'],{**config['values'],'report_issues':False,'return_to_warehouse':False})
a=document(main.warehouse,quantity=200)
b=document(main.warehouse,quantity=100)
r=document(main.warehouse,'receipt')
from test_receipt_bridge import payload
draft=payload(number='6X0DE')
draft.codes[0].raw=code('INTRODUCEDQ100SEARCH')
main.warehouse.sync_receipt(draft)
with main.warehouse.connection(True) as c:
    c.execute('UPDATE warehouse_documents SET number=? WHERE id=?',('FLOW-001',a['id']))
    c.execute('UPDATE warehouse_documents SET number=? WHERE id=?',('FLOW-001',b['id']))
    c.execute('UPDATE warehouse_documents SET recipient_name=? WHERE id=?',('Второй получатель',b['id']))
for d in [a,b]:main.warehouse.set_check_on_scan(d['id'],True)
from pathlib import Path
Path(TEST_FILE).write_text(json.dumps({'main':a['id'],'next':b['id'],'receipt':r['id'],
    'first':code('INTRODUCEDQ100FLOWA'),'second':code('INTRODUCEDQ100FLOWB')}))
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
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,args=['--no-sandbox'])
            context=browser.new_context(viewport={'width':390,'height':844});errors=[]
            page=context.new_page();page.on('pageerror',lambda error:errors.append(str(error)))
            def lookup(value):
                page.locator('#document-scan').fill(value)
                page.locator('#document-scan').press('Enter')
            def scan(value):
                page.locator('#wh-scan').evaluate('(input,value)=>input.value=value',value)
                page.locator('#wh-scan').press('Enter')
            page.goto(base+'/warehouse?kind=shipment')
            expect(page.locator('#document-scan')).to_be_focused()
            assert page.locator('#login').count()==0
            lookup('FLOW-00')
            expect(page.locator('#document-scan-feedback')).to_contain_text('не найдена')
            lookup('FLOW-001')
            expect(page.locator('#document-scan-choices button')).to_have_count(2)
            expect(page.locator('#document')).not_to_be_visible()
            expect(page.locator('#document-scan-choices')).to_contain_text('Второй получатель')
            # A slow response for an earlier choice must not replace a newly opened QR task.
            held=[]
            page.route('**/api/warehouse/documents/'+data['main'],lambda route:held.append(route))
            with page.expect_request('**/api/warehouse/documents/'+data['main']):
                page.locator('#document-scan-choices button').filter(has_not_text='Второй получатель').click()
            # Unique task QR switches from shipment to receipt without guessing by number.
            lookup('GIS-WH:'+data['receipt'])
            expect(page.locator('#doc-title')).to_contain_text('Тест/001')
            assert 'kind=receipt' in page.url
            with page.expect_response('**/api/warehouse/documents/'+data['main']):held[0].continue_()
            assert data['receipt'] in page.url
            page.unroute('**/api/warehouse/documents/'+data['main'])
            page.locator('#back').click()
            expect(page.locator('#document-scan')).to_be_visible()
            lookup(']Q3GIS-WH:'+data['main'])
            expect(page.locator('#worker-quantity')).to_have_text('0 / 200 шт.')
            assert 'kind=shipment' in page.url
            expect(page.locator('#remaining-lines')).to_contain_text('Осталось: 200 шт.')
            expect(page.locator('#report-issue')).not_to_be_visible()
            expect(page.locator('#wh-scan')).to_be_focused()
            # Status bar restores focus without scrolling or discarding input.
            page.locator('#wh-scan').evaluate('(input)=>{input.blur();document.getElementById("back").focus()}')
            expect(page.locator('#scanner-resume')).to_be_visible()
            # Focus lock hides the button after 60 ms, before Playwright can finish its stability wait.
            page.locator('#scanner-resume').dispatch_event('click')
            expect(page.locator('#wh-scan')).to_be_focused()
            pending=[]
            page.route('**/api/warehouse/documents/*/scans',lambda route:pending.append(route))
            scan(data['first'])
            expect(page.locator('#scanner-sync')).to_contain_text('ЧЗ: проверяем')
            pending[0].fulfill(status=503,content_type='application/json',body=json.dumps({'message':'ЧЗ временно недоступен','code':'scan_verification_unavailable'}))
            expect(page.locator('#scanner-state')).to_contain_text('Отправка остановлена')
            expect(page.locator('#scanner-sync')).to_contain_text('Не сохранено: 1')
            expect(page.locator('#recent-scans li').first).to_contain_text('ожидает сохранения')
            expect(page.locator('#scan-feedback')).to_contain_text('Повторите отправку')
            expect(page.locator('#worker-quantity')).to_have_text('0 / 200 шт.')
            expect(page.locator('#remaining-lines')).to_contain_text('Осталось: 200 шт.')
            page.unroute('**/api/warehouse/documents/*/scans')
            page.locator('#scanner-resume').click()
            expect(page.locator('#worker-quantity')).to_have_text('100 / 200 шт.')
            expect(page.locator('#remaining-lines')).to_contain_text('Осталось: 100 шт.')
            expect(page.locator('#recent-scans li').first).to_contain_text('Проверен')
            scan(data['first'])
            expect(page.locator('#recent-scans li').first).to_contain_text('Повтор · повторно не учтён')
            expect(page.locator('#recent-scans li')).to_have_count(2)
            expect(page.locator('#worker-quantity')).to_have_text('100 / 200 шт.')
            expect(page.locator('#duplicate')).not_to_be_visible()
            # Tab reload preserves the short acknowledgement history.
            page.reload()
            expect(page.locator('#recent-scans li').first).to_contain_text('Повтор')
            scan(data['second'])
            expect(page.locator('#hide-packed-document')).to_be_enabled(timeout=15000)
            expect(page.locator('#worker-quantity')).to_have_text('200 / 200 шт.')
            expect(page.locator('#scanner-state')).to_contain_text('можно передать в упаковку')
            for width in [320,390,1440]:
                page.set_viewport_size({'width':width,'height':844})
                assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'),width
                bar=page.locator('#warehouse-live-status').bounding_box()
                assert bar and bar['y']+bar['height']<=845
            if os.getenv('WAREHOUSE_SCREENSHOT_DIR'):
                preview=Path(os.environ['WAREHOUSE_SCREENSHOT_DIR']);preview.mkdir(parents=True,exist_ok=True)
                page.set_viewport_size({'width':390,'height':844})
                page.screenshot(path=str(preview/'warehouse-flow-mobile.png'),full_page=True)
                page.set_viewport_size({'width':1440,'height':1000})
                page.screenshot(path=str(preview/'warehouse-flow-desktop.png'),full_page=True)
            page.locator('#hide-packed-document').click()
            expect(page.locator('#document')).not_to_be_visible()
            expect(page.locator('#next-task')).to_be_visible()
            expect(page.locator('#open-next-task')).to_have_text('Открыть № FLOW-001')
            assert 'doc=' not in page.url
            expect(page.locator('#document-scan')).to_be_focused()
            page.locator('#open-next-task').click()
            expect(page.locator('#worker-quantity')).to_have_text('0 / 100 шт.')
            assert data['next'] in page.url
            expect(page.locator('#next-task')).not_to_be_visible()
            # The completed shipment is hidden from lookup and cannot be confused with its namesake.
            found=context.request.post(base+'/api/warehouse/resolve-document',data={'code':'FLOW-001','kind':'shipment'}).json()
            assert [d['id'] for d in found['documents']]==[data['next']]
            page.goto(base+'/warehouse?kind=receipt')
            page.locator('#document-scan').click()
            for key in '6X0DE':
                page.locator('#invoice-keys').get_by_text(key,exact=True).click()
            page.locator('#document-scan-form button.primary').click()
            expect(page.locator('#document-scan-choices')).to_contain_text('Supplier')
            page.get_by_text('Начать приёмку',exact=True).click()
            expect(page.locator('#document')).to_be_visible()
            expect(page.locator('#worker-quantity')).to_have_text('0 / 50 шт.')
            assert not errors,errors
            browser.close()
    finally:
        server.terminate();server.wait(timeout=10)
print('Warehouse flow browser regression passed')
