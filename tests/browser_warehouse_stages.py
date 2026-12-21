"""Automatic warehouse stages, explicit packing handoff and retention across midnight."""
import json
import io
import zipfile
import openpyxl
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from zoneinfo import ZoneInfo

from playwright.sync_api import sync_playwright, expect

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from shipment_bulk import REQUIRED
from warehouse_excel import make_xlsx

GTIN='04640638345218';ORG='0000000001';BUYER='1234567890'
values=[[1,10,'PN-1',100,'STAGE1',GTIN,'Да',ORG,BUYER],
        [2,20,'PN-2',100,'STAGE2',GTIN,'Да',ORG,BUYER]]
goods=make_xlsx({'Товары':[REQUIRED,*values]})
customs=make_xlsx({'ГТД':[['Number','GoodId','Amount','Declaration','FromINN','ToINN'],
                         ['BUH-1',10,100,'DT-1',ORG,BUYER],
                         ['BUH-2',20,60,'DT-2A',ORG,BUYER],['BUH-2',20,40,'DT-2B',ORG,BUYER]]})
with tempfile.TemporaryDirectory(prefix='warehouse-stages-') as directory:
    folder=Path(directory);clock=folder/'clock';clock.write_text('0')
    with socket.socket() as sock:
        sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
    base=f'http://127.0.0.1:{port}'
    env={**os.environ,'GIS_MODE':'mock','ADMIN_KEY':'stage-browser-admin',
         'WAREHOUSE_DB':str(folder/'warehouse.sqlite3'),'TOKENS_FILE':str(folder/'tokens.json'),
         'STAGE_BROWSER_DIR':directory}
    boot="""import os,sys,json
from pathlib import Path
from datetime import datetime,timedelta,timezone
sys.path.insert(0,'tests')
from config import settings
from tokens import FileTokenStore
FileTokenStore(settings.tokens_file).set('0000000001','mock-token')
folder=Path(os.environ['STAGE_BROWSER_DIR'])
import warehouse_status
warehouse_status.utc_now=lambda:datetime.now(timezone.utc)+timedelta(seconds=float((folder/'clock').read_text()))
import main
from shipment_bulk import import_bulk
from test_shipment_bulk import excel,row
from test_warehouse import code
from warehouse_excel import scan_data
report=import_bulk(main.warehouse,excel(row(invoice=1,pn='PN-1',number='STAGE1'),row(invoice=2,good=20,pn='PN-2',number='STAGE2')))
ids=[item['document_id'] for item in report['results']]
for index,doc_id in enumerate(ids):main.warehouse.add_scan(doc_id,scan_data(code('INTRODUCEDQ100'+chr(65+index))))
(folder/'ids.json').write_text(json.dumps(ids))
import uvicorn
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT',str(port))
    server=subprocess.Popen([sys.executable,'-c',boot],cwd=ROOT,env=env,stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:urllib.request.urlopen(base+'/api/status',timeout=1);break
            except OSError:time.sleep(.1)
        else:raise AssertionError('GIS did not start')
        ids=json.loads((folder/'ids.json').read_text())
        with sync_playwright() as p:
            browser=p.chromium.launch(headless=True,executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'),args=['--no-sandbox'])
            context=browser.new_context(viewport={'width':390,'height':844})
            page=context.new_page();errors=[];page.on('pageerror',lambda error:errors.append(str(error)))
            page.goto(base+'/warehouse?kind=shipment')
            first=page.locator('[data-doc="'+ids[0]+'"]')
            second=page.locator('[data-doc="'+ids[1]+'"]')
            expect(first).to_contain_text('Ожидает бух. накладной',timeout=15000)
            expect(second).to_contain_text('Ожидает бух. накладной',timeout=15000)
            page.locator('#worker-extra-filters > summary').click()
            page.locator('#filter-warehouse-state').select_option('waiting_invoice')
            expect(page.locator('[data-doc]')).to_have_count(2)
            page.locator('#filter-warehouse-state').select_option('')
            assert context.request.post(base+'/api/admin/session',data={'key':'stage-browser-admin'}).ok
            assert page.locator('#export-flarp').count() == 0
            admin=context.new_page()
            admin.on('pageerror',lambda error:errors.append(str(error)))
            admin.goto(base+'/admin?kind=shipment&doc='+ids[0])
            expect(admin.locator('#export-flarp')).to_be_visible()
            with admin.expect_download() as downloaded:
                admin.locator('#export-flarp').click()
            download=downloaded.value
            assert download.suggested_filename == 'Flarp_STAGE1.xlsx'
            book=openpyxl.load_workbook(io.BytesIO(Path(download.path()).read_bytes()))
            assert list(book.active.values) == [('PN','Кол-во','КМ','InvoiceId'),('PN-1',100,'01'+GTIN+'21INTRODUCEDQ100A','1')]
            unchanged=context.request.get(base+'/api/admin/warehouse/documents/'+ids[0]).json()
            assert unchanged['status']=='active' and unchanged['gtd_state']=='pending'
            admin.locator('#back').click()
            expect(admin.locator('#flarp-export-selected')).to_be_disabled()
            for doc_id in ids:
                admin.locator('[data-export-select="'+doc_id+'"]').check()
            expect(admin.locator('#document-list')).to_be_visible()
            expect(admin.locator('#flarp-selected-count')).to_have_text('Выбрано накладных: 2')
            admin.wait_for_timeout(2500)
            expect(admin.locator('[data-export-select]:checked')).to_have_count(2)
            admin.locator('#advanced-filters > summary').click()
            admin.locator('#filter-status').select_option('completed')
            expect(admin.locator('[data-doc]')).to_have_count(0)
            expect(admin.locator('#flarp-selected-count')).to_have_text('Выбрано накладных: 2')
            with admin.expect_download() as downloaded:
                admin.locator('#flarp-export-selected').click()
            merged=openpyxl.load_workbook(io.BytesIO(Path(downloaded.value.path()).read_bytes()))
            assert list(merged.active.values)[0] == ('InvoiceId','КМ')
            assert [r[0] for r in list(merged.active.values)[1:]] == ['1','2']
            with admin.expect_download() as downloaded:
                admin.locator('#flarp-export-zip').click()
            archive=zipfile.ZipFile(downloaded.value.path())
            assert len(archive.namelist())==2
            admin.locator('#filter-status').select_option('')
            expect(admin.locator('[data-doc]')).to_have_count(2)
            admin.locator('#flarp-clear-selection').click()
            expect(admin.locator('[data-export-select]:checked')).to_have_count(0)
            admin.locator('#flarp-select-all').check()
            expect(admin.locator('[data-export-select]:checked')).to_have_count(2)
            assert admin.evaluate('document.documentElement.scrollWidth <= innerWidth')
            assert page.locator('#flarp-selection').count()==0
            admin.locator('#flarp-clear-selection').click()
            admin.locator('#new-document').click()
            admin.locator('#bulk-gtd-file').set_input_files({
                'name': 'customs.xlsx',
                'mimeType': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                'buffer': customs})
            admin.locator('#bulk-shipment-form button[type=submit]').click()
            expect(admin.locator('#bulk-shipment-report')).to_contain_text('Привязано вне списка Фларпа: 2')
            admin.close()
            response=context.request.post(base+'/api/admin/warehouse/shipment-invoices',
                headers={'X-Admin-Request':'1'},multipart={
                    'file':{'name':'goods.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':goods},
                    'gtd_file':{'name':'customs.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':customs}})
            assert response.ok,response.text()
            expect(first).to_contain_text('Уточните действие с КМ',timeout=15000)
            expect(second).to_contain_text('Требуется разбивка кодов',timeout=15000)
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            first.click()
            expect(page.locator('#warehouse-stage')).to_have_text('Уточните действие с КМ')
            expect(page.locator('#wh-scan')).to_be_disabled()
            expect(page.locator('#hide-packed-document')).to_be_disabled()
            expect(page.locator('#check-state')).to_contain_text('Уточните у менеджера')
            policies=make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Передача КМ']]})
            response=context.request.post(base+'/api/admin/warehouse/marking-policies',headers={'X-Admin-Request':'1'},
                multipart={'file':{'name':'policies.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':policies}})
            assert response.ok,response.text()
            expect(page.locator('#hide-packed-document')).to_be_enabled(timeout=10000)
            expect(page.locator('#document')).to_be_visible()
            page.locator('#back').click()
            expect(page.locator('[data-doc]')).to_have_count(2)
            shipping=context.new_page()
            shipping.on('pageerror',lambda error:errors.append(str(error)))
            shipping.on('dialog',lambda dialog:dialog.accept())
            shipping.goto(base+'/admin?kind=shipment')
            expect(shipping.locator('#mark-selected-shipped')).to_be_disabled()
            shipping.locator('#flarp-select-all').check()
            expect(shipping.locator('[data-export-select]:checked')).to_have_count(2)
            shipping.locator('#mark-selected-shipped').click()
            expect(shipping.locator('#notice')).to_contain_text('Ни одна накладная не изменена')
            expect(shipping.locator('[data-doc]')).to_have_count(2)
            assert all(not context.request.get(base+'/api/admin/warehouse/documents/'+key).json()['shipped_at'] for key in ids)
            # Only the checked shipment with an agreed action is eligible.
            shipping.locator('#flarp-select-all').uncheck()
            shipping.locator('[data-export-select="'+ids[0]+'"]').check()
            shipping.locator('#mark-selected-shipped').click()
            expect(shipping.locator('[data-doc]')).to_have_count(1)
            expect(page.locator('[data-doc]')).to_have_count(1,timeout=10000)
            assert not context.request.get(base+'/api/admin/warehouse/documents/'+ids[1]).json()['shipped_at']
            shipping.locator('#filter-trash').select_option('shipped')
            shipped_row=shipping.locator('[data-doc="'+ids[0]+'"]')
            expect(shipped_row).to_contain_text('Отгружено')
            shipped_row.click()
            expect(shipping.locator('#mark-shipped')).to_have_text('Снять признак отгрузки')
            shipping.locator('#mark-shipped').click()
            expect(first).to_have_count(1,timeout=10000)
            shipping.close()
            moscow=ZoneInfo('Europe/Moscow');now=datetime.now(timezone.utc)
            tomorrow=(now.astimezone(moscow)+timedelta(days=1)).replace(hour=0,minute=0,second=1,microsecond=0)
            tmp=folder/'next-clock';tmp.write_text(str((tomorrow.astimezone(timezone.utc)-now).total_seconds()));tmp.replace(clock)
            page.wait_for_timeout(2500)
            expect(first).to_have_count(1)
            expect(second).to_have_count(1)
            first.click()
            expect(page.locator('#hide-packed-document')).to_have_text('Передано в упаковку')
            expect(page.locator('#hide-packed-document')).to_be_enabled(timeout=10000)
            page.locator('#hide-packed-document').click()
            expect(page.locator('#document-list')).to_be_visible()
            expect(first).to_have_count(0,timeout=10000)
            expect(second).to_have_count(1)
            saved=context.request.get(base+'/api/admin/warehouse/documents/'+ids[0]).json()
            assert saved['status']=='completed' and saved['warehouse_visible'] is False
            assert not saved['archived_at'] and not saved['shipped_at'] and len(saved['scans'])==1
            admin_docs=context.request.get(base+'/api/admin/warehouse/documents?kind=shipment').json()['documents']
            assert ids[0] in [doc['id'] for doc in admin_docs]
            assert context.request.get(base+'/api/warehouse/documents/'+ids[0]).status==404
            original=openpyxl.load_workbook(io.BytesIO(customs))
            customs_rows=list(original.active.values)
            shifted=make_xlsx({'Обновлённая выгрузка':[list(customs_rows[0]),['UNRELATED',999,1,'OTHER-DT',ORG,BUYER],*customs_rows[1:]]})
            response=context.request.post(base+'/api/admin/warehouse/shipment-invoices',headers={'X-Admin-Request':'1'},
                multipart={'file':{'name':'goods-again.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':goods},
                           'gtd_file':{'name':'customs-again.xlsx','mimeType':'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet','buffer':shifted}})
            assert response.ok,response.text()
            same=context.request.get(base+'/api/admin/warehouse/documents/'+ids[0]).json()
            for field in ['status','version','revision','worker_hidden_at','completed_at','result_at','result','scans']:
                assert same[field]==saved[field],field
            page.wait_for_timeout(2500)
            expect(first).to_have_count(0)
            assert not errors,errors
            browser.close()
        print('Warehouse status browser regression passed')
    finally:server.terminate();server.wait(timeout=10)
