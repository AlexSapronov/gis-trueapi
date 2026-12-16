"""Domestic PN receipts register verified scan KMs, including old accepted scans."""
import fcntl
import json
from pathlib import Path
import sqlite3
import subprocess
import sys
import xml.etree.ElementTree as ET

import pytest

import accounting_export as export
import receipt_trs
from accounting_export import AccountingExporter, code38
from test_pn_receipt import create
from test_warehouse import store, svc, ORG, GTIN, code
from warehouse_service import add_warehouse_scan, check_document
from warehouse_store import WarehouseStore

ACTUAL = '00400004171001'


async def received(store, svc, *, quantity=40, serial=None):
    doc = create(store)
    raw = code(serial or ('INTRODUCEDQ' + str(quantity)).ljust(20, 'x')).replace(GTIN, ACTUAL)
    scan = await add_warehouse_scan(store, svc, doc['id'], raw, pn_line_id=doc['lines'][0]['pn_line_id'])
    return doc, scan['scan']


def exporter(tmp_path, store, svc):
    e = AccountingExporter(lambda: store, lambda: svc, tmp_path / 'trs', lambda: [ORG], [28], kind='inventory', mock=True)
    with e.db() as db:
        db.execute('UPDATE state SET attempted=9999999999,successful=1')
    return e


def request(store):
    with store.connection() as db:
        return dict(db.execute('SELECT * FROM warehouse_receipt_trs LIMIT 1').fetchone())


@pytest.mark.asyncio
async def test_partial_receipt_scan_immediately_forces_trs_and_preserves_baseline(tmp_path, store, svc, monkeypatch):
    doc, scan = await received(store, svc)
    assert not doc['expected'] and not any(line['gtin'] for line in doc['lines'])
    assert request(store)['state'] == 'waiting'
    e = exporter(tmp_path, store, svc)
    with e.db() as db:
        db.executemany('INSERT INTO baseline VALUES(?,?)', [('existing-without-dt', 10), (code38(scan['cis']), 40)])
        db.execute('INSERT INTO baseline_declarations VALUES(?,?)', (code38(scan['cis']), ''))
    async def forbidden(*args, **kwargs):
        raise AssertionError('Urgent TRS must not wait for a global inventory export')
    monkeypatch.setattr(export, 'collect', forbidden)
    assert await e.tick()
    assert store.get(doc['id'])['status'] == 'active'  # 40 of 100: no completion required.
    assert request(store)['state'] == 'published'
    run = e.status()['runs'][0]
    root = ET.fromstring(e.file(run['id'], 'inventory.xml').read_bytes())
    assert root.attrib['Mode'] == 'delta' and root.attrib['Count'] == '1'
    item = root.find('Item')
    assert item.findtext('Code') == code38(scan['cis'])
    assert item.findtext('GTIN') == ACTUAL
    assert item.findtext('QuantityInPack') == '40'
    assert item.findtext('PN') == 'PN-1'
    assert item.findtext('DeclarationNumber') in ('', None)
    with e.db() as db:
        baseline = dict(db.execute('SELECT code,quantity FROM baseline').fetchall())
        assert baseline == {'existing-without-dt': 10, code38(scan['cis']): 40}
        assert db.execute('SELECT attempted FROM state').fetchone()[0] == 9999999999
    assert not await e.tick()
    assert len(e.status()['runs']) == 1
    payload = json.loads(request(store)['payload'])[0]
    assert payload['owner_inn'] == '7770000000'


@pytest.mark.asyncio
async def test_history_completed_archived_and_duplicate_codes_are_registered_once(tmp_path, store, svc):
    doc, scan = await received(store, svc, quantity=100)
    assert (await check_document(store, svc, doc['id']))['can_complete']
    store.complete(doc['id'])
    with store.connection(True) as db:
        db.execute("UPDATE warehouse_documents SET archived_at='2026-12-01' WHERE id=?", (doc['id'],))
        db.execute('DELETE FROM warehouse_receipt_trs')  # Pre-feature warehouse history.
    duplicate, _ = await received(store, svc, quantity=100)
    with store.connection(True) as db:
        db.execute('DELETE FROM warehouse_receipt_trs')
    restarted = WarehouseStore(store.path)
    e = exporter(tmp_path, restarted, svc)
    assert await e.tick()
    assert request(store)['state'] == 'published'
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM warehouse_receipt_trs').fetchone()[0] == 1
        assert db.execute('SELECT count(*) FROM warehouse_scans').fetchone()[0] == 2
    assert not await e.tick()


