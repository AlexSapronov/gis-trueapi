"""Current/deleted scan reprinting in the admin UI, including document trash."""
import io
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
from pypdf import PdfReader

ROOT = Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='scan-label-browser-') as directory:
    folder = Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'GIS_MODE': 'mock', 'ADMIN_KEY': 'label-browser-key',
           'WAREHOUSE_DB': str(folder / 'warehouse.db'), 'TOKENS_FILE': str(folder / 'tokens.json'),
           'LABEL_BROWSER_DIR': directory}
    boot = """import os,sys,json
from pathlib import Path
sys.path.insert(0,'tests')
import main,uvicorn
from test_warehouse import document
from test_scan_labels import radio
from warehouse_excel import scan_data
main.warehouse_coordinator.start=lambda:None
doc=document(main.warehouse)
old=main.warehouse.add_scan(doc['id'],scan_data(radio(quantity=100)))['scan']
main.warehouse.delete_scan(doc['id'],old['id'])
new=main.warehouse.add_scan(doc['id'],scan_data(radio(quantity=40)))['scan']
manual=main.warehouse.add_scan(doc['id'],scan_data(radio(serial='B',quantity=None)))['scan']
Path(os.environ['LABEL_BROWSER_DIR'],'ids.json').write_text(json.dumps([doc['id'],old['id'],new['id'],manual['id']]))
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT', str(port))
    server = subprocess.Popen([sys.executable, '-c', boot], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + '/api/status', timeout=1)
                break
            except OSError:
                time.sleep(.1)
        else:
            raise AssertionError('GIS did not start')
        doc_id, old_id, new_id, manual_id = json.loads((folder / 'ids.json').read_text())
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=['--no-sandbox'],
                                       executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context = browser.new_context(viewport={'width': 1280, 'height': 900})
            assert context.request.post(base + '/api/admin/session', data={'key': 'label-browser-key'}).ok
            snapshot_url = base + '/api/admin/warehouse/documents/' + doc_id
            before = context.request.get(snapshot_url).json()
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base + '/admin?kind=shipment&doc=' + doc_id)
            page.locator('#scan-details > summary').click()
            expect(page.locator('[data-label-scan]')).to_have_count(2)
            page.locator('[data-label-scan="' + new_id + '"]').click()
            expect(page.locator('#scan-label-dialog')).to_be_visible()
            expect(page.locator('#scan-label-quantity')).to_have_value('40')
            expect(page.locator('#scan-label-quantity')).to_have_attribute('readonly', '')
            with page.expect_download() as downloaded:
                page.locator('#scan-label-form button[type=submit]').click()
            pdf = PdfReader(io.BytesIO(Path(downloaded.value.path()).read_bytes()))
            assert len(pdf.pages) == 1 and '40' in pdf.pages[0].extract_text()
            expect(page.locator('#scan-label-dialog')).not_to_be_visible()
            expect(page.locator('#notice')).to_have_text('PDF этикетки восстановлен')

            page.locator('[data-label-scan="' + manual_id + '"]').click()
            expect(page.locator('#scan-label-missing')).to_be_visible()
            expect(page.locator('#scan-label-quantity')).to_have_value('')
            expect(page.locator('#scan-label-quantity')).not_to_have_attribute('readonly', '')
            page.locator('#scan-label-quantity').fill('17')
            with page.expect_download() as downloaded:
                page.locator('#scan-label-form button[type=submit]').click()
            assert '17' in PdfReader(io.BytesIO(Path(downloaded.value.path()).read_bytes())).pages[0].extract_text()
            expect(page.locator('#scan-label-dialog')).not_to_be_visible()

            page.locator('#scan-history-mode').check()
            expect(page.locator('[data-label-scan]')).to_have_count(3)
            expect(page.locator('#scans')).to_contain_text('Удалён из документа')
            page.locator('[data-label-scan="' + old_id + '"]').click()
            expect(page.locator('#scan-label-quantity')).to_have_value('100')
            expect(page.locator('#scan-label-note')).to_contain_text('Удалён из документа')
            # A failed download leaves the form open with an actionable error.
            page.route('**/scan-labels/*/pdf', lambda route: route.fulfill(status=503, json={'message': 'Ошибка формирования PDF'}))
            page.locator('#scan-label-form button[type=submit]').click()
            expect(page.locator('#scan-label-error')).to_have_text('Ошибка формирования PDF')
            expect(page.locator('#scan-label-dialog')).to_be_visible()
            page.unroute('**/scan-labels/*/pdf')
            with page.expect_download() as downloaded:
                page.locator('#scan-label-form button[type=submit]').click()
            text = PdfReader(io.BytesIO(Path(downloaded.value.path()).read_bytes())).pages[0].extract_text()
            assert '100' in text
            expect(page.locator('#scan-label-dialog')).not_to_be_visible()
            page.locator('#scan-query').fill('does-not-exist')
            expect(page.locator('#scans')).to_contain_text('Подходящих сканов в истории нет')
            page.locator('#scan-query').fill('')
            expect(page.locator('[data-label-scan]')).to_have_count(3)
            assert context.request.get(snapshot_url).json() == before

            # Reprinting is available even when editing the document is forbidden.
            deleted = context.request.delete(snapshot_url, headers={'X-Admin-Request': '1'},
                data={'version': before['version'], 'revision': before['revision']})
            assert deleted.ok, deleted.text()
            page.reload()
            expect(page.locator('#save')).to_be_disabled()
            page.locator('#scan-details > summary').click()
            page.locator('#scan-history-mode').check()
            page.set_viewport_size({'width': 390, 'height': 844})
            page.locator('[data-label-scan="' + old_id + '"]').click()
            expect(page.locator('#scan-label-dialog')).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.locator('#scan-label-cancel').click()
            # Worker screens keep the existing scan workflow and have no reprint controls.
            page.goto(base + '/warehouse?kind=shipment')
            assert page.locator('#scan-history-mode').count() == 0
            assert page.locator('#scan-label-dialog').count() == 0
            assert not errors, errors
            browser.close()
        print('Scan label browser regression passed: current/history/PDF/error/trash/mobile')
    finally:
        server.terminate()
        server.wait(timeout=10)
