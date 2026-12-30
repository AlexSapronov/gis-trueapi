"""Restart-safe XML streams for the accounting system.

Each stream publishes immutable generations independently. Legacy two-file
publications and their inventory checkpoints remain readable after migration.
"""
from __future__ import annotations

from tools.accounting_calendar import FIRST_AUDIT, PAUSE_END, paused
from local_work import run_local
from operation_diagnostics import timed_async, safe_failure, operation_id, LOG as OPERATION_LOG

import asyncio
from contextlib import contextmanager, closing
from datetime import datetime, timedelta, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import re
import shutil
import sqlite3
import time
from uuid import uuid4
from zoneinfo import ZoneInfo
import xml.etree.ElementTree as ET

from accounting_trueapi import ExportError, InventoryClient
from datamatrix import pack_quantity, canonical_full, parse
from gtd import interpret_gtd_record
from service import _pair_info_records, _info_record_gtin_matches
from models import ErrorCategory
from trueapi import TrueApiError

FILES = ('inventory.xml', 'scans.xml')
LOG = logging.getLogger(__name__)


def xml_filename(role, at):
    prefix = {'inventory.xml': 'TRS', 'scans.xml': 'BCIB'}[role]
    timestamp = datetime.fromisoformat(at.replace('Z', '+00:00'))
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    stamp = timestamp.astimezone(ZoneInfo('Europe/Moscow')).strftime('%Y%m%d%H%M')
    return f'{prefix}_{stamp}.xml'


def utc_now():
    return datetime.now(timezone.utc)


def sync_directory(path):
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def positive(value):
    if isinstance(value, bool):
        return None
    if re.fullmatch(r'[0-9]+', str(value)) and 0 < int(value) <= 2147483647:
        return int(value)
    return None


def code38(value):
    """Add GS1 AIs to normalized storage keys; never cut or pad a serial."""
    value = str(value or '')
    if re.fullmatch(r'01[0-9]{14}21[!-~]{20}', value):
        return value
    if re.fullmatch(r'[0-9]{14}[!-~]{20}', value):
        return '01' + value[:14] + '21' + value[14:]
    parsed = parse(canonical_full(value))
    result = parsed.api_cis
    if result and re.fullmatch(r'01[0-9]{14}21[!-~]{20}', result):
        return result
    raise ExportError('КМ нельзя представить 38 символами без изменения идентификатора: ' + value[:80])


def declaration(info):
    number = (info.get('declaration') or {}).get('declarationRegNumber')
    if number:
        return str(number)
    number = ((info.get('specialAttributes') or {}).get('approvementDocument') or {}).get('declarationRegNumber')
    if number:
        return str(number)
    numbers = info.get('declarationRegistrationNumbers')
    if isinstance(numbers, str) and numbers.startswith('['):
        try:
            numbers = json.loads(numbers)
        except ValueError:
            pass
    if isinstance(numbers, list):
        if len(set(numbers)) > 1:
            raise ExportError('Для одного КМ ЧЗ вернул несколько номеров ГТД')
        return str(numbers[0]) if numbers else ''
    return str(numbers or '')


