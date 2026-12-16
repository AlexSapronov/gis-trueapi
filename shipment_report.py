"""Import snapshot tabs and a live accounting queue of shipments ready for XML."""
import io
import json
from collections import Counter, defaultdict
from datetime import date

import xlsxwriter


# Virtual accounting cutover: compare the warehouse document date, not download/import time.
XML_READY_FROM = date(2026, 12, 1)


def ready_for_xml(document):
    """The accounting queue follows packing readiness until admin shipment."""
    from warehouse_status import stage, attention_blocked
    if (document.get('shipment_mode') == 'samples' or document.get('kind') != 'shipment' or document.get('deleted_at')
            or document.get('shipped_at') or document.get('archived_at')):
        return False
    try:
        if date.fromisoformat(document['date']) < XML_READY_FROM:
            return False
        if stage(document) != 'packing_ready':
            return False
    except (ValueError, KeyError):
        return False
    result = document.get('result') or {}
    return bool(document.get('scans') and any(line['gtin'] for line in document['lines'])
                and document.get('gtd_state') == 'ready' and (result.get('gtd') or {}).get('ok')
                and not document.get('checking') and not document.get('split_locked') and all(s['state'] == 'done' for s in document.get('splits', []))
                and not document.get('scan_rejection') and not attention_blocked(document)
                and not any(code.get('errors') for code in result.get('codes', []))
                and not any(row.get('remaining') != 0 for row in result.get('rows', [])))


def latest_accounting_items(connection):
    """Return the latest task snapshot and retain the last binding for every task identity.

    A later warehouse import can change the warehouse invoice number while keeping
    InvoiceId. That must not erase the accounting rows already owned by the old
    identity: those rows remain reserved, but cannot be replayed onto the new task.
    """
    latest, skipped, historical = {}, {}, defaultdict(dict)
    rows = connection.execute("""SELECT json_extract(entry.value,'$.document_id') document_id,
                entry.value FROM warehouse_bulk_reports batch,json_each(batch.report,'$.results') entry
            WHERE json_extract(entry.value,'$.document_id') IS NOT NULL
              AND (json_extract(entry.value,'$.status') IN ('created','updated','unchanged')
                OR (json_extract(entry.value,'$.status')='skipped'
                    AND json_extract(entry.value,'$.accounting_metadata_only')=1))
            ORDER BY batch.rowid DESC""")

    def identity(item):
        return tuple(item.get(key) for key in ('org_inn','recipient_inn','number','invoice_id'))

    for row in rows:
        document_id = row['document_id']
        item = json.loads(row['value'])
        links = item.get('accounting_links') or []
        if links:
            key = identity(item)
            # Newest non-empty binding wins for this exact warehouse identity.
            historical[document_id].setdefault(key, {
                'org_inn': item.get('org_inn'),
                'recipient_inn': item.get('recipient_inn'),
                'number': item.get('number'),
                'invoice_id': item.get('invoice_id'),
                'accounting_links': links,
            })

        if document_id in latest:
            continue
        previous = skipped.get(document_id)
        if previous is not None and identity(previous) != identity(item):
            latest[document_id] = previous
            continue
        if (item.get('status') == 'unchanged' and item.get('gtd_state') == 'ready'
                and not links and not item.get('accounting_file_uploaded')):
            skipped.setdefault(document_id, item)
            continue
        latest[document_id] = item

    for document_id, item in skipped.items():
        latest.setdefault(document_id, item)
    for document_id, item in latest.items():
        item['historical_accounting_bindings'] = list(historical.get(document_id, {}).values())
    return latest


