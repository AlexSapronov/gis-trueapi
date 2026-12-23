"""Warehouse policies, independent of the existing general business_verdict."""
from __future__ import annotations

from local_work import run_local
from operation_diagnostics import timed_async, safe_failure

import asyncio
import re
from datetime import datetime, timezone
from functools import lru_cache
from uuid import NAMESPACE_URL, uuid5

from organizations import registry
from datamatrix import strip_ai30
from warehouse_excel import import_xlsx, positive_integer, scan_data
from warehouse_workflow import split_selection
from warehouse_verification import pending, unavailable
import warehouse_store
from warehouse_division.errors import DivisionError


def split_scan_identity(cis):
    """Convert the division engine GS1 KI into the scanner identity; preserve serial bytes."""
    if (isinstance(cis, str) and len(cis) == 38 and cis.startswith('01')
            and cis[2:16].isascii() and cis[2:16].isdigit() and cis[16:18] == '21'):
        return cis[2:16] + cis[18:]
    return cis


def split_needs_refresh(doc):
    splits = doc.get('splits', [])
    if any(split['state'] not in ('done', 'failed') for split in splits):
        return True
    checked = {code.get('cis'): code for code in (doc.get('result') or {}).get('codes', [])}
    for split in splits:
        if split['state'] != 'done':
            continue
        for item in split.get('expected_codes', []):
            code = checked.get(split_scan_identity(item['cis']))
            if (not code or code.get('status') == 'EMITTED' or
                    (code.get('status') == 'INTRODUCED' and code.get('quantity') != item.get('quantity'))):
                return True
    return False



async def resolve_pns(service, gtins, org_inn):
    """Only documented `model`; neither productName nor guesses are PN."""
    missing = set(gtins)
    found, warnings = {}, []
    inns = [org_inn] + [i for i in registry.inns() if i != org_inn]
    for inn in inns:
        if not missing:
            break
        token = await run_local(service.tokens.get, inn)
        if not token:
            continue
        try:
            records = await service.client.product_info(sorted(missing), token)
        except Exception:
            warnings.append(f'Не удалось получить модель/артикул через True API для ИНН {inn}')
            continue
        for rec in records:
            gtin, model = rec.get('gtin'), rec.get('model')
            if gtin in missing and isinstance(model, str) and model.strip():
                found[gtin] = model.strip()
                missing.remove(gtin)
    if missing:
        warnings.append('Заполните PN вручную: ' + ', '.join(sorted(missing)))
    return found, warnings


async def import_document(store, service, content, kind, org_inn=None,
                          document_number=None, document_date=None, *, sales_username=None):
    header, lines, expected = (await run_local(
        import_xlsx, content, kind, org_inn or None, document_number or None, document_date or None))
    warnings = []
    if kind == 'shipment' and (await run_local(store.application_settings))['values']['auto_pn']:
        missing = [line['gtin'] for line in lines if line['gtin'] and not line['pn']]
        try:
            async with asyncio.timeout(90):
                pns, warnings = await resolve_pns(service, missing, header['org_inn'])
        except TimeoutError:
            pns, warnings = {}, ['Получение PN заняло слишком много времени. Заполните PN вручную.']
        for line in lines:
            if not line['pn'] and line['gtin'] in pns:
                line.update(pn=pns[line['gtin']], pn_source='trueapi')
    document = (await run_local(store.create, header, lines, expected, sales_username=sales_username))
    return {**document, 'import_warnings': warnings}


