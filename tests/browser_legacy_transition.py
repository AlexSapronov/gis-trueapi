"""Worker/admin keep packing blocked while accounting stays pending."""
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
MESSAGE = 'Ожидается бухгалтерская накладная с разбивкой по ГТД'

with tempfile.TemporaryDirectory(prefix='legacy-browser-') as directory:
    folder = Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'GIS_MODE': 'mock', 'ADMIN_KEY': 'legacy-browser',
           'WAREHOUSE_DB': str(folder / 'warehouse.sqlite3'), 'TOKENS_FILE': str(folder / 'tokens.json')}
    boot = '''import sys
sys.path.insert(0,'tests')
import main
from test_shipment_bulk import row,excel
from shipment_bulk import import_bulk
from warehouse_excel import scan_data
from pathlib import Path
main.svc.tokens.set('0000000001','mock')
main.svc.client.our_gtin='00400002192176'
original=main.svc.client.short_info
async def short(cises,token):
    records=await original(cises,token)
    for record in records:
        record['result']['specialAttributes']={'introducedDate':'2026-12-01T00:00:00+03:00' if record['result']['cis'].endswith('yyyyy') else '2026-11-30T23:59:59+03:00'}
    return records[::-1]
main.svc.client.short_info=short
report=import_bulk(main.warehouse,excel(row(good=495687,quantity=3050,gtin='00400002192176')))
doc_id=report['results'][0]['document_id']
main.warehouse.add_scan(doc_id,scan_data('010040000417100121INTRODUCEDQ3050xxxxx\\x1d91EE12\\x1d92ABCDcrypto+/='),document_gtin='00400002192176',pn_confirmed=True)
other=import_bulk(main.warehouse,excel(row(invoice=2,good=495688,quantity=3050,gtin='00400002192176')))['results'][0]['document_id']
main.warehouse.add_scan(other,scan_data('010040000417100121INTRODUCEDQ3050yyyyy\\x1d91EE12\\x1d92ABCDcrypto+/='),document_gtin='00400002192176',pn_confirmed=True)
Path(ID_FILE+'.other').write_text(other)
Path(ID_FILE).write_text(doc_id)
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('ID_FILE', repr(str(folder / 'id'))).replace('TEST_PORT', str(port))
    server = subprocess.Popen([sys.executable, '-c', boot], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(150):
            try:
                urllib.request.urlopen(base + '/api/status', timeout=1)
                break
            except OSError:
                time.sleep(.1)
        else:
            raise AssertionError('GIS did not start')
        doc_id = (folder / 'id').read_text()
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'), args=['--no-sandbox'])
            context = browser.new_context(viewport={'width': 390, 'height': 844})
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base + '/warehouse?kind=shipment')
            expect(page.locator('[data-doc="' + doc_id + '"]')).to_contain_text('Ожидает бух. накладной', timeout=20000)
            page.locator('[data-doc="' + doc_id + '"]').click()
            expect(page.locator('#check-state')).to_contain_text(MESSAGE)
            expect(page.locator('#scans')).to_contain_text('фактический владелец сохранён')
            expect(page.locator('#complete')).to_be_hidden()
            assert context.request.post(base + '/api/admin/session', data={'key': 'legacy-browser'}).ok
            page.goto(base + '/admin?kind=shipment&doc=' + doc_id)
            expect(page.locator('#check-state')).to_contain_text(MESSAGE)
            other = (folder / 'id.other').read_text()
            page.goto(base + '/admin?kind=shipment&doc=' + other)
            expect(page.locator('#check-state')).to_contain_text('КМ принадлежит другому юридическому лицу', timeout=20000)
            page.goto(base + '/warehouse?kind=shipment&doc=' + other)
            expect(page.locator('#split-panel')).to_contain_text('КМ принадлежит другому юридическому лицу')
            assert not errors, errors
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
print('Legacy transition browser passed')