def local_snapshot(store, include_parents=True, since=None, shipments_only=False, active_only=False):
    """Retain history for inventory; BCIB uses only current scan membership."""
    with store.connection() as c:
        documents = {r['id']: dict(r) for r in c.execute('''SELECT d.id,d.org_inn,d.recipient_inn,d.kind,d.deleted_at,s.invoice_id
            FROM warehouse_documents d LEFT JOIN warehouse_shipment_sources s ON s.document_id=d.id''')}
        scans = {}
        if not active_only:
            for event in c.execute("""SELECT document_id,action,details,created_at FROM warehouse_events
                    WHERE action IN ('scan_added','scan_removed','scan_removed_for_gtd_split') ORDER BY id"""):
                record = json.loads(event['details'])
                if event['action'] == 'scan_removed_for_gtd_split':
                    record = record.get('scan', {})
                if record.get('id'):
                    scans.setdefault(record['id'], {}).update(record, document_id=event['document_id'])
        active_ids = set()
        for row in c.execute('SELECT * FROM warehouse_scans'):
            active_ids.add(row['id'])
            scans.setdefault(row['id'], {}).update(dict(row))
        evidence = {}
        quantities = {}

        def remember_quantity(scan_id, at, detail):
            api = detail.get('api') or detail
            info = api.get('raw_api') or {}
            quantity = (positive(detail.get('quantity')) or positive(api.get('quantity_in_pack'))
                        or positive(info.get('quantityInPack')))
            if quantity and at >= quantities.get(scan_id, ('', 0))[0]:
                quantities[scan_id] = (at, quantity)

        for row in c.execute('SELECT result,created_at FROM warehouse_checks ORDER BY created_at,id'):
            for item in json.loads(row['result']).get('codes', []):
                if item.get('scan_id'):
                    remember_quantity(item['scan_id'], row['created_at'], item)
                    evidence[item['scan_id']] = (row['created_at'], item)
        for row in c.execute('SELECT scan_id,result,checked_at FROM warehouse_scan_verifications'):
            remember_quantity(row['scan_id'], row['checked_at'], json.loads(row['result']))
            if row['checked_at'] >= evidence.get(row['scan_id'], ('', {}))[0]:
                evidence[row['scan_id']] = (row['checked_at'], json.loads(row['result']))
        confirmations = {r['scan_id']: dict(r) for r in c.execute('SELECT * FROM warehouse_scan_pn_confirmations')}
        lines = {(r['document_id'], r['gtin']): r['pn'] for r in c.execute('SELECT document_id,gtin,pn FROM warehouse_lines')}
        parent = {}
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if include_parents and 'division_operations' in tables:
            for row in c.execute('SELECT source,new_code,pn FROM division_operations WHERE new_code IS NOT NULL'):
                child, source = code38(row['new_code']), code38(row['source'])
                if child in parent and parent[child]['code'] != source:
                    raise ExportError('Неоднозначный родитель разделённого КМ')
                parent[child] = {'code': source, 'pn': row['pn']}
        # Also covers pre-migration external KM Split operations retained by GIS.
        for row in c.execute('SELECT source_cis,expected_codes FROM warehouse_splits') if include_parents else []:
            for item in json.loads(row['expected_codes']):
                if item.get('role') == 'source':
                    continue
                raw = item.get('cis') or item.get('code')
                if raw:
                    child, source = code38(raw), code38(row['source_cis'])
                    if child != source:
                        parent.setdefault(child, {'code': source, 'pn': ''})
        records = []
        for scan_id, scan in scans.items():
            doc = documents.get(scan.get('document_id'))
            if not doc or (shipments_only and doc['kind'] != 'shipment'):
                continue
            active_scan = scan_id in active_ids and not doc['deleted_at']
            if active_only and not active_scan:
                continue
            if since and scan.get('scanned_at', '') < since.isoformat():
                continue
            code = code38(scan.get('full_code') or scan.get('raw_code') or scan.get('cis'))
            detail = evidence.get(scan_id, ('', {}))[1]
            api = detail.get('api') or detail
            info = api.get('raw_api') or {}
            confirmation = confirmations.get(scan_id, {})
            pn = confirmation.get('pn') or scan.get('confirmed_pn') or lines.get((doc['id'], confirmation.get('document_gtin') or scan.get('gtin')), '')
            quantity = quantities.get(scan_id, ('', None))[1]
            records.append(dict(code=code, quantity=quantity, pn=pn, info=info,
                status=info.get('status') or detail.get('status') or api.get('status'),
                org_inn=doc['org_inn'], recipient_inn=doc['recipient_inn'], kind=doc['kind'],
                active_scan=active_scan,
                invoice_id=doc['invoice_id'] or '', scanned_at=scan.get('scanned_at') or '',
                checked_at=evidence.get(scan_id, ('', {}))[0]))
        return records, parent


def _find_auth_job(cutoff, inn, store):
    with store.connection() as c:
        existing = c.execute("""SELECT id FROM gis_signer_jobs WHERE inn=?
            AND state IN ('queued','leased','signing') AND created_at>=? ORDER BY created_at DESC LIMIT 1""",
            (inn, cutoff)).fetchone()
    return existing

def _expire_auth_job(job_id, store):
    with store.connection(True) as c:
        c.execute("""UPDATE gis_signer_jobs SET state='failed',error='Истекло ожидание подписи XML-выгрузки',
            lease=NULL,lease_until=NULL WHERE id=? AND state IN ('queued','leased')""", (job_id,))

async def refresh_with_signer(store, service, inn, *, timeout=180, poll=2):
    """Use the existing auth queue; the Windows signer still owns the key."""
    cutoff = (utc_now() - timedelta(seconds=timeout)).isoformat()
    existing = await run_local(_find_auth_job, cutoff, inn, store)
    if existing:
        job_id = existing['id']
    else:
        challenge = await service.auth_challenge(inn)
        job_id = (await run_local(store.signer_job_create, inn, challenge['uuid'], challenge['data']))['id']
    deadline = time.monotonic() + timeout
    while True:
        job = (await run_local(store.signer_job_get, job_id))
        if job['state'] == 'done':
            return await run_local(service._org_token, inn)
        if job['state'] == 'failed':
            raise ExportError(f'Подписант не обновил токен ЧЗ для ИНН {inn}: ' + job['error'])
        if time.monotonic() >= deadline:
            await run_local(_expire_auth_job, job_id, store)
            raise ExportError(f'Нет ответа Windows-подписанта для ИНН {inn}. Запустите подписант и повторите выгрузку.')
        await asyncio.sleep(poll)


def _registered_boxes(store, numbers):
    """Only confirmed local manifests. A numeric string alone is not proof of a KITU."""
    if not numbers:
        return {}
    boxes = {}
    with store.connection() as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='kitu_batches'").fetchone():
            return {}
        for row in db.execute("""SELECT DISTINCT b.id, b.body FROM json_each(?) n
                JOIN kitu_claims c ON c.code=n.value JOIN kitu_batches b ON b.id=c.batch
                WHERE b.state='done'""", (json.dumps(sorted(numbers)),)):
            for unit in json.loads(row['body'])['aggregationUnits']:
                number = unit['unitSerialNumber']
                if number in numbers:
                    boxes[number] = unit['sntins']
    return boxes


