"""Read-only shipment history for warehouse workers."""
from datetime import datetime, timedelta, timezone

MSK = timezone(timedelta(hours=3))
PAGE_SIZE = 30


def history(connection, query, start, end, page, selected):
    connection.create_function('wh_fold', 1, lambda value: (value or '').casefold())
    where = """FROM warehouse_documents d
        LEFT JOIN warehouse_shipment_sources s ON s.document_id=d.id
        WHERE d.kind='shipment' AND d.status!='draft'
        AND d.deleted_at IS NULL AND d.archived_at IS NULL
        AND COALESCE(d.shipped_at,d.worker_hidden_at) IS NOT NULL"""
    args = []
    for day, op in [(start, '>='), (end, '<=')]:
        if day:
            where += f" AND date(COALESCE(d.shipped_at,d.worker_hidden_at), '+3 hours') {op} ?"
            args.append(day.isoformat())
    if query.strip():
        where += """ AND (instr(wh_fold(d.number),?) OR instr(wh_fold(d.recipient_name),?)
                     OR instr(wh_fold(s.invoice_id),?) OR instr(wh_fold(d.id),?))"""
        args.extend([query.strip().casefold()] * 4)
    if selected:
        where += ' AND d.id=?'
        args.append(selected)
    rows = connection.execute("""SELECT d.id,d.number,d.date,d.org_name,d.recipient_name,
        d.shipped_at,d.worker_hidden_at,s.invoice_id """ + where + """
        ORDER BY COALESCE(d.shipped_at,d.worker_hidden_at) DESC,d.id
        LIMIT ? OFFSET ?""", (*args, PAGE_SIZE + 1, 0 if selected else (page-1)*PAGE_SIZE)).fetchall()
    docs = [dict(row) for row in rows[:PAGE_SIZE]]
    for doc in docs:
        for key in ('shipped_at', 'worker_hidden_at'):
            if doc[key]:
                doc[key] = datetime.fromisoformat(doc[key]).astimezone(MSK).strftime('%d.%m.%Y %H:%M')
    result = dict(docs=docs, more=len(rows)>PAGE_SIZE)
    if selected and docs:
        result['lines'] = connection.execute(
            """SELECT pn,gtin,quantity FROM warehouse_lines WHERE document_id=?
               UNION ALL SELECT pn,'Без маркировки',quantity FROM warehouse_unmarked_lines
               WHERE document_id=? ORDER BY pn,gtin""",
            (selected, selected)).fetchall()
        result['codes'] = [row['cis'] for row in connection.execute(
            'SELECT cis FROM warehouse_scans WHERE document_id=? ORDER BY scanned_at,id', (selected,))]
    return result
