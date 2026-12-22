"""Business invariants and concurrent clients sharing durable SQLite state."""
import asyncio
import io
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone

import httpx
import openpyxl
import pytest
from fastapi.testclient import TestClient
from pypdf import PdfReader

import main
import warehouse_store
from mockclient import MockTrueApiClient
from service import Service
from tokens import FileTokenStore
from trueapi import PRODUCT_INFO_PATH, TrueApiClient
from warehouse_excel import (canonical_full, decode_excel_string, export_shipment, export_flarp,
                             import_xlsx, make_xlsx, read_excel_strings, scan_data, template)
from warehouse_service import check_document, resolve_pns
from warehouse_store import WarehouseError, WarehouseStore

GTIN = '04640638345218'
ORG = '0000000001'
ORG2 = '0000000002'


def code(serial='INTRODUCEDQ100', tail='91EE12\x1d92ABCDcrypto+/='):
    return '01' + GTIN + '21' + serial + '\x1d' + tail


def workbook(kind='shipment', rows=None, org=ORG):
    metadata = [('Поле', 'Значение'), ('Номер документа', 'Тест/001'), ('Дата документа', '2026-10-21'), ('ИНН организации', org)]
    if kind == 'shipment':
        metadata += [('Получатель', 'Получатель'), ('ИНН получателя', '1234567890')]
    cols = ['PN', 'GTIN', 'Количество'] if kind == 'shipment' else ['PN', 'GTIN', 'Код маркировки', 'Количество в КМ']
    return make_xlsx({'Документ': metadata, 'Товары': [cols] + (rows or [['PN-1', GTIN, 100]])})


@pytest.fixture
def store(tmp_path):
    return WarehouseStore(tmp_path / 'warehouse.sqlite3')


@pytest.fixture
def svc(tmp_path):
    tokens = FileTokenStore(tmp_path / 'tokens.json')
    tokens.set(ORG, 'token1')
    tokens.set(ORG2, 'token2')
    return Service(MockTrueApiClient(), tokens)


def document(store, kind='shipment', quantity=100, rows=None, start=True):
    if kind == 'receipt' and rows is None:
        rows = [['PN-1', GTIN, code(), quantity]]
    data = import_xlsx(workbook(kind, rows or [['PN-1', GTIN, quantity]]), kind)
    d = store.create(*data)
    return store.start(d['id']) if start else d


def add(store, d, raw=None):
    return store.add_scan(d['id'], scan_data(raw or code()))


def test_trueapi_signer_queue_uses_a_one_time_lease(tmp_path):
    store = WarehouseStore(tmp_path / 'signer.sqlite3')
    job = store.signer_job_create(ORG, 'challenge-uuid', 'signed challenge bytes')
    queued = store.signer_next('A' * 40)
    assert queued['id'] == job['id'] and queued['kind'] == 'auth_true'
    assert not queued['detached'] and queued['thumbprint'] == 'A' * 40
    claimed = store.signer_claim_result(queued['id'], queued['lease'], queued['sha256'])
    assert claimed['challenge_uuid'] == 'challenge-uuid'
    with pytest.raises(WarehouseError):
        store.signer_claim_result(queued['id'], queued['lease'], queued['sha256'])
    assert store.signer_job_finish(queued['id'], 'done')['state'] == 'done'


@pytest.mark.parametrize('kind', ['shipment', 'receipt'])
def test_shared_scans_and_restart(store, svc, kind):
    d = document(store, kind)
    add(store, d)
    other = WarehouseStore(store.path)
    assert len(other.get(d['id'])['scans']) == 1
    assert other.get(d['id'])['result'] is None
    result = asyncio.run(check_document(other, svc, d['id']))
    assert result['result']['ok'] and result['can_complete']
    other.complete(d['id'])
    restarted = WarehouseStore(store.path)
    assert restarted.get(d['id'])['status'] == 'completed'
    with pytest.raises(WarehouseError):
        add(restarted, d, code('INTRODUCEDQ101'))
    with pytest.raises(WarehouseError):
        restarted.delete_scan(d['id'], result['scans'][0]['id'])


def test_atomic_duplicate_across_devices(store):
    d = document(store)
    a, b = WarehouseStore(store.path), WarehouseStore(store.path)
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda s: add(s, d), [a, b]))
    assert sorted(r['duplicate'] for r in results) == [False, True]
    assert len(store.get(d['id'])['scans']) == 1
    assert store.get(d['id'])['version'] == d['version'] + 1


@pytest.mark.asyncio
async def test_russian_scan_matches_receipt_and_is_stored_as_english(store, svc):
    english = ']d2010464063834521821AbC"d/ef\x1d91EE12\x1d92+Ab/Cd=='
    russian = 'ъв2010464063834521821ФиСЭв.уа\x1d91УУ12\x1d92+Фи.Св=='
    d = document(store, 'receipt', rows=[['PN', GTIN, english, 100]])
    first = add(store, d, russian)
    assert first['scan']['raw_code'] == english
    assert add(store, d, english)['duplicate']
    checked = await check_document(store, svc, d['id'])
    assert checked['can_complete'] and checked['result']['ok']


@pytest.mark.parametrize('kind', ['receipt', 'shipment'])
@pytest.mark.asyncio
async def test_completed_receipts_hidden_and_shipments_retained_today_then_reopened(store, svc, kind):
    d = document(store, kind)
    add(store, d)
    await check_document(store, svc, d['id'])
    assert any(row['id'] == d['id'] for row in store.list())
    store.complete(d['id'])
    expected = [d['id']] if kind == 'shipment' else []
    assert [row['id'] for row in store.list()] == expected
    assert [row['id'] for row in store.list(status='completed')] == expected
    assert [row['id'] for row in store.list(admin=True, status='completed')] == [d['id']]
    store.start(d['id'], reopen=True)
    assert [row['id'] for row in store.list()] == [d['id']]


def test_concurrent_distinct_scans_are_not_lost(store):
    d = document(store)
    with ThreadPoolExecutor(8) as pool:
        list(pool.map(lambda i: add(WarehouseStore(store.path), d, code(f'INTRODUCEDQ{i}')), range(1, 21)))
    assert len(store.get(d['id'])['scans']) == 20


@pytest.mark.parametrize('kind', ['shipment', 'receipt'])
def test_scan_is_local_only_and_does_not_recalculate(store, svc, kind):
    d = document(store, kind)
    async def forbidden(*args, **kwargs):
        pytest.fail('Network called during scanning or receipt reconciliation')
    svc.client.info = forbidden
    svc.client.product_info = forbidden
    add(store, d)
    assert store.get(d['id'])['result'] is None
    if kind == 'receipt':
        checked = asyncio.run(check_document(store, svc, d['id']))
        assert checked['can_complete']
        before = checked['result']
        add(store, d, code('OTHERQ100'))
        after = store.get(d['id'])
        assert after['result'] == before and not after['check_current']


@pytest.mark.parametrize('status,ok', [('INTRODUCED', True), ('APPLIED', False), ('EMITTED', False),
                                      ('RETIRED', False), ('UNKNOWN', False), (None, False)])
def test_only_introduced_allowed(store, svc, status, ok):
    d = document(store)
    add(store, d)
    original = svc.client.info
    async def info(cises, token):
        records = await original(cises, token)
        for r in records:
            r['cisInfo']['status'] = status
        return records
    svc.client.info = info
    result = asyncio.run(check_document(store, svc, d['id']))
    assert result['can_complete'] is ok
    if not ok:
        with pytest.raises(WarehouseError):
            store.complete(d['id'])


@pytest.mark.parametrize('during_window', [False, True])
@pytest.mark.parametrize('owner,strict,mismatch', [(ORG, True, False), (ORG2, True, True),
                                                 (ORG2, False, False), ('7777777777', False, True),
                                                 (None, False, False)])
def test_owner_policy(store, svc, monkeypatch, during_window, owner, strict, mismatch):
    monkeypatch.setattr(warehouse_store, 'shipment_owner_warning_active', lambda *args: during_window)
    d = document(store)
    d = store.edit(d['id'], d['version'], strict_owner=strict)
    add(store, d)
    original = svc.client.info
    async def info(cises, token):
        records = await original(cises, token)
        for r in records:
            r['cisInfo']['ownerInn'] = owner
        return records
    svc.client.info = info
    checked = asyncio.run(check_document(store, svc, d['id']))
    warning = mismatch and during_window
    ok = owner is not None and (not mismatch or during_window)
    assert checked['can_complete'] is ok
    assert checked['result']['owner_mismatch_warnings'] == int(warning)
    assert checked['result']['rows'][0]['actual'] == (100 if ok else 0)
    assert bool(checked['result']['codes'][0].get('owner_warning')) is warning