def _assign_whole_codes_to_gtd_bins(scans, capacities, state_limit=100_000):
    """Place as many complete KMs as possible into accounting GTD buckets.

    Exact search is used for normal-sized batches. A deterministic best-fit
    fallback keeps large warehouse batches bounded in runtime.
    """
    order = sorted(range(len(scans)), key=lambda i: (-scans[i]['quantity'], i))

    if len(order) <= 64:
        class SearchLimit(Exception):
            pass

        visited = 0

        @lru_cache(maxsize=state_limit)
        def solve(position, remaining):
            nonlocal visited
            visited += 1
            if visited > state_limit:
                raise SearchLimit
            if position == len(order):
                return 0, ()

            scan_index = order[position]
            quantity = scans[scan_index]['quantity']
            skipped_count, skipped_choices = solve(position + 1, remaining)
            best_count = skipped_count
            best_choices = (-1,) + skipped_choices

            # Best-fit first; equal residual capacities are interchangeable.
            seen_capacities = set()
            candidates = sorted(
                (index for index, capacity in enumerate(remaining) if capacity >= quantity),
                key=lambda index: (remaining[index] - quantity, index),
            )
            for index in candidates:
                if remaining[index] in seen_capacities:
                    continue
                seen_capacities.add(remaining[index])
                updated = list(remaining)
                updated[index] -= quantity
                count, choices = solve(position + 1, tuple(updated))
                count += 1
                # On a tie prefer keeping the larger, earlier item whole.
                if count > best_count or (count == best_count and best_choices[0] == -1):
                    best_count = count
                    best_choices = (index,) + choices
            return best_count, best_choices

        try:
            _, choices = solve(0, tuple(capacities))
            assigned = {}
            remaining = list(capacities)
            for position, bin_index in enumerate(choices):
                if bin_index < 0:
                    continue
                scan_index = order[position]
                assigned[scan_index] = bin_index
                remaining[bin_index] -= scans[scan_index]['quantity']
            return assigned, remaining
        except SearchLimit:
            pass

    # Large batches: compare several deterministic best-fit strategies.
    item_orders = [
        order,
        sorted(range(len(scans)), key=lambda i: (scans[i]['quantity'], i)),
        list(range(len(scans))),
    ]
    bin_orders = [
        list(range(len(capacities))),
        sorted(range(len(capacities)), key=lambda i: capacities[i]),
        sorted(range(len(capacities)), key=lambda i: capacities[i], reverse=True),
    ]
    best_score = None
    best_assignment, best_remaining = {}, list(capacities)
    for item_order in item_orders:
        for bin_order in bin_orders:
            for tight_fit in (True, False):
                remaining = list(capacities)
                assigned = {}
                for scan_index in item_order:
                    quantity = scans[scan_index]['quantity']
                    fitting = [i for i in bin_order if remaining[i] >= quantity]
                    if not fitting:
                        continue
                    if tight_fit:
                        chosen = min(fitting, key=lambda i: (remaining[i] - quantity, i))
                    else:
                        chosen = max(fitting, key=lambda i: (remaining[i], -i))
                    assigned[scan_index] = chosen
                    remaining[chosen] -= quantity
                score = (
                    len(assigned),
                    -sum(value > 0 for value in remaining),
                    sum(value * value for value in remaining),
                )
                if best_score is None or score > best_score:
                    best_score = score
                    best_assignment, best_remaining = assigned, remaining
    return best_assignment, best_remaining


def reconcile_gtd_fifo(doc, details):
    if not doc.get('gtd_required'):
        return None
    state = doc.get('gtd_state') or 'pending'
    # Transition eligibility affects owner verification only, never accounting readiness.
    if state != 'ready' or not doc.get('gtd_rows'):
        return dict(ok=False, state=state,
                    message=doc.get('gtd_message') or 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.',
                    split_required=[], missing=[], extra=[])

    result = _reconcile_gtd_rows(doc, details)
    # Accounting remains authoritative. The owner exception must not remove
    # a real GTD row or suppress a quantity mismatch / required split.
    if any(d.get('legacy_owner_warning') and d.get('legacy_transition') for d in details):
        result['legacy_transition'] = True
    return result


