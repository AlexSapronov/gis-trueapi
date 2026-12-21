"""Production transition: real dates, per-position accounting, durable forced TRS."""
import fcntl
import json
import xml.etree.ElementTree as ET

import pytest

import accounting_export as export
from accounting_export import AccountingExporter
from gtd import introduced_before_transition
from shipment_bulk import import_bulk
from test_shipment_bulk import row, excel, gtd_book, gtd_row
from test_warehouse import store, svc, ORG, GTIN, code
from warehouse_excel import scan_data
from warehouse_service import check_document
from warehouse_store import WarehouseStore, WarehouseError

TARGET = '00400002192176'
OLD = '2026-11-30T23:59:59+03:00'


@pytest.fixture(autouse=True)
def api_owner(svc, monkeypatch):
    # The generic mock treats every non-demo GTIN as a supplier KM. These
    # fixtures explicitly model an eligible owner for the production GTIN.
    original = svc.client.info

    async def info(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = ORG
        return records

    monkeypatch.setattr(svc.client, 'info', info)


def add_task(store, *, values=None, accounting=None, serial='INTRODUCEDQ3050xxxxx'):
    values = values or [row(good=495687, quantity=3050, gtin=TARGET)]
    report = import_bulk(store, excel(*values), accounting)
    doc_id = report['results'][0]['document_id']
    raw = code(serial).replace(GTIN, values[0][5])
    store.add_scan(doc_id, scan_data(raw))
    return doc_id


def dates(svc, monkeypatch, value=OLD, *, overrides=None):
    original = svc.client.short_info

    async def short(cises, token):
        records = await original(cises, token)
        for record in records:
            info = record['result']
            info['specialAttributes'] = {'introducedDate': (overrides or {}).get(info['gtin'], value)}
        return records[::-1]  # Pair by KI, never response position.

    monkeypatch.setattr(svc.client, 'short_info', short)


@pytest.mark.parametrize('value,allowed', [
    (OLD, True), ('2026-12-01T00:00:00+03:00', False),
    ('2026-11-30T21:00:00Z', False), ('2026-11-30T20:59:59Z', True),
    (None, False), ('2026-11-30', False), ('2026-11-30T23:00:00', False),
    ('garbage', False), (1796072399, False),
])
def test_exact_cutoff(value, allowed):
    assert introduced_before_transition(value) is allowed


@pytest.mark.asyncio
@pytest.mark.parametrize('value,serial', [
    (OLD, 'INTRODUCEDQ3050xxxxx'),
    ('2026-12-01T00:00:00+03:00', 'INTRODUCEDQ3050xxxxx'),
    (None, 'INTRODUCEDQ3050xxxxx'),
    (OLD, 'EMITTEDQ3050xxxxxxxx'),
    (OLD, 'INTRODUCEDQ3049xxxxx'),
])
async def test_completion_requires_accounting_even_for_old_km(store, svc, monkeypatch, value, serial):
    doc_id = add_task(store, serial=serial)
    dates(svc, monkeypatch, value)
    checked = await check_document(store, svc, doc_id)
    assert not checked['can_complete']
    assert not checked['packing_allowed'] and not checked['shipping_allowed']
    assert checked['gtd_state'] == 'pending' and not checked['gtd_rows']
    assert not checked['result']['legacy_transition']
    with pytest.raises(WarehouseError):
        store.complete(doc_id)
    with store.connection() as db:
        assert not db.execute('SELECT * FROM warehouse_transition_exports').fetchall()


@pytest.mark.asyncio
async def test_saved_legacy_success_cannot_authorize_completion(store, svc, monkeypatch):
    doc_id = add_task(store)
    dates(svc, monkeypatch)
    checked = await check_document(store, svc, doc_id)
    result = checked['result']
    result.update(ok=True, legacy_transition=True)
    result['gtd'].update(ok=True, state='legacy_transition', legacy_transition=True,
                         message='КМ введён в оборот до 01.12.2026. Применён переходный порядок. Можно паковать')
    with store.connection(True) as db:
        db.execute('UPDATE warehouse_documents SET result=? WHERE id=?', (json.dumps(result), doc_id))
    doc = store.get(doc_id)
    assert not doc['can_complete'] and not doc['packing_allowed'] and not doc['shipping_allowed']
    assert doc['warehouse_state'] == 'waiting_invoice'
    assert not doc['result']['ok'] and not doc['result']['legacy_transition']
    assert 'Можно паковать' not in doc['result']['gtd']['message']
    summary = store.documents.page(summary=True)['documents'][0]
    assert not summary['packing_allowed'] and not summary['legacy_transition']
    assert summary['warehouse_state'] == 'waiting_invoice'
    with pytest.raises(WarehouseError):
        store.complete(doc_id)
    with pytest.raises(WarehouseError):
        store.complete(doc_id, automatic=True)


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['api', 'emission_only', 'wrong_ki', 'short_status', 'owner', 'crypto'])
async def test_fail_closed(store, svc, monkeypatch, failure):
    doc_id = add_task(store)
    original = svc.client.short_info

    async def short(cises, token):
        if failure == 'api':
            raise RuntimeError('offline')
        records = await original(cises, token)
        for record in records:
            info = record['result']
            info['specialAttributes'] = {'introducedDate': OLD}
            if failure == 'owner':
                info['specialAttributes'] = {}
            if failure == 'emission_only':
                info['specialAttributes'] = {}
                info['emissionDate'] = OLD
            if failure == 'wrong_ki':
                info['requestedCis'] = 'wrong'
            if failure == 'short_status':
                info['status'] = 'EMITTED'
        return records

    monkeypatch.setattr(svc.client, 'short_info', short)
    if failure == 'owner':
        info = svc.client.info

        async def wrong_owner(cises, token):
            records = await info(cises, token)
            for record in records:
                record['cisInfo']['ownerInn'] = '9999999999'
            return records

        monkeypatch.setattr(svc.client, 'info', wrong_owner)
        settings = store.application_settings()
        store.update_settings(settings['revision'], dict(settings['values'], owner_mismatch_until=''))
    if failure == 'crypto':
        with store.connection(True) as connection:
            connection.execute('UPDATE warehouse_scans SET has_crypto=0 WHERE document_id=?', (doc_id,))
    checked = await check_document(store, svc, doc_id)
    assert not checked['can_complete']