def test_shipment_owner_warning_expires_for_unfinished_check(store, svc, monkeypatch):
    instant = datetime(2026, 12, 9, 20, 59, 59, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant.astimezone(tz)

    monkeypatch.setattr(warehouse_store, 'datetime', Clock)
    d = document(store)
    original = svc.client.info

    async def info(cises, token):
        records = await original(cises, token)
        for record in records:
            record['cisInfo']['ownerInn'] = '7777777777'
        return records

    svc.client.info = info
    add(store, d)
    assert asyncio.run(check_document(store, svc, d['id']))['can_complete']
    instant = datetime(2026, 12, 9, 21, tzinfo=timezone.utc)
    assert not store.get(d['id'])['check_current']
    with pytest.raises(WarehouseError):
        store.complete(d['id'])
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert checked['check_current'] and not checked['can_complete']
    assert checked['result']['codes'][0]['errors']


def test_alternative_token_can_resolve_owner(store, svc):
    d = document(store)
    add(store, d)
    original = svc.client.info
    async def info(cises, token):
        records = await original(cises, token)
        if token == 'token1':
            for r in records:
                r['cisInfo']['ownerInn'] = None
        return records
    svc.client.info = info
    assert asyncio.run(check_document(store, svc, d['id']))['can_complete']


@pytest.mark.parametrize('value', [None, 0, -1, 1.5, 'wrong', True])
def test_missing_quantity_counts_one_and_invalid_quantity_blocks(store, svc, value):
    d = document(store)
    add(store, d)
    original = svc.client.info
    async def info(cises, token):
        records = await original(cises, token)
        for r in records:
            r['cisInfo']['quantityInPack'] = value
        return records
    svc.client.info = info
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert not checked['can_complete'] and checked['result']['rows'][0]['actual'] == (1 if value is None else 0)


@pytest.mark.parametrize('quantities,expected,ok', [([100,200],300,True), ([100],300,False), ([100,200],100,False)])
def test_sum_quantity_not_number_of_codes(store, svc, quantities, expected, ok):
    d = document(store, quantity=expected)
    for i,q in enumerate(quantities):
        add(store, d, code(f'INTRODUCEDQ{q}S{i}'))
    result = asyncio.run(check_document(store, svc, d['id']))
    assert result['result']['rows'][0]['actual'] == sum(quantities)
    assert result['can_complete'] is ok


def test_extra_gtin_blocks_even_when_planned_quantity_matches(store, svc):
    d = document(store)
    add(store, d)
    # Keep validating unexpected scans already saved by older application versions.
    extra = scan_data(code().replace(GTIN, '04646063126927'))
    with store.connection(True) as c:
        c.execute('INSERT INTO warehouse_scans VALUES (?,?,?,?,?,?,?,?)',
                  ('legacy-extra', d['id'], extra['cis'], extra['raw_code'], extra['full_code'],
                   extra['gtin'], int(extra['has_crypto']), d['updated_at']))
    result = asyncio.run(check_document(store, svc, d['id']))
    assert not result['can_complete']


@pytest.mark.parametrize('kind', ['receipt', 'shipment'])
def test_scan_rejects_unplanned_gtin_without_changing_current_check(clients, store, svc, kind):
    worker, _ = clients
    d = document(store, kind)
    add(store, d)
    before = asyncio.run(check_document(store, svc, d['id']))
    with store.connection() as c:
        events = c.execute('SELECT count(*) FROM warehouse_events').fetchone()[0]
    response = worker.post('/api/warehouse/documents/' + d['id'] + '/scans',
                           json={'code': code().replace(GTIN, '04646063126927')})
    assert response.status_code == 422
    assert response.json()['code'] == 'gtin_not_in_document'
    assert '04646063126927' in response.json()['message']
    assert store.get(d['id']) == before
    with store.connection() as c:
        assert c.execute('SELECT count(*) FROM warehouse_events').fetchone()[0] == events
    # The document remains usable and duplicates retain their existing actions.
    assert worker.post('/api/warehouse/documents/' + d['id'] + '/scans',
                       json={'code': code()}).json()['duplicate']
    assert worker.post('/api/warehouse/documents/' + d['id'] + '/scans',
                       json={'code': code('NEXT')}).status_code == 200


def test_api_failure_blocks_completion(store, svc):
    d = document(store)
    add(store, d)
    async def fail(*args):
        raise httpx.ConnectError('unavailable')
    svc.client.info = fail
    result = asyncio.run(check_document(store, svc, d['id']))
    assert not result['can_complete']
    assert result['result']['codes'][0]['errors']


def test_api_gtin_mismatch_blocks(store, svc):
    d = document(store)
    add(store, d)
    original = svc.client.info
    async def info(cises, token):
        records = await original(cises, token)
        records[0]['cisInfo']['gtin'] = '00000000000000'
        return records
    svc.client.info = info
    assert not asyncio.run(check_document(store, svc, d['id']))['can_complete']


def test_scan_during_network_check_makes_result_stale(store, svc):
    async def scenario():
        d = document(store)
        add(store, d)
        entered, release = asyncio.Event(), asyncio.Event()
        original = svc.client.info
        async def slow_info(cises, token):
            entered.set()
            await release.wait()
            return await original(cises, token)
        svc.client.info = slow_info
        task = asyncio.create_task(check_document(store, svc, d['id']))
        await entered.wait()
        assert store.get(d['id'])['checking']
        with pytest.raises(WarehouseError):
            store.begin_check(d['id'])
        add(WarehouseStore(store.path), d, code('INTRODUCEDQ200'))
        release.set()
        result = await task
        assert result['result']['ok']  # the original snapshot matches
        assert not result['check_current'] and not result['can_complete']
        assert len(result['scans']) == 2
        with pytest.raises(WarehouseError):
            store.complete(d['id'])
    asyncio.run(scenario())


def test_delete_and_owner_mode_invalidate_check(store, svc):
    d = document(store)
    added = add(store, d)
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert checked['can_complete']
    updated = store.edit(d['id'], checked['version'], strict_owner=False)
    assert not updated['check_current']
    checked = asyncio.run(check_document(store, svc, d['id']))
    deleted = store.delete_scan(d['id'], added['scan']['id'])
    assert not deleted['can_complete'] and deleted['result'] == checked['result']


def test_complete_requires_explicit_check_and_freezes_all_devices(store):
    d = document(store)
    add(store, d)
    with pytest.raises(WarehouseError):
        store.complete(d['id'])


def test_receipt_requires_exact_set_and_full_crypto(store, svc):
    d = document(store, 'receipt', rows=[['PN',GTIN,code('A'),100],['PN',GTIN,code('B'),100]])
    add(store, d, code('A'))
    result = asyncio.run(check_document(store, svc, d['id']))
    assert not result['can_complete'] and len(result['result']['missing']) == 1
    add(store, d, code('B', tail='91EE12\x1d92DIFFERENT'))
    result = asyncio.run(check_document(store, svc, d['id']))
    assert not result['can_complete']
    assert result['result']['codes'][1]['errors']


@pytest.mark.parametrize('crypto_tail', [
    '91EE12\x1d92' + 'Ab+/_' * 8 + 'Ab+/',
    '93AB12',
])
def test_receipt_accepts_marking_bm_label_with_ai30(store, svc, crypto_tail):
    # marking-bm: XLS exports the original SUZ KM; label adds GS + AI 30.
    base = code('5pZpV1RbL3/uSA&!*"FB', tail=crypto_tail)
    label = base + '\x1d30100'
    d = document(store, 'receipt', rows=[['PN', GTIN, base, 100]])
    assert d['expected'][0]['full_code'] == base
    assert add(store, d, label)['scan']['full_code'] == label
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert checked['can_complete'] and checked['result']['ok']
    assert checked['result']['accepted_count'] == 1
    assert checked['result']['rows'][0]['actual'] == 100


@pytest.mark.parametrize('quantity_suffix', [
    '\x1d30101',   # AI 30 quantity is metadata and no longer validated
    '\x1d300',     # even a different/zero value cannot change KM identity
    '\x1d30100',
    '30101',       # scanner dropped the GS before AI 30
])
def test_receipt_ignores_ai30_value_and_separator(store, svc, quantity_suffix):
    base = code('5pZpV1RbL3/uSA&!*"FB', tail='91EE12\x1d92' + 'Ab+/_' * 8 + 'Ab+/')
    d = document(store, 'receipt', rows=[['PN', GTIN, base, 100]])
    add(store, d, base + quantity_suffix)
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert checked['can_complete'] and checked['result']['ok']
    assert checked['result']['rows'][0]['actual'] == 100


@pytest.mark.parametrize('quantity_suffix', [
    '\x1d30123456789',  # invalid AI length
    '\x1d30100extra',   # trailing garbage is not AI 30
])
def test_receipt_rejects_malformed_ai30(store, svc, quantity_suffix):
    base = code('5pZpV1RbL3/uSA&!*"FB', tail='91EE12\x1d92' + 'Ab+/_' * 8 + 'Ab+/')
    d = document(store, 'receipt', rows=[['PN', GTIN, base, 100]])
    add(store, d, base + quantity_suffix)
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert not checked['can_complete']
    assert checked['result']['accepted_count'] == 0
    assert checked['result']['codes'][0]['errors']


def test_receipt_ai30_on_document_but_not_scan(store, svc):
    base = code('5pZpV1RbL3/uSA&!*"FB', tail='93AB12')
    d = document(store, 'receipt', rows=[['PN', GTIN, base + '\x1d30100', 100]])
    add(store, d, base)
    assert asyncio.run(check_document(store, svc, d['id']))['can_complete']


def test_receipt_ai30_does_not_mask_changed_crypto_tail(store, svc):
    base = code('5pZpV1RbL3/uSA&!*"FB', tail='91EE12\x1d92' + 'Ab+/_' * 8 + 'Ab+/')
    d = document(store, 'receipt', rows=[['PN', GTIN, base, 100]])
    # Same GTIN, serial and AI 30. One different character in AI 92 remains a hard failure.
    altered_crypto = base.replace('Ab+/_', 'Ab+/X', 1)
    add(store, d, altered_crypto + '\x1d30100')
    checked = asyncio.run(check_document(store, svc, d['id']))
    assert not checked['can_complete']
    assert checked['result']['accepted_count'] == 0
    assert 'криптографическую часть' in checked['result']['codes'][0]['errors'][0]



# A real radio-label scan from a keyboard-wedge scanner that dropped ASCII 29:
# 20-character serial (comma is its last character), 91(4), 92(44), 30(59).
RADIO_SCANNER_59 = (
    '0104640638340848215Fkf4uDFLgKvhtDZZhZ,'
    '91EE1292edaSRVpCamSxfXZVfSI80+GT7re4DCnTvCv324GIKDY=3059'
)
RADIO_SOURCE_59 = (
    '0104640638340848215Fkf4uDFLgKvhtDZZhZ,'
    '\x1d91EE12\x1d92edaSRVpCamSxfXZVfSI80+GT7re4DCnTvCv324GIKDY='
)


def test_radio_scanner_restores_only_exact_gs_boundaries():
    source = RADIO_SOURCE_59 + '\x1d3059'
    for scan in (
        RADIO_SCANNER_59,
        RADIO_SCANNER_59[:38] + '\x1d' + RADIO_SCANNER_59[38:],
        source.replace('\x1d92', '92').replace('\x1d30', '30'),
        source,
    ):
        normalized = scan_data(scan)
        assert normalized['raw_code'] == scan
        assert normalized['full_code'] == source
        assert normalized['has_crypto']
        assert normalized['cis'] == '04640638340848' + '5Fkf4uDFLgKvhtDZZhZ,'


def test_receipt_accepts_real_radio_code_without_scanner_gs(store, svc):
    d = document(store, 'receipt', rows=[['PN', '04640638340848', RADIO_SOURCE_59, 59]])
    add(store, d, RADIO_SCANNER_59)
    result = asyncio.run(check_document(store, svc, d['id']))
    assert result['can_complete'] and result['result']['ok']
    assert result['result']['accepted_count'] == 1
    assert result['result']['rows'][0]['actual'] == 59


def test_receipt_normalizes_scans_saved_by_old_version(store, svc):
    d = document(store, 'receipt', rows=[['PN', '04640638340848', RADIO_SOURCE_59, 59]])
    old = scan_data(RADIO_SCANNER_59)
    # Old gis-trueapi restored only the first GS before AI 91.
    old['full_code'] = RADIO_SCANNER_59[:38] + '\x1d' + RADIO_SCANNER_59[38:]
    store.add_scan(d['id'], old)
    result = asyncio.run(check_document(store, svc, d['id']))
    assert result['can_complete']
    assert result['result']['accepted_count'] == 1


def test_receipt_radio_recovery_rejects_corrupted_crypto(store, svc):
    d = document(store, 'receipt', rows=[['PN', '04640638340848', RADIO_SOURCE_59, 59]])
    add(store, d, RADIO_SCANNER_59.replace('edaSR', 'XdaSR'))
    result = asyncio.run(check_document(store, svc, d['id']))
    assert not result['can_complete']
    assert result['result']['accepted_count'] == 0
    assert result['result']['rows'][0]['actual'] == 0
    assert result['result']['codes'][0]['errors']


@pytest.mark.parametrize('raw', [
    RADIO_SCANNER_59[:-2] + '58',
    RADIO_SCANNER_59[:-4],  # AI 30 absent entirely
])
def test_receipt_radio_ignores_missing_or_different_ai30(store, svc, raw):
    d = document(store, 'receipt', rows=[['PN', '04640638340848', RADIO_SOURCE_59 + '\x1d3059', 59]])
    add(store, d, raw)
    assert asyncio.run(check_document(store, svc, d['id']))['can_complete']


@pytest.mark.parametrize('alias', ['<GS>', '<FNC>', '<FNC1>', '{GS}', '{FNC1}', '[GS]'])
def test_receipt_accepts_separator_aliases_in_excel_and_scan(store, svc, alias):
    source = RADIO_SOURCE_59.replace('\x1d', alias)
    d = document(store, 'receipt', rows=[['PN', '04640638340848', source, 59]])
    scanned = RADIO_SCANNER_59.replace('3059', alias + '3059')
    result = add(store, d, alias + scanned)
    assert result['scan']['raw_code'] == alias + scanned
    assert asyncio.run(check_document(store, svc, d['id']))['can_complete']


def test_receipt_duplicate_scan_with_or_without_fnc_is_one_km(store):
    d = document(store, 'receipt', rows=[['PN', '04640638340848', RADIO_SOURCE_59, 59]])
    first = add(store, d, RADIO_SCANNER_59)
    duplicate = add(store, d, RADIO_SOURCE_59.replace('\x1d', '<FNC>'))
    assert not first['duplicate']
    assert duplicate['duplicate']
    assert len(store.get(d['id'])['scans']) == 1


def test_radio_93_without_scanner_gs_and_no_91ee_in_serial():
    code_93 = '01' + GTIN + '21' + 'S' * 20 + '93AB12' + '30100'
    expected = '01' + GTIN + '21' + 'S' * 20 + '\x1d93AB12\x1d30100'
    parsed = scan_data(code_93)
    assert parsed['full_code'] == expected
    assert parsed['has_crypto']


def test_radio_recovery_does_not_guess_in_short_or_truncated_formats():
    from warehouse_excel import restore_radio_separators
    assert restore_radio_separators(code('SERIAL').replace('\x1d', '')) == code('SERIAL').replace('\x1d', '')
    assert restore_radio_separators(RADIO_SCANNER_59[:-8]) == RADIO_SCANNER_59[:-8]
    # A literal "91EE" may legitimately occur inside the 20-char serial.
    special = '01' + GTIN + '21' + 'A91EE' + 'B' * 15
    whole = special + '91EE12' + '92' + 'X' * 44 + '3059'
    expected = special + '\x1d91EE12\x1d92' + 'X' * 44 + '\x1d3059'
    assert scan_data(whole)['full_code'] == expected
    assert scan_data(whole)['cis'] == GTIN + 'A91EE' + 'B' * 15


def test_receipt_unknown_code_never_counts(store, svc):
    d = document(store, 'receipt')
    add(store, d, code('INTRODUCEDQ200'))
    result = asyncio.run(check_document(store, svc, d['id']))
    assert not result['can_complete'] and result['result']['rows'][0]['actual'] == 0


def test_receipt_prefix_and_gs_aliases_match(store, svc):
    d = document(store, 'receipt')
    add(store, d, ']d2' + code().replace('\x1d','{GS}'))
    assert asyncio.run(check_document(store, svc, d['id']))['can_complete']


def test_excel_preserves_full_dm_gs_and_literals(store, svc):
    raw = code(tail='91EE12\x1d92+/=_x001D_&<>')
    d = document(store)
    add(store, d, raw)
    asyncio.run(check_document(store, svc, d['id']))
    completed = store.complete(d['id'])
    content = export_shipment(completed)
    book = openpyxl.load_workbook(io.BytesIO(content))
    cell = book.active['C2']
    assert cell.data_type == 's'
    assert read_excel_strings(content)['Коды маркировки']['C2'] == raw
    assert book.active['B2'].value == GTIN
    received = import_xlsx(workbook('receipt', [['PN',GTIN,raw,100]]), 'receipt')
    assert received[2][0]['raw_code'] == raw


def test_pn_required_before_export_but_can_be_supplied_after_completion(store, svc):
    d = document(store, rows=[['', GTIN, 100]])
    async def no_pn(*args): return []
    svc.client.product_info = no_pn
    add(store, d)
    asyncio.run(check_document(store, svc, d['id']))
    completed = store.complete(d['id'])
    with pytest.raises(WarehouseError): export_shipment(completed)
    updated = store.edit(d['id'], completed['version'], pns={GTIN:'MANUAL-PN'})
    assert updated['check_current']
    assert export_shipment(updated)


def test_resolve_only_documented_model_and_never_product_name(svc):
    assert asyncio.run(resolve_pns(svc,[GTIN],ORG))[0][GTIN].startswith('MOCK-PN-')
    async def no_model(*args): return [{'gtin':GTIN,'name':'NOT-PN','productName':'NOT-PN'}]
    svc.client.product_info = no_model
    found, warnings = asyncio.run(resolve_pns(svc,[GTIN],ORG))
    assert found == {} and warnings
    async def failure(*args): raise httpx.ConnectError('offline')
    svc.client.product_info = failure
    assert asyncio.run(resolve_pns(svc,[GTIN],ORG))[0] == {}


@pytest.mark.parametrize('rows,contains', [
    ([['PN',GTIN,0]],'Количество'),([['PN',GTIN,1.2]],'Количество'),
    ([['PN','04640638345219',100]],'контрольной'),
    ([['PN',GTIN,100],['OTHER',GTIN,100]],'разные PN'),
])
def test_import_row_errors(rows, contains):
    with pytest.raises(WarehouseError, match=contains):
        import_xlsx(workbook(rows=rows),'shipment')


@pytest.mark.parametrize('value', [
    GTIN,                  # existing 14-digit text with its leading zero
    GTIN[1:],              # 13-digit text without the leading zero
    int(GTIN),             # number from Excel after the leading zero was lost
    float(int(GTIN)),      # numeric Excel cells may be exposed as floats
])
def test_shipment_gtin_restores_leading_zero_from_text_or_number(value):
    _, lines, expected = import_xlsx(workbook(rows=[['PN-1', value, 100]]), 'shipment')
    assert lines == [dict(gtin=GTIN, pn='PN-1', pn_source='excel', quantity=100)]
    assert expected == []


@pytest.mark.parametrize('gtin', ['00400002192176', '00123456789012'])
def test_shipment_gtin_restores_two_leading_zeroes(gtin):
    for value in (gtin, gtin[1:], gtin[2:], int(gtin), float(gtin)):
        _, lines, _ = import_xlsx(workbook(rows=[['PN', value, 25]]), 'shipment')
        assert lines[0]['gtin'] == gtin


@pytest.mark.parametrize('value', ['12345678901231', 12345678901231])
def test_shipment_gtin_without_leading_zero_is_preserved(value):
    _, lines, _ = import_xlsx(workbook(rows=[['PN-14', value, 25]]), 'shipment')
    assert lines[0]['gtin'] == '12345678901231'


def test_shipment_mixed_numeric_and_text_gtins_merge_to_same_product():
    _, lines, _ = import_xlsx(workbook(rows=[
        ['PN-1', GTIN, 3],
        ['PN-1', int(GTIN), 5],
        ['PN-1', GTIN[1:], 7],
        ['PN-2', 12345678901231, 11],
    ]), 'shipment')
    assert lines == [
        dict(gtin=GTIN, pn='PN-1', pn_source='excel', quantity=15),
        dict(gtin='12345678901231', pn='PN-2', pn_source='excel', quantity=11),
    ]


@pytest.mark.parametrize('value,reason', [
    (12345678901, '12, 13 или 14'),
    ('12345678901', '12, 13 или 14'),
    (400002192177, 'контрольной'),
    ('400002192177', 'контрольной'),
    ('123456789012345', '13 или 14'),
    (123456789012345, '13 или 14'),
    ('4.640638345218E12', '13 или 14'),
    ('04640638345219', 'контрольной'),
    (4640638345219, 'контрольной'),
    (123.5, 'целым числом'),
    (True, '13 или 14'),
    ('not-a-GTIN', '13 или 14'),
])
def test_shipment_rejects_invalid_gtins_with_row_number(value, reason):
    with pytest.raises(WarehouseError, match='строка 2.*' + reason):
        import_xlsx(workbook(rows=[['PN-1', value, 1]]), 'shipment')


def test_shipment_formula_in_gtin_cell_is_rejected():
    book = openpyxl.load_workbook(io.BytesIO(workbook()))
    book['Товары']['B2'] = '=4640638345218'
    out = io.BytesIO()
    book.save(out)
    with pytest.raises(WarehouseError, match='строка 2.*формулы'):
        import_xlsx(out.getvalue(), 'shipment')


def test_legacy_receipt_gtin_still_requires_exact_text():
    with pytest.raises(WarehouseError, match='строка 2.*текстовую'):
        import_xlsx(workbook('receipt', [['PN', int(GTIN), code(), 100]]), 'receipt')


def test_repeated_gtin_rows_merged():
    _, lines, _ = import_xlsx(workbook(rows=[['',GTIN,100],['PN',GTIN,200]]),'shipment')
    assert lines == [dict(gtin=GTIN,pn='PN',pn_source='excel',quantity=300)]


def test_receipt_duplicate_expected_codes_rejected():
    with pytest.raises(WarehouseError,match='строка 3.*Дубликат'):
        import_xlsx(workbook('receipt',[['PN',GTIN,code(),100],['PN',GTIN,']d2'+code(),100]]),'receipt')


def test_receipt_gtin_mismatch_and_no_sender_required():
    header, _, _ = import_xlsx(workbook('receipt',[['PN',GTIN,code(),100]]),'receipt')
    assert not header['recipient_inn']
    with pytest.raises(WarehouseError,match='не соответствует'):
        import_xlsx(workbook('receipt',[['PN','04646063126927',code(),100]]),'receipt')



def receipt_three_columns(rows, columns=None):
    metadata = [('Поле', 'Значение'), ('Номер документа', 'Тест/КМ-001'),
                ('Дата документа', '2026-10-21'), ('ИНН организации', ORG)]
    return make_xlsx({'Документ': metadata,
                      'Товары': [columns or ['КМ', 'PN', 'Количество']] + rows})


def test_receipt_template_uses_km_pn_quantity_and_text_preservation():
    book = openpyxl.load_workbook(io.BytesIO(template('receipt')))
    assert [c.value for c in book['Товары'][1]] == ['КМ', 'PN', 'Количество']
    assert book['Товары'].column_dimensions['A'].number_format == '@'
    assert book['Товары'].column_dimensions['B'].number_format == '@'


def test_receipt_three_columns_derives_gtin_from_each_km_and_sums_quantities():
    other_gtin = '04646063126927'
    raw = code('A')
    second = code('B')
    other = code('C').replace(GTIN, other_gtin)
    header, lines, expected = import_xlsx(
        receipt_three_columns([[raw, 'PN-1', 10], [second, 'PN-1', 20],
                               [other, 'PN-2', 7]]), 'receipt')
    assert header['kind'] == 'receipt'
    assert lines == [
        {'gtin': GTIN, 'pn': 'PN-1', 'pn_source': 'excel', 'quantity': 30},
        {'gtin': other_gtin, 'pn': 'PN-2', 'pn_source': 'excel', 'quantity': 7},
    ]
    assert [item['gtin'] for item in expected] == [GTIN, GTIN, other_gtin]
    assert [item['quantity'] for item in expected] == [10, 20, 7]
    assert [item['raw_code'] for item in expected] == [raw, second, other]


def test_receipt_three_columns_allows_alias_headers_and_unmarked_rows():
    raw = code('R1')
    content = receipt_three_columns(
        [[raw, '', 100], [None, 'BOLT-1', 7], [None, 'BOLT-1', 8]],
        columns=['Код маркировки', 'PN', 'Кол-во'])
    _, lines, expected = import_xlsx(content, 'receipt')
    assert expected[0]['gtin'] == GTIN
    assert len(expected) == 1
    assert lines == [
        {'gtin': GTIN, 'pn': '', 'pn_source': '', 'quantity': 100},
        {'gtin': '', 'pn': 'BOLT-1', 'pn_source': 'excel', 'quantity': 7},
        {'gtin': '', 'pn': 'BOLT-1', 'pn_source': 'excel', 'quantity': 8},
    ]


@pytest.mark.parametrize('rows,contains', [
    ([[code('A'), 'PN', 1], [']d2' + code('A'), 'PN', 1]], 'строка 3.*Дубликат'),
    ([[code('A'), 'PN-1', 1], [code('B'), 'PN-2', 1]], 'строка 3.*разные PN'),
    ([[code('A').replace(GTIN, '04640638345219'), 'PN', 1]], 'строка 2.*контрольн'),
    ([['not-a-datamatrix', 'PN', 1]], 'строка 2.*структур'),
    ([[' ', 'PN', 1]], 'строка 2.*Пустой код'),
    ([[None, None, 1]], 'строка 2.*PN'),
    ([[code('A'), 'PN', 0]], 'строка 2.*Количество'),
    ([[123456789, 'PN', 1]], 'строка 2.*текстовую'),
])
def test_receipt_three_column_validation_keeps_row_context(rows, contains):
    with pytest.raises(WarehouseError, match=contains):
        import_xlsx(receipt_three_columns(rows), 'receipt')


def test_receipt_three_column_rejects_formula_km():
    book = openpyxl.load_workbook(io.BytesIO(receipt_three_columns([[code('A'), 'PN', 1]])))
    book['Товары']['A2'] = '=CONCAT("01", "x")'
    out = io.BytesIO()
    book.save(out)
    with pytest.raises(WarehouseError, match='строка 2.*формулы'):
        import_xlsx(out.getvalue(), 'receipt')


def test_admin_import_receipt_three_columns_stores_expected_codes(clients, store):
    a, _ = clients
    raw = code('FROMEXCEL')
    response = a.post('/api/admin/warehouse/documents',
                      headers={'X-Admin-Key': 'test-admin'},
                      data={'kind': 'receipt'},
                      files={'file': ('receipt.xlsx', receipt_three_columns([[raw, 'PN', 100]]))})
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt['kind'] == 'receipt'
    assert receipt['lines'][0]['gtin'] == GTIN
    assert receipt['lines'][0]['quantity'] == 100
    assert len(receipt['expected']) == 1
    assert receipt['expected'][0]['raw_code'] == raw


def flat_datamatrix(rows, headers=None):
    return make_xlsx({'DataMatrix': [headers or ['Полный DM', 'GTIN', 'PN', 'Кол-во', None]] + rows})


def test_receipt_datamatrix_flat_import_with_extra_column_and_unmarked_goods():
    raw = code('FULL20CHARS0000001').replace('\x1d', '')
    second = code('FULL20CHARS0000002').replace('\x1d', '')
    content = flat_datamatrix([
        [raw, int(GTIN), 'PN-1', 100, 8536699008],
        [second, GTIN, 'PN-1', 200, 8536699008],
        [None, None, 'UNMARKED', 7, None],
        [None, None, 'UNMARKED', 8, None],
    ])
    header, lines, expected = import_xlsx(content, 'receipt', ORG, 'Поставка 123', '2026-10-28')
    assert header['number'] == 'Поставка 123'
    assert header['date'] == '2026-10-28'
    assert header['org_inn'] == ORG and header['kind'] == 'receipt'
    assert lines == [
        dict(gtin=GTIN, pn='PN-1', pn_source='excel', quantity=300),
        dict(gtin='', pn='UNMARKED', pn_source='excel', quantity=7),
        dict(gtin='', pn='UNMARKED', pn_source='excel', quantity=8),
    ]
    assert len(expected) == 2
    assert [e['gtin'] for e in expected] == [GTIN, GTIN]
    assert [e['quantity'] for e in expected] == [100, 200]
    assert [e['raw_code'] for e in expected] == [raw, second]


@pytest.mark.parametrize('override', [
    (None, '2026-10-28', ORG),
    ('Накладная', None, ORG),
    ('Накладная', '2026-10-28', None),
])
def test_receipt_datamatrix_requires_number_date_and_organization(override):
    number, date_, org = override
    with pytest.raises(WarehouseError, match='номер, дату'):
        import_xlsx(flat_datamatrix([[code(), GTIN, 'PN', 100]]),
                    'receipt', org, number, date_)


@pytest.mark.parametrize('rows,contains', [
    ([[code('A'), '04646063126927', 'PN', 100]], 'не соответствует'),
    ([[None, GTIN, 'PN', 100]], 'не соответствует'),
    ([[code('A'), GTIN, 'PN', 100], [']d2'+code('A'), GTIN, 'PN', 100]], 'строка 3.*Дубликат'),
    ([[code('A'), GTIN, 'PN1', 100], [code('B'), GTIN, 'PN2', 100]], 'строка 3.*разные PN'),
    ([['INVALID', GTIN, 'PN', 100]], 'структур'),
    ([[None, None, None, 5]], 'PN'),
    ([[code('A'), GTIN, 'PN', 0]], 'Количество'),
])
def test_receipt_datamatrix_rejects_bad_rows_with_sheet_and_line(rows, contains):
    with pytest.raises(WarehouseError, match='DataMatrix, строка 2.*' + contains if 'строка 3' not in contains else contains):
        import_xlsx(flat_datamatrix(rows), 'receipt', ORG, 'Накладная', '2026-10-28')


def test_receipt_datamatrix_rejects_wrong_header_and_fails_closed_without_metadata():
    with pytest.raises(WarehouseError, match='ожидаются столбцы'):
        import_xlsx(flat_datamatrix([[code(), GTIN, 'PN', 1]],
            ['DM', 'GTIN', 'PN', 'Кол-во']), 'receipt', ORG, 'Накладная', '2026-10-28')
    with pytest.raises(WarehouseError, match='Дата документа'):
        import_xlsx(flat_datamatrix([[code(), GTIN, 'PN', 1]]),
                    'receipt', ORG, 'Накладная', 'not-a-date')


def test_admin_receipt_datamatrix_api_requires_explicit_metadata(clients):
    a, _ = clients
    headers = {'X-Admin-Key': 'test-admin'}
    file_content = flat_datamatrix([[code('FLAT'), GTIN, 'PN', 100, 8536699008],
                                    [None, None, 'BOLT', 5, None]])
    url = '/api/admin/warehouse/documents'
    without = a.post(url, headers=headers, data={'kind':'receipt', 'org_inn': ORG},
                     files={'file':('received.xlsx', file_content)})
    assert without.status_code == 422 and 'номер, дату' in without.json()['message']
    response = a.post(url, headers=headers,
                      data={'kind':'receipt', 'org_inn':ORG, 'document_number':'REC-222',
                            'document_date':'2026-10-28'},
                      files={'file':('received.xlsx',file_content)})
    assert response.status_code == 200, response.text
    document = response.json()
    assert document['number'] == 'REC-222' and document['kind'] == 'receipt'
    assert document['lines'][0]['gtin'] == GTIN
    assert len(document['expected']) == 1
    assert len(document['lines']) == 2


def test_template_format_and_invalid_file():
    for kind in ('shipment','receipt'):
        book = openpyxl.load_workbook(io.BytesIO(template(kind)))
        assert book.sheetnames == ['Документ','Товары']
        assert book['Товары'].column_dimensions['B'].number_format == '@'
    with pytest.raises(WarehouseError): import_xlsx(b'not xlsx','shipment')


def test_formula_cells_rejected_and_export_not_formula():
    book = openpyxl.load_workbook(io.BytesIO(workbook()))
    book['Товары']['A2'] = '=1+1'
    stream = io.BytesIO(); book.save(stream)
    with pytest.raises(WarehouseError,match='формулы'):
        import_xlsx(stream.getvalue(),'shipment')
    out = openpyxl.load_workbook(io.BytesIO(make_xlsx({'X':[['PN'],['=DANGEROUS()']]})))
    assert out.active['A2'].data_type == 's'


def test_admin_edit_optimistic_version_and_reopen(store, svc):
    d = document(store)
    add(store, d)
    with pytest.raises(WarehouseError,match='изменён'):
        store.edit(d['id'], d['version'], strict_owner=False)
    checked = asyncio.run(check_document(store, svc, d['id']))
    store.complete(d['id'])
    reopened = store.start(d['id'],reopen=True)
    assert not reopened['can_complete'] and not reopened['check_current']
    assert len(reopened['scans']) == 1


@pytest.fixture
def clients(monkeypatch, store, svc):
    monkeypatch.setattr(main,'warehouse',store)
    monkeypatch.setattr(main,'svc',svc)
    monkeypatch.setattr(main.settings,'admin_key','test-admin')
    return TestClient(main.app), TestClient(main.app)


def test_admin_endpoints_require_header_not_url(clients):
    a,_ = clients
    base = '/api/admin/warehouse'
    for path in ['/documents','/settings','/templates/shipment']:
        assert a.get(base+path).status_code == 403
        assert a.get(base+path+'?key=test-admin').status_code == 403
        assert a.get(base+path,headers={'X-Admin-Key':'test-admin'}).status_code == 200
    assert a.post(base+'/documents/a/start').status_code == 403
    assert a.patch(base+'/documents/a',json={'version':0}).status_code == 403
    assert a.get('/admin/warehouse').status_code == 200
    assert 'test-admin' not in a.get('/admin/warehouse').text


def test_admin_downloads_only_unscanned_receipt_labels(clients, store, svc, monkeypatch):
    import warehouse_labels

    a, _ = clients
    headers = {'X-Admin-Key': 'test-admin'}
    first = code('A' * 20, '93Aa+1')
    rejected = code('B' * 20, '93Aa+2')
    missing = code('C' * 20, '91EE12\x1d92' + 'a' * 44 + '\x1d3040')
    d = document(store, 'receipt', rows=[
        ['PN-1', GTIN, first, 100], ['PN-1', GTIN, rejected, 120], ['PN-1', GTIN, missing, 40],
    ])
    url = f"/api/admin/warehouse/documents/{d['id']}/missing-labels"
    assert a.get(url).status_code == 403
    assert a.get(url, headers=headers).status_code == 409
    add(store, d, first)
    add(store, d, code('B' * 20, '93Bad2'))
    asyncio.run(check_document(store, svc, d['id']))

    labels = []
    render = warehouse_labels.render_label

    def record(full, pn, quantity):
        labels.append((full, pn, quantity))
        return render(full, pn, quantity)

    monkeypatch.setattr(warehouse_labels, 'render_label', record)
    response = a.get(url, headers=headers)
    assert response.status_code == 200, response.text
    assert response.headers['content-type'] == 'application/pdf'
    assert response.headers['cache-control'] == 'no-store'
    assert response.headers['content-disposition'].endswith('.pdf')
    pages = PdfReader(io.BytesIO(response.content)).pages
    assert len(pages) == 1
    assert len(pages[0].images) == 1
    text = pages[0].extract_text()
    assert 'PN-1' in text and missing[:19] in text and missing[19:38] in text
    assert labels == [(missing, 'PN-1', 40)]

    add(store, d, missing)
    assert a.get(url, headers=headers).status_code == 409
    asyncio.run(check_document(store, svc, d['id']))
    assert a.get(url, headers=headers).status_code == 409


def test_missing_receipt_label_requires_crypto_and_encodes_literal_gs(clients, store, svc):
    from datamatrix import radio_label_payload
    from marking_bm_pdf.labels import GS1Matrix

    raw = code('A' * 20, '91EE12\x1d92' + 'x' * 44)
    normalized = radio_label_payload(raw.replace('\x1d', ''))
    assert normalized == raw
    words = GS1Matrix(normalized)._encode_c40(normalized)
    words = words[:words.index(129)]
    assert words[0] == 232 and words.count(232) == 1 and words.count(30) == 2

    a, _ = clients
    d = document(store, 'receipt', rows=[['PN-1', GTIN, raw[:38], 40]])
    asyncio.run(check_document(store, svc, d['id']))
    response = a.get(f"/api/admin/warehouse/documents/{d['id']}/missing-labels",
                     headers={'X-Admin-Key': 'test-admin'})
    assert response.status_code == 422
    assert 'криптохвост' in response.json()['message']


def test_http_import_pn_and_shared_workflow(clients):
    a,b = clients
    headers = {'X-Admin-Key':'test-admin'}
    created = a.post('/api/admin/warehouse/documents', headers=headers,
                     data={'kind':'shipment'},files={'file':('shipment.xlsx',workbook(rows=[['',GTIN,100]]))})
    assert created.status_code == 200, created.text
    d = created.json(); path = '/api/warehouse/documents/' + d['id']
    assert d['lines'][0]['pn_source'] == 'trueapi'
    assert b.get(path).status_code == 404
    assert a.post('/api/admin/warehouse/documents/'+d['id']+'/start',headers=headers).status_code == 200
    assert a.post(path+'/scans',json={'code':code()}).json()['duplicate'] is False
    assert len(b.get(path).json()['scans']) == 1
    assert b.post(path+'/scans',json={'code':']d2'+code()}).json()['duplicate'] is True
    assert b.post(path+'/complete').status_code == 409
    assert b.post(path+'/check').json()['can_complete']
    assert a.post(path+'/complete').json()['status'] == 'completed'
    assert b.post(path+'/scans',json={'code':code('INTRODUCEDQ200')}).status_code == 409
    assert a.get('/api/admin/warehouse/documents/'+d['id']+'/export',headers=headers).status_code == 200


def test_product_info_uses_documented_endpoint_and_chunks():
    calls=[]
    def handler(req):
        import json
        body=json.loads(req.content)
        calls.append((req.url.path,body,req.headers['Authorization']))
        return httpx.Response(200,json={'results':[{'gtin':g,'model':'PN'} for g in body['gtins']]})
    async def scenario():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as http:
            client=TrueApiClient('https://example.invalid',http=http)
            result=await client.product_info([GTIN]*1001,'secret')
            assert len(result)==1001
    asyncio.run(scenario())
    assert [len(c[1]['gtins']) for c in calls]==[1000,1]
    assert calls[0][0]==PRODUCT_INFO_PATH
    assert calls[0][2]=='Bearer secret'


def test_plan_edits_invalidate_check_and_metadata_has_optimistic_revision(store, svc):
    d = document(store)
    add(store,d)
    checked = asyncio.run(check_document(store,svc,d['id']))
    assert checked['can_complete']
    changed = store.edit(d['id'],checked['version'],quantities={GTIN:200},revision=checked['revision'])
    assert not changed['check_current'] and not changed['can_complete']
    with pytest.raises(WarehouseError):
        store.edit(d['id'],changed['version'],quantities={GTIN:0})
    first_edit = store.edit(d['id'],changed['version'],pns={GTIN:'NEW'},revision=changed['revision'])
    with pytest.raises(WarehouseError,match='изменён'):
        store.edit(d['id'],changed['version'],pns={GTIN:'STALE'},revision=changed['revision'])
    assert store.get(d['id'])['lines'][0]['pn'] == 'NEW'


def test_admin_key_unicode_is_rejected_and_token_page_contains_no_key(clients):
    a,_=clients
    assert a.get('/api/admin/warehouse/documents', headers={'X-Admin-Key': 'wrong'}).status_code==403
    assert main._check_admin('неверный ключ') is False
    page=a.get('/admin/token?key=test-admin')
    assert page.status_code==200 and 'test-admin' not in page.text
    assert a.post('/admin/token?key=test-admin', data={'inn':ORG,'uuid':'uuid','signature':'signature'}).status_code==403
    assert a.post('/admin/token',headers={'X-Admin-Key':'test-admin'},data={'inn':ORG,'uuid':'uuid','signature':'signature'}).json()['ok']


def test_admin_session_survives_refresh_and_covers_all_sections(clients):
    a,b = clients
    login = a.post('/api/admin/session',json={'key':'test-admin'})
    assert login.status_code == 200
    cookie = login.headers['set-cookie'].lower()
    assert 'httponly' in cookie and 'samesite=strict' in cookie and 'max-age=28800' in cookie
    assert 'test-admin' not in cookie
    assert a.get('/api/admin/session').status_code == 200
    assert a.get('/api/admin/warehouse/documents').status_code == 200
    assert b.get('/api/admin/warehouse/documents').status_code == 403
    assert a.get('/admin').status_code == 200
    assert a.get('/admin/token').url.path == '/admin'
    assert a.get('/admin/token').url.query == b'section=token'
    r = a.post('/admin/token', headers={'X-Admin-Request':'1'},
               data={'inn':ORG,'uuid':'uuid','signature':'signature'})
    assert r.json()['ok']
    assert a.delete('/api/admin/session',headers={'X-Admin-Request':'1'}).status_code == 200
    assert a.get('/api/admin/warehouse/documents').status_code == 403


def test_cookie_session_requires_csrf_header_for_writes(clients):
    a,_ = clients
    a.post('/api/admin/session',json={'key':'test-admin'})
    for path,method,body in [('/api/admin/warehouse/documents/missing/start','POST',None),
                             ('/api/admin/warehouse/documents/missing','DELETE',{'version':0,'revision':0})]:
        assert a.request(method,path,json=body).status_code == 403
    assert a.post('/admin/token',data={'inn':ORG,'uuid':'uuid','signature':'signature'}).status_code == 403
    assert a.delete('/api/admin/session').status_code == 403
    assert a.get('/api/admin/session').status_code == 200


def test_session_expiration_tampering_and_key_rotation(clients, monkeypatch):
    import admin_auth
    a,_ = clients
    a.post('/api/admin/session',json={'key':'test-admin'})
    value = a.cookies.get(admin_auth.COOKIE_NAME)
    assert admin_auth.valid_session(value,'test-admin')
    assert not admin_auth.valid_session(value+'x','test-admin')
    assert not admin_auth.valid_session('invalid','test-admin')
    assert not admin_auth.valid_session(value,'change-me-in-production')
    monkeypatch.setattr(main.settings,'admin_key','rotated-key')
    assert a.get('/api/admin/session').status_code == 403
    monkeypatch.setattr(main.settings,'admin_key','test-admin')
    expires = int(value.split('.')[0])
    monkeypatch.setattr(admin_auth.time,'time',lambda:expires + 1)
    assert a.get('/api/admin/session').status_code == 403


def test_session_fail_closed_and_https_cookie(clients,monkeypatch):
    a,_ = clients
    assert a.post('/api/admin/session',json={'key':'wrong'}).status_code == 403
    assert a.post('/api/admin/session',json={'key':'неверный ключ'}).status_code == 403
    https = TestClient(main.app,base_url='https://testserver')
    assert '; Secure' in https.post('/api/admin/session',json={'key':'test-admin'}).headers['set-cookie']
    monkeypatch.setattr(main.settings,'admin_key','change-me-in-production')
    assert a.post('/api/admin/session',json={'key':'change-me-in-production'}).status_code == 403


@pytest.mark.parametrize('kind',['shipment','receipt'])
@pytest.mark.parametrize('status',['draft','active','completed'])
def test_admin_document_deletion_hides_and_blocks_operations_but_keeps_history(store,svc,kind,status):
    d = document(store,kind,start=status!='draft')
    if status != 'draft': add(store,d)
    if status == 'completed':
        asyncio.run(check_document(store,svc,d['id']))
        store.complete(d['id'])
    d = store.get(d['id'])
    store.delete(d['id'],d['version'],d['revision'])
    assert not store.list(admin=True) and not store.list()
    with pytest.raises(WarehouseError): store.get(d['id'])
    with pytest.raises(WarehouseError): add(store,d)
    with pytest.raises(WarehouseError): store.start(d['id'],reopen=True)
    with pytest.raises(WarehouseError): store.complete(d['id'])
    with pytest.raises(WarehouseError): store.edit(d['id'],d['version'],pns={GTIN:'PN'})
    with store.connection() as c:
        row=c.execute('SELECT deleted_at FROM warehouse_documents WHERE id=?',(d['id'],)).fetchone()
        assert row['deleted_at']
        if status != 'draft':
            assert c.execute('SELECT count(*) FROM warehouse_scans WHERE document_id=?',(d['id'],)).fetchone()[0] == 1
    assert not WarehouseStore(store.path).list(admin=True)


def test_deletion_rejects_stale_confirmation_and_running_check(store):
    d = document(store)
    add(store,d)
    with pytest.raises(WarehouseError,match='изменён'):
        store.delete(d['id'],d['version'],d['revision'])
    updated=store.get(d['id'])
    check_id,_=store.begin_check(d['id'])
    with pytest.raises(WarehouseError,match='Дождитесь'):
        store.delete(d['id'],updated['version'],updated['revision'])
    store.cancel_check(d['id'],check_id)
    store.delete(d['id'],updated['version'],updated['revision'])


def test_delete_api_requires_admin_and_stops_other_device(clients,store):
    a,b=clients
    d=document(store)
    path='/api/admin/warehouse/documents/'+d['id']
    body={'version':d['version'],'revision':d['revision']}
    assert b.request('DELETE',path,json=body).status_code==403
    a.post('/api/admin/session',json={'key':'test-admin'})
    assert a.request('DELETE',path,json=body).status_code==403
    result=a.request('DELETE',path,json=body,headers={'X-Admin-Request':'1'})
    assert result.status_code==200 and result.json()['deleted']
    public='/api/warehouse/documents/'+d['id']
    assert b.get(public).status_code==404
    assert b.post(public+'/scans',json={'code':code()}).status_code==404
    assert b.post(public+'/check').status_code==404
    assert b.post(public+'/complete').status_code==404
    assert a.get(path).json()['deleted_at']
    assert a.get(path+'/export').status_code==404


def test_document_filters_distinguish_scans_from_launch_status(store):
    draft=document(store,start=False)
    empty=document(store)
    scanned=document(store);add(store,scanned)
    assert {d['id'] for d in store.list(scan_state='unscanned')}=={empty['id']}
    assert {d['id'] for d in store.list(scan_state='scanned')}=={scanned['id']}
    assert {d['id'] for d in store.list(admin=True,status='draft')}=={draft['id']}
    assert not store.list(status='draft')
    assert len(store.list(org_inn=ORG))==2
    assert not store.list(org_inn=ORG2)


def test_admin_search_dates_and_trash_filters(store):
    a=document(store)
    b=document(store,start=False)
    with store.connection(True) as c:
        c.execute("UPDATE warehouse_documents SET number='Тест Альфа',recipient_name='Клиент Бета',date='2026-10-20' WHERE id=?",(a['id'],))
    assert [d['id'] for d in store.list(admin=True,query='КЛИЕНТ бета')]==[a['id']]
    assert [d['id'] for d in store.list(admin=True,query='альфа')]==[a['id']]
    assert len(store.list(admin=True,date_from='2026-10-21',date_to='2026-10-21'))==1
    assert not store.list(admin=True,query="%' OR 1=1 --")
    store.delete(b['id'],b['version'],b['revision'])
    assert [d['id'] for d in store.list(admin=True,trash=True)]==[b['id']]
    assert [d['id'] for d in store.list(trash=True)]==[a['id']]  # worker cannot access trash


@pytest.mark.parametrize('kind',['shipment','receipt'])
@pytest.mark.parametrize('status',['draft','active','completed'])
def test_restore_preserves_scans_and_original_status(store,svc,kind,status):
    d=document(store,kind,start=status!='draft')
    if status!='draft':add(store,d)
    if status=='completed':
        asyncio.run(check_document(store,svc,d['id']));store.complete(d['id'])
    before=store.get(d['id']);store.delete(d['id'],before['version'],before['revision'])
    trashed=store.get(d['id'],include_deleted=True)
    assert not trashed['can_complete']
    with pytest.raises(WarehouseError):store.restore(d['id'],before['version'],before['revision'])
    restored=store.restore(d['id'],trashed['version'],trashed['revision'])
    assert restored['status']==status and restored['scans']==before['scans']
    assert not restored['deleted_at'] and not restored['can_complete']
    assert not store.list(admin=True,trash=True)
    if status=='completed' and kind=='shipment':assert export_shipment(restored)
    with pytest.raises(WarehouseError):store.restore(d['id'],restored['version'],restored['revision'])



@pytest.mark.parametrize('kind', ['shipment', 'receipt'])
def test_archive_completed_without_errors_keeps_scans_history_and_can_restore(store, svc, kind):
    d = document(store, kind)
    add(store, d)
    asyncio.run(check_document(store, svc, d['id']))
    completed = store.complete(d['id'])
    baseline = store.get(d['id'])
    archived = store.archive(d['id'], completed['version'], completed['revision'], completed['number'])
    assert archived['status'] == 'completed' and archived['archived_at']
    assert archived['completed_at'] == completed['completed_at']
    assert archived['scans'] == baseline['scans']
    assert archived['expected'] == baseline['expected']
    assert archived['result'] == baseline['result']
    assert archived['check_current']
    assert not store.list(admin=True, kind=kind)
    assert [r['id'] for r in store.list(admin=True, archived=True, kind=kind)] == [d['id']]
    assert not store.list(archived=True)  # warehouse cannot ask for the admin archive
    assert not store.list(admin=True, trash=True)
    restarted = WarehouseStore(store.path)
    assert restarted.get(d['id'])['archived_at']
    with restarted.connection() as c:
        events = [r['action'] for r in c.execute(
            'SELECT action FROM warehouse_events WHERE document_id=? ORDER BY id', (d['id'],))]
    assert events[-1] == 'archived'
    if kind == 'shipment':
        assert export_shipment(archived)
    with pytest.raises(WarehouseError, match='архив'):
        store.start(d['id'], reopen=True)
    with pytest.raises(WarehouseError, match='архив'):
        store.edit(d['id'], archived['version'], pns={GTIN: 'CHANGE'})
    with pytest.raises(WarehouseError, match='архив'):
        store.delete(d['id'], archived['version'], archived['revision'])
    with pytest.raises(WarehouseError):
        store.archive(d['id'], archived['version'], archived['revision'], archived['number'])
    with pytest.raises(WarehouseError, match='изменён'):
        store.unarchive(d['id'], baseline['version'], baseline['revision'], baseline['number'])
    restored = restarted.unarchive(d['id'], archived['version'], archived['revision'], archived['number'])
    assert restored['status'] == 'completed' and not restored['archived_at']
    assert restored['scans'] == baseline['scans'] and restored['result'] == baseline['result']
    assert restored['check_current']
    assert [r['id'] for r in store.list(admin=True, kind=kind)] == [d['id']]
    with restarted.connection() as c:
        assert c.execute("SELECT action FROM warehouse_events WHERE document_id=? ORDER BY id DESC LIMIT 1",
                         (d['id'],)).fetchone()['action'] == 'unarchived'
    with pytest.raises(WarehouseError, match='не находится'):
        store.unarchive(d['id'], restored['version'], restored['revision'], restored['number'])
    reopened = store.start(d['id'], reopen=True)
    assert reopened['status'] == 'active' and not reopened['check_current']


def test_archive_rejects_incomplete_wrong_number_and_stale_revisions(store, svc):
    d = document(store)
    with pytest.raises(WarehouseError, match='завершённого'):
        store.archive(d['id'], d['version'], d['revision'], d['number'])
    add(store, d)
    failed = asyncio.run(check_document(store, svc, d['id']))
    with pytest.raises(WarehouseError, match='завершённого'):
        store.archive(d['id'], failed['version'], failed['revision'], failed['number'])
    completed = store.complete(d['id'])
    with pytest.raises(WarehouseError, match='точный номер'):
        store.archive(d['id'], completed['version'], completed['revision'], 'WRONG')
    with pytest.raises(WarehouseError, match='изменён'):
        store.archive(d['id'], completed['version'], completed['revision']-1, completed['number'])
    assert not store.get(d['id'])['archived_at']


def test_archive_requires_resolved_issues_and_no_pending_replies(store, svc):
    d = document(store, quantity=200)
    add(store, d)
    checked = asyncio.run(check_document(store, svc, d['id']))
    issue = store.report_issue(d['id'], checked['version'], checked['result_at'], 'Нужно уточнение')
    current = store.get(d['id'])
    store.edit(d['id'], current['version'], quantities={GTIN: 100}, revision=current['revision'])
    asyncio.run(check_document(store, svc, d['id']))
    completed = store.complete(d['id'])
    with pytest.raises(WarehouseError, match='открытых'):
        store.archive(d['id'], completed['version'], completed['revision'], completed['number'])
    store.resolve_issue(d['id'], issue['id'], 'Состав проверен')
    completed = store.get(d['id'])
    assert store.archive(d['id'], completed['version'], completed['revision'], completed['number'])['archived_at']


def test_archiving_is_admin_only_via_api_and_hidden_from_warehouse(clients, store, svc):
    a, b = clients
    h = {'X-Admin-Key': 'test-admin'}
    d = document(store, 'receipt')
    add(store, d)
    asyncio.run(check_document(store, svc, d['id']))
    d = store.complete(d['id'])
    base = '/api/admin/warehouse/documents/' + d['id']
    body = {'version': d['version'], 'revision': d['revision'], 'confirmation': d['number']}
    assert b.post(base + '/archive', json=body).status_code == 403
    assert a.post(base + '/archive', headers=h, json={**body, 'confirmation':'wrong'}).status_code == 422
    assert a.post(base + '/archive', headers=h, json=body).status_code == 200
    assert a.post(base + '/archive', headers=h, json=body).status_code == 409
    assert a.get('/api/admin/warehouse/documents?kind=receipt&archived=true', headers=h).json()['documents'][0]['id'] == d['id']
    assert a.get('/api/admin/warehouse/documents?kind=receipt', headers=h).json()['documents'] == []
    assert b.get('/api/warehouse/documents/' + d['id']).status_code == 404
    assert b.post('/api/warehouse/documents/' + d['id'] + '/scans', json={'code':code()}).status_code == 404
    assert b.get('/api/warehouse/documents?archived=true').json()['documents'] == []
    assert b.post(base + '/unarchive', json=body).status_code == 403
    latest = a.get(base, headers=h).json()
    restored = a.post(base + '/unarchive', headers=h, json={
        'version': latest['version'], 'revision': latest['revision'], 'confirmation': latest['number']})
    assert restored.status_code == 200 and not restored.json()['archived_at']
    assert a.get('/api/admin/warehouse/documents?kind=receipt&archived=true', headers=h).json()['documents'] == []


def failed_check(store,svc):
    d=document(store,quantity=200);add(store,d)
    return asyncio.run(check_document(store,svc,d['id']))


def test_problem_report_is_snapshot_with_operations_and_resolves_explicitly(store,svc):
    d=failed_check(store,svc)
    assert not d['result']['ok']
    issue=store.report_issue(d['id'],d['version'],d['result_at'],'Не хватает товара')
    assert store.get(d['id'])['reported_current_result']
    assert store.list(admin=True,issue_state='open')[0]['id']==d['id']
    assert not store.list(admin=True,issue_state='closed')
    store.delete_scan(d['id'],d['scans'][0]['id'])
    detail=store.issue(d['id'],issue['id'])
    assert detail['snapshot']['scans']==d['scans']
    assert detail['snapshot']['result']==d['result']
    events=store.issue_events(d['id'],issue['id'])['events']
    assert {'created','started','scan_added','check_started','checked','scan_removed','issue_reported'} <= {e['action'] for e in events}
    removed=next(e for e in events if e['action']=='scan_removed')
    assert removed['details']['raw_code']==d['scans'][0]['raw_code']
    with pytest.raises(WarehouseError):store.resolve_issue(d['id'],issue['id'],' ')
    store.resolve_issue(d['id'],issue['id'],'Склад заменил товар')
    assert not store.get(d['id'])['open_issues']
    assert store.list(admin=True,issue_state='closed')[0]['id']==d['id']
    assert store.issue(d['id'],issue['id'])['resolution']=='Склад заменил товар'


def test_report_deduplication_across_devices(store,svc):
    d=failed_check(store,svc)
    with ThreadPoolExecutor(2) as pool:
        reports=list(pool.map(lambda _:WarehouseStore(store.path).report_issue(d['id'],d['version'],d['result_at']),range(2)))
    assert sorted(r['duplicate'] for r in reports)==[False,True]
    assert reports[0]['id']==reports[1]['id']
    assert len(store.issues(d['id']))==1


def test_report_rejects_stale_unchecked_and_successful_results(store,svc):
    d=document(store)
    with pytest.raises(WarehouseError):store.report_issue(d['id'],d['version'],'none')
    add(store,d);ok=asyncio.run(check_document(store,svc,d['id']))
    with pytest.raises(WarehouseError):store.report_issue(d['id'],ok['version'],ok['result_at'])
    store.delete_scan(d['id'],ok['scans'][0]['id'])
    failed=failed_check(store,svc)
    add(store,failed,code('INTRODUCEDQ50'))
    with pytest.raises(WarehouseError):store.report_issue(failed['id'],failed['version'],failed['result_at'])
    fresh=asyncio.run(check_document(store,svc,failed['id']))
    with pytest.raises(WarehouseError):store.report_issue(failed['id'],fresh['version'],failed['result_at'])


def test_successful_recheck_does_not_clear_responsible_attention(store,svc):
    d=failed_check(store,svc)
    report=store.report_issue(d['id'],d['version'],d['result_at'])
    add(store,d,code('INTRODUCEDQ100B'))
    good=asyncio.run(check_document(store,svc,d['id']))
    assert good['can_complete'] and good['open_issues']==1
    assert not store.issue(d['id'],report['id'])['resolved_at']
    restarted=WarehouseStore(store.path)
    assert restarted.get(d['id'])['open_issues']==1


def test_problem_events_paginate_without_duplicates(store,svc):
    d=failed_check(store,svc)
    issue=store.report_issue(d['id'],d['version'],d['result_at'])
    first=store.issue_events(d['id'],issue['id'],limit=3)
    second=store.issue_events(d['id'],issue['id'],before=first['next_before'],limit=3)
    assert len(first['events'])==3
    assert not {e['id'] for e in first['events']} & {e['id'] for e in second['events']}


def test_filter_restore_and_problem_apis(clients,store,svc):
    a,b=clients;h={'X-Admin-Key':'test-admin'}
    d=failed_check(store,svc);path='/api/warehouse/documents/'+d['id'];admin='/api/admin/warehouse/documents/'+d['id']
    assert b.get('/api/warehouse/documents?scan_state=invalid').status_code==422
    assert a.get('/api/admin/warehouse/documents?date_from=2026-10-22&date_to=2026-10-21',headers=h).status_code==422
    report=b.post(path+'/issues',json={'version':d['version'],'result_at':d['result_at'],'message':'Нужна помощь'})
    assert report.status_code==200
    issue=report.json()['id']
    assert b.get(admin+'/issues').status_code==403
    assert b.get(admin+'/issues/'+issue).status_code==403
    assert a.get(admin+'/issues/'+issue,headers=h).json()['snapshot']['scans']==d['scans']
    assert a.get(admin+'/issues/'+issue+'/events',headers=h).json()['events']
    assert b.post(admin+'/issues/'+issue+'/resolve',json={'resolution':'Ок'}).status_code==403
    fresh=store.get(d['id']);store.delete(d['id'],fresh['version'],fresh['revision'])
    trashed=store.get(d['id'],include_deleted=True);body={'version':trashed['version'],'revision':trashed['revision']}
    assert b.post(admin+'/restore',json=body).status_code==403
    assert b.get('/api/warehouse/documents?trash=true').json()['documents']==[]
    assert a.get('/api/admin/warehouse/documents?trash=true&issue_state=open',headers=h).json()['documents'][0]['id']==d['id']
    assert a.post(admin+'/restore',headers=h,json=body).status_code==200
    assert a.post(admin+'/issues/'+issue+'/resolve',headers=h,json={'resolution':'Разобрано'}).status_code==200


def test_receipt_issue_keeps_missing_codes_without_any_true_api_call(store,svc):
    async def forbidden(*args,**kwargs):pytest.fail('Receipt/reporting must stay local')
    svc.client.info=forbidden;svc.client.product_info=forbidden
    d=document(store,'receipt')
    failed=asyncio.run(check_document(store,svc,d['id']))
    report=store.report_issue(d['id'],failed['version'],failed['result_at'],'Ожидаемый товар не приехал')
    detail=store.issue(d['id'],report['id'])
    assert detail['snapshot']['result']['missing'][0]['cis']==scan_data(code())['cis']
    assert detail['snapshot']['expected'][0]['raw_code']==code()
    assert not detail['snapshot']['scans']


def test_return_to_warehouse_preserves_check_and_does_not_block_work(store,svc):
    d=failed_check(store,svc)
    issue=store.report_issue(d['id'],d['version'],d['result_at'])
    add(store,d,code('INTRODUCEDQ100B'))
    checked=asyncio.run(check_document(store,svc,d['id']))
    assert checked['can_complete']
    reply=store.return_to_warehouse(d['id'],issue['id'],'Исправлено, продолжайте','request1')
    after=store.get(d['id'])
    assert after['version']==checked['version'] and after['check_current'] and after['can_complete']
    assert after['status']=='active' and after['open_issues']==0 and after['pending_returns']==1
    assert after['warehouse_replies'][0]['message']=='Исправлено, продолжайте'
    assert store.issue(d['id'],issue['id'])['resolved_at']
    assert store.list()[0]['pending_returns']==1
    # Completing is permitted before anyone acknowledges the reply.
    assert store.complete(d['id'])['status']=='completed'
    with pytest.raises(WarehouseError):store.return_to_warehouse(d['id'],issue['id'],'Ещё один ответ','completed')
    assert store.acknowledge_return(d['id'],reply['id'])['acknowledged']
    assert not store.get(d['id'])['pending_returns']
    assert store.issue(d['id'],issue['id'])['returns'][0]['acknowledged_at']


def test_return_and_ack_survive_restart_and_are_idempotent(store,svc):
    d=failed_check(store,svc);issue=store.report_issue(d['id'],d['version'],d['result_at'])
    first=store.return_to_warehouse(d['id'],issue['id'],'Доберите товар','idempotent1')
    with ThreadPoolExecutor(2) as pool:
        repeated=list(pool.map(lambda _:WarehouseStore(store.path).return_to_warehouse(d['id'],issue['id'],'Доберите товар','idempotent1'),range(2)))
    assert all(r['id']==first['id'] and r['duplicate'] for r in repeated)
    assert len(WarehouseStore(store.path).get(d['id'])['warehouse_replies'])==1
    with pytest.raises(WarehouseError):store.return_to_warehouse(d['id'],issue['id'],'Другой текст','idempotent1')
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda _:WarehouseStore(store.path).acknowledge_return(d['id'],first['id']),range(2)))
    assert not WarehouseStore(store.path).get(d['id'])['warehouse_replies']
    actions=[e['action'] for e in store.issue_events(d['id'],issue['id'])['events']]
    assert actions.count('returned_to_warehouse')==1 and actions.count('warehouse_return_acknowledged')==1