def _reconcile_gtd_rows(doc, details):
    rows_by_gtin = {}
    for row in doc['gtd_rows']:
        rows_by_gtin.setdefault(row['gtin'], []).append(row)

    scans_by_gtin = {}
    split_order = {}
    for split in doc.get('splits', []):
        for index, item in enumerate(split.get('expected_codes') or []):
            split_order[split_scan_identity(item['cis'])] = (
                split.get('source_scanned_at') or split.get('created_at') or '',
                split.get('created_at') or '', index,
            )
    for detail in details:
        scans_by_gtin.setdefault(detail.get('document_gtin') or detail['gtin'], []).append(detail)
    for values in scans_by_gtin.values():
        values.sort(key=lambda item: split_order.get(
            item['cis'], (item.get('scanned_at') or '', '', -1)))

    split_required, missing, extra = [], [], []
    has_invalid_scan = any(detail.get('errors') for detail in details)

    for gtin, target_rows in rows_by_gtin.items():
        target_rows = sorted(
            target_rows,
            key=lambda row: row.get('position', row.get('source_row', 0)),
        )

        # The accounting GTD is authoritative. Rows for the same declaration
        # form one bucket, so an internal line boundary never forces a KM split.
        bins = []
        bin_by_declaration = {}
        for row_index, row in enumerate(target_rows):
            declaration = str(row.get('declaration') or '').strip() or None
            key = ('declaration', declaration) if declaration else ('without_declaration',)
            if key not in bin_by_declaration:
                bin_by_declaration[key] = len(bins)
                bins.append({'quantity': 0, 'declaration': declaration})
            bins[bin_by_declaration[key]]['quantity'] += row['quantity']

        valid_scans = []
        actual_total = 0
        for scan in scans_by_gtin.get(gtin, []):
            quantity = scan.get('quantity')
            if scan.get('errors') or type(quantity) is not int or quantity <= 0:
                has_invalid_scan = True
                continue
            valid_scans.append(scan)
            actual_total += quantity

        target_total = sum(item['quantity'] for item in bins)
        if actual_total < target_total:
            missing.append(dict(gtin=gtin, quantity=target_total - actual_total))
            continue
        if actual_total > target_total:
            excess = actual_total - target_total
            for scan in reversed(valid_scans):
                if not excess:
                    break
                amount = min(excess, scan['quantity'])
                if amount:
                    extra.append(dict(gtin=gtin, scan_id=scan['scan_id'], quantity=amount))
                    excess -= amount
            continue

        # Find a whole-code assignment before proposing any physical split.
        assignment, remaining = _assign_whole_codes_to_gtd_bins(
            valid_scans, [item['quantity'] for item in bins],
        )
        split_indexes = [
            index for index in range(len(valid_scans))
            if index not in assignment
        ]
        # Larger residual KMs first gives a stable, compact split plan.
        split_indexes.sort(key=lambda index: (-valid_scans[index]['quantity'], index))

        for scan_index in split_indexes:
            scan = valid_scans[scan_index]
            left = scan['quantity']
            chunks, declarations = [], []
            for bin_index, bucket in enumerate(bins):
                if left <= 0:
                    break
                if remaining[bin_index] <= 0:
                    continue
                take = min(left, remaining[bin_index])
                if take:
                    chunks.append(take)
                    declarations.append(bucket['declaration'])
                    remaining[bin_index] -= take
                    left -= take
            if left > 0:
                extra.append(dict(gtin=gtin, scan_id=scan['scan_id'], quantity=left))
            elif len(chunks) > 1:
                split_required.append(dict(
                    scan_id=scan['scan_id'], cis=scan['cis'], gtin=gtin,
                    original_quantity=scan['quantity'], parts=chunks[:-1],
                    remaining_quantity=chunks[-1], declarations=declarations,
                ))

        remaining_total = sum(remaining)
        if remaining_total:
            missing.append(dict(gtin=gtin, quantity=remaining_total))

    for gtin in scans_by_gtin:
        if gtin not in rows_by_gtin:
            extra.append(dict(gtin=gtin, quantity=sum(
                detail.get('quantity') or 0 for detail in scans_by_gtin[gtin])))

    ok = not split_required and not missing and not extra and not has_invalid_scan
    if split_required:
        message = 'Необходимо разделить КМ для соответствия бухгалтерской разбивке по ГТД. Выбран вариант с наименьшим количеством разделяемых КМ. Упаковку пока не начинать.'
    elif missing or extra:
        message = 'Количество по строкам бухгалтерской накладной не совпадает со сканами. Проверьте состав отгрузки.'
    elif has_invalid_scan:
        message = 'Есть КМ с ошибками проверки. Исправьте их перед упаковкой.'
    else:
        message = 'КМ распределены по бухгалтерской разбивке без разделения. Можно паковать.'
    return dict(ok=ok, state='ready' if ok else 'mismatch', message=message,
                split_required=split_required, missing=missing, extra=extra)