@pytest.mark.asyncio
async def test_removed_and_cancelled_history_not_exported(tmp_path, store, svc):
    doc, scan = await received(store, svc)
    store.delete_scan(doc['id'], scan['id'])
    e = exporter(tmp_path, store, svc)
    assert not await e.tick()
    assert request(store)['state'] == 'cancelled'
    doc, scan = await received(store, svc, serial='INTRODUCEDQ40yyyyyyy')
    with store.connection(True) as db:
        db.execute("UPDATE warehouse_documents SET deleted_at='2026-12-16' WHERE id=?", (doc['id'],))
        db.execute('DELETE FROM warehouse_receipt_trs')
    assert not receipt_trs.discover(store)
    assert not await e.tick()
    assert not e.status()['runs']


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['status', 'api', 'quantity', 'pn', 'gtin', 'short_api'])
async def test_failed_codes_are_reported_and_retryable(tmp_path, store, svc, monkeypatch, failure):
    doc, scan = await received(store, svc)
    original = svc.client.info
    async def changed(cises, token):
        if failure == 'api':
            raise RuntimeError('offline')
        records = await original(cises, token)
        for record in records:
            if failure == 'status': record['cisInfo']['status'] = 'WRITTEN_OFF'
            if failure == 'quantity': record['cisInfo']['quantityInPack'] = None
            if failure == 'gtin': record['cisInfo']['gtin'] = GTIN
        return records
    monkeypatch.setattr(svc.client, 'info', changed)
    if failure == 'short_api':
        async def offline(*args, **kwargs): raise RuntimeError('short offline')
        monkeypatch.setattr(svc.client, 'short_info', offline)
    if failure == 'pn':
        with store.connection(True) as db:
            db.execute("UPDATE warehouse_receipt_pn_lines SET pn='Changed' WHERE document_id=?", (doc['id'],))
    e = exporter(tmp_path, store, svc)
    assert not await e.tick()
    queued = request(store)
    assert queued['state'] == 'waiting' and queued['error'] and queued['retry_after'] > 0
    assert not e.status()['runs']
    report = tmp_path / 'report.csv'
    mappings = tmp_path / 'gtin-map.csv'
    tool = Path(__file__).parents[1] / 'tools/receipt_trs_report.py'
    result = subprocess.run([sys.executable, str(tool), '--db', str(store.path), '--csv', str(report), '--gtin-map-csv', str(mappings)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {'states': {'waiting': 1}, 'not_queued': 0}
    assert scan['cis'] in report.read_text(encoding='utf-8-sig')
    assert ACTUAL in mappings.read_text(encoding='utf-8-sig')
    if failure == 'status': assert 'WRITTEN_OFF' in report.read_text(encoding='utf-8-sig')


@pytest.mark.asyncio
async def test_busy_export_publication_error_restart_and_recovery(tmp_path, store, svc, monkeypatch):
    doc, scan = await received(store, svc)
    e = exporter(tmp_path, store, svc)
    with (e.folder / '.export.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not await e.tick()
    original = e._finish
    def crash(*args, **kwargs): raise RuntimeError('Crash after durable rename')
    monkeypatch.setattr(e, '_finish', crash)
    assert not await e.tick()
    assert request(store)['state'] == 'waiting'
    with store.connection(True) as db:
        db.execute('UPDATE warehouse_receipt_trs SET retry_after=0')
    e = exporter(tmp_path, WarehouseStore(store.path), svc)
    assert not await e.tick()  # Recover existing immutable publication, no duplicate.
    assert request(store)['state'] == 'published'
    assert len(e.status()['runs']) == 1


@pytest.mark.asyncio
async def test_current_gtd_and_pn_preserved(tmp_path, store, svc, monkeypatch):
    doc, scan = await received(store, svc)
    original = svc.client.short_info
    async def with_dt(cises, token):
        records = await original(cises, token)
        for record in records:
            record['result']['specialAttributes'] = {'approvementDocument': {'declarationRegNumber': '10228010/091026/5333724'}}
        return records[::-1]
    monkeypatch.setattr(svc.client, 'short_info', with_dt)
    e = exporter(tmp_path, store, svc)
    assert await e.tick()
    run = e.status()['runs'][0]
    root = ET.fromstring(e.file(run['id'], 'inventory.xml').read_bytes())
    assert root.findtext('Item/DeclarationNumber') == '10228010/091026/5333724'
    assert root.findtext('Item/PN') == 'PN-1'


@pytest.mark.asyncio
async def test_valid_position_exported_when_other_position_no_longer_introduced(tmp_path, store, svc, monkeypatch):
    good, good_scan = await received(store, svc, quantity=100)
    bad, bad_scan = await received(store, svc, quantity=100, serial='INTRODUCEDQ100yyyyyy')
    original = svc.client.info
    async def mixed(cises, token):
        records = await original(cises, token)
        for record in records:
            if record['cisInfo']['cis'].endswith('yyyyyy'):
                record['cisInfo']['status'] = 'WRITTEN_OFF'
        return records[::-1]  # Service must preserve KI identity.
    monkeypatch.setattr(svc.client, 'info', mixed)
    e = exporter(tmp_path, store, svc)
    assert await e.tick()
    with store.connection() as db:
        states = {row['cis']: row['state'] for row in db.execute('SELECT cis,state FROM warehouse_receipt_trs')}
    assert states == {good_scan['cis']: 'published', bad_scan['cis']: 'waiting'}
    run = e.status()['runs'][0]
    root = ET.fromstring(e.file(run['id'], 'inventory.xml').read_bytes())
    assert root.attrib['Count'] == '1' and root.findtext('Item/Code') == code38(good_scan['cis'])