def test_unread_reply_does_not_block_scans_and_can_reply_to_closed_issue(store,svc):
    d=failed_check(store,svc);issue=store.report_issue(d['id'],d['version'],d['result_at'])
    store.resolve_issue(d['id'],issue['id'],'Проверено')
    store.return_to_warehouse(d['id'],issue['id'],'Можно собирать дальше','already_closed')
    add(store,d,code('INTRODUCEDQ100B'))
    assert len(store.get(d['id'])['scans'])==2
    assert store.get(d['id'])['pending_returns']==1
    assert asyncio.run(check_document(store,svc,d['id']))['can_complete']


def test_return_requires_comment_active_document_and_correct_issue(store,svc):
    d=failed_check(store,svc);issue=store.report_issue(d['id'],d['version'],d['result_at'])
    other=document(store)
    with pytest.raises(WarehouseError):store.return_to_warehouse(d['id'],issue['id'],' ','empty')
    with pytest.raises(WarehouseError):store.return_to_warehouse(other['id'],issue['id'],'Текст','wrong_doc')
    with pytest.raises(WarehouseError):store.acknowledge_return(d['id'],'missing')
    fresh=store.get(d['id']);store.delete(d['id'],fresh['version'],fresh['revision'])
    with pytest.raises(WarehouseError):store.return_to_warehouse(d['id'],issue['id'],'Текст','deleted')