@timed_async('chz.check_codes', id_arg=None)
async def shipment_results(service, doc):
    policy = doc.get('runtime_settings', {}).get('values', {})
    allowed = policy.get('shipment_statuses', ['INTRODUCED'])
    scans = doc['scans']
    results = await service.scan_batch([s['raw_code'] for s in scans], doc['org_inn'])
    # Owner fields may be visible only to another organization. Retry only unresolved codes.
    for inn in registry.inns():
        if inn == doc['org_inn'] or not (await run_local(service.tokens.has, inn)):
            continue
        unresolved = [i for i, r in enumerate(results) if r.error_category or not r.owner_inn]
        if not unresolved:
            break
        alternatives = await service.scan_batch([scans[i]['raw_code'] for i in unresolved], inn)
        for i, alt in zip(unresolved, alternatives):
            if not alt.error_category and alt.owner_inn:
                results[i] = alt
    marked = [line for line in doc['lines'] if line['gtin']]
    totals = {line['gtin']: 0 for line in marked}
    details, pns = [], {}
    warn_on_owner_mismatch = warehouse_store.shipment_owner_warning_active(policy.get('owner_mismatch_until'))
    for scan, r in zip(scans, results):
        reasons = []
        owner_mismatch = None
        api = r.raw_api or {}
        if r.error_category or not r.api_checked:
            reasons.append(r.error_message or 'Проверка через True API не выполнена')
        if api.get('gtin') != scan['gtin']:
            reasons.append('GTIN в ответе True API не совпадает с отсканированным')
        if r.status not in allowed:
            reasons.append(f'Недопустимый статус: {r.status or "не установлен"}. Допустимы: {", ".join(allowed)}')
        if not r.owner_inn:
            reasons.append('Владелец не установлен')
        elif doc['strict_owner'] and r.owner_inn != doc['org_inn']:
            owner_mismatch = 'КМ принадлежит другому юридическому лицу'
        elif not doc['strict_owner'] and not registry.has(r.owner_inn):
            owner_mismatch = 'КМ принадлежит сторонней организации'
        if owner_mismatch and not warn_on_owner_mismatch:
            reasons.append(owner_mismatch + '; замените КМ')
        quantity = None
        try:
            quantity = positive_integer(r.quantity_in_pack)
        except ValueError:
            reasons.append('Нет достоверного положительного целого quantityInPack')
        document_gtin = scan.get('document_gtin') or scan['gtin']
        if scan.get('document_gtin') and not any(l['gtin'] == document_gtin and l['pn'] == scan.get('confirmed_pn') for l in marked):
            reasons.append('Состав документа изменён после подтверждения PN; удалите скан и подтвердите заново')
        if document_gtin not in totals:
            reasons.append('Лишний GTIN, отсутствует в документе')
        if not scan['has_crypto'] and not (scan.get('validation') or {}).get('kitu'):
            reasons.append('Нет полной криптографической части; замените скан полным КМ')
        if not scan.get('document_gtin') and isinstance(api.get('model'), str) and api['model'].strip():
            pns[scan['gtin']] = api['model'].strip()
        details.append(dict(scan_id=scan['id'], cis=scan['cis'], gtin=scan['gtin'],
                            document_gtin=document_gtin, confirmed_pn=scan.get('confirmed_pn'),
                            scanned_at=scan['scanned_at'], status=r.status, owner_inn=r.owner_inn,
                            owner_name=r.owner_name, quantity=quantity, errors=reasons,
                            api=r.as_dict(include_raw_api=True)))
        details[-1]['verification_pending'] = pending(r)
        if owner_mismatch and not warn_on_owner_mismatch:
            details[-1]['owner_error'] = owner_mismatch + '; замените КМ'
        if owner_mismatch and warn_on_owner_mismatch:
            details[-1]['owner_warning'] = owner_mismatch

    from legacy_transition import verify_dates
    await verify_dates(service, doc, details)
    for detail in details:
        if not detail['errors']:
            totals[detail['document_gtin']] += detail['quantity']
    rows = [dict(gtin=l['gtin'], required=l['quantity'], actual=totals[l['gtin']],
                 remaining=l['quantity'] - totals[l['gtin']]) for l in marked]
    gtd = (await run_local(reconcile_gtd_fifo, doc, details))
    ok = ((bool(scans) or not marked) and not any(d['errors'] for d in details)
          and all(r['remaining'] == 0 for r in rows) and (gtd is None or gtd['ok']))
    return dict(ok=ok, rows=rows, codes=details, missing=[], checked_count=len(scans),
                legacy_transition=bool(gtd and gtd.get('legacy_transition')),
                owner_mismatch_warnings=sum('owner_warning' in d for d in details), gtd=gtd), pns


