"""Import snapshot tabs and a live accounting queue of shipments ready for XML."""
import io
import json
from collections import defaultdict
from datetime import date

import xlsxwriter


# Virtual accounting cutover: compare the warehouse document date, not download/import time.
XML_READY_FROM = date(2026, 12, 1)


def ready_for_xml(document, was_filled=False):
    """Use the same completed/current-check gate as XML preparation."""
    from upd_xml import check_document
    from warehouse_store import WarehouseError
    if was_filled:
        return False
    try:
        if date.fromisoformat(document['date']) < XML_READY_FROM:
            return False
        check_document(document)
    except (ValueError, KeyError, WarehouseError):
        return False
    result = document.get('result') or {}
    return bool(document.get('scans') and any(line['gtin'] for line in document['lines'])
                and document.get('gtd_state') == 'ready' and (result.get('gtd') or {}).get('ok')
                and not document.get('checking') and not document.get('split_locked') and all(s['state'] == 'done' for s in document.get('splits', []))
                and not document.get('scan_rejection') and not document.get('open_issues')
                and not document.get('pending_returns')
                and not any(code.get('errors') for code in result.get('codes', []))
                and not any(row.get('remaining') != 0 for row in result.get('rows', [])))


def current_report(store, report_id):
    """Refresh XML readiness in one read-only database snapshot.

    One accounting Number can cover several warehouse tasks, even in different
    imports. Never advertise that Number until every associated marked task is
    ready; show all its warehouse links together. The other tabs stay snapshots.
    """
    from warehouse_store import WarehouseError
    with store.connection() as connection:
        saved = connection.execute('SELECT report FROM warehouse_bulk_reports WHERE id=?', (report_id,)).fetchone()
        if not saved:
            raise WarehouseError('Отчёт загрузки не найден', 404)
        report = json.loads(saved['report'])
        wanted = {item['document_id'] for item in report['results']
                  if item.get('document_id') and item.get('status') in ('created', 'updated', 'unchanged')
                  and item.get('has_marked_goods', True)}
        report['xml_ready_shipments'] = []
        if not wanted:
            return report
        # Number can change without changing GTD quantities. Use the latest
        # successful import per task, rather than a stale report's old mapping.
        latest = {}
        rows = connection.execute("""SELECT json_extract(entry.value,'$.document_id') document_id,
                    entry.value FROM warehouse_bulk_reports batch,json_each(batch.report,'$.results') entry
                WHERE json_extract(entry.value,'$.document_id') IS NOT NULL
                  AND json_extract(entry.value,'$.status') IN ('created','updated','unchanged')
                ORDER BY batch.rowid DESC""")
        for row in rows:
            if row['document_id'] not in latest:
                latest[row['document_id']] = json.loads(row['value'])
        groups = defaultdict(set)
        candidates = set()

        def accounting_key(item, link):
            return (item.get('org_inn') or '', item.get('recipient_inn') or '', link['number'])

        for document_id, item in latest.items():
            if not item.get('has_marked_goods', True):
                continue
            for link in item.get('accounting_links', []):
                # A missing accounting Number cannot tell accounting which XML to prepare.
                if not link.get('number'):
                    continue
                key = accounting_key(item, link)
                groups[key].add(document_id)
                if document_id in wanted:
                    candidates.add(key)
        needed = {document_id for key in candidates for document_id in groups[key]}
        documents = {}
        eligible = set()
        for document_id in needed:
            try:
                document = store._snapshot(connection, document_id, include_deleted=True)
            except WarehouseError as exc:
                if exc.status != 404:
                    raise
                continue
            documents[document_id] = document
            was_filled = bool(connection.execute("""SELECT 1 FROM upd_uploads
                    WHERE document_id=? AND output IS NOT NULL
                    UNION ALL SELECT 1 FROM warehouse_events
                    WHERE document_id=? AND action='upd_prepared' LIMIT 1""",
                    (document_id, document_id)).fetchone())
            if ready_for_xml(document, was_filled):
                eligible.add(document_id)
        ready_numbers = {key for key in candidates if groups[key] <= eligible}
        for document_id, item in latest.items():
            if document_id not in eligible:
                continue
            links = [link for link in item.get('accounting_links', [])
                     if accounting_key(item, link) in ready_numbers]
            if not links:
                continue
            document = documents[document_id]
            report['xml_ready_shipments'].append({
                **{key:document[key] for key in ('number','recipient_name','recipient_inn','org_inn')},
                'document_id':document_id, 'invoice_id':item['invoice_id'], 'accounting_links':links})
        return report


