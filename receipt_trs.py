"""TRS registrations for accepted domestic PN receipt scans, including history."""
import json
import time

from local_work import run_local
from warehouse_excel import positive_integer


# Completed/archived receipts keep their accepted scan membership. Removed
# scans and revoked/deleted receipts are deliberately not receipt evidence.
SOURCE = '''SELECT s.*,p.document_gtin,p.pn,l.pn AS current_pn,d.org_inn,v.result AS verification_result
    FROM warehouse_scans s JOIN warehouse_documents d ON d.id=s.document_id
    JOIN warehouse_scan_pn_confirmations p ON p.scan_id=s.id
    JOIN warehouse_receipt_pn_lines l ON l.id=p.document_gtin AND l.document_id=d.id
    LEFT JOIN warehouse_scan_verifications v ON v.scan_id=s.id
    WHERE d.kind='receipt' AND d.receipt_mode='pn' AND d.deleted_at IS NULL'''


def enqueue(store, connection, scan, document_id, detail=None):
    detail = detail or json.loads(scan.get('verification_result') or '{}')
    evidence = dict(GTIN=scan['gtin'], PN=scan.get('confirmed_pn') or scan.get('pn') or '',
                    QuantityInPack=detail.get('quantity'), owner_inn=detail.get('owner_inn'), status=detail.get('status'))
    inserted = connection.execute('''INSERT OR IGNORE INTO warehouse_receipt_trs(cis,scan_id,document_id,payload)
        VALUES(?,?,?,?)''', (scan['cis'], scan['id'], document_id, json.dumps([evidence], ensure_ascii=False))).rowcount
    if inserted:
        store._event(connection, document_id, 'receipt_trs_queued',
                     dict(cis=scan['cis'], scan_id=scan['id']), actor='system')
    else:
        connection.execute('''UPDATE warehouse_receipt_trs SET state='waiting',scan_id=?,document_id=?,retry_after=0,error=''
            WHERE cis=? AND state='cancelled' ''', (scan['id'], document_id, scan['cis']))


def discover(store):
    """Restart-safe backfill. Deduplicate by actual KI, not by scan or task."""
    with store.connection(True) as db:
        rows = db.execute(SOURCE + ''' AND NOT EXISTS(SELECT 1 FROM warehouse_receipt_trs q
            WHERE q.cis=s.cis AND q.state<>'cancelled') ORDER BY s.scanned_at,s.id LIMIT 1000''').fetchall()
        for row in rows:
            enqueue(store, db, dict(row), row['document_id'])
        return len(rows)


def due(store):
    with store.connection() as db:
        return bool(db.execute("SELECT 1 FROM warehouse_receipt_trs WHERE state IN ('waiting','pending') AND retry_after<=? LIMIT 1",
                               (time.time(),)).fetchone())


def candidates(store):
    with store.connection() as db:
        requests = [dict(row) for row in db.execute('''SELECT * FROM warehouse_receipt_trs
            WHERE state IN ('waiting','pending') AND retry_after<=? ORDER BY cis LIMIT 1000''', (time.time(),))]
        result = []
        for request in requests:
            scan = db.execute(SOURCE + ' AND s.cis=? ORDER BY s.scanned_at DESC,s.id DESC LIMIT 1', (request['cis'],)).fetchone()
            result.append((request, dict(scan) if scan else None))
        return result


def defer(store, request, error, *, cancelled=False, delay=60):
    with store.connection(True) as db:
        db.execute('''UPDATE warehouse_receipt_trs SET state=?,retry_after=?,error=?,attempts=attempts+1
            WHERE cis=? AND state<>'published' ''',
                   ('cancelled' if cancelled else 'waiting', time.time() + delay, str(error)[:2000], request['cis']))
        store._event(db, request['document_id'], 'receipt_trs_result',
                     dict(cis=request['cis'], result='cancelled' if cancelled else 'deferred', error=str(error)[:2000]), actor='system')


def save_prepared(store, request, scan, payload):
    with store.connection(True) as db:
        current = db.execute(SOURCE + ' AND s.id=?', (scan['id'],)).fetchone()
        if not current or current['pn'] != scan['pn'] or current['current_pn'] != scan['pn']:
            return False
        db.execute('''UPDATE warehouse_receipt_trs SET payload=?,state='pending',scan_id=?,document_id=?,error=''
            WHERE cis=? AND state<>'published' ''',
                   (json.dumps([payload], ensure_ascii=False), scan['id'], scan['document_id'], request['cis']))
        return True