def _receipt_full_code_error(expected_code: str, scanned_code: str, expected_quantity: int) -> str | None:
    """Compare the *entire* KM and its crypto, ignoring GS/FNC1 and AI 30.

    All recognized GS/FNC1 representations are treated identically, including
    partially lost separators. The optional AI 30 is packaging metadata, not
    part of KM identity, and must never determine receipt acceptance.
    """
    expected = strip_ai30(expected_code).replace('\x1d', '')
    scanned = strip_ai30(scanned_code).replace('\x1d', '')
    if scanned == expected:
        return None
    # If GS was dropped before AI 30 in an otherwise equal KM, allow that
    # trailing AI too. A suffix is accepted only after an *exact* crypto match.
    for short, long in ((expected, scanned), (scanned, expected)):
        if long.startswith(short) and re.fullmatch(r'30[0-9]{1,8}', long[len(short):]):
            return None
    return 'Полный КМ не совпадает с ожидаемым: проверьте криптографическую часть'

def receipt_results(doc):
    expected = {e['cis']: e for e in doc['expected']}
    marked = [line for line in doc['lines'] if line['gtin']]
    totals = {l['gtin']: 0 for l in marked}
    accepted, details = set(), []
    for scan in doc['scans']:
        e, errors = expected.get(scan['cis']), []
        if e is None:
            errors.append('КМ отсутствует в документе приёмки')
        elif (scan.get('validation') or {}).get('kitu'):
            # A confirmed transport scan supplies KI identity, never the crypto tail.
            if scan['gtin'] != e['gtin'] or scan['validation'].get('quantity') != e['quantity']:
                errors.append('Вложение КИТУ не соответствует заданию')
            else:
                accepted.add(scan['cis'])
                totals[e['gtin']] += e['quantity']
        else:
            mismatch = _receipt_full_code_error(
                e['full_code'], scan['full_code'], e['quantity']
            )
            if mismatch:
                errors.append(mismatch)
            else:
                accepted.add(scan['cis'])
                totals[e['gtin']] += e['quantity']
        details.append(dict(scan_id=scan['id'], cis=scan['cis'], gtin=scan['gtin'],
                            quantity=e['quantity'] if e else None, errors=errors))
    missing = [dict(cis=e['cis'], gtin=e['gtin']) for cis, e in expected.items() if cis not in accepted]
    rows = [dict(gtin=l['gtin'], required=l['quantity'], actual=totals[l['gtin']],
                 remaining=l['quantity'] - totals[l['gtin']]) for l in marked]
    return dict(ok=(bool(expected) or not marked) and not missing and not any(d['errors'] for d in details),
                rows=rows, codes=details, missing=missing, checked_count=len(doc['scans']), accepted_count=len(accepted))


async def refresh_gtd_splits(store, service, doc):
    client = getattr(service, 'division', None)
    if not client or not client.enabled:
        return doc
    for split in doc.get('splits', []):
        if split['state'] in ('done', 'failed'):
            continue
        try:
            if split.get('external_batch_id'):
                remote = await client.status(split['external_batch_id'])
            elif split.get('source_raw_code'):
                # The same durable request_id recovers a timeout without reissuing a new order.
                remote = await client.create(split['source_raw_code'], split['parts'], split['request_id'],
                                             **({'report_before_print':True} if split.get('workflow') == 'selected' else {}))
            else:
                continue
            batch_id = remote.get('id') or split.get('external_batch_id')
            (await run_local(store.update_split, doc['id'], split['id'], remote))
            doc = (await run_local(store.get, doc['id']))
            if remote.get('state') == 'ready_to_rescan':
                expected = remote.get('expected_codes') or []
                expected_cis = {split_scan_identity(item['cis']): item['cis'] for item in expected}
                scanned = {item['cis']: item for item in doc['scans'] if item['cis'] in expected_cis}
                if (expected_cis and len(expected_cis) == len(expected) and set(scanned) == set(expected_cis)
                        and all(scanned[cis]['has_crypto'] for cis in expected_cis)):
                    try:
                        remote = await client.confirm(batch_id, list(expected_cis.values()))
                        (await run_local(store.update_split, doc['id'], split['id'], remote))
                        doc = (await run_local(store.get, doc['id']))
                    except DivisionError as exc:
                        # The report confirmation may have completed. Read its durable batch status
                        # before attempting confirmation again on the next check.
                        (await run_local(store.update_split, doc['id'], split['id'],
                                           {'state':'ready_to_rescan',
                                            'expected_codes':expected,
                                            'error':'Не удалось получить подтверждение отправки DIVISIONMARK: ' + str(exc)}))
                        doc = (await run_local(store.get, doc['id']))
        except DivisionError as exc:
            (await run_local(store.update_split, doc['id'], split['id'],
                               {'state':split['state'], 'expected_codes':split.get('expected_codes') or [],
                                'error':'Не удалось обновить состояние разделения: ' + str(exc)}))
            doc = (await run_local(store.get, doc['id']))
    return doc


