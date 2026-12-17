"""Transition owner verification and transactional TRS outbox; accounting is mandatory."""
import json
import re
import time

from gtd import introduced_before_transition

MESSAGE = 'КМ введён в оборот до 01.12.2026. Переходный порядок не отменяет проверку бухгалтерской накладной и ГТД.'


def transition_gtins(doc):
    if not doc.get('gtd_required') or doc.get('gtd_state') != 'pending':
        return {}
    items = [item for item in doc.get('shipment_items', []) if item['gtin']]
    missing = set(json.loads(doc.get('gtd_missing_items') or '[]'))
    if not missing:
        # Old tasks retain their scans. A historic error proves absence only
        # for the named GoodId; other lines must still have real accounting rows.
        match = re.search(r'GoodId (\d+),', doc.get('gtd_message') or '')
        if match:
            missing = {match[1]}
        elif not doc.get('gtd_rows') and (doc.get('gtd_message') or '') in (
            '', 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.'):
            missing = {item['good_id'] for item in items}
    covered = {row['good_id'] for row in doc.get('gtd_rows', [])}
    if any(item['good_id'] not in missing | covered for item in items) or missing & covered:
        return {}
    result = {}
    for item in items:
        if item['good_id'] in missing:
            # Scanner quantities are grouped by GTIN, so ambiguous GoodIds
            # cannot be exempted independently.
            if sum(other['gtin'] == item['gtin'] for other in items) != 1:
                return {}
            result[item['gtin']] = item['good_id']
    return result


def accounting_owner_gtins(doc):
    """Allow owner-date verification without bypassing real accounting rows."""
    if not doc.get('gtd_required') or doc.get('gtd_state') != 'ready':
        return {}
    items = [item for item in doc.get('shipment_items', []) if item['gtin']]
    result = {}
    for item in items:
        gtin, good = item['gtin'], item['good_id']
        if sum(other['gtin'] == gtin for other in items) != 1:
            continue
        rows = [r for r in doc.get('gtd_rows', []) if r['gtin'] == gtin]
        if (rows and all(r['good_id'] == good for r in rows)
                and sum(r['quantity'] for r in rows) == item['quantity']):
            result[gtin] = good
    return result


async def verify_dates(service, doc, details):
    from accounting_export import code38
    missing = transition_gtins(doc)
    accounting = accounting_owner_gtins(doc)
    # No extra API lookup for ordinary owner-valid accounting positions.
    owner_targets = {d['document_gtin'] for d in details
                     if d.get('owner_error') and d.get('document_gtin') in accounting}
    candidates = [d for d in details if d.get('document_gtin') in missing.keys() | owner_targets
                  and (not d['errors'] or d['errors'] == [d.get('owner_error')])
                  and d['status'] == 'INTRODUCED']
    if not candidates:
        return
    try:
        records = await service.lookup_gtd_batch([code38(d['cis']) for d in candidates], doc['org_inn'],
                                                allow_missing=True, include_attributes=True)
    except Exception:
        # Optional metadata failure never authorizes completion.
        return
    for detail in candidates:
        record = records.get(code38(detail['cis'])) or {}
        detail['introduced_date'] = record.get('introduced_date')
        detail['declaration_number'] = record.get('declaration_number')
        detail['legacy_candidate'] = bool(record.get('found') and record.get('status') == 'INTRODUCED'
                                          and introduced_before_transition(record.get('introduced_date')))

    # A known external owner is permitted only for a completely verified,
    # fully counted position with a confirmed product PN.
    for gtin in missing.keys() | owner_targets:
        position = [d for d in details if d['document_gtin'] == gtin]
        pn = next((line['pn'] for line in doc['lines'] if line['gtin'] == gtin), '')
        expected = sum(item['quantity'] for item in doc['shipment_items'] if item['gtin'] == gtin)
        if (not position or not pn.strip()
                or sum(d.get('quantity') or 0 for d in position) != expected
                or any(not d.get('legacy_candidate') or
                       (d['errors'] and d['errors'] != [d.get('owner_error')]) or
                       (d['gtin'] != gtin and d.get('confirmed_pn') != pn) for d in position)):
            continue
        for detail in position:
            if detail.get('owner_error'):
                detail['errors'].remove(detail['owner_error'])
                detail['legacy_owner_warning'] = detail['owner_error'].replace('; замените КМ', '') + '. Применён переходный порядок; фактический владелец сохранён.'
                if gtin in accounting:
                    detail['legacy_transition'] = True
                    detail['good_id'] = accounting[gtin]


def enqueue(store, connection, doc):
    from accounting_export import code38
    payload = []
    for detail in doc['result']['codes']:
        if not detail.get('legacy_transition'):
            continue
        pn = next((line['pn'] for line in doc['lines'] if line['gtin'] == detail['document_gtin']), '')
        model = ((detail.get('api') or {}).get('raw_api') or {}).get('model')
        if isinstance(model, str) and model.strip():
            pn = model.strip()
        payload.append(dict(Code=code38(detail['cis']), GTIN=detail['gtin'],
                            QuantityInPack=detail['quantity'], PN=pn,
                            DeclarationNumber=detail.get('declaration_number') or '',
                            good_id=detail['good_id'], cis=detail['cis'],
                            introduced_date=detail['introduced_date'], owner_inn=detail['owner_inn']))
        payload[-1]['owner_exception'] = bool(detail.get('legacy_owner_warning'))
    inserted = connection.execute('''INSERT OR IGNORE INTO warehouse_transition_exports
        (document_id,version,payload) VALUES(?,?,?)''',
        (doc['id'], doc['version'], json.dumps(payload, ensure_ascii=False))).rowcount
    if inserted:
        store._event(connection, doc['id'], 'legacy_transition',
                     dict(version=doc['version'], codes=payload, trs='pending'), actor='system')


def requests(store):
    with store.connection() as connection:
        return [dict(row) for row in connection.execute('''SELECT * FROM warehouse_transition_exports
            WHERE state='pending' AND retry_after<=? ORDER BY document_id,version''', (time.time(),))]


def assigned(store, batch, run_id):
    with store.connection(True) as connection:
        for request in batch:
            connection.execute('''UPDATE warehouse_transition_exports SET run_id=?,attempts=attempts+1
                WHERE document_id=? AND version=? AND state='pending' ''',
                (run_id, request['document_id'], request['version']))


def failed(store, batch, error):
    with store.connection(True) as connection:
        for request in batch:
            connection.execute('''UPDATE warehouse_transition_exports SET retry_after=?,error=?
                WHERE document_id=? AND version=? AND state='pending' ''',
                (time.time() + 60, str(error)[:2000], request['document_id'], request['version']))
            store._event(connection, request['document_id'], 'legacy_transition_trs',
                         dict(version=request['version'], run_id=request.get('run_id'),
                              result='retry', error=str(error)[:2000]), actor='system')


def reconcile(store, completed):
    """A recovered immutable publication acknowledges exactly its assigned requests."""
    with store.connection(True) as connection:
        for request in connection.execute("SELECT * FROM warehouse_transition_exports WHERE state='pending' AND run_id IS NOT NULL").fetchall():
            if request['run_id'] in completed:
                connection.execute("UPDATE warehouse_transition_exports SET state='published',published_at=?,error='' WHERE document_id=? AND version=?",
                                   (completed[request['run_id']], request['document_id'], request['version']))
                store._event(connection, request['document_id'], 'legacy_transition_trs',
                             dict(version=request['version'], run_id=request['run_id'], result='published'), actor='system')