def report_sheets(report):
    clients = {}
    links = defaultdict(int)
    missing = []
    for item in report['results']:
        policy = item.get('marking_policy') or {}
        marked_task = (bool(item.get('document_id'))
                       and item.get('status') in ('created', 'updated', 'unchanged')
                       and item.get('has_marked_goods', True))
        if marked_task and policy.get('action') == 'clarify':
            inn = item.get('recipient_inn') or ''
            key = (inn, policy.get('warning') or 'Уточните действие с КМ у менеджера')
            clients.setdefault(key, item.get('recipient_name') or 'Наименование не заполнено')
        if not item.get('document_id'):
            continue
        if item.get('gtd_state') in ('pending', 'invalid'):
            status = ('Бухгалтерская накладная не готова' if item['gtd_state'] == 'pending'
                      else 'Разбивка требует исправления')
            missing.append([item['number'], item['invoice_id'], item.get('recipient_name') or '',
                            item.get('recipient_inn') or '', item.get('org_inn') or '',
                            status, item.get('gtd_message') or ''])
    for item in report.get('xml_ready_shipments', []):
        for link in item.get('accounting_links', []):
            key = (link['number'], item['number'], item['invoice_id'],
                   item.get('recipient_name') or '', item.get('recipient_inn') or '',
                   item.get('org_inn') or '', link['good_id'], link['declaration'])
            links[key] += link['quantity']
    return {
        'Уточнить действия с КМ': [['Клиент', 'ИНН', 'Статус'],
            *[[name, inn, reason] for (inn, reason), name in clients.items()]],
        'Готовы к XML УПД': [['Бухгалтерская накладная (Number)', 'Складское задание', 'InvoiceId',
            'Клиент', 'ИНН получателя', 'ИНН отправителя', 'GoodId', 'ГТД', 'Количество, шт.'],
            *[[*key, quantity] for key, quantity in links.items()]],
        'Ожидают бухнакладных': [['Складское задание', 'InvoiceId', 'Клиент', 'ИНН получателя',
            'ИНН отправителя', 'Статус', 'Пояснение'], *missing],
    }


def export_report(report):
    stream = io.BytesIO()
    book = xlsxwriter.Workbook(stream, {'in_memory': True, 'strings_to_formulas': False,
                                       'strings_to_urls': False})
    head = book.add_format({'bold': True, 'bg_color': '#DCEAF5', 'text_wrap': True, 'border': 1})
    text = book.add_format({'num_format': '@', 'valign': 'top', 'text_wrap': True})
    number = book.add_format({'num_format': '#,##0', 'valign': 'top'})
    for title, rows in report_sheets(report).items():
        sheet = book.add_worksheet(title)
        sheet.freeze_panes(1, 0)
        sheet.set_row(0, 32)
        for col, label in enumerate(rows[0]):
            width = 52 if label in ('Статус', 'Пояснение') else 38 if label == 'Клиент' else 26
            sheet.set_column(col, col, width)
        for r, row in enumerate(rows):
            for c, value in enumerate(row):
                if isinstance(value, str):
                    sheet.write_string(r, c, value[:32767], head if r == 0 else text)
                else:
                    sheet.write(r, c, value, head if r == 0 else number)
        sheet.autofilter(0, 0, max(0, len(rows)-1), len(rows[0])-1)
    book.close()
    return stream.getvalue()