async def start_gtd_splits(store, service, doc, result, selection=None):
    client = getattr(service, 'division', None)
    plans = (result.get('gtd') or {}).get('split_required') or []
    if not plans:
        return result, doc
    if not client or not client.enabled:
        result['ok'] = False
        result['gtd']['state'] = 'blocked'
        result['gtd']['message'] = ('Найдены КМ, которые нужно разделить для соответствия ГТД, '
                                    'но автоматическое разделение не настроено. Упаковка запрещена.')
        return result, doc
    if doc.get('split_locked') or any(split['state'] != 'done' for split in doc.get('splits', [])):
        result['ok'] = False
        result['gtd']['state'] = 'splitting'
        result['gtd']['message'] = 'Ожидайте КМ'
        return result, doc
    scans = {scan['id']: scan for scan in doc['scans']}
    started = []
    for plan in plans:
        scan = scans.get(plan['scan_id'])
        if not scan:
            continue
        request_id = str(uuid5(NAMESPACE_URL,
                               f"gis-trueapi:{doc['id']}:{scan['id']}:{','.join(map(str, plan['parts']))}"))
        try:
            local = (await run_local(store.create_split, doc['id'], scan['id'], request_id, plan['parts'], {'state':'ordering'}, selection=selection))
            reserved = next(item for item in local['splits'] if item['request_id'] == request_id)
            remote = await client.create(scan['raw_code'], plan['parts'], request_id,
                                         **({'report_before_print':True} if selection is not None else {}))
            (await run_local(store.update_split, doc['id'], reserved['id'], remote))
            started.append(reserved['id'])
        except DivisionError as exc:
            result['ok'] = False
            result['gtd']['state'] = 'blocked'
            result['gtd']['message'] = ('Не удалось запустить автоматическое разделение КМ. '
                                        'Исходный скан сохранён; повторная отправка использует тот же идентификатор. '
                                        + str(exc))
            return result, doc
    result['ok'] = False
    result['gtd']['state'] = 'splitting'
    result['gtd']['message'] = ('Программа запустила автоматическое разделение КМ. '
                                'Ожидайте выпуска новых кодов. Упаковку пока не начинать.')
    result['gtd']['split_started'] = True
    return result, (await run_local(store.get, doc['id']))


@timed_async('warehouse.check', id_arg=2)
async def check_document(store, service, document_id):
    check_id, doc = (await run_local(store.begin_check, document_id))
    check_version = doc['version']
    policy = doc['runtime_settings']['values']
    try:
        async with asyncio.timeout(policy['check_timeout_seconds']):
            if doc['kind'] == 'shipment':
                doc = await refresh_gtd_splits(store, service, doc)
                from receipt_kitu import confirm_contents, local_contents
                packages = {}
                for scan in doc['scans']:
                    number = (scan.get('validation') or {}).get('kitu')
                    if number:
                        packages.setdefault(number, []).append(scan)
                for number, children in packages.items():
                    original = await run_local(local_contents, store, number)
                    if {s['cis'] for s in original} != {s['cis'] for s in children}:
                        raise warehouse_store.WarehouseError('В задании неполный состав КИТУ. Сверьте сканы упаковки.', 409)
                    await confirm_contents(service, doc['org_inn'], number, children)
                result, pns = await shipment_results(service, doc)
                (await run_local(store.assert_document_available, doc))
                if ((result.get('gtd') or {}).get('split_required')
                        and all(split['state'] == 'done' for split in doc['splits'])):
                    selection = (await run_local(split_selection, doc, result))
                    if selection:
                        result['gtd']['selection']=selection
                        result['gtd']['state']='select_source'
                        amounts=selection['parts']+[selection['remaining_quantity']]
                        result['gtd']['message']=(f"Возьмите один КМ {selection['pn']} на {selection['source_quantity']} шт. "
                            + 'Считайте его для разделения на '+', '.join(str(q)+' шт.' for q in amounts)+'.')
                missing = [l['gtin'] for l in doc['lines'] if l['gtin'] and not l['pn'] and l['gtin'] not in pns]
                resolved, warnings = await resolve_pns(service, missing, doc['org_inn']) if missing and policy['auto_pn'] else ({}, [])
                if policy['auto_pn']:
                    (await run_local(store.fill_pns, document_id, {**pns, **resolved}))
                result['warnings'] = warnings
            elif doc.get('receipt_mode')=='pn':
                from warehouse_pn_receipt import check_pn_receipt
                result = await check_pn_receipt(service, doc)
            else:
                result = (await run_local(receipt_results, doc))
            result['checked_at'] = datetime.now(timezone.utc).isoformat()
            result['policy'] = {'settings_revision': doc['runtime_settings']['revision'],
                                'shipment_statuses': policy['shipment_statuses'], 'strict_owner': bool(doc['strict_owner']),
                                'owner_mismatch_until': policy['owner_mismatch_until']}
            checked=(await run_local(store.finish_check, document_id, check_id, check_version, result))
            if checked['can_complete'] and any(split.get('workflow') == 'selected' for split in checked['splits']):
                return (await run_local(store.complete, document_id))
            return checked
    except BaseException:
        (await run_local(store.cancel_check, document_id, check_id))
        raise