async def _inventory_units(store, rows, inn, api, client):
    """Expand transport IDs before code38. Child status, owner and quantity are checked by collect."""
    boxes = set()
    direct = []
    for row in rows:
        number = row.get('requestedCis') or row.get('cis')
        if (any(row.get(field) == 'BOX' for field in ('packageType', 'extendedPackageType', 'generalPackageType'))
                or re.fullmatch(r'[0-9]{24}(?:[0-9]{2})?', str(number or ''))):
            if not number:
                raise ExportError('В отчёте ЧЗ отсутствует номер КИТУ')
            boxes.add(number)
        else:
            direct.append(row)
    if not boxes:
        return direct
    contents = await run_local(_registered_boxes, store, boxes)
    unknown = sorted(boxes - contents.keys())
    for offset in range(0, len(unknown), 1000):
        batch = unknown[offset:offset+1000]
        paired = _pair_info_records(await api(inn, lambda token: client.info(batch, token)), batch)
        for number in batch:
            record = paired.get(number) or {}
            info = record.get('cisInfo') or {}
            children = info.get('child') or info.get('cisChildren')
            if (record.get('errorCode') or record.get('errorMessage')
                    or info.get('status') not in ('FORMED', 'INTRODUCED')
                    or not isinstance(children, list)):
                raise ExportError('ЧЗ не подтвердил состав КИТУ: ' + number)
            contents[number] = children
    # Keep the original inventory rows (including declarations) ahead of synthetic candidates.
    for number, children in contents.items():
        if not children or not all(isinstance(c, str) and c for c in children):
            raise ExportError('Неполный состав КИТУ: ' + number)
        direct.extend({'requestedCis': child} for child in children)
    return direct


async def collect(store, service, organizations, groups, *, mock=False, inventory_client=None, now=None, auth_refresh=None, scan_organizations=None, strict_external_receipts=False):
    now = now or utc_now()
    scans, parents = await run_local(local_snapshot, store)
    if scan_organizations is not None:
        allowed = set(scan_organizations)
        scans = [scan for scan in scans if scan['org_inn'] in allowed]
    inns = list(organizations)
    if not inns:
        raise ExportError('Не настроены организации для выгрузки')
    tokens = {}
    for inn in inns:
        if not (await run_local(service.tokens.get, inn)) and auth_refresh:
            await auth_refresh(inn)
        tokens[inn] = await run_local(service._org_token, inn)

    async def api(inn, request):
        try:
            return await request(tokens[inn])
        except TrueApiError as exc:
            if (exc.status != 401 and exc.category not in (ErrorCategory.TOKEN_INVALID, ErrorCategory.UNAUTHORIZED)) or not auth_refresh:
                raise
            tokens[inn] = await auth_refresh(inn)
            return await request(tokens[inn])
    candidates, metadata, buyers = set(), {}, {}
    scanned_codes = {s['code'] for s in scans}
    warnings = []
    for scan in sorted(scans, key=lambda s: (s['checked_at'], s['scanned_at'])):
        code = scan['code']
        candidates.add(code)
        previous = metadata.setdefault(code, {})
        previous.update({k: v for k, v in scan.items() if v not in (None, '', {})})
        if scan['kind'] == 'shipment' and scan['recipient_inn']:
            buyers.setdefault(code, set()).add(scan['recipient_inn'])
    inventory_client = inventory_client or InventoryClient(service.client)
    for inn, token in tokens.items():
        owned = [] if mock else await api(inn, lambda token: inventory_client.owned(inn, token, groups))
        for info in await _inventory_units(store, owned, inn, api, service.client):
            code = code38(info.get('requestedCis') or info.get('cis'))
            candidates.add(code)
            metadata.setdefault(code, {}).setdefault('org_inn', inn)
            metadata[code]['owned'] = True
            metadata[code].setdefault('inventory_info', info)
    # Ancestors are queried for declaration inheritance, not automatically exported.
    ancestry = set(candidates)
    for code in list(candidates):
        seen = set()
        while code in parents:
            if code in seen:
                raise ExportError('Циклическая связь родителей разделённых КМ')
            seen.add(code)
            code = parents[code]['code']
            ancestry.add(code)
    infos = {}
    grouped = {}
    for code in sorted(ancestry):
        inn = metadata.get(code, {}).get('org_inn')
        inn = inn if inn in tokens else inns[0]
        grouped.setdefault(inn, []).append(code)
    for inn, codes in grouped.items():
        token = tokens[inn]
        for offset in range(0, len(codes), 1000):
            batch = codes[offset:offset + 1000]
            paired = _pair_info_records(await api(inn, lambda token: service.client.info(batch, token)), batch)
            if set(paired) != set(batch):
                raise ExportError('ЧЗ вернул неполные сведения о кодах; выгрузка не опубликована')
            for code, record in paired.items():
                if record.get('errorCode') or record.get('errorMessage'):
                    if service._info_error_category(record) == ErrorCategory.KM_NOT_FOUND:
                        infos[code] = {'status': 'NOT_FOUND'}
                        warnings.append('КМ не зарегистрирован в ЧЗ: ' + code)
                        continue
                    raise ExportError('ЧЗ не вернул актуальные сведения о КМ ' + code)
                info = record.get('cisInfo')
                if not isinstance(info, dict) or not info.get('status') or not _info_record_gtin_matches(record, code):
                    raise ExportError('В ответе ЧЗ отсутствует статус или некорректен GTIN КМ ' + code)
                if info['status'] == 'INTRODUCED' and info.get('quantityInPack') not in (None, '') and not positive(info['quantityInPack']):
                    raise ExportError('ЧЗ вернул некорректное количество для КМ ' + code)
                infos[code] = {**info, 'quantityInPack': pack_quantity(info)}
            missing_dt = [code for code in batch if infos[code]['status'] != 'NOT_FOUND' and not declaration(infos[code])]
            if missing_dt:
                short = _pair_info_records(await api(inn, lambda token: service.client.short_info(missing_dt, token)), missing_dt, short=True)
                for code, record in short.items():
                    details = interpret_gtd_record(record, code, code[2:16])
                    if details.get('gtin') != code[2:16]:
                        raise ExportError('В ответе ЧЗ по ГТД указан другой GTIN КМ ' + code)
                    if details.get('declaration_number'):
                        infos[code]['declaration'] = {'declarationRegNumber': details['declaration_number']}
    # Product cards supplement PN; a single model per GTIN is required.
    gtins = sorted({code[2:16] for code in candidates})
    models = {}
    for offset in range(0, len(gtins), 1000):
        for product in await api(inns[0], lambda token: service.client.product_info(gtins[offset:offset + 1000], token)):
            if isinstance(product.get('model'), str) and product['model'].strip():
                models.setdefault(product.get('gtin'), set()).add(product['model'].strip())
    return await run_local(build_export_rows, candidates, infos, metadata, tokens, buyers,
                           scanned_codes, parents, models, warnings, scans, now, strict_external_receipts)