def matching_accounting_links(document, item):
    """Historical metadata is usable only against the current exact GTD allocation."""
    if not item or document.get('gtd_state') != 'ready':
        return []
    if any(item.get(key) != document.get(key) for key in
           ('org_inn','recipient_inn','number','invoice_id')):
        return []
    links = item.get('accounting_links') or []
    if not links or not all(link.get('number') for link in links):
        return []
    def key(row):
        return str(row['good_id']), row['declaration'], row['quantity']
    if Counter(map(key, links)) != Counter(map(key, document['gtd_rows'])):
        return []
    # A legacy Excel numeric recipient cell can lose leading zeroes. Only
    # tolerate this inside an already exactly bound report item, never when
    # identifying a new counterparty or matching the sender.
    def same_recipient(value, expected):
        if value == expected:
            return True
        return (isinstance(value, str) and isinstance(expected, str)
                and value.isascii() and expected.isascii()
                and value.isdigit() and expected.isdigit()
                and expected.startswith('0') and value == expected.lstrip('0'))
    if any(link.get('from_inn', document['org_inn']) != document['org_inn']
           or not same_recipient(link.get('to_inn', document['recipient_inn']), document['recipient_inn'])
           for link in links):
        return []
    return links


def current_report(store, report_id):
    """Refresh the global ready/unshipped queue in one read-only snapshot.

    Import counts and other sheets remain snapshots. The XML sheet uses every
    task's latest successful accounting links, regardless of report membership,
    previous downloads or successful XML filling.
    """
    from warehouse_store import WarehouseError
    with store.connection() as connection:
        saved = connection.execute('SELECT report FROM warehouse_bulk_reports WHERE id=?', (report_id,)).fetchone()
        if not saved:
            raise WarehouseError('Отчёт загрузки не найден', 404)
        report = json.loads(saved['report'])
        report['xml_ready_shipments'] = []
        from shipment_binding import closed_numbers, conflicts
        closed = closed_numbers(connection)
        latest = latest_accounting_items(connection)
        candidates = {row['id'] for row in connection.execute("""SELECT id FROM warehouse_documents
            WHERE kind='shipment' AND deleted_at IS NULL AND archived_at IS NULL AND shipped_at IS NULL
              AND date>=? AND status IN ('active','completed')""", (XML_READY_FROM.isoformat(),))}
        for document_id, item in latest.items():
            if document_id not in candidates or conflicts(item,closed) or not item.get('has_marked_goods', True):
                continue
            try:
                document = store._snapshot(connection, document_id, include_deleted=True)
            except WarehouseError as exc:
                if exc.status != 404:
                    raise
                continue
            if not ready_for_xml(document):
                continue
            links = matching_accounting_links(document, item)
            if not links:
                continue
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
    sheets = {
        'Уточнить действия с КМ': [['Клиент', 'ИНН', 'Статус'],
            *[[name, inn, reason] for (inn, reason), name in clients.items()]],
        'Готовы к XML УПД': [['Бухгалтерская накладная (Number)', 'Складское задание', 'InvoiceId',
            'Клиент', 'ИНН получателя', 'ИНН отправителя', 'GoodId', 'ГТД', 'Количество, шт.'],
            *[[*key, quantity] for key, quantity in links.items()]],
        'Ожидают бухнакладных': [['Складское задание', 'InvoiceId', 'Клиент', 'ИНН получателя',
            'ИНН отправителя', 'Статус', 'Пояснение'], *missing],
    }

    if 'accounting_counts' in report:
        warehouse = dict(created='Создано', updated='Обновлено', unchanged='Без изменений',
                         skipped='Пропущено', error='Ошибка')
        accounting = dict(corrected='Уточнены ГТД', linked_existing='Привязано вне списка Фларпа', linked='Привязано',
                          ambiguous='Неоднозначно', waiting='Ожидает', conflict='Конфликт',
                          invalid='Ошибка разбивки')
        audit = [['Складское задание', 'InvoiceId', 'Склад', 'Бухгалтерия', 'Номер УПД', 'Пояснение']]
        for item in report['results']:
            numbers = sorted({x['number'] for x in item.get('accounting_links', []) if x.get('number')})
            audit.append([item['number'], item['invoice_id'],
                          warehouse.get(item.get('warehouse_status', item['status']), 'Вне списка'),
                          accounting.get(item.get('accounting_status'), '—'), ', '.join(numbers),
                          item.get('gtd_message') or item.get('message', '')])
        sheets['Результаты импорта'] = audit
    return sheets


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