@pytest.mark.asyncio
async def test_existing_task_recheck_without_removing_scans(store, svc, monkeypatch):
    doc_id = add_task(store)
    before = store.get(doc_id)['scans']
    assert not (await check_document(store, svc, doc_id))['can_complete']
    restarted = WarehouseStore(store.path)
    dates(svc, monkeypatch)
    assert not (await check_document(restarted, svc, doc_id))['can_complete']
    assert restarted.get(doc_id)['scans'] == before


@pytest.mark.asyncio
@pytest.mark.parametrize('plan_gtin,actual_gtin,quantity', [
    (TARGET, '00400004171001', 3050), ('04630750314414', '00400004233372', 500)])
async def test_external_owner_with_confirmed_pn_real_scenarios(store, svc, monkeypatch, plan_gtin, actual_gtin, quantity):
    values = row(good=495687, quantity=quantity, gtin=plan_gtin)
    doc_id = import_bulk(store, excel(values), gtd_book(gtd_row(values)))['results'][0]['document_id']
    raw = code(('INTRODUCEDQ' + str(quantity)).ljust(20, 'x')).replace(GTIN, actual_gtin)
    store.add_scan(doc_id, scan_data(raw), document_gtin=plan_gtin, pn_confirmed=True)
    original = svc.client.info

    async def supplier(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo'].update(ownerInn='9999999999', ownerName='ООО ПРАЙМИМПОРТ')
        return records

    monkeypatch.setattr(svc.client, 'info', supplier)
    settings = store.application_settings()
    store.update_settings(settings['revision'], dict(settings['values'], owner_mismatch_until=''))
    assert not (await check_document(store, svc, doc_id))['can_complete']
    scans = store.get(doc_id)['scans']
    dates(svc, monkeypatch)
    checked = await check_document(store, svc, doc_id)
    assert checked['can_complete'] and checked['check_current']
    detail = checked['result']['codes'][0]
    assert not detail['errors'] and detail['legacy_owner_warning']
    assert detail['owner_inn'] == '9999999999'
    assert checked['result']['rows'][0]['actual'] == quantity
    assert checked['result']['owner_mismatch_warnings'] == 0
    from warehouse_excel import make_xlsx
    assert not store.documents.page(summary=True)['documents'][0]['packing_allowed']
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[checked['recipient_inn'],'Передача КМ']]}),'buyers.xlsx')
    assert store.documents.page(summary=True)['documents'][0]['packing_allowed']
    store.complete(doc_id)
    assert store.get(doc_id)['scans'] == scans
    with store.connection() as db:
        item = json.loads(db.execute('SELECT payload FROM warehouse_transition_exports').fetchone()[0])[0]
    assert item['owner_exception'] and item['owner_inn'] == '9999999999'
    assert item['GTIN'] == actual_gtin and item['QuantityInPack'] == quantity