@timed_async('warehouse.split', id_arg=2)
async def select_split_source(store, service, document_id, raw_code, selection_id, version):
    check_id,doc=(await run_local(store.begin_check, document_id,invalidate_result=False))
    try:
        selection=(doc.get('result') or {}).get('gtd',{}).get('selection')
        if (not doc['check_current'] or not selection or selection['id'] != selection_id or doc['version'] != version
                or doc.get('scan_rejection') or doc['split_locked']):
            raise warehouse_store.WarehouseError('План разделения изменился. Обновите накладную.',409)
        client = getattr(service, 'division', None)
        if not client or not client.enabled:
            raise warehouse_store.WarehouseError('Автоматическое разделение не настроено. Обратитесь к ответственному.',409)
        scanned=scan_data(raw_code)
        source=next((scan for scan in doc['scans'] if scan['id'] in selection['candidate_scan_ids']
                     and scan['cis']==scanned['cis']),None)
        if source is None or not scanned['has_crypto']:
            raise warehouse_store.WarehouseError(f"Считайте полный КМ {selection['pn']} на {selection['source_quantity']} шт.")
        async with asyncio.timeout(doc['runtime_settings']['values']['check_timeout_seconds']):
            proof,_=await shipment_results(service,{**doc,'scans':[{**source,**scanned}]})
        if proof['codes'][0]['errors'] or proof['codes'][0]['quantity'] != selection['source_quantity']:
            raise warehouse_store.WarehouseError('Выбранный КМ не прошёл проверку: '+
                '; '.join(proof['codes'][0]['errors'] or ['изменилось количество в КМ']))
        plan=dict(scan_id=source['id'],parts=selection['parts'])
        await start_gtd_splits(store,service,doc,{'ok':False,'gtd':{'split_required':[plan]}},
                              selection={**selection,'check_id':check_id})
    finally:
        (await run_local(store.cancel_check, document_id,check_id))
    return (await run_local(store.get, document_id))