def test_return_api_authentication_and_reply_identity(clients,store,svc):
    a,b=clients;h={'X-Admin-Key':'test-admin'}
    d=failed_check(store,svc);issue=store.report_issue(d['id'],d['version'],d['result_at'])
    endpoint='/api/admin/warehouse/documents/'+d['id']+'/issues/'+issue['id']+'/return'
    body={'resolution':'Замените ошибочный КМ','request_id':'test-request'}
    assert b.post(endpoint,json=body).status_code==403
    a.post('/api/admin/session',json={'key':'test-admin'})
    assert a.post(endpoint,json=body).status_code==403  # cookie alone is insufficient for a write
    reply=a.post(endpoint,json=body,headers={'X-Admin-Request':'1'}).json()
    public='/api/warehouse/documents/'+d['id']
    assert b.get(public).json()['warehouse_replies'][0]['id']==reply['id']
    other=document(store)
    assert b.post('/api/warehouse/documents/'+other['id']+'/returns/'+reply['id']+'/acknowledge').status_code==404
    assert b.post(public+'/returns/'+reply['id']+'/acknowledge').status_code==200
    assert not b.get(public).json()['pending_returns']


# Runtime application settings: persisted policies, concurrent admins and API enforcement.
def configure(store, **changes):
    previous = store.application_settings()
    return store.update_settings(previous['revision'], {**previous['values'], **changes})


