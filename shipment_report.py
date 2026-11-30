"""Excel snapshot of a bulk shipment import, including actual customs allocations."""
import io
from collections import defaultdict

import xlsxwriter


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
        for link in item.get('accounting_links', []):
            key = (link['number'] or 'Number не указан', item['number'], item['invoice_id'],
                   item.get('recipient_name') or '', item.get('recipient_inn') or '',
                   item.get('org_inn') or '', link['good_id'], link['declaration'])
            links[key] += link['quantity']
        if item.get('gtd_state') in ('pending', 'invalid'):
            status = ('Бухгалтерская накладная не готова' if item['gtd_state'] == 'pending'
                      else 'Разбивка требует исправления')
            missing.append([item['number'], item['invoice_id'], item.get('recipient_name') or '',
                            item.get('recipient_inn') or '', item.get('org_inn') or '',
                            status, item.get('gtd_message') or ''])
    return {
        'Уточнить действия с КМ': [['Клиент', 'ИНН', 'Статус'],
            *[[name, inn, reason] for (inn, reason), name in clients.items()]],
        'Бухнакладные и задания': [['Бухгалтерская накладная (Number)', 'Складское задание', 'InvoiceId',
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
