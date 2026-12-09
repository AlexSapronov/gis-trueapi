"""Paper-UPD admin preview, explicit submission and existing signer compatibility."""
import base64
import json
import os
from pathlib import Path
import socket
import sqlite3
from datetime import datetime, timezone
import subprocess
import sys
import tempfile
import time
import urllib.request

from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
with tempfile.TemporaryDirectory(prefix='paper-browser-') as directory:
    folder=Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    token='p'*64
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'paper-browser',
         'GIS_SIGNER_TOKEN':token,'GIS_SIGNER_THUMBPRINT':'A'*40,
         'WAREHOUSE_DB':str(folder/'state.db'),'TOKENS_FILE':str(folder/'tokens.json'),
         'PAPER_BROWSER_DIR':directory}
    boot="""import asyncio,json,os,sys,io
import openpyxl
from pathlib import Path
sys.path.insert(0,'tests')
import main,uvicorn
from test_paper_withdrawal import setup_ready, accounting
main.svc.tokens.set('0000000001','token1')
backend,doc_id,values=asyncio.run(setup_ready(main.warehouse,main.svc))
book=openpyxl.load_workbook(io.BytesIO(accounting(values,price=0.6987)))
book.active.cell(2,10,156)
book.save(Path(os.environ['PAPER_BROWSER_DIR'],'currency.xlsx'))
doc=main.warehouse.get(doc_id)
backend.configure(doc_id,False,doc['version'],doc['revision'])
main.paper_withdrawals=backend
main.svc.paper_withdrawals=backend
Path(os.environ['PAPER_BROWSER_DIR'],'id.txt').write_text(doc_id)
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try: urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        doc_id=(folder/'id.txt').read_text()
        with sync_playwright() as playwright:
            browser=playwright.chromium.launch(headless=True,args=['--no-sandbox'],executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context=browser.new_context(viewport={'width':1400,'height':1000})
            assert context.request.post(base+'/api/admin/session',data={'key':'paper-browser'}).ok
            page=context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            page.goto(base+'/admin?kind=shipment&doc='+doc_id)
            page.locator('#paper-withdrawal > summary').click()
            expect(page.locator('#paper-no-edo')).not_to_be_checked()
            expect(page.locator('#paper-submit')).to_be_disabled()
            page.locator('#paper-no-edo').check()
            expect(page.locator('#paper-preview')).to_contain_text('FromINN): 0000000001')
            expect(page.locator('#paper-preview')).to_contain_text('PAPER-1 от 2026-12-01')
            expect(page.locator('#paper-prices')).to_contain_text('51.24')
            expect(page.locator('#paper-submit')).to_be_enabled()
            expect(page.locator('#paper-reason')).to_have_value('PRODUCTION_USE')
            page.locator('#paper-reason').select_option('EAS_TRADE_112')
            expect(page.locator('#paper-submit')).to_be_disabled()
            expect(page.locator('#paper-status')).to_contain_text('9 цифр')
            expect(page.locator('#paper-accounting-editor')).to_be_hidden()
            page.locator('#paper-reason').select_option('PRODUCTION_USE')
            expect(page.locator('#paper-submit')).to_be_enabled()
            confirmations=[]
            page.on('dialog',lambda dialog:(confirmations.append(dialog.message),dialog.accept()))
            page.locator('#paper-accounting-editor > summary').click()
            page.locator('#paper-accounting-file').set_input_files(str(folder/'currency.xlsx'))
            page.locator('#paper-accounting-upload').click()
            expect(page.locator('#paper-status')).to_contain_text('Валютный')
            expect(page.locator('#paper-submit')).to_be_disabled()
            expect(page.locator('#paper-accounting-number')).to_have_value('PAPER-1')
            expect(page.locator('#paper-accounting-date')).to_have_value('2026-12-01')
            price=page.locator('#paper-accounting-rows input')
            expect(price).to_have_value('')
            price.fill('8,90')
            page.locator('#paper-accounting-save').click()
            expect(page.locator('#paper-prices')).to_contain_text('8.90')
            expect(page.locator('#paper-submit')).to_be_enabled()
            page.locator('#paper-submit').click()
            expect(page.locator('#paper-status')).to_contain_text('Ожидает подписи')
            expect(page.locator('#paper-submit')).to_be_disabled()
            assert confirmations and 'PAPER-1' in confirmations[-1]
            response=context.request.post(base+'/api/signer/next',headers={'Authorization':'Bearer '+token})
            assert response.ok
            job=response.json();body=json.loads(base64.b64decode(job['payload_base64']))
            assert job['kind']=='report' and job['detached'] and job['id'].startswith('withdrawal:')
            assert body['inn']=='0000000001' and body['document_date']=='2026-12-01'
            assert body['products'][0]['product_cost']==890
            expect(page.locator('#paper-status')).to_contain_text('Подписывается')
            page.locator('#paper-cancel').click()
            expect(page.locator('#paper-status')).to_contain_text('Отменён до отправки')
            expect(page.locator('#paper-submit')).to_be_enabled()
            # Model a successful dispatch whose receipt was lost. Invalid local
            # signing IDs should yield a helpful message without an HTTP 422.
            page.locator('#paper-submit').click()
            expect(page.locator('#paper-status')).to_contain_text('Ожидает подписи')
            with sqlite3.connect(folder/'state.db') as db:
                db.execute("UPDATE paper_withdrawals SET state='unknown',updated_at=? WHERE rowid=(SELECT max(rowid) FROM paper_withdrawals)",
                           (datetime.now(timezone.utc).isoformat(),))
            expect(page.locator('#paper-reconcile')).to_be_visible()
            page.locator('#paper-remote-id').fill('32ab9893cab54aff80ea66fec5bacaca')
            page.locator('#paper-link').click()
            expect(page.locator('#paper-status')).to_contain_text('ID документа из ЛК ЧЗ')
            assert not errors,errors
            worker=browser.new_context()
            assert worker.request.get(base+f'/api/admin/warehouse/documents/{doc_id}/paper-withdrawal').status==403
            browser.close()
    finally:
        server.terminate()
        try:server.wait(5)
        except subprocess.TimeoutExpired:server.kill();server.wait()
print('Paper withdrawal browser regression passed')
