"""Scan a locally issued transport unit as one atomic scanner operation."""
import asyncio
import json
import logging
import re
from datetime import datetime, timezone

from local_work import run_local
from warehouse_excel import scan_data
from warehouse_store import WarehouseError
from warehouse_verification import unavailable


def transport_number(raw):
    value = raw.strip().removeprefix(']C0')
    return value if re.fullmatch(r'[0-9]{24}(?:[0-9]{2})?', value) else None


def local_contents(store, number):
    with store.connection() as db:
        row = db.execute("""SELECT b.body FROM kitu_claims c JOIN kitu_batches b ON b.id=c.batch
            WHERE c.code=? AND b.state='done'""", (number,)).fetchone()
    if not row:
        raise WarehouseError('КИТУ не найден среди подтверждённых упаковок. Проверьте этикетку.', 409)
    body = json.loads(row['body'])
    matches = [u for u in body['aggregationUnits'] if u['unitSerialNumber'] == number]
    if len(matches) != 1 or not matches[0]['sntins']:
        raise WarehouseError('Неоднозначный состав КИТУ', 409)
    codes = matches[0]['sntins']
    scans = [scan_data(code) for code in codes]
    if (len({s['cis'] for s in scans}) != len(codes)
            or any(s['has_crypto'] or '01'+s['gtin']+'21'+s['cis'][14:] != code
                   for s, code in zip(scans, codes))):
        raise WarehouseError('Некорректный состав КИТУ', 409)
    return scans


async def confirm_contents(service, inn, number, scans):
    from service import _pair_info_records
    from trueapi import TrueApiError
    from warehouse_service import split_scan_identity

    token = await run_local(service._org_token, inn)
    try:
        rows = await service.client.info([number], token)
    except TrueApiError as exc:
        if exc.status not in (400, 403, 404, 422):
            raise
        rows = []
    if len(rows) == 1 and isinstance(rows[0], dict) and (rows[0].get('errorCode') or rows[0].get('errorMessage')):
        # A per-code API error may omit both identity fields.
        if not rows[0].get('cisInfo') and not rows[0].get('requestedCis') and not rows[0].get('cis'):
            rows = []
    records = _pair_info_records(rows, [number])
    record = records.get(number) or {}
    info = record.get('cisInfo') or {}
    status = info.get('status')
    error = record.get('errorCode') or record.get('errorMessage')
    children = info.get('child') if info.get('child') is not None else info.get('cisChildren')
    if status and status not in ('FORMED', 'INTRODUCED'):
        raise WarehouseError(f'ЧЗ: статус КИТУ {str(status)[:40]}. Сверьте упаковку в ЛК.', 409, 'kitu_status')
    if info.get('countChildren') not in (None, '', len(scans), str(len(scans))):
        raise WarehouseError('Количество вложений КИТУ в ЧЗ отличается от локального состава.', 409, 'kitu_mismatch')
    if children is not None:
        if (not isinstance(children, list) or len(children) != len(scans)
                or not all(isinstance(item, str) for item in children)
                or {split_scan_identity(item) for item in children} != {s['cis'] for s in scans}):
            raise WarehouseError('Состав КИТУ в ЧЗ отличается от локального состава.', 409, 'kitu_mismatch')
        if status and not error:
            return

    # A receiver may only see the children. Never accept the local manifest alone.
    codes = [s['raw_code'] for s in scans]
    linked = _pair_info_records(await service.client.info(codes, token), codes)
    confirmed = 0
    for code in codes:
        child = linked.get(code) or {}
        ci = child.get('cisInfo') or {}
        if child.get('errorCode') or child.get('errorMessage') or ci.get('status') != 'INTRODUCED':
            continue
        parents = [ci[k] for k in ('parent', 'parentCis', 'parentCode') if ci.get(k)]
        if parents and all(parent == number for parent in parents):
            confirmed += 1
    if confirmed != len(scans):
        raise WarehouseError(f'ЧЗ подтвердил состав КИТУ для {confirmed} из {len(scans)} КИ. Проверьте вложения в ЛК.',
                             409, 'kitu_links')


def commit(store, doc, number, scans, details, line_id):
    from warehouse_mobile import begin, finish, current_scan
    from warehouse_pn_receipt import save_scan
    key = doc['id']
    with store.database.atomic_import() as db:
        begin(db, key)
        current = store._doc(db, key)
        store._active(current)
        store._require_isolation_ack(db, key)
        store._assert_split_unlocked(db, key)
        if current['version'] != doc['version'] or current['revision'] != doc['revision']:
            raise WarehouseError('Задание изменилось. Повторите сканирование КИТУ.', 409)
        # One mobile request covers all children, including its replay receipt.
        token = current_scan.set(None)
        try:
            if details:
                for scan, detail in zip(scans, details, strict=True):
                    version = store._doc(db, key)['version']
                    detail = dict(detail, kitu=number)
                    if line_id:
                        result = save_scan(store, dict(doc, version=version), scan, line_id, detail)
                    else:
                        target = scan.get('document_gtin')
                        result = store.add_scan(key, scan, target, bool(target),
                                                checked_version=version, verification=detail)
                    if result['duplicate']:
                        raise WarehouseError('Вложение уже принято. Обновите задание.', 409)
                store._event(db, key, doc['kind']+'_kitu', dict(kitu=number, codes=[s['cis'] for s in scans]))
                row = result['scan']
            else:
                row = next(s for s in doc['scans'] if s['cis'] == scans[0]['cis'])
        finally:
            current_scan.reset(token)
        return finish(db, key, dict(kitu=number, added=len(details), total=len(scans),
                                    duplicate=not details, scan=row, validated=bool(details),
                                    quantity=sum(d['quantity'] for d in details)))