def evidence(store, request, scan, info):
    payload = dict(Code=scan['code'], GTIN=scan['gtin'], PN=scan['pn'],
                   QuantityInPack=info.quantity_in_pack, owner_inn=info.owner_inn, status=info.status)
    with store.connection(True) as db:
        db.execute("UPDATE warehouse_receipt_trs SET payload=? WHERE cis=? AND state<>'published'",
                   (json.dumps([payload], ensure_ascii=False), request['cis']))


async def prepare(store, service):
    from accounting_export import code38
    grouped = {}
    for request, scan in await run_local(candidates, store):
        if not scan:
            await run_local(defer, store, request, 'Скан изъят или приёмка отменена', cancelled=True)
            continue
        via_kitu = json.loads(scan.get('verification_result') or '{}').get('kitu')
        if (not scan['has_crypto'] and not via_kitu) or not scan['pn'].strip() or scan['pn'] != scan['current_pn']:
            await run_local(defer, store, request, 'Нет полного КМ или действующего подтверждения PN', delay=3600)
            continue
        try:
            scan['code'] = code38(scan['cis'])
        except ValueError as exc:
            await run_local(defer, store, request, str(exc), delay=3600)
            continue
        grouped.setdefault(scan['org_inn'], []).append((request, scan))
    for inn, group in grouped.items():
        try:
            checked = await service.scan_batch([scan['raw_code'] for _, scan in group], inn)
            if len(checked) != len(group):
                raise ValueError('ЧЗ вернул неполные сведения о КМ')
        except Exception as exc:
            for request, _ in group:
                await run_local(defer, store, request, 'Ошибка ЧЗ: ' + str(exc))
            continue
        verified = []
        for (request, scan), info in zip(group, checked):
            await run_local(evidence, store, request, scan, info)
            if info.error_category or not info.api_checked:
                await run_local(defer, store, request, 'Ошибка ЧЗ: ' + (info.error_message or 'Проверка КМ недоступна'))
                continue
            try:
                if (info.raw_api or {}).get('gtin') != scan['gtin']:
                    raise ValueError('Нет достоверного ответа ЧЗ по GTIN КМ')
                if info.status != 'INTRODUCED':
                    raise ValueError('Статус КМ: ' + str(info.status) + '; в TRS допускается INTRODUCED')
                quantity = positive_integer(info.quantity_in_pack)
                verified.append((request, scan, info, quantity))
            except ValueError as exc:
                await run_local(defer, store, request, str(exc), delay=3600)
        if not verified:
            continue
        try:
            # Existing KI-paired lookup: no declaration is allowed, API errors retry.
            declarations = await service.lookup_gtd_batch([scan['code'] for _, scan, _, _ in verified], inn, allow_missing=True)
        except Exception as exc:
            for request, _, _, _ in verified:
                await run_local(defer, store, request, 'Ошибка ЧЗ при запросе ГТД: ' + str(exc))
            continue
        for request, scan, info, quantity in verified:
            payload = dict(Code=scan['code'], QuantityInPack=quantity, GTIN=scan['gtin'], PN=scan['pn'],
                           DeclarationNumber=declarations.get(scan['code']) or '', owner_inn=info.owner_inn,
                           status=info.status, scan_id=scan['id'], cis=scan['cis'], scanned_at=scan['scanned_at'])
            if not await run_local(save_prepared, store, request, scan, payload):
                await run_local(defer, store, request, 'Приёмка или PN изменились во время проверки')


def requests(store):
    with store.connection() as db:
        return [dict(row, receipt_cis=row['cis']) for row in db.execute('''SELECT * FROM warehouse_receipt_trs
            WHERE state='pending' AND retry_after<=? ORDER BY cis LIMIT 1000''', (time.time(),))]


def assigned(store, batch, run_id):
    with store.connection(True) as db:
        for request in batch:
            db.execute("UPDATE warehouse_receipt_trs SET run_id=?,attempts=attempts+1 WHERE cis=? AND state='pending'",
                       (run_id, request['receipt_cis']))


def failed(store, batch, error):
    for request in batch:
        defer(store, request, 'Ошибка публикации TRS: ' + str(error))


def reconcile(store, completed):
    with store.connection(True) as db:
        for request in db.execute("SELECT * FROM warehouse_receipt_trs WHERE state<>'published' AND run_id IS NOT NULL").fetchall():
            if request['run_id'] in completed:
                db.execute("UPDATE warehouse_receipt_trs SET state='published',published_at=?,error='' WHERE cis=?",
                           (completed[request['run_id']], request['cis']))
                store._event(db, request['document_id'], 'receipt_trs_result',
                             dict(cis=request['cis'], scan_id=request['scan_id'], result='published',
                                  run_id=request['run_id'], codes=json.loads(request['payload'])), actor='system')