def build_export_rows(candidates, infos, metadata, tokens, buyers, scanned_codes,
                      parents, models, warnings, scans, now, strict_external_receipts=False):
    active_receipts = {s['code'] for s in scans if s['kind'] == 'receipt' and s['active_scan']}
    shipment_codes = {s['code'] for s in scans if s['kind'] == 'shipment'}
    inventory = []
    for code in sorted(candidates):
        info, saved = infos[code], metadata.get(code, {})
        if info['status'] != 'INTRODUCED':
            continue
        owner = info.get('ownerInn')
        if owner and owner not in tokens and owner in buyers.get(code, set()):
            continue  # already transferred to this shipment's buyer
        if saved.get('owned') and owner and owner not in tokens and code not in scanned_codes:
            continue
        external = bool(owner and owner not in tokens)
        if external and code not in active_receipts and code not in shipment_codes:
            continue  # removed/deleted receipt alone is not evidence of physical stock
        external_receipt = external and code in active_receipts
        quantity = positive(info.get('quantityInPack'))
        if external_receipt and quantity is None:
            if strict_external_receipts:
                raise ExportError('ЧЗ не вернул актуальное количество принятого КМ стороннего владельца: ' + code)
            warnings.append('Нет актуального количества принятого КМ стороннего владельца: ' + code)
        quantity = quantity or saved.get('quantity') or 1
        # Prefer fresh information along the entire split chain over historical evidence.
        chain, seen, node = [], set(), code
        while True:
            if node in seen:
                raise ExportError('Циклическая связь разделённых КМ')
            chain.append(node)
            seen.add(node)
            if node not in parents:
                break
            node = parents[node]['code']
        number = next((value for node in chain if (value :=
            declaration(infos.get(node, {})) or declaration(metadata.get(node, {}).get('inventory_info') or {}))), '')
        if not number:
            number = next((value for node in chain if (value :=
                declaration(metadata.get(node, {}).get('info') or {}))), '')
            if external_receipt and number:
                warnings.append('Актуальный ГТД не получен; сохранён ранее известный ГТД КМ: ' + code)
        choices = models.get(code[2:16], set())
        pn = next(iter(choices)) if len(choices) == 1 else saved.get('pn') or parents.get(code, {}).get('pn') or ''
        inventory.append(dict(Code=code, QuantityInPack=quantity, DeclarationNumber=number, GTIN=code[2:16], PN=pn))
    for field, label in (('DeclarationNumber', 'ГТД'), ('PN', 'PN')):
        missing = sum(not row[field] for row in inventory)
        if missing:
            warnings.append(f'КМ без доступного значения {label}: {missing}. Поле оставлено пустым.')
    scan_rows, scan_warnings = recent_scan_rows(scans, now, infos)
    return inventory, scan_rows, sorted(set(warnings + scan_warnings))


def recent_scan_rows(scans, now, infos=None):
    recent = {}
    warnings = []
    infos = infos or {}
    cutoff = now - timedelta(days=3)
    for scan in scans:
        if scan['kind'] != 'shipment' or not scan['active_scan']:
            continue
        try:
            scanned = datetime.fromisoformat(scan['scanned_at'].replace('Z', '+00:00'))
        except ValueError:
            raise ExportError('У скана отсутствует корректная дата') from None
        if not cutoff <= scanned <= now:
            continue
        if not scan['invoice_id']:
            warnings.append('Скан отгрузки пропущен: нет исходного InvoiceId: ' + scan['code'])
            continue
        key = (scan['code'], scan['invoice_id'])
        row = dict(Code=scan['code'], QuantityInPack=positive(infos.get(scan['code'], {}).get('quantityInPack')) or scan['quantity'] or 1, InvoiceId=scan['invoice_id'])
        if key not in recent or scan['scanned_at'] > recent[key][0]:
            recent[key] = (scan['scanned_at'], row)
    return [recent[k][1] for k in sorted(recent)], sorted(set(warnings))