def test_settings_persist_and_conflicting_admin_cannot_overwrite(store):
    old = store.application_settings()
    updated = configure(store, manual_input=False, receipt_default_org=ORG2)
    restarted = WarehouseStore(store.path)
    assert restarted.application_settings() == updated
    assert restarted.settings_history()[0]['changes']['manual_input'] == {'before': True, 'after': False}
    with pytest.raises(WarehouseError, match='другим администратором'):
        restarted.update_settings(old['revision'], old['values'])
    assert configure(store, manual_input=False)['revision'] == updated['revision']
    with pytest.raises(WarehouseError, match='справочнике'):
        configure(store, receipt_default_org='9999999999')
    assert restarted.application_settings() == updated


@pytest.mark.parametrize('patch', [
    {'shipment_statuses': []}, {'shipment_statuses': ['UNKNOWN']},
    {'shipment_statuses': ['INTRODUCED', 'INTRODUCED']},
    {'verdict_unknown': 'ok'}, {'check_timeout_seconds': 29},
    {'check_timeout_seconds': 541}, {'manual_input': 'false'}, {'invented': True},
    {'receipt_missing_codes_threshold': -1}, {'receipt_missing_codes_threshold': 10001},
    {'receipt_missing_codes_threshold': 1.5}, {'receipt_missing_codes_threshold': True},
])
def test_settings_api_rejects_invalid_values_without_mutation(clients, store, patch):
    a, _ = clients
    old = store.application_settings()
    r = a.put('/api/admin/warehouse/settings', headers={'X-Admin-Key': 'test-admin'},
              json={'revision': old['revision'], 'values': {**old['values'], **patch}})
    assert r.status_code == 422
    assert store.application_settings() == old
    assert store.settings_history() == []


