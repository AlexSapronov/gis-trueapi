"""External Broadcast -> debug WebView -> Room -> isolated mock backend.

Requires host Python + playwright, adb, homeTestDebug and artificial id/raw JSON.
"""
import argparse
import hashlib
import json
from pathlib import Path
import shlex
import socket
import subprocess
import time
import urllib.request


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--adb', default='adb')
    parser.add_argument('--serial', required=True)
    parser.add_argument('--origin', required=True)
    parser.add_argument('--fixture', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()
    from playwright.sync_api import sync_playwright

    def get(path):
        with urllib.request.urlopen(args.origin+path, timeout=10) as response:
            return json.load(response)

    caps = get('/api/warehouse/mobile/capabilities')
    assert caps['environment'] == 'test' and caps['mode'] == 'mock', 'Only test/mock is permitted'
    assert caps.get('discovery_protocol') == 1, 'Update the mock backend for APK 0.2.0'
    fixture = json.loads(args.fixture.read_text(encoding='utf-8'))
    raw, document = fixture['raw'], fixture['id']
    assert isinstance(raw, str) and 0 < len(raw) <= 4096 and '\0' not in raw
    initial_count = len(get('/api/warehouse/documents/'+document)['scans'])
    package = 'ru.gistrueapi.warehouse.test.dev'
    adb = [args.adb, '-s', args.serial]

    def run(*command):
        return subprocess.check_output(adb+list(command))

    run('shell', 'am', 'force-stop', package)  # Preserves Room and preferences.
    run('shell', 'input', 'keyevent', 'KEYCODE_WAKEUP')
    run('shell', 'wm', 'dismiss-keyguard')
    time.sleep(1.5)
    run('shell', 'am', 'start', '-W', '-n', package+'/ru.gistrueapi.warehouse.MainActivity')
    time.sleep(1.5)
    run('shell', 'am', 'broadcast', '-a', 'ru.gistrueapi.warehouse.SCAN', '-p', package,
        '--es', 'barcode', shlex.quote(raw))
    pid = run('shell', 'pidof', package).decode().strip()
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    run('forward', f'tcp:{port}', 'localabstract:webview_devtools_remote_'+pid)
    args.output.mkdir(parents=True, exist_ok=True)
    try:
        # Old S55 WebView exposes its browser socket before the page target.
        # Wait for the target before attaching the host debugger.
        until = time.monotonic()+25
        while True:
            try:
                with urllib.request.urlopen(f'http://127.0.0.1:{port}/json/list', timeout=1) as response:
                    targets = json.load(response)
                if any(t.get('type') == 'page' and '/warehouse' in t.get('url', '') for t in targets):
                    break
            except OSError:
                pass
            if time.monotonic() >= until:
                raise AssertionError('S55 WebView page target did not become ready')
            time.sleep(.2)
        with sync_playwright() as p:
            browser = None
            until = time.monotonic()+20
            while browser is None:
                try:
                    browser = p.chromium.connect_over_cdp(f'http://127.0.0.1:{port}', timeout=2000)
                except Exception:
                    if time.monotonic() >= until:
                        raise
                    time.sleep(.2)
            context = browser.contexts[0]
            page = context.pages[0] if context.pages else context.wait_for_event('page', timeout=30000)
            page.locator('[data-found-index]').first.wait_for(timeout=30000)
            assert page.locator('#document').is_hidden(), 'Discovery must not auto-select a task'
            assert len(get('/api/warehouse/documents/'+document)['scans']) == initial_count
            target = page.locator('[data-found-document="'+document+'"]')
            for _ in range(20):
                if target.count():
                    break
                old = page.locator('[data-found-index]').first.inner_text()
                page.locator('[data-lookup-page]').last.click()
                page.wait_for_function('(old)=>document.querySelector("[data-found-index]")?.innerText!==old', arg=old)
            assert target.count() == 1, 'Expected one exact target document'
            (args.output/'s55-ui-discovery.png').write_bytes(run('exec-out', 'screencap', '-p'))
            target.click()
            page.locator('#document').wait_for(state='visible')
            page.wait_for_function('WarehouseMobile.rows.some(r=>["saved","verified"].includes(r.state))', timeout=30000)
            after = get('/api/warehouse/documents/'+document)
            assert len(after['scans']) == initial_count+1
            assert any(scan['raw_code'] == raw for scan in after['scans']), 'Payload changed'
            assert page.locator('#list-pagination').is_hidden()
            assert page.evaluate('document.documentElement.scrollWidth<=innerWidth')
            (args.output/'s55-ui-card.png').write_bytes(run('exec-out', 'screencap', '-p'))
            proof = {'passed': True, 'document': document, 'before': initial_count, 'after': len(after['scans']),
                     'payload_length': len(raw), 'gs_positions': [i for i,c in enumerate(raw) if c=='\x1d'],
                     'payload_sha256': hashlib.sha256(raw.encode()).hexdigest(), 'instance': caps['instance_id']}
            (args.output/'s55-ui-proof.json').write_text(json.dumps(proof, indent=2), encoding='utf-8')
            print(json.dumps(proof))
    finally:
        run('forward', '--remove', f'tcp:{port}')


if __name__ == '__main__':
    main()