async def shipment_bindings(store, doc, scans, target, confirmed):
    lines = {line['gtin']: line['pn'] for line in doc['lines'] if line['gtin']}
    missing = {s['gtin'] for s in scans} - lines.keys()
    bindings = {}
    for gtin in sorted(missing):
        prior = await run_local(store.remembered_shipment_pn, doc['id'], gtin)
        if prior:
            bindings[gtin] = (prior['document_gtin'], prior['pn'])
        elif not doc['runtime_settings']['values']['worker_confirm_shipment_pn']:
            raise WarehouseError('Для КИТУ требуется подтверждение PN ответственным.', 409, 'pn_approval_required')
        elif len(missing) != 1:
            raise WarehouseError('В КИТУ несколько неизвестных GTIN. Согласуйте соответствия PN.', 409)
        elif not confirmed or not lines.get(target):
            raise WarehouseError(f'GTIN {gtin} отсутствует в задании. Подтвердите PN вложений КИТУ.',
                                 422, 'gtin_not_in_document')
        else:
            bindings[gtin] = (target, lines[target])
    return bindings


async def receive(store, service, doc, number, selected, live_check, document_gtin=None, pn_confirmed=False):
    shipment = doc['kind'] == 'shipment'
    if doc.get('scan_rejection'):
        raise WarehouseError('Подтвердите изъятие ошибочной позиции для проверки.', 409, 'isolation_required')
    from warehouse_service import shipment_results
    from warehouse_pn_receipt import verify_codes
    scans = await run_local(local_contents, store, number)
    existing = {s['cis'] for s in doc['scans']}
    overlap = sum(s['cis'] in existing for s in scans)
    if overlap == len(scans):
        return await run_local(commit, store, doc, number, scans, [], None)
    if overlap:
        raise WarehouseError(f'В задании уже есть {overlap} из {len(scans)} КИ этой упаковки. Сверьте состав.', 409)

    line_id = None
    expected = {e['cis']: e for e in doc['expected']}
    if shipment:
        bindings = await shipment_bindings(store, doc, scans, document_gtin, pn_confirmed)
        for scan in scans:
            if scan['gtin'] in bindings:
                scan['document_gtin'], scan['confirmed_pn'] = bindings[scan['gtin']]
    elif doc['receipt_mode'] == 'pn':
        if len({s['gtin'] for s in scans}) != 1:
            raise WarehouseError('Для приёмки по PN в КИТУ должен быть один GTIN.', 409)
        bindings = {b['gtin']: b['line_id'] for b in doc['pn_bindings']}
        line_id = selected or bindings.get(scans[0]['gtin'])
        if not line_id:
            raise WarehouseError(f'Выберите PN для всех {len(scans)} КИ упаковки', 422, 'pn_selection_required')
    elif any(s['cis'] not in expected for s in scans):
        raise WarehouseError('В КИТУ есть КИ вне задания приёмки. Ничего не добавлено.', 409)

    candidates = [dict(s, id=f'kitu-{i}', scanned_at=datetime.now(timezone.utc).isoformat(),
                       validation={'kitu': number}, document_gtin=line_id) for i, s in enumerate(scans)]
    try:
        async with asyncio.timeout(doc['runtime_settings']['values']['check_timeout_seconds']):
            await confirm_contents(service, doc['org_inn'], number, scans)
            if line_id:
                details = await verify_codes(service, doc, candidates)
            elif shipment or doc['check_on_scan'] or live_check:
                result, _ = await shipment_results(service, dict(doc, scans=doc['scans']+candidates))
                if len(result['codes']) != len(doc['scans']) + len(candidates):
                    raise unavailable()
                by_id = {d['scan_id']: d for d in result['codes']}
                details = [by_id[s['id']] for s in candidates]
                if any(r['remaining'] < 0 for r in result['rows']):
                    raise WarehouseError('Количество превышает план задания', 409)
            else:
                details = [dict(cis=s['cis'], gtin=s['gtin'], quantity=expected[s['cis']]['quantity'],
                                errors=[]) for s in scans]
    except WarehouseError as exc:
        logging.getLogger(__name__).warning('KITU receipt doc=%s box=%s refusal=%s', doc['id'], number, exc.code)
        raise
    except Exception as exc:
        logging.getLogger(__name__).warning('KITU receipt doc=%s box=%s error=%s http=%s',
            doc['id'], number, type(exc).__name__, getattr(exc, 'status', None))
        raise unavailable() from exc
    for scan, detail in zip(scans, details, strict=True):
        if detail.get('verification_pending'):
            raise unavailable()
        if detail['errors']:
            raise WarehouseError('КИТУ не принят: '+'; '.join(detail['errors']), 409)
        if not shipment and not line_id and detail['quantity'] != expected[scan['cis']]['quantity']:
            raise WarehouseError('Количество ЧЗ не совпадает с заданием приёмки', 409)
    added = await run_local(commit, store, doc, number, scans, details, line_id)
    if shipment and result['rows'] and all(row['remaining'] == 0 for row in result['rows']):
        from warehouse_service import check_document
        try:
            await check_document(store, service, doc['id'])
        except Exception:
            # The mobile acknowledgement has already committed. Never resend these scans.
            logging.getLogger(__name__).exception('KITU shipment check failed doc=%s', doc['id'])
    return added
