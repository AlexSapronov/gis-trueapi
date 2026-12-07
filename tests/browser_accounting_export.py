"""Real administrator login, independent XML generation and downloads."""
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET

from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0)); port = sock.getsockname()[1]
base = f'http://127.0.0.1:{port}'
with tempfile.TemporaryDirectory() as folder:
    env = dict(os.environ, GIS_MODE='mock', ADMIN_KEY='accounting-browser-key',
        WAREHOUSE_DB=folder+'/warehouse.sqlite3',TOKENS_FILE=folder+'/tokens.json',ACCOUNTING_EXPORT_DIR=folder+'/exports')
    boot = '''
import sys
sys.path.insert(0,'tests')
import main,uvicorn
from accounting_export import AccountingExchange
from test_warehouse import document,code,ORG
from warehouse_excel import scan_data
main.svc.tokens.set(ORG,'mock-token')
d=document(main.warehouse)
entry=main.warehouse.add_scan(d['id'],scan_data(code('INTRODUCEDQ12'.ljust(20,'x'))))
with main.warehouse.connection(True) as c:
    c.execute('INSERT INTO warehouse_shipment_sources VALUES(?,?,?)',(ORG,'8356430',d['id']))
    c.execute('INSERT INTO warehouse_scan_verifications VALUES(?,?,?)',(entry['scan']['id'],'{\"quantity\":12}',entry['scan']['scanned_at']))
main.accounting_exporter=AccountingExchange(lambda:main.warehouse,lambda:main.svc,
    main.settings.accounting_export_dir,lambda:[ORG],[28],enabled=False,mock=True)
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('TEST_PORT',str(port))
    server = subprocess.Popen([sys.executable,'-c',boot], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base+'/api/status',timeout=1); break
            except OSError: time.sleep(.1)
        else: raise AssertionError('GIS did not start')
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True,args=['--no-sandbox'],executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context=browser.new_context(viewport={'width':1440,'height':1000})
            assert context.request.get(base+'/api/admin/accounting-export').status==403
            assert context.request.post(base+'/api/admin/session',data={'key':'accounting-browser-key'}).ok
            page=context.new_page(); errors=[]
            page.on('pageerror',lambda e:errors.append(str(e)))
            page.goto(base+'/admin')
            page.locator('a[href="/admin/accounting-export"]').click()
            expect(page.locator('h1')).to_have_text('XML для учётной системы')
            page.locator('#theme-btn').click()
            expect(page.locator('html')).to_have_attribute('data-theme','dark')
            page.locator('#theme-btn').click()
            expect(page.locator('#accounting-empty')).to_have_text('Готовых выгрузок пока нет.')
            page.locator('#accounting-generate-inventory').click()
            expect(page.locator('#accounting-runs tbody tr')).to_have_count(1,timeout=20000)
            expect(page.locator('#accounting-runs')).to_contain_text('Полный реестр · 1 КМ')
            page.locator('#accounting-generate-scans').click()
            expect(page.locator('#accounting-runs tbody tr')).to_have_count(2,timeout=20000)
            for name in ('inventory.xml','scans.xml'):
                link=page.locator('#accounting-runs a[href$="'+name+'"]')
                response=context.request.get(base+link.get_attribute('href'))
                assert response.ok and response.headers['content-type'].startswith('application/xml')
                prefix = 'TRS_' if name == 'inventory.xml' else 'BCIB_'
                assert response.headers['content-disposition'].startswith('attachment; filename=\"' + prefix)
                assert response.headers['content-disposition'].endswith('.xml\"')
                root=ET.fromstring(response.body())
                assert root.find('Item/QuantityInPack').text=='12'
                assert len(root.find('Item/Code').text)==38
                if name=='scans.xml': assert root.find('Item/InvoiceId').text=='8356430'
            page.locator('#accounting-generate-inventory').click()
            expect(page.locator('#accounting-runs tbody tr')).to_have_count(3,timeout=20000)
            expect(page.locator('#accounting-runs tbody tr').first).to_contain_text('Изменения · 0 КМ')
            page.locator('#accounting-generate-inventory-full').click()
            expect(page.locator('#accounting-runs tbody tr')).to_have_count(4,timeout=20000)
            expect(page.locator('#accounting-runs tbody tr').first).to_contain_text('Полный реестр · 1 КМ')
            page.locator('#accounting-generate-inventory').click()
            expect(page.locator('#accounting-runs tbody tr')).to_have_count(5,timeout=20000)
            expect(page.locator('#accounting-runs tbody tr').first).to_contain_text('Изменения · 0 КМ')
            if os.getenv('ACCOUNTING_SCREENSHOTS'):
                page.screenshot(path=os.environ['ACCOUNTING_SCREENSHOTS']+'/accounting-desktop.png',full_page=True)
            page.set_viewport_size({'width':390,'height':844})
            expect(page.locator('#accounting-generate-scans')).to_be_visible()
            if os.getenv('ACCOUNTING_SCREENSHOTS'):
                page.screenshot(path=os.environ['ACCOUNTING_SCREENSHOTS']+'/accounting-mobile.png',full_page=True)
            assert not errors,errors
            browser.close()
    finally:
        server.terminate();server.wait(timeout=10)
print('Accounting XML browser regression passed')