@timed_async('warehouse.scan', id_arg=2)
async def add_warehouse_scan(store, service, document_id, raw_code, document_gtin=None, pn_confirmed=False, pn_line_id=None, *, live_check=False):
    requested_gtin,requested_confirmation=document_gtin,pn_confirmed
    for attempt in range(2):
        document_gtin,pn_confirmed=requested_gtin,requested_confirmation
        doc=(await run_local(store.get, document_id))
        if doc['kind'] in ('receipt', 'shipment'):
            from receipt_kitu import transport_number, receive
            number = transport_number(raw_code)
            if number:
                return await receive(store, service, doc, number, pn_line_id, live_check, document_gtin, pn_confirmed)
        if doc.get('receipt_mode')=='pn':
            from warehouse_pn_receipt import add_pn_receipt_scan
            return await add_pn_receipt_scan(store,service,doc,raw_code,pn_line_id)
        if doc.get('scan_rejection'):
            raise warehouse_store.WarehouseError('Подтвердите изъятие ошибочной позиции для проверки.',409,code='isolation_required')
        # A terminal may request an extra check, never relax document policy.
        immediate = doc['check_on_scan'] or live_check
        if (doc['kind']=='shipment' and not doc['runtime_settings']['values']['worker_confirm_shipment_pn']):
            try:parsed=scan_data(raw_code)
            except warehouse_store.WarehouseError as exc:
                if immediate:return (await run_local(store.reject_scan, document_id,raw_code,exc.message))
                raise
            marked={line['gtin'] for line in doc['lines'] if line['gtin']}
            remembered=(await run_local(store.remembered_shipment_pn, document_id,parsed['gtin']))
            if parsed['gtin'] not in marked and not remembered:
                raise warehouse_store.WarehouseError(f'GTIN {parsed["gtin"]} отсутствует в задании. Новое соответствие PN должен утвердить ответственный. '
                    'Отложите упаковку отдельно и обратитесь к администратору.',409,code='pn_approval_required')
            if document_gtin and parsed['gtin'] not in marked and remembered and document_gtin!=remembered['document_gtin']:
                raise warehouse_store.WarehouseError('Используйте утверждённое ответственным соответствие PN.',409,code='pn_approval_required')
        if not immediate:
            return (await run_local(store.add_scan, document_id,scan_data(raw_code),document_gtin,pn_confirmed))
        added = None
        try:
            scan=scan_data(raw_code)
            if any(item['cis']==scan['cis'] for item in doc['scans']):
                return (await run_local(store.add_scan, document_id,scan,document_gtin,pn_confirmed,checked_version=doc['version']))
            # Resolve inherited PN for a replacement label before API/document validation.
            for split in doc['splits']:
                if split['state']=='ready_to_rescan' and any(split_scan_identity(item['cis'])==scan['cis'] for item in split['expected_codes']):
                    original=next((item for item in doc.get('source_confirmations',[]) if item['scan_id']==split['source_scan_id']),None)
                    if original:
                        document_gtin=original['document_gtin'];pn_confirmed=True
            if doc['kind']=='shipment' and document_gtin is None:
                remembered=(await run_local(store.remembered_shipment_pn, document_id,scan['gtin']))
                if remembered:
                    document_gtin=remembered['document_gtin'];pn_confirmed=True
            if (doc['kind']=='shipment' and document_gtin is None
                    and not any(line['gtin']==scan['gtin'] for line in doc['lines'])):
                raise warehouse_store.WarehouseError(
                    f"GTIN {scan['gtin']} отсутствует в составе документа. Выберите PN и подтвердите соответствие.",
                    code='gtin_not_in_document')
            candidate={**scan,'id':'candidate','scanned_at':datetime.now(timezone.utc).isoformat(),
                       'document_gtin':document_gtin if pn_confirmed else None}
            if candidate['document_gtin']:
                line=next((l for l in doc['lines'] if l['gtin']==document_gtin),None)
                candidate['confirmed_pn']=line['pn'] if line else ''
            async with asyncio.timeout(doc['runtime_settings']['values']['check_timeout_seconds']):
                result,_=await shipment_results(service,{**doc,'scans':doc['scans']+[candidate]})
            detail=next(item for item in result['codes'] if item['scan_id']=='candidate')
            if detail.get('verification_pending'):
                raise unavailable()
            errors=list(detail['errors'])
            target=document_gtin if pn_confirmed else scan['gtin']
            if any(row['gtin']==target and row['remaining']<0 for row in result['rows']):
                errors.append('Количество превышает план документа')
            if doc['kind']=='receipt':
                receipt=receipt_results({**doc,'scans':[candidate]})
                errors.extend(receipt['codes'][0]['errors'])
                expected=next((item for item in doc['expected'] if item['cis']==scan['cis']),None)
                if expected and detail['quantity'] != expected['quantity']:
                    errors.append('Количество ЧЗ не совпадает с исходным документом приёмки')
            if errors:
                return (await run_local(store.reject_scan, document_id,raw_code,'; '.join(dict.fromkeys(errors)),scan['cis']))
            added=(await run_local(store.add_scan, document_id,scan,document_gtin,pn_confirmed,checked_version=doc['version'],verification=detail))
            if doc['kind']=='shipment' and result['rows'] and all(row['remaining']==0 for row in result['rows']):
                try:
                    await check_document(store,service,document_id)
                except Exception:
                    # The scan was accepted; a failed full-document check stays retryable.
                    pass
            return added
        except warehouse_store.WarehouseError as exc:
            if added is not None:
                return added
            if exc.code=='scan_version_changed' and attempt==0:
                continue
            if exc.status in (409,503) or exc.code=='gtin_not_in_document':
                raise
            return (await run_local(store.reject_scan, document_id,raw_code,exc.message))
        except TimeoutError:
            if added is not None:
                return added
            raise unavailable()
    raise warehouse_store.WarehouseError('Документ изменился. Повторите сканирование.',409)