@pytest.mark.asyncio
@pytest.mark.parametrize('failure', ['date', 'unknown_date', 'quantity', 'status', 'pn', 'crypto', 'owner_unknown', 'api'])
async def test_external_owner_exception_fail_closed(store, svc, monkeypatch, failure):
    serial = 'EMITTEDQ3050xxxxxxxx' if failure == 'status' else 'INTRODUCEDQ3049xxxxx' if failure == 'quantity' else 'INTRODUCEDQ3050xxxxx'
    doc_id = add_task(store, serial=serial)
    original = svc.client.info

    async def supplier(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = None if failure == 'owner_unknown' else '9999999999'
        return records

    monkeypatch.setattr(svc.client, 'info', supplier)
    settings = store.application_settings()
    store.update_settings(settings['revision'], dict(settings['values'], owner_mismatch_until=''))
    dates(svc, monkeypatch, None if failure == 'unknown_date' else '2026-12-01T00:00:00+03:00' if failure == 'date' else OLD)
    if failure == 'api':
        async def offline(*args, **kwargs):
            raise RuntimeError('offline')
        monkeypatch.setattr(svc.client, 'short_info', offline)
    with store.connection(True) as db:
        if failure == 'pn':
            db.execute("UPDATE warehouse_lines SET pn='' WHERE document_id=?", (doc_id,))
        if failure == 'crypto':
            db.execute('UPDATE warehouse_scans SET has_crypto=0 WHERE document_id=?', (doc_id,))
    checked = await check_document(store, svc, doc_id)
    assert not checked['can_complete']
    assert not checked['result']['codes'][0].get('legacy_owner_warning')


@pytest.mark.asyncio
@pytest.mark.parametrize('accounting_present,new_date,allowed', [(False, None, False), (False, OLD, False), (True, None, False)])
async def test_mixed_task(store, svc, monkeypatch, accounting_present, new_date, allowed):
    old = row(good=495687, quantity=3050, gtin=TARGET)
    other = row(good=777, quantity=100, gtin=GTIN)
    doc_id = add_task(store, values=[old, other], accounting=gtd_book(gtd_row(other)) if accounting_present else None)
    store.add_scan(doc_id, scan_data(code('INTRODUCEDQ100xxxxxx')))
    dates(svc, monkeypatch, overrides={GTIN: new_date})
    checked = await check_document(store, svc, doc_id)
    assert checked['can_complete'] is allowed
    assert len(checked['gtd_rows']) == int(accounting_present)
    if accounting_present:
        # Partial real binding remains stable on reimport, including its reservation.
        import_bulk(store, excel(old, other), gtd_book(gtd_row(other)))
        assert store.get(doc_id)['gtd_rows'] == checked['gtd_rows']
        assert not (await check_document(store, svc, doc_id))['can_complete']


@pytest.mark.asyncio
async def test_real_gtd_precedence_and_no_forced_export(store, svc, monkeypatch):
    values = row(good=495687, quantity=3050, gtin=TARGET)
    doc_id = add_task(store, values=[values], accounting=gtd_book(gtd_row(values, 3000, 'D1'), gtd_row(values, 50, 'D2')))
    dates(svc, monkeypatch)
    checked = await check_document(store, svc, doc_id)
    assert not checked['can_complete'] and checked['result']['gtd']['split_required']
    assert not checked['result']['legacy_transition']


@pytest.mark.asyncio
async def test_same_position_old_and_new_km_cannot_bypass(store, svc, monkeypatch):
    doc_id = add_task(store, values=[row(good=495687, quantity=6100, gtin=TARGET)])
    store.add_scan(doc_id, scan_data(code('INTRODUCEDQ3050yyyyy').replace(GTIN, TARGET)))
    original = svc.client.short_info

    async def mixed(cises, token):
        records = await original(cises, token)
        for record in records:
            info = record['result']
            info['specialAttributes'] = {'introducedDate': OLD if info['cis'].endswith('xxxxx') else '2026-12-01T00:00:00+03:00'}
        return records[::-1]

    monkeypatch.setattr(svc.client, 'short_info', mixed)
    checked = await check_document(store, svc, doc_id)
    assert all(row['remaining'] == 0 for row in checked['result']['rows'])
    assert not checked['can_complete'] and not checked['result']['legacy_transition']


@pytest.mark.asyncio
async def test_other_accounting_error_not_bypassed(store, svc, monkeypatch):
    old, other = row(good=495687, quantity=3050, gtin=TARGET), row(good=777)
    doc_id = add_task(store, values=[old, other], accounting=gtd_book(gtd_row(other, 99)))
    store.add_scan(doc_id, scan_data(code('INTRODUCEDQ100xxxxxx')))
    dates(svc, monkeypatch)
    checked = await check_document(store, svc, doc_id)
    assert checked['gtd_state'] == 'invalid'
    assert not checked['can_complete'] and not checked['result']['legacy_transition']


@pytest.mark.asyncio
async def test_real_accounting_completes_without_transition(store, svc, monkeypatch):
    values = row(good=495687, quantity=3050, gtin=TARGET)
    doc_id = add_task(store, values=[values], accounting=gtd_book(gtd_row(values)))
    dates(svc, monkeypatch, None)
    checked = await check_document(store, svc, doc_id)
    assert checked['can_complete'] and not checked['result']['legacy_transition']
    store.complete(doc_id)
    with store.connection() as db:
        assert not db.execute('SELECT * FROM warehouse_transition_exports').fetchall()


async def finished_task(store, svc, monkeypatch):
    values = row(good=495687, quantity=3050, gtin=TARGET)
    doc_id = add_task(store, values=[values], accounting=gtd_book(gtd_row(values)))
    original = svc.client.info

    async def supplier(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = '9999999999'
        return records

    monkeypatch.setattr(svc.client, 'info', supplier)
    settings = store.application_settings()
    store.update_settings(settings['revision'], dict(settings['values'], owner_mismatch_until=''))
    dates(svc, monkeypatch)
    assert (await check_document(store, svc, doc_id))['can_complete']
    store.complete(doc_id)
    with store.connection() as connection:
        item = json.loads(connection.execute('SELECT payload FROM warehouse_transition_exports').fetchone()[0])[0]
    return doc_id, {key: item[key] for key in ('Code', 'QuantityInPack', 'DeclarationNumber', 'GTIN', 'PN')}


def exporter(tmp_path, store, svc):
    return AccountingExporter(lambda: store, lambda: svc, tmp_path / 'trs', lambda: [ORG], [28], kind='inventory')


@pytest.mark.asyncio
@pytest.mark.parametrize('inventory_present', [True, False])
async def test_forced_trs_unchanged_baseline_and_idempotence(tmp_path, store, svc, monkeypatch, inventory_present):
    doc_id, item = await finished_task(store, svc, monkeypatch)
    e = exporter(tmp_path, store, svc)
    with e.db() as db:
        db.execute("UPDATE state SET successful=1,attempted=9999999999")
        db.execute('INSERT INTO baseline VALUES(?,?)', (item['Code'], 3050))
        db.execute('INSERT INTO baseline_declarations VALUES(?,?)', (item['Code'], ''))

    async def collect(*args, **kwargs):
        return [item] if inventory_present else [], [], []

    monkeypatch.setattr(export, 'collect', collect)
    assert await e.tick()
    run = e.status()['runs'][0]
    xml = ET.fromstring(e.file(run['id'], 'inventory.xml').read_bytes())
    assert xml.attrib['Mode'] == 'delta'
    assert xml.findtext('Item/GTIN') == TARGET
    assert xml.findtext('Item/QuantityInPack') == '3050'
    assert xml.findtext('Item/Code') == item['Code']
    assert e.file(run['id'], 'inventory.xml').name.startswith('TRS_')
    with e.db() as db:
        assert db.execute('SELECT attempted FROM state').fetchone()[0] == 9999999999
    with store.connection() as db:
        assert db.execute('SELECT state FROM warehouse_transition_exports').fetchone()[0] == 'published'
    assert not await e.tick()
    assert len(e.status()['runs']) == 1


@pytest.mark.asyncio
async def test_busy_restart_retry_and_publication_crash(tmp_path, store, svc, monkeypatch):
    doc_id, item = await finished_task(store, svc, monkeypatch)
    e = exporter(tmp_path, store, svc)
    e.folder.mkdir()
    with (e.folder / '.export.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert not await e.run(transition_only=True)
    e = exporter(tmp_path, WarehouseStore(store.path), svc)

    original_publish = e._publish_run

    def offline(*args, **kwargs):
        raise RuntimeError('offline')

    monkeypatch.setattr(e, '_publish_run', offline)
    assert not await e.run(transition_only=True)
    with store.connection(True) as db:
        request = dict(db.execute('SELECT * FROM warehouse_transition_exports').fetchone())
        assert request['state'] == 'pending' and request['error'] == 'offline'
        db.execute('UPDATE warehouse_transition_exports SET retry_after=0')

    async def collect(*args, **kwargs):
        return [item], [], []

    monkeypatch.setattr(export, 'collect', collect)
    monkeypatch.setattr(e, '_publish_run', original_publish)
    original = e._finish

    def crash(*args):
        raise RuntimeError('power loss after rename')

    monkeypatch.setattr(e, '_finish', crash)
    assert not await e.run(transition_only=True)
    # Files are durable but exporter checkpoint and outbox ack were not committed.
    e = exporter(tmp_path, WarehouseStore(store.path), svc)
    with store.connection(True) as db:
        db.execute('UPDATE warehouse_transition_exports SET retry_after=0')
    assert not await e.run(transition_only=True)  # Recovery acknowledges, without a duplicate run.
    assert len(e.status()['runs']) == 1
    with store.connection() as db:
        assert db.execute('SELECT state FROM warehouse_transition_exports').fetchone()[0] == 'published'
        assert db.execute("SELECT count(*) FROM warehouse_events WHERE action='legacy_transition_trs' AND json_extract(details,'$.result')='published'").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('historical', [False, True])
async def test_pbpz5_refresh_preserves_scan_and_legacy_trs(store, svc, monkeypatch, historical):
    old_gtin, actual = '04630750314414', '00400004233372'
    initial = row(good=495687, pn='0870-0102', quantity=500, gtin=old_gtin, number='PBPZ5')
    updated = row(good=495687, pn='0870-0102', quantity=500, gtin=actual, number='PBPZ5')
    doc_id = import_bulk(store, excel(initial), gtd_book(gtd_row(initial)))['results'][0]['document_id']
    store.add_scan(doc_id, scan_data(code('INTRODUCEDQ500xxxxxx').replace(GTIN, actual)),
                   document_gtin=old_gtin, pn_confirmed=True)
    before = store.get(doc_id)['scans'][0]
    original = svc.client.info

    async def supplier(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = '9999999999'
        return records

    monkeypatch.setattr(svc.client, 'info', supplier)
    settings = store.application_settings()
    store.update_settings(settings['revision'], dict(settings['values'], owner_mismatch_until=''))
    dates(svc, monkeypatch)
    assert (await check_document(store, svc, doc_id))['can_complete']
    if historical:
        with monkeypatch.context() as patch:
            patch.setattr(store, '_repair_shipment_pn_targets', lambda *args, **kwargs: False)
            import_bulk(store, excel(updated), gtd_book(gtd_row(updated)))
    else:
        import_bulk(store, excel(updated), gtd_book(gtd_row(updated)))
    checked = await check_document(store, svc, doc_id)
    assert checked['can_complete'], checked['result']
    assert checked['result']['rows'][0]['actual'] == 500
    scan = checked['scans'][0]
    for key in ('id', 'raw_code', 'cis', 'gtin', 'scanned_at', 'confirmed_pn', 'pn_confirmed_at'):
        assert scan[key] == before[key]
    assert scan['document_gtin'] == actual
    assert checked['result']['codes'][0]['legacy_owner_warning']
    store.complete(doc_id)
    with store.connection() as db:
        item = json.loads(db.execute('SELECT payload FROM warehouse_transition_exports').fetchone()[0])[0]
        assert item['GTIN'] == actual and item['QuantityInPack'] == 500 and item['owner_exception']
        assert db.execute("SELECT count(*) FROM warehouse_events WHERE action='scan_pn_rebound'").fetchone()[0] == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('new_good,new_pn,new_gtin,allowed', [
    (495687, 'PN', '00400002192176', True),
    (777, 'PN', '00400002192176', False),
    (495687, 'OTHER', '00400002192176', False),
    (495687, 'OTHER', '00400004233372', False),
])
async def test_refresh_rebind_requires_same_good_and_pn(store, svc, monkeypatch, new_good, new_pn, new_gtin, allowed):
    old_gtin, actual = '04630750314414', '00400004233372'
    doc_id = import_bulk(store, excel(row(good=495687, quantity=500, gtin=old_gtin)))['results'][0]['document_id']
    store.add_scan(doc_id, scan_data(code('INTRODUCEDQ500xxxxxx').replace(GTIN, actual)),
                   document_gtin=old_gtin, pn_confirmed=True)
    import_bulk(store, excel(row(good=new_good, pn=new_pn, quantity=500, gtin=new_gtin)))
    dates(svc, monkeypatch)
    checked = await check_document(store, svc, doc_id)
    assert not checked['can_complete'], checked['result']
    assert checked['scans'][0]['document_gtin'] == (new_gtin if allowed else old_gtin)


@pytest.mark.asyncio
@pytest.mark.parametrize('date,serial,split,allowed', [
    (OLD, 'INTRODUCEDQ3050xxxxx', False, True),
    ('2026-12-01T00:00:00+03:00', 'INTRODUCEDQ3050xxxxx', False, False),
    (None, 'INTRODUCEDQ3050xxxxx', False, False),
    (OLD, 'INTRODUCEDQ3049xxxxx', False, False),
    (OLD, 'INTRODUCEDQ3050xxxxx', True, False),
])
async def test_5n42e_legacy_owner_with_real_accounting(store, svc, monkeypatch, date, serial, split, allowed):
    actual = '00400004171001'
    values = row(good=495687, pn='50394-8055 MGrid WTB Crimp Term PhBr 2.5Sn, 2mm',
                 quantity=3050, gtin=actual, number='5N42E')
    accounting = (gtd_book(gtd_row(values, 3000, 'D1'), gtd_row(values, 50, 'D2'))
                  if split else gtd_book(gtd_row(values)))
    doc_id = import_bulk(store, excel(values), accounting)['results'][0]['document_id']
    store.add_scan(doc_id, scan_data(code(serial).replace(GTIN, actual)))
    original = svc.client.info

    async def supplier(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = '6679183595'
        return records

    monkeypatch.setattr(svc.client, 'info', supplier)
    settings = store.application_settings()
    store.update_settings(settings['revision'], dict(settings['values'], owner_mismatch_until=''))
    dates(svc, monkeypatch, date)
    checked = await check_document(store, svc, doc_id)
    assert checked['gtd_state'] == 'ready'
    assert checked['can_complete'] is allowed, checked['result']
    assert len(checked['gtd_rows']) == (2 if split else 1)
    if split:
        assert checked['result']['gtd']['split_required']
    if allowed:
        detail = checked['result']['codes'][0]
        assert detail['introduced_date'] == OLD and detail['legacy_owner_warning']
        assert checked['result']['gtd']['ok']
        store.complete(doc_id)
        with store.connection() as db:
            item = json.loads(db.execute('SELECT payload FROM warehouse_transition_exports').fetchone()[0])[0]
            assert item['GTIN'] == actual and item['QuantityInPack'] == 3050
            assert item['owner_inn'] == '6679183595' and item['owner_exception']
    else:
        with store.connection() as db:
            assert not db.execute('SELECT * FROM warehouse_transition_exports').fetchall()
