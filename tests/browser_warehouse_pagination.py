"""Global sorting, paging, filter resets and selection across admin pages."""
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
with tempfile.TemporaryDirectory(prefix='warehouse-pages-') as directory:
    folder = Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'GIS_MODE':'mock', 'ADMIN_KEY':'pagination-test',
           'WAREHOUSE_DB':str(folder/'state.db'), 'TOKENS_FILE':str(folder/'tokens.json')}
    boot = '''import sys
sys.path.insert(0,'tests')
import main
from test_warehouse import document
for index in range(61):
    doc = document(main.warehouse)
    with main.warehouse.connection(True) as db:
        db.execute('UPDATE warehouse_documents SET number=? WHERE id=?',(f'PAGE-{index:03}',doc['id']))
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('TEST_PORT', str(port))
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
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch(headless=True, args=['--no-sandbox'])
            context = browser.new_context(viewport={'width':390,'height':844})
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base+'/warehouse?kind=shipment')
            expect(page.locator('[data-doc]')).to_have_count(50)
            page.locator('#document-sort').select_option('number')
            expect(page.locator('[data-doc]').first).to_contain_text('PAGE-000')
            page.locator('#list-next').click()
            expect(page.locator('[data-doc]')).to_have_count(11)
            expect(page.locator('[data-doc]').first).to_contain_text('PAGE-050')
            expect(page.locator('#list-next')).to_be_disabled()
            page.locator('[data-doc]').first.click()
            expect(page.locator('#document')).to_be_visible()
            expect(page.locator('#list-pagination')).not_to_be_visible()
            page.locator('#back').click()
            expect(page.locator('[data-doc]').first).to_contain_text('PAGE-050')
            expect(page.locator('#list-prev')).to_be_visible()
            page.locator('#filter-query').click()
            page.locator('#filter-query').fill('PAGE-060')
            expect(page.locator('[data-doc]')).to_have_count(1)
            expect(page.locator('[data-doc]').first).to_contain_text('PAGE-060')
            expect(page.locator('#list-pagination')).not_to_be_visible()
            page.locator('#filter-query').fill('')
            expect(page.locator('[data-doc]')).to_have_count(50)
            expect(page.locator('[data-doc]').first).to_contain_text('PAGE-000')
            assert context.request.post(base+'/api/admin/session', data={'key':'pagination-test'}).ok
            page.goto(base+'/admin?kind=shipment')
            page.locator('#document-sort').select_option('number')
            expect(page.locator('[data-doc]').first).to_contain_text('PAGE-000')
            page.locator('[data-export-select]').first.check()
            page.locator('#list-next').click()
            expect(page.locator('[data-doc]')).to_have_count(11)
            page.locator('[data-export-select]').first.check()
            expect(page.locator('#flarp-selected-count')).to_have_text('Выбрано накладных: 2')
            page.locator('#list-prev').click()
            expect(page.locator('[data-export-select]').first).to_be_checked()
            assert not errors, errors
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
print('Warehouse pagination browser regression passed')