async def collect_scans(store, now):
    scans, _ = await run_local(local_snapshot, store, include_parents=False,
                                       since=now - timedelta(days=3), shipments_only=True, active_only=True)
    return await run_local(recent_scan_rows, scans, now)


def xml_bytes(kind, rows, run_id, at, full=False):
    attrs = {'SchemaVersion': '1', 'RunId': run_id, 'GeneratedAt': at}
    if kind == 'Inventory':
        attrs['Mode'] = 'full' if full else 'delta'
    else:
        attrs['PeriodFrom'] = (datetime.fromisoformat(at) - timedelta(days=3)).isoformat()
        attrs['PeriodTo'] = at
    attrs['Count'] = str(len(rows))
    root = ET.Element(kind, attrs)
    for row in rows:
        item = ET.SubElement(root, 'Item')
        for key, value in row.items():
            text = str(value)
            if any(ord(char) < 32 and char not in '\t\n\r' for char in text):
                raise ExportError('Недопустимый для XML символ в поле ' + key)
            ET.SubElement(item, key).text = text
    ET.indent(root)
    return ET.tostring(root, encoding='utf-8', xml_declaration=True)


def next_workday_export(candidate, now):
    """Clamp a regular export to weekdays 08:00–18:00 Moscow (last slot 18:00)."""
    candidate = max(candidate, now)
    if paused(candidate):
        candidate = PAUSE_END
    local = datetime.fromtimestamp(candidate, ZoneInfo('Europe/Moscow'))
    opening = local.replace(hour=8, minute=0, second=0, microsecond=0)
    # The scheduler polls every ten seconds; allow the whole 18:00 minute.
    closing = opening.replace(hour=18, minute=1)
    if local.weekday() < 5 and opening <= local < closing:
        return local.timestamp()
    if local >= closing or local.weekday() >= 5:
        opening += timedelta(days=1)
    while opening.weekday() >= 5 or paused(opening.timestamp()):
        opening += timedelta(days=1)
    return opening.timestamp()