@pytest.mark.parametrize('threshold', [0, 20, 10000])
@pytest.mark.asyncio
async def test_receipt_missing_display_threshold_preserves_check_and_full_result(store, svc, threshold):
    d = document(store, 'receipt')
    checked = await check_document(store, svc, d['id'])
    configure(store, receipt_missing_codes_threshold=threshold)
    current = WarehouseStore(store.path).get(d['id'])
    assert current['runtime_settings']['values']['receipt_missing_codes_threshold'] == threshold
    assert current['result'] == checked['result']
    assert len(current['result']['missing']) == 1
    assert current['check_current'] and not current['can_complete']


def test_settings_session_csrf_and_concurrent_save(clients, store):
    a, b = clients
    path = '/api/admin/warehouse/settings'
    old = store.application_settings()
    body = {'revision': old['revision'], 'values': {**old['values'], 'worker_delete_scans': False}}
    assert a.put(path, json=body).status_code == 403
    assert a.post('/api/admin/session', json={'key': 'test-admin'}).status_code == 200
    assert a.put(path, json=body).status_code == 403
    assert a.put(path, json=body, headers={'X-Admin-Request': '1'}).status_code == 200
    assert b.put(path, json=body, headers={'X-Admin-Key': 'test-admin'}).status_code == 409
    payload = a.get(path).json()
    assert payload['runtime']['revision'] == 1 and payload['history'][0]['revision'] == 1
    assert 'admin_key' not in payload['runtime']['values']


def test_admin_navigation_link_is_hidden_but_direct_admin_page_remains_available(clients):
    client, _ = clients
    for path in ('/', '/warehouse?kind=shipment', '/admin'):
        response = client.get(path)
        assert response.status_code == 200
        assert 'data-mode="admin"' not in response.text
    assert 'id="login"' in client.get('/admin').text


@pytest.mark.asyncio
async def test_runtime_verdict_applies_single_batch_but_never_masks_api_or_structure_errors(store, svc):
    svc.policy_getter = lambda: store.application_settings()['values']
    configure(store, verdict_emitted='error', verdict_applied='warning')
    assert (await svc.scan(code('EMITTED01'))).verdict == 'error'
    batch = await svc.scan_batch([code('EMITTED01'), code('APPLIED01'), 'bad'])
    assert [r.verdict for r in batch] == ['error', 'warning', 'error']
    assert batch[-1].error_category
    configure(store, verdict_emitted='ok')
    assert (await svc.scan(code('EMITTED01'))).verdict == 'ok'
    missing = await svc.scan(code('NOTFOUND01'))
    assert missing.error_category and missing.verdict == 'error'


@pytest.mark.asyncio
async def test_policy_change_invalidates_unshipped_documents_preserves_receipt(store, svc):
    shipped = document(store); add(store, shipped)
    completed = await check_document(store, svc, shipped['id']); store.complete(shipped['id'])
    receipt = document(store, 'receipt'); add(store, receipt)
    await check_document(store, svc, receipt['id'])
    d = document(store); add(store, d, code('APPLIED01'))
    failed = await check_document(store, svc, d['id'])
    assert not failed['result']['ok']
    # A check that started under old rules must not authorize completion after a save.
    check_id, snapshot = store.begin_check(d['id'])
    configure(store, shipment_statuses=['INTRODUCED', 'APPLIED'])
    old_result = {**failed['result'], 'ok': True}
    late = store.finish_check(d['id'], check_id, snapshot['version'], old_result)
    assert not late['check_current'] and not late['can_complete']
    with pytest.raises(WarehouseError):
        store.complete(d['id'])
    checked = await check_document(store, svc, d['id'])
    assert checked['check_current'] and checked['result']['policy']['settings_revision'] == 1
    # APPLIED fixture has a different quantity, so do not loosen quantity matching.
    assert not checked['result']['codes'][0]['errors']
    assert store.get(receipt['id'])['check_current']
    assert store.get(shipped['id'])['status'] == 'active'
    assert not store.get(shipped['id'])['check_current']
    assert len(checked['scans']) == 1


@pytest.mark.asyncio
async def test_feature_switches_enforced_server_side_without_blocking_scans(clients, store, svc):
    a, _ = clients
    d = document(store); add(store, d, code('INTRODUCEDQ50'))
    checked = await check_document(store, svc, d['id'])
    configure(store, report_comment_required=True)
    report = {'version': checked['version'], 'result_at': checked['result_at'], 'message': ''}
    path = '/api/warehouse/documents/' + d['id']
    assert a.post(path + '/issues', json=report).status_code == 422
    report['message'] = 'Недостача'
    issue = a.post(path + '/issues', json=report).json()
    configure(store, report_issues=False, return_to_warehouse=False, worker_delete_scans=False)
    assert a.post(path + '/issues', json=report).status_code == 409
    assert a.delete(path + '/scans/' + checked['scans'][0]['id']).status_code == 409
    admin_path = '/api/admin/warehouse/documents/' + d['id'] + '/issues/' + issue['id'] + '/return'
    assert a.post(admin_path, headers={'X-Admin-Key':'test-admin'}, json={'resolution':'Продолжайте', 'request_id':'settings-test'}).status_code == 409
    assert a.post(path + '/scans', json={'code':code('INTRODUCEDQ50B')}).status_code == 200
    assert len(store.get(d['id'])['scans']) == 2


