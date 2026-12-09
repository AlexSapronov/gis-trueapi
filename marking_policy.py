"""Customer marking defaults imported from an explicit summary, never department notes."""
from __future__ import annotations

import io
import re
import zipfile
from datetime import datetime, timezone

import openpyxl

MAX_SIZE = 10 * 1024 * 1024
MAX_ROWS = 20000
LABELS = {'transfer': 'Передача КМ', 'withdraw': 'Вывод из оборота', 'clarify': 'Уточнить у менеджера'}


def fail(message):
    from warehouse_store import WarehouseError
    raise WarehouseError(message)


def normalize_inn(value):
    if isinstance(value, bool) or value is None:
        return ''
    if isinstance(value, (float, int)):
        if isinstance(value, float) and not value.is_integer():
            return ''
        value = str(int(value))
    value = str(value).strip()
    # Excel numeric cells lose leading zeroes (e.g. Bashkortostan legal entities).
    if value.isascii() and value.isdigit() and len(value) in (9, 11):
        value = '0' + value
    return value


def parse_policies(content):
    if len(content) > MAX_SIZE:
        fail('Размер файла превышает 10 МБ')
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(i.file_size for i in archive.infolist()) > 80 * 1024 * 1024:
                fail('Слишком большой распакованный Excel')
        book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except Exception as exc:
        from warehouse_store import WarehouseError
        if isinstance(exc, WarehouseError):
            raise
        fail('Не удалось прочитать XLSX-файл')
    try:
        summaries = [s for s in book if s.title.strip().casefold() == 'all']
        if summaries:
            sheet = summaries[0]
        elif len(book.sheetnames) == 1:
            sheet = book.active
        else:
            fail('В книге с несколькими листами нужен сводный лист ALL')
        rows = sheet.iter_rows()
        headers = [str(c.value or '').strip().casefold() for c in next(rows, ())]
        inns = [i for i, h in enumerate(headers) if h in ('инн юл клиента', 'инн', 'инн ка', 'инн юр. лица клиента')]
        actions = [i for i, h in enumerate(headers) if h in ('пл', 'действия с км', 'действие', 'действие с км')]
        if len(inns) != 1 or len(actions) != 1:
            fail('Нужны столбцы «ИНН ЮЛ клиента» и «ПЛ» либо «ИНН» и «Действия с КМ»')
        entries, duplicates = {}, 0
        for n, row in enumerate(rows, 2):
            if n > MAX_ROWS + 1:
                fail('В справочнике допускается не более 20 000 строк')
            cells = [row[i] if i < len(row) else None for i in (inns[0], actions[0])]
            raw_inn, raw_action = [c.value if c else None for c in cells]
            if all(v is None or str(v).strip() == '' for v in (raw_inn, raw_action)):
                continue
            if any(c is not None and c.data_type == 'f' for c in cells):
                fail(f'Лист {sheet.title}, строка {n}: замените формулы значениями')
            text = str(raw_action or '').strip().casefold()
            action = {'передача': 'transfer', 'передача км': 'transfer', 'вывод': 'withdraw',
                      'вывод из оборота': 'withdraw'}.get(text, 'clarify')
            values = re.split(r'[\n\r;,]+', raw_inn) if isinstance(raw_inn, str) else [raw_inn]
            for value in values:
                if len(values) > 1 and not value.strip():
                    continue
                inn = normalize_inn(value)
                if not re.fullmatch(r'(?:[0-9]{8}|[0-9]{10}|[0-9]{12}|[0-9]{14})', inn):
                    fail(f'Лист {sheet.title}, строка {n}: некорректный ИНН')
                entry = dict(inn=inn, action=action, source_action=str(raw_action or '').strip(), source_row=n)
                if inn in entries:
                    if entries[inn]['action'] != action:
                        fail(f'Лист {sheet.title}, строка {n}: противоречивые действия для ИНН {inn}')
                    duplicates += 1
                else:
                    entries[inn] = entry
        if not entries:
            fail('В справочнике нет ИНН; прежние настройки сохранены')
        return sheet.title, list(entries.values()), duplicates
    finally:
        book.close()


class MarkingPolicies:
    def import_marking_policies(self, content, filename):
        sheet, entries, duplicates = parse_policies(content)
        timestamp = datetime.now(timezone.utc).isoformat()
        with self.connection(True) as c:
            c.execute('DELETE FROM warehouse_marking_policies')
            c.executemany('INSERT INTO warehouse_marking_policies(inn,action,source_action,source_row) VALUES (:inn,:action,:source_action,:source_row)', entries)
            c.execute('INSERT INTO warehouse_marking_policy_imports(filename,sheet,imported_at,entry_count) VALUES (?,?,?,?)',
                      (filename[:300], sheet, timestamp, len(entries)))
        return {**self.marking_policy_summary(), 'duplicates': duplicates,
                'clarify': sum(e['action'] == 'clarify' for e in entries)}

    def marking_policy_summary(self):
        with self.connection() as c:
            last = c.execute('SELECT rowid AS revision,* FROM warehouse_marking_policy_imports ORDER BY rowid DESC LIMIT 1').fetchone()
            return {'count': c.execute('SELECT count(*) FROM warehouse_marking_policies').fetchone()[0],
                    'last_import': dict(last) if last else None}

    def _marking_policy(self, c, doc):
        entry = c.execute('SELECT * FROM warehouse_marking_policies WHERE inn=?',
                          (normalize_inn(doc.get('recipient_inn')),)).fetchone() if doc['kind'] == 'shipment' and doc.get('shipment_mode') != 'samples' else None
        return policy_for_document(doc, entry)


def policy_for_document(doc, entry):
    if doc['kind'] != 'shipment':
        return None
    if doc.get('shipment_mode') == 'samples':
        return dict(inn='', action='withdraw', label='Образцы · безвозмездная передача',
                    warning='', source_action='samples', found=True)
    inn = normalize_inn(doc.get('recipient_inn'))
    action = entry['action'] if entry else 'clarify'
    warning = ''
    if action == 'clarify':
        warning = (f'Для ИНН {inn} действие с КМ не согласовано. ' if entry else
                   (f'ИНН {inn} отсутствует в справочнике действий с КМ. ' if inn else 'ИНН получателя не указан. '))
        warning += 'Уточните у менеджера, что делать с маркировкой.'
    return dict(inn=inn, action=action, label=LABELS[action], warning=warning,
                source_action=entry['source_action'] if entry else '', found=entry is not None)