class AccountingExporter:
    def _last_attempt(self):
        with self.db() as db:
            attempted = db.execute('SELECT attempted FROM state').fetchone()[0]
        return attempted

    def _record_run_failure(self, exc):
        with self.db() as db:
            db.execute('UPDATE state SET error=? WHERE id=1', (str(exc)[:2000],))

    def __init__(self, store_getter, service_getter, folder, organizations, groups, *, enabled=True, mock=False, interval=3600, signer_enabled=False, kind='both', aligned=False, daily_full=False, workdays_only=False):
        self.store_getter, self.service_getter = store_getter, service_getter
        self.folder = Path(folder)
        self.organizations, self.groups = organizations, groups
        self.enabled, self.mock, self.interval = enabled, mock, interval
        self.signer_enabled = signer_enabled
        self.aligned, self.daily_full = aligned, daily_full
        self.workdays_only = workdays_only
        if kind not in ('both', 'inventory', 'scans'):
            raise ValueError('Неизвестный вид выгрузки')
        self.kind = kind
        self.task = None
        self.manual_task = None

    @contextmanager
    def db(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.folder / '.state.sqlite3', timeout=15)) as db, db:
            db.row_factory = sqlite3.Row
            db.executescript('''
                CREATE TABLE IF NOT EXISTS state(id INTEGER PRIMARY KEY CHECK(id=1), attempted REAL NOT NULL DEFAULT 0,
                    successful INTEGER NOT NULL DEFAULT 0,error TEXT NOT NULL DEFAULT '');
                INSERT OR IGNORE INTO state(id) VALUES(1);
                CREATE TABLE IF NOT EXISTS baseline(code TEXT PRIMARY KEY,quantity INTEGER NOT NULL);
                CREATE TABLE IF NOT EXISTS baseline_declarations(code TEXT PRIMARY KEY, declaration TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS runs(id TEXT PRIMARY KEY,created_at TEXT NOT NULL,full INTEGER NOT NULL,
                    inventory_count INTEGER NOT NULL,scan_count INTEGER NOT NULL,warnings TEXT NOT NULL,
                    state TEXT NOT NULL,snapshot TEXT NOT NULL);
            ''')
            # Serialize the schema check with ALTER: status and export workers
            # may initialize the same stream concurrently on first access.
            db.execute('BEGIN IMMEDIATE')
            if 'kind' not in {r[1] for r in db.execute('PRAGMA table_info(runs)')}:
                db.execute("ALTER TABLE runs ADD COLUMN kind TEXT NOT NULL DEFAULT 'both'")
            db.commit()
            yield db

    def _finish(self, db, run):
        snapshot = json.loads(run['snapshot'])
        if run['kind'] != 'scans':
            db.execute('DELETE FROM baseline')
            db.executemany('INSERT INTO baseline VALUES(?,?)',
                ((code, value[0] if isinstance(value, list) else value) for code, value in snapshot.items()))
            db.execute('DELETE FROM baseline_declarations')
            db.executemany('INSERT INTO baseline_declarations VALUES(?,?)',
                ((code, value[1]) for code, value in snapshot.items() if isinstance(value, list) and value[1] is not None))
        db.execute("UPDATE runs SET state='completed',snapshot='{}' WHERE id=?", (run['id'],))
        db.execute("UPDATE state SET successful=1,error='' WHERE id=1")

    def _recover(self):
        with self.db() as db:
            for run in db.execute("SELECT * FROM runs WHERE state='pending'").fetchall():
                destination = self.folder / run['id']
                names = FILES if run['kind'] == 'both' else (run['kind'] + '.xml',)
                if all(self._path(run, name).is_file() for name in names):
                    self._finish(db, run)
                else:
                    db.execute('DELETE FROM runs WHERE id=?', (run['id'],))
            for path in self.folder.glob('.building-*'):
                if path.is_dir():
                    shutil.rmtree(path)
            latest = db.execute("SELECT id FROM runs WHERE state='completed' ORDER BY created_at DESC LIMIT 1").fetchone()
            if latest:
                self._latest(latest['id'])
        self._reconcile_transitions()

    def _reconcile_transitions(self):
        if self.kind == 'scans':
            return
        from legacy_transition import reconcile
        with self.db() as db:
            completed = {row['id']: row['created_at'] for row in db.execute(
                "SELECT id,created_at FROM runs WHERE state='completed' AND kind!='scans'")}
        reconcile(self.store_getter(), completed)
        from receipt_trs import reconcile as reconcile_receipts
        reconcile_receipts(self.store_getter(), completed)

    def _latest(self, run_id):
        temporary = self.folder / '.latest-new'
        temporary.unlink(missing_ok=True)
        temporary.symlink_to(run_id, target_is_directory=True)
        os.replace(temporary, self.folder / 'latest')
        sync_directory(self.folder)

    def _schedule(self, db, now):
        """Return next eligible attempt and daily full deadline, using persisted history."""
        attempted = db.execute('SELECT attempted FROM state').fetchone()[0]
        if self.aligned:
            regular = (int(attempted // self.interval) + 1) * self.interval if attempted else now
        else:
            regular = attempted + self.interval
        # Keep the unrestricted interval for full-audit retries, including weekends.
        full_retry = regular
        if self.workdays_only:
            regular = next_workday_export(regular, now)
        if not self.daily_full:
            return regular, None, False
        local = datetime.fromtimestamp(now, ZoneInfo('Europe/Moscow'))
        slot = local.replace(hour=5, minute=0, second=0, microsecond=0)
        if local < slot:
            slot -= timedelta(days=1)
        deadline = slot.timestamp()
        # Skip holiday audits, including catch-up before 05:00 on the first day back.
        if paused(now) or paused(deadline):
            return min(regular, FIRST_AUDIT), FIRST_AUDIT, False
        last = db.execute("SELECT MAX(created_at) FROM runs WHERE state='completed' AND full=1 AND kind!='scans'").fetchone()[0]
        due = not last or datetime.fromisoformat(last).timestamp() < deadline
        if due:
            # At 05:00 the full audit takes precedence, even after a manual delta.
            # A failed attempt retries at the next normal slot, not every ten seconds.
            full_at = deadline if attempted < deadline else full_retry
            return min(regular, full_at), full_at, True
        full_at = (slot + timedelta(days=1)).timestamp()
        if paused(full_at):
            full_at = FIRST_AUDIT
        return min(regular, full_at), full_at, False

    def _scheduled_due(self):
        with self.db() as db:
            now = time.time()
            return now >= self._schedule(db, now)[0]

    def _begin_run(self, scheduled, force_full, transition_only=False):
        with self.db() as db:
            now = time.time()
            next_at, _, daily_due = self._schedule(db, now)
            if (scheduled or transition_only) and paused(now):
                return None
            if scheduled and now < next_at:
                return None
            if not transition_only:
                db.execute("UPDATE state SET attempted=?,error='' WHERE id=1", (now,))
            full = False if transition_only else (force_full or (scheduled and daily_due) or not bool(db.execute('SELECT successful FROM state').fetchone()[0]))
            baseline = {r['code']: (r['quantity'], r['declaration']) for r in db.execute(
                'SELECT b.code,b.quantity,d.declaration FROM baseline b LEFT JOIN baseline_declarations d ON d.code=b.code')}
        return full, baseline

    def _publish_run(self, staging, run_id, at, full, rows, scans, inventory, warnings, checkpoint=None):
        staging.mkdir()
        for name, kind, data in zip(FILES, ('Inventory', 'WarehouseScans'), (rows, scans)):
            if self.kind != 'both' and name != self.kind + '.xml':
                continue
            with (staging / xml_filename(name, at)).open('wb') as stream:
                stream.write(xml_bytes(kind, data, run_id, at, full))
                stream.flush()
                os.fsync(stream.fileno())
        sync_directory(staging)
        snapshot = checkpoint if checkpoint is not None else {r['Code']: [r['QuantityInPack'], r['DeclarationNumber']] for r in inventory}
        with self.db() as db:
            db.execute('INSERT INTO runs VALUES(?,?,?,?,?,?,?,?,?)', (run_id, at, int(full), len(rows), len(scans), json.dumps(warnings, ensure_ascii=False), 'pending', json.dumps(snapshot), self.kind))
        os.replace(staging, self.folder / run_id)
        sync_directory(self.folder)
        with self.db() as db:
            self._finish(db, db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone())
        # Consumers use an immutable run directory. latest is a convenience pointer.
        self._latest(run_id)

    @timed_async('accounting.export', id_arg=None)
    async def run(self, *, scheduled=False, force_full=False, transition_only=False):
        if force_full and self.kind == 'scans':
            raise ValueError('Полная актуализация доступна только для остатков')
        self.folder.mkdir(parents=True, exist_ok=True)
        with (self.folder / '.export.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return False
            await run_local(self._recover)
            from legacy_transition import requests, assigned, failed
            import receipt_trs
            if self.kind != 'scans':
                await run_local(receipt_trs.discover, self.store_getter())
                await receipt_trs.prepare(self.store_getter(), self.service_getter())
            batch = await run_local(requests, self.store_getter()) if self.kind != 'scans' else []
            if self.kind != 'scans':
                batch += await run_local(receipt_trs.requests, self.store_getter())
            if transition_only and not batch:
                return False
            beginning = await run_local(self._begin_run, scheduled, force_full, transition_only)
            if beginning is None:
                return False
            full, baseline = beginning
            staging = None
            try:
                at = utc_now().isoformat()
                async def renew(inn):
                    return await refresh_with_signer(self.store_getter(), self.service_getter(), inn)
                forced = {}
                receipt_codes = set()
                for request in batch:
                    for saved in json.loads(request['payload']):
                        row = {key: saved[key] for key in ('Code', 'QuantityInPack', 'DeclarationNumber', 'GTIN', 'PN')}
                        if 'receipt_cis' in request:
                            receipt_codes.add(row['Code'])
                        if row['Code'] in forced and forced[row['Code']] != row and 'receipt_cis' not in request:
                            raise ExportError('Несогласованные заявки переходного TRS: ' + row['Code'])
                        forced[row['Code']] = row
                if self.kind == 'scans':
                    inventory = []
                    scans, warnings = await collect_scans(self.store_getter(), datetime.fromisoformat(at))
                    full = False
                elif transition_only:
                    # Requests already carry verified facts. Do not wait for
                    # a global dispenser inventory to register accepted KMs.
                    inventory, scans, warnings = list(forced.values()), [], []
                else:
                    inventory, scans, warnings = await collect(self.store_getter(), self.service_getter(),
                        self.organizations(), self.groups, mock=self.mock, now=datetime.fromisoformat(at),
                        auth_refresh=renew if self.signer_enabled else None, strict_external_receipts=full)
                # Completion evidence also covers KMs omitted from inventory by
                # owner filtering. Never change their actual owner to include them.
                by_code = {row['Code']: row for row in inventory}
                for code, saved in forced.items():
                    by_code.setdefault(code, saved)
                    if code in receipt_codes:
                        by_code[code]['PN'] = saved['PN']
                    for field in ('DeclarationNumber', 'PN'):
                        if not by_code[code].get(field):
                            by_code[code][field] = saved[field]
                inventory = [by_code[code] for code in sorted(by_code)]
                rows = inventory if full else [r for r in inventory if r['Code'] in forced or baseline.get(r['Code']) != (r['QuantityInPack'], r['DeclarationNumber'])]
                run_id = datetime.fromisoformat(at).strftime('%Y%m%dT%H%M%SZ-') + uuid4().hex[:12]
                OPERATION_LOG.info('accounting run_id=%s operation_id=%s kind=%s', run_id, operation_id.get(), self.kind)
                staging = self.folder / ('.building-' + run_id)
                await run_local(assigned, self.store_getter(), [r for r in batch if 'receipt_cis' not in r], run_id)
                await run_local(receipt_trs.assigned, self.store_getter(), [r for r in batch if 'receipt_cis' in r], run_id)
                checkpoint = None
                if transition_only:
                    checkpoint = {code: list(value) for code, value in baseline.items()}
                    checkpoint.update({r['Code']: [r['QuantityInPack'], r['DeclarationNumber']] for r in inventory})
                await run_local(self._publish_run, staging, run_id, at, full, rows, scans, inventory, warnings, checkpoint)
                staging = None
                await run_local(self._reconcile_transitions)
                return True
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                safe_failure(LOG, 'Accounting XML export failed')
                await run_local(self._record_run_failure, exc)
                await run_local(failed, self.store_getter(), [r for r in batch if 'receipt_cis' not in r], exc)
                await run_local(receipt_trs.failed, self.store_getter(), [r for r in batch if 'receipt_cis' in r], exc)
                return False
            finally:
                if staging:
                    await run_local(shutil.rmtree, staging, ignore_errors=True)

    def status(self):
        with self.db() as db:
            state = dict(db.execute('SELECT * FROM state').fetchone())
            next_at, full_at, _ = self._schedule(db, time.time())
            runs = [dict(r) for r in db.execute("SELECT id,created_at,full,inventory_count,scan_count,warnings,kind FROM runs WHERE state='completed' ORDER BY created_at DESC LIMIT 100")]
        for run in runs:
            run['warnings'] = json.loads(run['warnings'])
            run['files'] = list(FILES) if run['kind'] == 'both' else [run['kind'] + '.xml']
            run['filenames'] = {name: self._path(run, name).name for name in run['files']}
        return dict(kind=self.kind, enabled=self.enabled, running=self.running(), folder=str(self.folder), interval_seconds=self.interval,
            next_run_at=datetime.fromtimestamp(next_at, timezone.utc).isoformat() if state['attempted'] or self.workdays_only else None,
            next_full_run_at=datetime.fromtimestamp(full_at, timezone.utc).isoformat() if full_at is not None else None,
            error=state['error'], runs=runs)

    def running(self):
        self.folder.mkdir(parents=True, exist_ok=True)
        with (self.folder / '.export.lock').open('a') as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                return False
            except BlockingIOError:
                return True

    def trigger(self, *, force_full=False):
        if force_full and self.kind == 'scans':
            raise ValueError('Полная актуализация доступна только для остатков')
        if self.running() or (self.manual_task and not self.manual_task.done()):
            return False
        self.manual_task = asyncio.create_task(self.run(force_full=force_full))
        return True

    async def atrigger(self, *, force_full=False):
        if force_full and self.kind == 'scans':
            raise ValueError('Полная актуализация доступна только для остатков')
        if self.manual_task and not self.manual_task.done():
            return False
        if await run_local(self.running):
            return False
        # Another request may have started a job while flock was checked.
        if self.manual_task and not self.manual_task.done():
            return False
        self.manual_task = asyncio.create_task(self.run(force_full=force_full))
        return True

    def start(self):
        if self.enabled and (not self.task or self.task.done()):
            self.task = asyncio.create_task(self._loop())

    async def _loop(self):
        while True:
            try:
                await self.tick()
            except Exception:
                safe_failure(LOG, 'Accounting export scheduler failed')
            await asyncio.sleep(10)

    async def tick(self):
        # Receipt and transition queues bypass the regular schedule.
        if paused(time.time()):
            return False
        if self.manual_task and not self.manual_task.done():
            return False
        if self.kind != 'scans':
            import receipt_trs
            await run_local(receipt_trs.discover, self.store_getter())
        if self.kind != 'scans':
            from legacy_transition import requests
            if await run_local(requests, self.store_getter()) or await run_local(receipt_trs.due, self.store_getter()):
                return await self.run(transition_only=True)
        if await run_local(self._scheduled_due):
            return await self.run(scheduled=True)
        return False

    async def close(self):
        tasks = [t for t in (self.task, self.manual_task) if t]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.task = self.manual_task = None

    def _path(self, run, role):
        destination = self.folder / run['id']
        named = destination / xml_filename(role, run['created_at'])
        return named if named.is_file() else destination / role

    def file(self, run_id, name):
        if not re.fullmatch(r'[0-9]{8}T[0-9]{6}Z-[0-9a-f]{12}', run_id):
            raise ExportError('Файл не найден')
        with self.db() as db:
            run = db.execute("SELECT id,created_at,kind FROM runs WHERE id=? AND state='completed'", (run_id,)).fetchone()
        if not run:
            raise ExportError('Файл не найден')
        roles = FILES if run['kind'] == 'both' else (run['kind'] + '.xml',)
        role = next((role for role in roles if name in (role, xml_filename(role, run['created_at']))), None)
        if role is None:
            raise ExportError('Файл не найден')
        path = self._path(run, role)
        if not path.is_file():
            raise ExportError('Файл не найден')
        return path


class AccountingExchange:
    """Independent schedules, locks, errors and checkpoints for each XML stream."""
    def __init__(self, store_getter, service_getter, folder, organizations, groups, **options):
        interval = options.pop('interval', None)
        self.streams = {
            'inventory': AccountingExporter(store_getter, service_getter, folder, organizations, groups,
                                            kind='inventory', interval=interval or 1200, aligned=True, daily_full=True, workdays_only=True, **options),
            'scans': AccountingExporter(store_getter, service_getter, Path(folder) / 'scans', organizations, groups,
                                        kind='scans', interval=interval or 600, aligned=True, workdays_only=True, **options),
        }

    def start(self):
        for stream in self.streams.values():
            stream.start()

    async def close(self):
        await asyncio.gather(*(stream.close() for stream in self.streams.values()))

    def trigger(self, kind, *, force_full=False):
        return self.streams[kind].trigger(force_full=force_full)

    async def atrigger(self, kind, *, force_full=False):
        return await self.streams[kind].atrigger(force_full=force_full)

    def status(self):
        statuses = {kind: stream.status() for kind, stream in self.streams.items()}
        runs = sorted((run for status in statuses.values() for run in status['runs']),
                      key=lambda run: run['created_at'], reverse=True)[:100]
        return dict(streams=statuses, runs=runs)

    def file(self, run_id, name):
        # Original two-file generations remain downloadable after the upgrade.
        for stream in self.streams.values():
            try:
                return stream.file(run_id, name)
            except ExportError:
                pass
        raise ExportError('Файл не найден')