@pytest.mark.asyncio
async def test_auto_pn_switch_and_default_owner_affect_only_new_documents(store, svc):
    old = document(store)
    configure(store, auto_pn=False, strict_owner_default=False)
    d = document(store, rows=[['', GTIN, 100]])
    assert not d['strict_owner'] and store.get(old['id'])['strict_owner']
    async def forbidden(*args, **kwargs):
        pytest.fail('Product lookup called when automatic PN is disabled')
    svc.client.product_info = forbidden
    add(store, d)
    checked = await check_document(store, svc, d['id'])
    assert checked['lines'][0]['pn'] == ''
    assert checked['can_complete']


@pytest.mark.asyncio
async def test_check_timeout_and_receipt_template_use_saved_settings(clients, store, svc, monkeypatch):
    configure(store, check_timeout_seconds=30, receipt_default_org=ORG2)
    original_timeout, deadlines = asyncio.timeout, []
    def record_timeout(delay):
        deadlines.append(delay)
        return original_timeout(delay)
    monkeypatch.setattr(asyncio, 'timeout', record_timeout)
    d = document(store); add(store, d)
    checked = await check_document(store, svc, d['id'])
    assert 30 in deadlines and checked['can_complete']
    a, _ = clients
    response = a.get('/api/admin/warehouse/templates/receipt', headers={'X-Admin-Key':'test-admin'})
    book = openpyxl.load_workbook(io.BytesIO(response.content))
    metadata = {r[0]:r[1] for r in book['Документ'].iter_rows(min_row=2,values_only=True)}
    assert metadata['ИНН организации'] == ORG2


@pytest.mark.parametrize('kind', ['receipt', 'shipment'])
@pytest.mark.asyncio
async def test_full_invoice_unmarked_rows_survive_restart_without_affecting_check(store, svc, kind):
    marked = ['PN-1', GTIN, code(), 100] if kind == 'receipt' else ['PN-1', GTIN, 100]
    unmarked = [['BOLT', '', '', 5], ['BOLT', None, None, 7]] if kind == 'receipt' else [['BOLT', '', 5], ['BOLT', None, 7]]
    d = document(store, kind, rows=[marked, *unmarked])
    add(store, d)
    restarted = WarehouseStore(store.path)
    assert [(l['pn'], l['quantity']) for l in restarted.get(d['id'])['lines'] if not l['gtin']] == [('BOLT', 5), ('BOLT', 7)]
    checked = await check_document(restarted, svc, d['id'])
    assert checked['can_complete']
    assert checked['result']['rows'] == [dict(gtin=GTIN, required=100, actual=100, remaining=0)]
    restarted.complete(d['id'])
    if kind == 'shipment':
        book = openpyxl.load_workbook(io.BytesIO(export_shipment(restarted.get(d['id']))))
        assert book.active.max_row == 2
        assert book.active['A2'].value == 'PN-1'


@pytest.mark.parametrize('kind', ['receipt', 'shipment'])
@pytest.mark.asyncio
async def test_invoice_without_marked_goods_does_not_invent_scanned_quantity(store, svc, kind):
    rows = [['BOLT', '', '', 7]] if kind == 'receipt' else [['BOLT', '', 7]]
    d = document(store, kind, rows=rows)
    checked = await check_document(store, svc, d['id'])
    assert checked['can_complete'] and checked['result']['rows'] == []
    # No marked GTINs means no scanned KM can be added.
    with pytest.raises(WarehouseError, match='отсутствует в составе документа'):
        add(store, d)
    assert store.get(d['id']) == checked


@pytest.mark.parametrize('kind,rows,reason', [
    ('shipment', [['', '', 5]], 'PN'),
    ('shipment', [['BOLT', '04640638345219', 5]], 'контрольной'),
    ('shipment', [['BOLT', '', 0]], 'Количество'),
    ('receipt', [['BOLT', '', code(), 5]], 'КМ без GTIN'),
])
def test_unmarked_import_does_not_silently_discard_bad_data(kind, rows, reason):
    with pytest.raises(WarehouseError, match=reason):
        import_xlsx(workbook(kind, rows), kind)


def test_worker_number_and_date_filters_combine_without_exposing_hidden_documents(clients, store):
    a, worker = clients
    active = document(store)
    other = document(store)
    draft = document(store, start=False)
    with store.connection(True) as c:
        c.execute("UPDATE warehouse_documents SET number='НКЛ/АБ-123',date='2026-10-20' WHERE id=?", (active['id'],))
        c.execute("UPDATE warehouse_documents SET number='НКЛ/АБ-123',date='2026-10-19' WHERE id=?", (other['id'],))
        c.execute("UPDATE warehouse_documents SET number='НКЛ/АБ-123',date='2026-10-20' WHERE id=?", (draft['id'],))
    path = '/api/warehouse/documents'
    result = worker.get(path, params={'query':'аб-12', 'date_from':'2026-10-20', 'date_to':'2026-10-20', 'org_inn':ORG, 'scan_state':'unscanned'})
    assert result.status_code == 200
    assert [d['id'] for d in result.json()['documents']] == [active['id']]
    assert worker.get(path, params={'query':'Получатель'}).json()['documents'] == []
    assert worker.get(path, params={'query':"%' OR 1=1 --"}).json()['documents'] == []
    assert worker.get(path, params={'date_from':'2026-10-22','date_to':'2026-10-21'}).status_code == 422
    assert worker.get(path, params={'date_from':'invalid'}).status_code == 422



def test_flarp_export_verified_quantity_gs1_and_literal_pn(store, svc):
    d = document(store, rows=[['=PN-FLARP', GTIN, 100]])
    for serial in ['INTRODUCEDQ40', 'INTRODUCEDQ60']:
        add(store, d, ']d2' + code(serial))
    asyncio.run(check_document(store, svc, d['id']))
    d = store.complete(d['id'])
    # Simulate the confirmed PN override used when the physical GTIN differs.
    d['lines'][0]['gtin'] = '04630750320507'
    for scan in d['scans']:
        scan['document_gtin'] = d['lines'][0]['gtin']
    content = export_flarp(d)
    book = openpyxl.load_workbook(io.BytesIO(content))
    assert book.sheetnames == ['Для перегрузки в Flarp']
    assert list(book.active.values) == [
        ('PN', 'Кол-во', 'КМ', 'InvoiceId'),
        ('=PN-FLARP', 40, '01' + GTIN + '21INTRODUCEDQ40', None),
        ('=PN-FLARP', 60, '01' + GTIN + '21INTRODUCEDQ60', None),
    ]
    assert book.active['A2'].data_type == 's'
    assert book.active['B2'].data_type == 'n'
    assert book.active['C2'].data_type == 's'


@pytest.mark.parametrize('change', [
    {'status':'active'}, {'kind':'receipt'}, {'check_current':False},
    {'split_locked':True}, {'checking':True}, {'open_issues':1},
    {'pending_returns':1}, {'gtd_required':True, 'gtd_state':'pending'},
    {'result':{'ok':False}},
])
def test_flarp_export_available_regardless_of_workflow_state(store, svc, change):
    d = document(store); add(store, d)
    asyncio.run(check_document(store, svc, d['id']))
    d = store.complete(d['id'])
    for scan in d['scans']:
        scan['validation'] = {'cis':scan['cis'], 'quantity':100}
    d.update(change)
    assert export_flarp(d)


def test_flarp_export_http_is_admin_only_and_named_per_invoice(clients, store, svc, monkeypatch):
    admin, worker = clients
    d = document(store); add(store, d)
    path = '/api/admin/warehouse/documents/' + d['id'] + '/export-flarp'
    assert worker.get(path).status_code in (401, 403)
    headers = {'X-Admin-Key':'test-admin'}
    asyncio.run(check_document(store, svc, d['id']))
    saved = store.get(d['id'])
    async def no_api(*args):
        raise AssertionError('Flarp export must not call API')
    monkeypatch.setattr(main.svc, 'scan_batch', no_api)
    response = admin.get(path, headers=headers)
    assert store.get(d['id']) == saved
    assert response.status_code == 200
    assert 'Flarp_' in response.headers['Content-Disposition']
    book = openpyxl.load_workbook(io.BytesIO(response.content))
    assert book.active.max_column == 4
    assert book.active.max_row == 2


def test_flarp_export_missing_quantity_or_pn_is_not_silently_omitted(store):
    d = document(store); add(store, d)
    d = store.get(d['id'])
    with pytest.raises(WarehouseError, match='количеств'):
        export_flarp(d)
    d['lines'][0]['pn'] = ''
    with pytest.raises(WarehouseError, match='PN'):
        export_flarp(d)


def test_flarp_export_preserves_twenty_character_serial_and_leading_zero():
    serial = '54kF:ojJpjDecZDAsjFe'
    full = '010464063834953721' + serial + '\x1d91EE12\x1d92crypto'
    scan = dict(scan_data(full), id=1)
    scan['validation'] = {'cis':scan['cis'], 'quantity':25}
    doc = {'lines':[{'gtin':scan['gtin'], 'pn':'PN-1'}], 'scans':[scan]}
    book = openpyxl.load_workbook(io.BytesIO(export_flarp(doc)))
    assert book.active['C2'].value == '010464063834953721' + serial


def test_flarp_export_empty_and_missing_saved_quantity(clients, store, monkeypatch):
    admin, _ = clients
    d = document(store)
    path = '/api/admin/warehouse/documents/' + d['id'] + '/export-flarp'
    headers = {'X-Admin-Key':'test-admin'}
    assert admin.get(path, headers=headers).status_code == 409
    add(store, d)
    async def unavailable(*args):
        raise AssertionError('Export must use saved data even when quantity is missing')
    monkeypatch.setattr(main.svc, 'scan_batch', unavailable)
    response = admin.get(path, headers=headers)
    assert response.status_code == 409
    assert 'количеств' in response.json()['message']


def test_flarp_saved_quantities_from_receipt_and_split_match_exact_codes(store):
    d = document(store, 'receipt'); add(store, d)
    d = store.get(d['id'])
    assert export_flarp(d)
    scan = d['scans'][0]
    d['expected'] = []
    d['kind'] = 'shipment'
    d['splits'] = [{'state':'done', 'expected_codes':[
        {'cis':'01'+GTIN+'21INTRODUCEDQ100', 'quantity':44}]}]
    book = openpyxl.load_workbook(io.BytesIO(export_flarp(d)))
    assert book.active['B2'].value == 44
    d['splits'][0]['expected_codes'][0]['cis'] += 'OTHER'
    with pytest.raises(WarehouseError, match='нет сохранённого количества'):
        export_flarp(d)


def test_flarp_last_result_uses_scan_identity_not_document_total(store, svc):
    d = document(store, quantity=200); add(store, d)
    asyncio.run(check_document(store, svc, d['id']))
    # The successful per-code reading is still useful in an incomplete invoice.
    add(store, d, code('INTRODUCEDQ100B'))
    d = store.get(d['id'])
    assert not d['check_current']
    d['scans'][1]['validation'] = {'cis': d['scans'][1]['cis'], 'quantity':100}
    book = openpyxl.load_workbook(io.BytesIO(export_flarp(d)))
    assert [row[1] for row in list(book.active.values)[1:]] == [100,100]
    # A previous scan with the same code but a different scan ID is not a match.
    d['scans'][0]['id'] = 'replacement-id'
    with pytest.raises(WarehouseError, match='нет сохранённого количества'):
        export_flarp(d)


def test_flarp_export_uses_persisted_scan_time_verification(clients, store, monkeypatch):
    admin, _ = clients
    d = document(store)
    code_data = scan_data(code())
    store.add_scan(d['id'], code_data, verification={'cis':code_data['cis'], 'quantity':100})
    async def unavailable(*args):
        raise AssertionError('No API during export')
    monkeypatch.setattr(main.svc, 'scan_batch', unavailable)
    response = admin.get('/api/admin/warehouse/documents/'+d['id']+'/export-flarp',
                         headers={'X-Admin-Key':'test-admin'})
    assert response.status_code == 200
    book = openpyxl.load_workbook(io.BytesIO(response.content))
    assert book.active['B2'].value == 100
    assert store.get(d['id'])['result'] is None


def test_flarp_invoice_id_from_original_import_repeats_per_code(store, svc):
    from shipment_bulk import import_bulk
    from test_shipment_bulk import excel, row
    imported = import_bulk(store, excel(row(invoice=8356430, quantity=100, number='CODE1')))
    doc_id = imported['results'][0]['document_id']
    d = store.get(doc_id)
    assert d['invoice_id'] == '8356430'
    for serial in ['INTRODUCEDQ40', 'INTRODUCEDQ60']:
        scan = scan_data(code(serial))
        quantity = 40 if serial.endswith('40') else 60
        store.add_scan(doc_id, scan, verification={'cis':scan['cis'], 'quantity':quantity})
    d = store.get(doc_id)
    content = export_flarp(d)
    book = openpyxl.load_workbook(io.BytesIO(content))
    assert [r[3] for r in list(book.active.values)] == ['InvoiceId','8356430','8356430']
    assert book.active['D2'].data_type == 's'
    assert WarehouseStore(store.path).get(doc_id)['invoice_id'] == '8356430'


def test_bulk_flarp_exports_selected_only_without_api_and_deduplicates(clients, store, monkeypatch):
    import zipfile
    admin, worker = clients
    ids = []
    for invoice in ['8356430','8370883','8378056']:
        d = document(store)
        with store.connection(True) as c:
            c.execute('INSERT INTO warehouse_shipment_sources VALUES (?,?,?)',(ORG,invoice,d['id']))
        scan = scan_data(code('INTRODUCEDQ100'+invoice[-4:]))
        store.add_scan(d['id'], scan, verification={'cis':scan['cis'], 'quantity':100})
        ids.append(d['id'])
    async def unavailable(*args):
        raise AssertionError('Bulk export cannot call API')
    monkeypatch.setattr(main.svc, 'scan_batch', unavailable)
    path='/api/admin/warehouse/flarp-export'
    assert worker.post(path,json={'document_ids':ids}).status_code==403
    headers={'X-Admin-Key':'test-admin'}
    selection=[ids[1],ids[0],ids[1]]
    response=admin.post(path,headers=headers,json={'document_ids':selection})
    assert response.status_code==200,response.text
    book=openpyxl.load_workbook(io.BytesIO(response.content))
    assert [r[0] for r in list(book.active.values)]==['InvoiceId','8370883','8356430']
    assert book.active.max_column==2
    assert book.active['B1'].value=='КМ'
    response=admin.post(path,headers=headers,json={'document_ids':selection,'file_format':'zip'})
    assert response.status_code==200
    archive=zipfile.ZipFile(io.BytesIO(response.content))
    assert len(archive.namelist())==len(set(archive.namelist()))==2
    assert [openpyxl.load_workbook(io.BytesIO(archive.read(name))).active['A2'].value
            for name in archive.namelist()]==['8370883','8356430']
    assert all(store.get(key)['status']=='active' for key in ids)


