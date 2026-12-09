"""Read-only shipment summary from persisted invoice quantities and GTD allocations."""
from collections import Counter, defaultdict
from datetime import date, datetime
import io

import xlsxwriter

from warehouse_store import WarehouseError


def build_report(store, org_inn: str, start: date, end: date):
    if start > end:
        raise WarehouseError('Дата начала не может быть позже даты окончания')
    totals, daily, detail, problems = Counter(), Counter(), [], []
    included = set()
    # shipped_at is written in UTC; use the business day in Moscow (UTC+3).
    # All data is read in a single transaction, not from scans or bulk import history.
    with store.connection() as db:
        documents = list(db.execute("""
            SELECT id, number, recipient_inn, gtd_state, date(shipped_at, '+3 hours') AS shipped_date,
                   datetime(shipped_at, '+3 hours') AS shipped_time
            FROM warehouse_documents
            WHERE kind='shipment' AND org_inn=? AND deleted_at IS NULL
              AND shipped_at IS NOT NULL AND COALESCE(shipment_mode, 'sale') != 'samples'
              AND date(shipped_at, '+3 hours') BETWEEN ? AND ?
            ORDER BY shipped_date, number, id
        """, (org_inn, start.isoformat(), end.isoformat())))
        for doc in documents:
            items = list(db.execute("""
                SELECT good_id,gtin,pn,quantity FROM warehouse_shipment_items
                WHERE document_id=? ORDER BY good_id,gtin
            """, (doc['id'],)))
            allocations = defaultdict(list)
            for row in db.execute("""
                SELECT good_id,gtin,quantity,declaration FROM warehouse_gtd_rows
                WHERE document_id=? ORDER BY position
            """, (doc['id'],)):
                allocations[(row['good_id'], row['gtin'])].append(row)
            def problem(pn, good_id, qty, message):
                problems.append([doc['shipped_date'], doc['number'], doc['recipient_inn'],
                                 pn, good_id, qty, message, doc['shipped_time']])
            if not items:
                problem('', '', None, 'Не сохранён исходный состав накладной (PN/GoodId)')
            for item in items:
                pn, qty = item['pn'], item['quantity']
                key = (item['good_id'], item['gtin'])
                rows = allocations.pop(key, [])
                if not pn.strip():
                    problem(pn, key[0], qty, 'Отсутствует PN')
                elif not key[1]:
                    problem(pn, key[0], qty, 'Для немаркируемой позиции ГТД в складской базе не сохраняется')
                elif doc['gtd_state'] != 'ready' or not rows:
                    problem(pn, key[0], qty, 'Нет подтверждённой разбивки по ГТД')
                elif (qty <= 0 or any(r['quantity'] <= 0 or not r['declaration'].strip() for r in rows)
                      or sum(r['quantity'] for r in rows) != qty):
                    problem(pn, key[0], qty, 'Количество или ГТД в разбивке не соответствует составу накладной')
                else:
                    for row in rows:
                        declaration, amount = row['declaration'], row['quantity']
                        totals[pn, declaration] += amount
                        daily[doc['shipped_date'], pn, declaration] += amount
                        detail.append([doc['shipped_date'], doc['number'], doc['recipient_inn'],
                                       pn, amount, declaration, key[0], doc['shipped_time']])
                    included.add(doc['id'])
            for (good_id, _), rows in allocations.items():
                problem('', good_id, sum(r['quantity'] for r in rows), 'ГТД без соответствующей исходной позиции')
    return {'rows': [[pn, qty, declaration] for (pn, declaration), qty in sorted(totals.items())],
            'daily': [[pn, qty, declaration, day] for (day, pn, declaration), qty in sorted(daily.items())],
            'detail': detail, 'problems': problems, 'documents': len(documents),
            'included_documents': len(included), 'quantity': sum(totals.values())}


def export_report(report, org_inn, start, end):
    stream = io.BytesIO()
    book = xlsxwriter.Workbook(stream, {'in_memory': True, 'strings_to_formulas': False,
                                       'strings_to_urls': False})
    header = book.add_format({'bold': True, 'bg_color': '#DCEAF5', 'text_wrap': True})
    text = book.add_format({'num_format': '@'})
    number = book.add_format({'num_format': '#,##0'})
    day_format = book.add_format({'num_format': 'dd.mm.yyyy'})
    time_format = book.add_format({'num_format': 'dd.mm.yyyy hh:mm:ss'})
    sheets = [
        ('Сводная', ['PN', 'Количество, шт.', 'ГТД'], report['rows'], [48, 20, 38]),
        ('Сводная по дням', ['PN', 'Количество, шт.', 'ГТД', 'Дата отметки (МСК)'],
         report['daily'], [48, 20, 38, 24]),
        ('Отгрузки', ['Дата отметки (МСК)', 'Накладная', 'ИНН получателя', 'PN', 'Количество, шт.', 'ГТД', 'GoodId', 'Дата и время отметки (МСК)'],
         report['detail'], [24, 24, 22, 48, 20, 38, 18, 32]),
        ('Проблемы', ['Дата отметки (МСК)', 'Накладная', 'ИНН получателя', 'PN', 'GoodId', 'Количество, шт.', 'Причина', 'Дата и время отметки (МСК)'],
         report['problems'], [24, 24, 22, 48, 18, 20, 95, 32]),
        ('Параметры', ['Параметр', 'Значение'],
         [['ИНН отправителя', org_inn], ['Начало (МСК)', start.isoformat()],
          ['Конец (МСК)', end.isoformat()], ['Накладных в периоде', report['documents']],
          ['Накладных с данными в сводной', report['included_documents']],
          ['Строк с проблемами', len(report['problems'])],
          ['Итого в сводной, шт.', report['quantity']],
          ['Полнота', 'Неполный отчёт: проверьте лист «Проблемы»' if report['problems'] else 'Нет выявленных проблем']],
         [40, 70])]
    for name, headings, rows, widths in sheets:
        sheet = book.add_worksheet(name)
        sheet.freeze_panes(1, 0)
        for col, (heading, width) in enumerate(zip(headings, widths)):
            sheet.set_column(col, col, width)
            sheet.write_string(0, col, heading, header)
        for i, row in enumerate(rows, 1):
            for col, value in enumerate(row):
                if headings[col] == 'Дата отметки (МСК)' and value:
                    sheet.write_datetime(i, col, date.fromisoformat(value), day_format)
                elif headings[col] == 'Дата и время отметки (МСК)' and value:
                    sheet.write_datetime(i, col, datetime.fromisoformat(value), time_format)
                elif isinstance(value, str):
                    sheet.write_string(i, col, value, text)
                elif value is not None:
                    sheet.write_number(i, col, value, number)
        sheet.autofilter(0, 0, len(rows), len(headings)-1)
    book.close()
    return stream.getvalue()
