"""Read-only shipment history for warehouse workers."""
import json
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
PAGE_SIZE = 30


def history(connection, query, start, end, page, selected):
    connection.create_function('wh_fold', 1, lambda value: (value or '').casefold())
    where = """FROM warehouse_documents d
        LEFT JOIN warehouse_shipment_sources s ON s.document_id=d.id
        WHERE d.kind='shipment' AND d.status!='draft'
        AND d.deleted_at IS NULL AND d.archived_at IS NULL
        AND d.worker_hidden_at IS NOT NULL AND d.shipped_at IS NULL"""
    args = []
    for day, op in [(start, '>='), (end, '<=')]:
        if day:
            where += f" AND date(d.worker_hidden_at, '+3 hours') {op} ?"
            args.append(day.isoformat())
    if query.strip():
        where += """ AND (instr(wh_fold(d.number),?) OR instr(wh_fold(d.recipient_name),?)
                     OR instr(wh_fold(s.invoice_id),?) OR instr(wh_fold(d.id),?))"""
        args.extend([query.strip().casefold()] * 4)
    if selected:
        where += ' AND d.id=?'
        args.append(selected)
    rows = connection.execute("""SELECT d.id,d.number,d.date,d.org_name,d.recipient_name,
        d.worker_hidden_at,s.invoice_id """ + where + """
        ORDER BY d.worker_hidden_at DESC,d.id
        LIMIT ? OFFSET ?""", (*args, PAGE_SIZE + 1, 0 if selected else (page-1)*PAGE_SIZE)).fetchall()
    docs = [dict(row) for row in rows[:PAGE_SIZE]]
    for doc in docs:
        doc['worker_hidden_at'] = datetime.fromisoformat(
            doc['worker_hidden_at']).astimezone(MSK).strftime('%d.%m.%Y %H:%M')
    result = dict(docs=docs, more=len(rows)>PAGE_SIZE)
    if selected and docs:
        result['lines'] = connection.execute(
            """WITH items AS (
                   SELECT pn,gtin,quantity FROM warehouse_shipment_items WHERE document_id=?
               )
               SELECT pn,gtin,quantity FROM items
               UNION ALL SELECT pn,gtin,quantity FROM warehouse_lines
               WHERE document_id=? AND NOT EXISTS (SELECT 1 FROM items WHERE items.gtin=warehouse_lines.gtin)
               UNION ALL SELECT pn,'Без маркировки',quantity FROM warehouse_unmarked_lines
               WHERE document_id=? ORDER BY pn,gtin""",
            (selected, selected, selected)).fetchall()
        result['codes'] = scan_details(connection, selected)
    return result


def scan_details(connection, selected):
    checked = {}
    row = connection.execute(
        'SELECT result,created_at FROM warehouse_checks WHERE document_id=? ORDER BY created_at DESC,id DESC LIMIT 1',
        (selected,)).fetchone()
    if row:
        checked = {item.get('scan_id'): item for item in json.loads(row['result']).get('codes', [])}
    codes = []
    for scan in connection.execute(
            """SELECT s.id,s.cis,s.gtin,v.result,v.checked_at
               FROM warehouse_scans s LEFT JOIN warehouse_scan_verifications v ON v.scan_id=s.id
               WHERE s.document_id=? ORDER BY s.scanned_at,s.id""", (selected,)):
        item = checked.get(scan['id'])
        if scan['result'] and (not item or scan['checked_at'] >= row['created_at']):
            item = json.loads(scan['result'])
        item = item or {}
        api = item.get('api') or item
        raw = api.get('raw_api') or {}
        values = (item.get('quantity'), api.get('quantity_in_pack'), raw.get('quantityInPack'))
        quantity = next((int(v) for v in values if str(v).isdecimal() and int(v) > 0), None)
        codes.append(dict(cis=scan['cis'], gtin=scan['gtin'], quantity=quantity))
    return codes