def test_bulk_flarp_rejects_invalid_selection_or_incomplete_data(clients, store):
    admin,_=clients
    path='/api/admin/warehouse/flarp-export';headers={'X-Admin-Key':'test-admin'}
    for body in [{'document_ids':[]},{'document_ids':['x']*201},{'document_ids':['x'],'file_format':'csv'}]:
        assert admin.post(path,headers=headers,json=body).status_code==422
    assert admin.post(path,headers=headers,json={'document_ids':['missing']}).status_code==404
    d=document(store)
    response=admin.post(path,headers=headers,json={'document_ids':[d['id']]})
    assert response.status_code==409
    assert d['number'] in response.json()['message']
    assert 'нет отсканированных КМ' in response.json()['message']


def test_bulk_flarp_does_not_require_quantity_pn_or_completed_status(clients, store):
    admin,_=clients
    d=document(store,rows=[['',GTIN,100]]);add(store,d)
    response=admin.post('/api/admin/warehouse/flarp-export',headers={'X-Admin-Key':'test-admin'},
                        json={'document_ids':[d['id']]})
    assert response.status_code==200
    book=openpyxl.load_workbook(io.BytesIO(response.content))
    assert list(book.active.values)==[('InvoiceId','КМ'),(None,'01'+GTIN+'21INTRODUCEDQ100')]


def test_admin_shipped_flag_hides_preserves_and_can_be_cleared(clients, store, svc):
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    admin,worker=clients
    d=document(store);add(store,d);d=asyncio.run(check_document(store,svc,d['id']))
    path='/api/admin/warehouse/documents/'+d['id']+'/shipped'
    body={'version':d['version'],'revision':d['revision'],'shipped':True}
    assert worker.post(path,json=body).status_code==403
    headers={'X-Admin-Key':'test-admin'}
    response=admin.post(path,headers=headers,json=body)
    assert response.status_code==200
    shipped=response.json()
    assert shipped['shipped_at'] and shipped['status']=='active'
    assert shipped['scans']==d['scans'] and not shipped['deleted_at'] and not shipped['archived_at']
    assert not shipped['warehouse_visible'] and not shipped['can_complete']
    assert not store.list() and not store.list(admin=True)
    assert [item['id'] for item in store.list(admin=True,shipped=True)]==[d['id']]
    assert worker.get('/api/warehouse/documents/'+d['id']).status_code==404
    assert worker.post('/api/warehouse/documents/'+d['id']+'/check').status_code==404
    assert admin.get('/api/admin/warehouse/documents',headers=headers,params={'shipped':'true'}).json()['documents'][0]['id']==d['id']
    assert WarehouseStore(store.path).get(d['id'])['shipped_at']==shipped['shipped_at']
    with pytest.raises(WarehouseError):add(store,d,code('INTRODUCEDQ200'))
    assert admin.post(path,headers=headers,json={**body,'shipped':False}).status_code==409
    response=admin.post(path,headers=headers,json={'version':shipped['version'],'revision':shipped['revision'],'shipped':False})
    assert response.status_code==200 and response.json()['shipped_at'] is None
    assert store.list()[0]['id']==d['id']


def test_shipped_invoice_reimport_cannot_reopen_or_change_scans(store):
    from shipment_bulk import import_bulk
    from test_shipment_bulk import excel,row
    report=import_bulk(store,excel(row(invoice=8356430)))
    key=report['results'][0]['document_id'];d=store.get(key)
    add(store,d);d=store.get(key)
    # Legacy already-shipped records may predate successful API checks.
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET shipped_at=? WHERE id=?',('2026-12-06T10:00:00+00:00',key))
    shipped=store.get(key)
    report=import_bulk(store,excel(row(invoice=8356430,quantity=200)))
    assert report['results'][0]['status']=='skipped'
    assert store.get(key)==shipped
    from warehouse_coordinator import WarehouseCoordinator
    coordinator=WarehouseCoordinator(lambda:store,lambda:None,quiet_seconds=0)
    asyncio.run(coordinator.process(key))
    assert store.get(key)==shipped


def test_shipped_flag_rejects_receipts_and_check_in_progress(store):
    d=document(store,'receipt')
    with pytest.raises(WarehouseError):store.set_shipped(d['id'],d['version'],d['revision'],True)
    d=document(store)
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET check_id=?,check_until=? WHERE id=?',('lease',9999999999,d['id']))
    with pytest.raises(WarehouseError,match='завершения проверки'):
        store.set_shipped(d['id'],d['version'],d['revision'],True)


def test_shipped_completed_document_keeps_exports_and_original_result(store,svc):
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    d=document(store);add(store,d)
    asyncio.run(check_document(store,svc,d['id']));d=store.complete(d['id'])
    shipped=store.set_shipped(d['id'],d['version'],d['revision'],True)
    assert shipped['status']=='completed' and shipped['check_current']
    assert shipped['result']==d['result'] and shipped['completed_at']==d['completed_at']
    assert export_flarp(shipped) and export_shipment(shipped)
    from upd_xml import check_document as check_xml
    check_xml(shipped)


def test_mass_shipped_admin_only_and_atomic_when_one_document_is_locked(clients,store,svc):
    admin,worker=clients
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    docs=[]
    for index in range(2):
        d=document(store);add(store,d,code('INTRODUCEDQ100M'+str(index)))
        asyncio.run(check_document(store,svc,d['id']))
        docs.append(store.complete(d['id']))
    path='/api/admin/warehouse/documents/shipped'
    body={'documents':[{'document_id':d['id'],'version':d['version'],'revision':d['revision']} for d in docs]}
    assert worker.post(path,json=body).status_code==403
    headers={'X-Admin-Key':'test-admin'}
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET check_id=?,check_until=? WHERE id=?',('lease',9999999999,docs[1]['id']))
    response=admin.post(path,headers=headers,json=body)
    assert response.status_code==409
    assert 'Ни одна накладная не изменена' in response.json()['message']
    assert store.get(docs[0]['id'])==docs[0]
    with store.connection(True) as c:
        assert c.execute("SELECT count(*) FROM warehouse_events WHERE action='shipped'").fetchone()[0]==0
        c.execute('UPDATE warehouse_documents SET check_id=NULL,check_until=NULL WHERE id=?',(docs[1]['id'],))
    response=admin.post(path,headers=headers,json=body)
    assert response.status_code==200 and response.json()['marked']==2
    assert not store.list() and not store.list(admin=True)
    assert len(store.list(admin=True,shipped=True))==2


def test_mass_shipped_rejects_stale_receipt_or_duplicate_targets_without_partial_update(clients,store):
    admin,_=clients;headers={'X-Admin-Key':'test-admin'};path='/api/admin/warehouse/documents/shipped'
    a=document(store);b=document(store,'receipt')
    def item(d):return {'document_id':d['id'],'version':d['version'],'revision':d['revision']}
    for targets in [[item(a),item(b)],[item(a),item(a)],[item(a),{**item(a),'document_id':'missing'}]]:
        assert admin.post(path,headers=headers,json={'documents':targets}).status_code>=400
        assert store.get(a['id'])==a
    assert admin.post(path,headers=headers,json={'documents':[]}).status_code==422
    assert admin.post(path,headers=headers,json={'documents':[item(a)]*201}).status_code==422
    assert admin.post(path,headers=headers,json={'documents':[{**item(a),'revision':a['revision']+1}]}).status_code==409


@pytest.mark.parametrize('shipped', [False, True])
def test_flarp_export_retains_confirmed_pn_after_document_gtin_changes(clients, store, svc, monkeypatch, shipped):
    admin, _ = clients
    d = document(store); add(store, d)
    asyncio.run(check_document(store, svc, d['id']))
    saved = store.get(d['id'])
    old_gtin = '04630750320507'
    with store.connection(True) as c:
        c.execute('INSERT INTO warehouse_scan_pn_confirmations VALUES (?,?,?,?,?)',
                  (saved['scans'][0]['id'], d['id'], old_gtin, saved['lines'][0]['pn'], '2026-12-01'))
    if shipped:
        with store.connection(True) as c:
            c.execute("UPDATE warehouse_documents SET shipped_at='2026-12-02' WHERE id=?", (d['id'],))
    before = store.get(d['id'])
    assert before['lines'][0]['pn'] == 'PN-1'
    assert before['lines'][0]['gtin'] != old_gtin
    async def no_api(*args):
        raise AssertionError('Flarp export must use saved scan data')
    monkeypatch.setattr(main.svc, 'scan_batch', no_api)
    path = '/api/admin/warehouse/documents/' + d['id'] + '/export-flarp'
    response = admin.get(path, headers={'X-Admin-Key':'test-admin'})
    assert response.status_code == 200, response.text
    rows = list(openpyxl.load_workbook(io.BytesIO(response.content)).active.values)
    assert rows[1] == ('PN-1', 100, '01'+GTIN+'21INTRODUCEDQ100', None)
    assert store.get(d['id']) == before
    stale = store.get(d['id'])
    stale['lines'][0]['pn'] = 'DIFFERENT-PN'
    with pytest.raises(WarehouseError, match='PN'):
        export_flarp(stale)


def test_receipt_work_status_and_discrepancy_flag_survive_restart(store,svc):
    d=document(store,'receipt')
    ident=d['id']
    assert d['receipt_state']=='receipt_pending'
    assert [r['id'] for r in store.list(kind='receipt',receipt_state='receipt_pending')]==[ident]
    d=store.set_receipt_requires_scanning(ident,True,version=d['version'],revision=d['revision'])
    assert d['receipt_state']=='receipt_needs_scanning'
    assert not d['can_complete']
    assert [r['id'] for r in store.list(kind='receipt',receipt_state='receipt_needs_scanning')]==[ident]
    store=WarehouseStore(store.path)
    d=store.get(ident)
    assert d['receipt_requires_scanning']
    d=store.set_receipt_requires_scanning(ident,False,version=d['version'],revision=d['revision'])
    assert d['receipt_state']=='receipt_pending'
    add(store,d)
    d=store.get(ident)
    assert d['receipt_state']=='receipt_in_progress'
    d=store.set_receipt_requires_scanning(ident,True,version=d['version'],revision=d['revision'])
    assert d['receipt_state']=='receipt_needs_scanning'
    checked=asyncio.run(check_document(store,svc,ident))
    assert checked['can_complete'] and checked['receipt_requires_scanning']
    done=store.complete(ident)
    assert done['receipt_state']=='receipt_completed' and not done['receipt_requires_scanning']
    assert store.list(kind='receipt')==[]


def test_receipt_flag_is_not_available_for_shipments_or_stale_revision(store):
    d=document(store,'shipment')
    with pytest.raises(WarehouseError):
        store.set_receipt_requires_scanning(d['id'],True,version=d['version'],revision=d['revision'])
    d=document(store,'receipt')
    with pytest.raises(WarehouseError):
        store.set_receipt_requires_scanning(d['id'],True,version=d['version'],revision=d['revision']+1)
    add(store,d)
    current=store.get(d['id'])
    store.delete_scan(d['id'],current['scans'][0]['id'])
    assert store.get(d['id'])['receipt_state']=='receipt_in_progress'


def test_admin_delete_all_scans_is_atomic_scoped_and_versioned(clients, store, svc):
    admin, worker = clients
    headers = {'X-Admin-Key': 'test-admin'}
    first, other = document(store, quantity=200), document(store)
    one = add(store, first, code('INTRODUCEDQ100A'))['scan']
    two = add(store, first, code('INTRODUCEDQ100B'))['scan']
    add(store, other, code('INTRODUCEDQ100C'))
    checked = asyncio.run(check_document(store, svc, first['id']))
    url = '/api/admin/warehouse/documents/' + first['id'] + '/scans'
    body = {key: checked[key] for key in ('version', 'revision')}
    assert worker.request('DELETE', url, json=body).status_code == 403
    assert admin.request('DELETE', url, headers=headers,
                         json={**body, 'revision': body['revision'] + 1}).status_code == 409
    assert len(store.get(first['id'])['scans']) == 2
    response = admin.request('DELETE', url, headers=headers, json=body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result['scans'] == [] and not result['check_current'] and not result['can_complete']
    assert result['version'] == checked['version'] + 1
    assert result['lines'] == checked['lines']
    assert len(store.get(other['id'])['scans']) == 1
    with store.connection() as c:
        events = c.execute("SELECT actor,details FROM warehouse_events WHERE document_id=? AND action='scan_removed'",
                           (first['id'],)).fetchall()
    import json
    assert {json.loads(e['details'])['id'] for e in events} == {one['id'], two['id']}
    assert all(e['actor'] == 'admin' for e in events)
    add(store, other, code('INTRODUCEDQ100A'))


def test_admin_delete_all_scans_blocks_completed_documents(store, svc):
    doc = document(store)
    add(store, doc)
    asyncio.run(check_document(store, svc, doc['id']))
    completed = store.complete(doc['id'])
    with pytest.raises(WarehouseError):
        store.delete_all_scans(doc['id'], completed['version'], completed['revision'])
    assert len(store.get(doc['id'])['scans']) == 1
