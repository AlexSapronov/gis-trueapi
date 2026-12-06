"""Admin navigation, real XLSX download/re-upload and mobile upload controls."""
import io
import os
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request

import openpyxl
from playwright.sync_api import sync_playwright, expect

ROOT = Path(__file__).resolve().parents[1]
with socket.socket() as sock:
    sock.bind(('127.0.0.1', 0))
    port = sock.getsockname()[1]
base = f'http://127.0.0.1:{port}'
with tempfile.TemporaryDirectory() as directory:
    folder = Path(directory)
    env = dict(os.environ, GIS_MODE='mock', ADMIN_KEY='invoice-browser',
        WAREHOUSE_DB=str(folder/'state.db'), TOKENS_FILE=str(folder/'tokens.json'),
        ACCOUNTING_EXPORT_ENABLED='false', INVOICE_BROWSER_DIR=directory)
    boot = '''
import asyncio,os,sys
from pathlib import Path
sys.path.insert(0,'tests')
import main,uvicorn
from test_invoice_excel import imported,ready,source
main.svc.tokens.set('0000000001','mock-token')
first,a=imported(main.warehouse)
second,b=imported(main.warehouse,2,'BUH-2')
asyncio.run(ready(main.warehouse,main.svc,first))
Path(os.environ['INVOICE_BROWSER_DIR'],'source.xlsx').write_bytes(source(a,b))
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
'''.replace('TEST_PORT', str(port))
    server = subprocess.Popen([sys.executable, '-c', boot], cwd=ROOT, env=env, stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base+'/api/status', timeout=1)
                break
            except OSError:
                time.sleep(.1)
        else:
            raise AssertionError('GIS did not start')
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=['--no-sandbox'],
                executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context = browser.new_context(viewport={'width':1440,'height':1000})
            assert context.request.post(base+'/api/admin/session', data={'key':'invoice-browser'}).ok
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))
            page.goto(base+'/admin')
            page.locator('a[href="/admin/invoice-excel"]').click()
            expect(page.locator('h1')).to_have_text('КИ в Excel')
            page.locator('#invoice-excel-file').set_input_files(folder/'source.xlsx')
            with page.expect_download() as event:
                page.locator('#invoice-excel-submit').click()
            downloaded = event.value
            assert downloaded.suggested_filename == 'source_КИ.xlsx'
            downloaded.save_as(folder/'filled.xlsx')
            first = openpyxl.load_workbook(folder/'filled.xlsx')
            assert first.sheetnames == ['Лист1','Проблемы']
            assert first.active.max_row == 4 and first['Проблемы'].max_row == 2
            expect(page.locator('#invoice-excel-status')).to_contain_text('Файл готов')
            expect(page.locator('#invoice-excel-submit')).to_be_enabled()
            page.locator('#invoice-excel-file').set_input_files(folder/'filled.xlsx')
            with page.expect_download() as event:
                page.locator('#invoice-excel-submit').click()
            second = openpyxl.load_workbook(io.BytesIO(Path(event.value.path()).read_bytes()))
            assert list(first.active.values) == list(second.active.values)
            # Problems refer to rows in the current input: splitting the first
            # invoice moves the pending invoice from row 3 to row 4 on re-upload.
            old_problem = list(first['Проблемы'].values)[1]
            new_problem = list(second['Проблемы'].values)[1]
            assert old_problem[1] == 3 and new_problem[1] == 4
            assert old_problem[:1] + old_problem[2:] == new_problem[:1] + new_problem[2:]
            page.locator('#invoice-excel-file').set_input_files({'name':'bad.xlsx','mimeType':
                'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':b'invalid'})
            page.locator('#invoice-excel-submit').click()
            expect(page.locator('#invoice-excel-error')).to_contain_text('Не удалось прочитать')
            page.set_viewport_size({'width':390,'height':844})
            expect(page.locator('#invoice-excel-file')).to_be_visible()
            expect(page.locator('#invoice-excel-submit')).to_be_visible()
            page.locator('#theme-btn').click()
            assert not errors, errors
            browser.close()
    finally:
        server.terminate()
        server.wait(timeout=10)
print('Invoice Excel browser regression passed')
