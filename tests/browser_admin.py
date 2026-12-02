"""Administrator navigation, selection boundaries, drafts and responsive layout.

Run with Playwright Chromium, or set PLAYWRIGHT_CHROMIUM_EXECUTABLE.
ADMIN_SCREENSHOTS optionally saves synthetic UI screenshots for visual review.
"""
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

with tempfile.TemporaryDirectory(prefix='admin-browser-') as directory:
    folder = Path(directory)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    base = f'http://127.0.0.1:{port}'
    env = {**os.environ, 'GIS_MODE': 'mock', 'ADMIN_KEY': 'admin-browser-key',
           'WAREHOUSE_DB': str(folder / 'warehouse.db'),
           'TOKENS_FILE': str(folder / 'tokens.json')}
    boot = """import sys,asyncio
sys.path.insert(0,'tests')
import main,uvicorn
from test_warehouse import document,add,ORG
from warehouse_service import check_document
main.svc.tokens.set(ORG,'mock-token')
first=document(main.warehouse);add(main.warehouse,first)
asyncio.run(check_document(main.warehouse,main.svc,first['id']))
main.warehouse.complete(first['id'])
document(main.warehouse,kind='receipt')
uvicorn.run(main.app,host='127.0.0.1',port=TEST_PORT,log_level='warning')
""".replace('TEST_PORT', str(port))
    server = subprocess.Popen([sys.executable, '-c', boot], cwd=ROOT, env=env,
                              stdout=subprocess.DEVNULL)
    try:
        for _ in range(100):
            try:
                urllib.request.urlopen(base + '/api/status', timeout=1)
                break
            except OSError:
                time.sleep(.1)
        else:
            raise AssertionError('GIS did not start')
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=['--no-sandbox'],
                                       executable_path=os.getenv('PLAYWRIGHT_CHROMIUM_EXECUTABLE'))
            context = browser.new_context(viewport={'width': 1440, 'height': 1000})
            assert context.request.post(base + '/api/admin/session', data={'key': 'admin-browser-key'}).ok
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda error: errors.append(str(error)))

            def navigate(selector):
                if page.locator('#admin-menu-toggle').is_visible():
                    page.locator('#admin-menu-toggle').click()
                page.locator(selector).click()

            def screenshot(name):
                if os.getenv('ADMIN_SCREENSHOTS'):
                    target = Path(os.environ['ADMIN_SCREENSHOTS'])
                    target.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=str(target / (name + '.png')), full_page=True)

            page.goto(base + '/admin')
            expect(page.locator('#document-list [data-doc]')).to_have_count(1)
            expect(page.locator('#import-box')).to_be_hidden()
            expect(page.locator('#policies-panel')).to_be_hidden()
            expect(page.locator('[data-kind=shipment]')).to_have_attribute('aria-current', 'page')
            expect(page.locator('#advanced-filters')).not_to_have_attribute('open', '')
            expect(page.locator('#selection-actions')).to_be_hidden()
            assert page.locator('#document-list').bounding_box()['y'] < 800
            screenshot('admin-registry-desktop')

            # A selection survives filtering within one kind, with an explicit warning.
            page.locator('[data-export-select]').check()
            expect(page.locator('#selection-actions')).to_be_visible()
            page.locator('#filter-query').fill('missing-invoice')
            expect(page.locator('[data-doc]')).to_have_count(0)
            expect(page.locator('#flarp-selection-scope')).to_have_text('Вне текущего списка: 1')
            page.locator('#filter-query').fill('')
            expect(page.locator('[data-doc]')).to_have_count(1)
            navigate('[data-kind=receipt]')
            expect(page.locator('#flarp-selected-count')).to_have_text('Выбрано накладных: 0')
            expect(page.locator('#selection-actions')).to_be_hidden()
            navigate('[data-kind=shipment]')
            expect(page.locator('[data-export-select]')).not_to_be_checked()

            # Reopening restores advanced filters visibly, rather than hiding active criteria.
            page.locator('#advanced-filters > summary').click()
            page.locator('#filter-status').select_option('completed')
            page.reload()
            expect(page.locator('#filter-status')).to_have_value('completed')
            expect(page.locator('#advanced-filters')).to_have_attribute('open', '')
            expect(page.locator('#advanced-filter-count')).to_have_text('(1)')
            page.locator('#document-filters button[type=reset]').click()
            expect(page.locator('#advanced-filter-count')).to_have_text('')

            # Files cannot silently change kind; clearing input makes navigation possible.
            page.locator('#new-document').click()
            expect(page.locator('#import-box')).to_be_visible()
            expect(page.locator('#document-list')).to_be_hidden()
            page.locator('#import-file').set_input_files({'name': 'draft.xlsx', 'mimeType': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'buffer': b'draft'})
            page.locator('[data-import-kind=receipt]').click()
            expect(page.locator('#notice')).to_contain_text('Сохраните или очистите')
            expect(page.locator('#import-box')).to_have_attribute('data-document-kind', 'shipment')
            page.locator('#import-form button[type=reset]').click()
            page.locator('[data-import-kind=receipt]').click()
            expect(page.locator('#bulk-shipment-box')).to_be_hidden()
            expect(page.locator('#receipt-mode-label')).to_be_visible()
            page.reload()
            expect(page.locator('#import-box')).to_be_visible()
            expect(page.locator('#import-box')).to_have_attribute('data-document-kind', 'receipt')
            page.locator('#import-back').click()
            expect(page.locator('#document-list')).to_be_visible()

            # Document actions retain exports; destructive actions require disclosure.
            navigate('[data-kind=shipment]')
            page.locator('[data-doc]').click()
            expect(page.locator('#export-flarp')).to_be_visible()
            expect(page.locator('#delete-document')).to_be_hidden()
            page.locator('#doc-lifecycle > summary').click()
            expect(page.locator('#delete-document')).to_be_visible()
            screenshot('admin-document-desktop')
            page.locator('#back').click()

            # Pending files in tools are protected and have a clear-input action.
            navigate('#gtd-tab')
            page.locator('#km-report-file').set_input_files({'name': 'draft.xlsx', 'mimeType': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'buffer': b'draft'})
            navigate('#settings-tab')
            expect(page.locator('#gtd-panel')).to_be_visible()
            page.locator('#km-report-form button[type=reset]').click()
            navigate('#settings-tab')
            expect(page.locator('#application-settings')).to_be_visible()

            # Accepted background jobs keep running while navigating; selected files clear.
            navigate('#gtd-tab')
            job_state = {'running': True}
            page.route('**/api/admin/warehouse/km-report', lambda route: route.fulfill(json={'id': 'ui-background'}))
            def job_response(route):
                if job_state['running']:
                    route.fulfill(json={'status': 'running', 'progress': 0, 'total': 1})
                else:
                    route.fulfill(json={'status': 'done', 'report': {'total': 1, 'unique': 1, 'with_quantity': 1, 'with_gtd': 1}})
            page.route('**/api/admin/warehouse/km-report/ui-background', job_response)
            page.locator('#km-report-file').set_input_files({'name': 'job.xlsx', 'mimeType': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet', 'buffer': b'job'})
            page.locator('#km-report-form button[type=submit]').click()
            expect(page.locator('#km-report-status')).to_contain_text('Можно переходить')
            expect(page.locator('#km-report-file')).to_have_value('')
            navigate('#settings-tab')
            expect(page.locator('#application-settings')).to_be_visible()
            job_state['running'] = False
            navigate('#gtd-tab')
            expect(page.locator('#km-report-download')).to_be_visible(timeout=10000)
            page.evaluate("sessionStorage.removeItem('km-report-job')")

            # Every admin destination fits desktop, tablet and narrow mobile in both themes.
            for width in (1440, 1024, 768, 390, 320):
                page.set_viewport_size({'width': width, 'height': 900})
                for selector, panel in [('[data-kind=shipment]', '#document-list'),
                                        ('#import-tab', '#import-box'),
                                        ('#policies-tab', '#policies-panel'),
                                        ('#token-tab', '#token-panel'),
                                        ('#gtd-tab', '#gtd-panel'),
                                        ('#gtd-excel-tab', '#gtd-excel-panel'),
                                        ('#settings-tab', '#application-settings')]:
                    navigate(selector)
                    expect(page.locator(panel)).to_be_visible()
                    expect(page.locator('#busy-state')).to_be_hidden()
                    for _ in range(2):
                        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth'), (width, panel)
                        page.locator('#theme-btn').click()
                navigate('[data-kind=shipment]')
                screenshot('admin-registry-' + str(width))
                if width <= 900:
                    expect(page.locator('#admin-navigation')).to_be_hidden()
                    page.locator('#admin-menu-toggle').click()
                    expect(page.locator('#admin-navigation')).to_be_visible()
                    assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
                    page.locator('#admin-menu-toggle').click()

            # The separate participant tool shares navigation and responsive styling.
            page.goto(base + '/admin/participants')
            expect(page.locator('a[aria-current=page]')).to_have_text('Контрагенты ЧЗ')
            expect(page.locator('#participants-form')).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth')
            page.locator('#admin-menu-toggle').click()
            page.locator('a[href="/admin?section=policies"]').click()
            expect(page.locator('#policies-panel')).to_be_visible()
            assert not errors, errors
            browser.close()
        print('Admin browser regression passed: sections, drafts, selections, responsive layout, themes')
    finally:
        server.terminate()
        server.wait(timeout=10)
