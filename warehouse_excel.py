"""Standard XLSX templates, strict import and lossless OOXML strings."""
from __future__ import annotations

import io
import re
import posixpath
import xml.etree.ElementTree as ET
import zipfile
from datetime import date, datetime

import openpyxl
import xlsxwriter

from datamatrix import (gtin_checksum_valid, normalize_scanner_layout, parse, GS,
                        canonical_full, restore_radio_separators)
from organizations import registry
from warehouse_store import WarehouseError

MAX_FILE_SIZE = 10 * 1024 * 1024
MAX_ROWS = 50000
_OOXML_ESCAPE = re.compile(r'_x([0-9A-Fa-f]{4})_')


def decode_excel_string(value):
    # Single pass preserves literal _xNNNN_ escaped by OOXML as _x005F_xNNNN_.
    return _OOXML_ESCAPE.sub(lambda m: chr(int(m[1], 16)), value) if isinstance(value, str) else value


def read_excel_strings(content):
    """Read original OOXML text: openpyxl removes _x005F_ before callers can decode GS.

    Decode exactly once from XML, preserving a literal `_x001D_` in crypto data.
    Map sheet name -> cell coordinate -> decoded string; numeric cells stay numeric.
    """
    ns = {'s': 'http://schemas.openxmlformats.org/spreadsheetml/2006/main'}
    rel_ns = '{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id'
    with zipfile.ZipFile(io.BytesIO(content)) as z:
        strings = []
        if 'xl/sharedStrings.xml' in z.namelist():
            root = ET.fromstring(z.read('xl/sharedStrings.xml'))
            strings = [decode_excel_string(''.join(t.text or '' for t in si.findall('.//s:t', ns)))
                       for si in root.findall('s:si', ns)]
        relationships = {r.attrib['Id']: r.attrib['Target'] for r in
                         ET.fromstring(z.read('xl/_rels/workbook.xml.rels'))}
        workbook = ET.fromstring(z.read('xl/workbook.xml'))
        result = {}
        for sheet in workbook.findall('s:sheets/s:sheet', ns):
            target = relationships[sheet.attrib[rel_ns]]
            path = target.lstrip('/') if target.startswith('/') else posixpath.normpath('xl/' + target)
            cells = {}
            for _, cell in ET.iterparse(io.BytesIO(z.read(path)), events=('end',)):
                if cell.tag != '{' + ns['s'] + '}c':
                    continue
                typ, coord = cell.get('t'), cell.get('r')
                if typ == 's':
                    v = cell.find('s:v', ns)
                    if v is not None:
                        cells[coord] = strings[int(v.text)]
                elif typ == 'inlineStr':
                    cells[coord] = decode_excel_string(''.join(t.text or '' for t in cell.findall('.//s:t', ns)))
                cell.clear()
            result[sheet.attrib['name']] = cells
        return result


def scan_data(raw):
    if not isinstance(raw, str) or len(raw) > 4096:
        raise WarehouseError('Код должен быть строкой длиной до 4096 символов')
    raw = normalize_scanner_layout(raw)
    full = restore_radio_separators(canonical_full(raw))
    p = parse(full)
    if not p.structure_valid or not full.startswith('01' + (p.gtin or '') + '21'):
        raise WarehouseError(p.structure_error or 'Некорректная структура DataMatrix')
    if not p.serial or len(p.serial) > 20:
        raise WarehouseError('Некорректная длина серийного номера; проверьте передачу GS сканером')
    # 91EE is the existing parser's explicit no-GS scanner fallback.
    if p.tail and not p.tail.startswith(GS):
        full = '01' + p.gtin + '21' + p.serial + GS + p.tail
    return dict(cis=p.normalized_cis, gtin=p.gtin, raw_code=raw, full_code=full, has_crypto=p.has_crypto)


def positive_integer(value):
    if isinstance(value, bool) or value is None:
        raise ValueError('Количество должно быть положительным целым числом')
    text = str(value).strip()
    if not re.fullmatch(r'[0-9]+(?:\.0+)?', text):
        raise ValueError('Количество должно быть положительным целым числом')
    n = int(text.split('.')[0])
    if n <= 0 or n > 2**31 - 1:
        raise ValueError('Количество должно быть от 1 до 2147483647')
    return n


def text_cell(cell, label, required=True, strings=None):
    if cell.data_type == 'f':
        raise ValueError(f'{label}: формулы не допускаются')
    value = strings.get(getattr(cell, 'coordinate', None), cell.value) if strings is not None else cell.value
    if value is None and not required:
        return ''
    if not isinstance(value, str) or (required and not value.strip()):
        raise ValueError(f'{label}: заполните текстовую ячейку (формат «Текст»); ведущие нули важны')
    return value.strip() if label != 'Код маркировки' else value


def shipment_gtin_cell(cell, strings=None):
    """Read Excel text/numeric GTIN and normalize GTIN-13 to canonical GTIN-14.

    Excel drops a leading zero from numeric cells. Restore it for 13-digit
    values, but never guess missing digits or alter a supplied 14-digit GTIN.
    """
    if cell.data_type == 'f':
        raise ValueError('GTIN: формулы не допускаются')
    value = strings.get(getattr(cell, 'coordinate', None), cell.value) if strings is not None else cell.value
    if value is None:
        return ''
    if isinstance(value, str):
        digits = value.strip()
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not value.is_integer():
            raise ValueError('GTIN должен быть целым числом без дробной части')
        digits = str(int(value))
    else:
        raise ValueError('GTIN должен содержать 13 или 14 цифр (текст или число Excel)')
    if not digits:
        return ''
    if not re.fullmatch(r'[0-9]{13,14}', digits):
        raise ValueError('GTIN должен содержать 13 или 14 цифр (текст или число Excel)')
    gtin = digits.zfill(14)
    if not gtin_checksum_valid(gtin):
        raise ValueError('GTIN: ошибка контрольной цифры')
    return gtin


def make_xlsx(sheets):
    stream = io.BytesIO()
    book = xlsxwriter.Workbook(stream, {'in_memory': True, 'strings_to_formulas': False, 'strings_to_urls': False})
    head = book.add_format({'bold': True, 'bg_color': '#DCEAF5', 'border': 1})
    text = book.add_format({'num_format': '@'})
    for name, rows in sheets.items():
        ws = book.add_worksheet(name)
        ws.freeze_panes(1, 0)
        ws.set_column(0, 0, 28, text)
        ws.set_column(1, 1, 24, text)
        ws.set_column(2, 2, 75, text)
        ws.set_column(3, 3, 22, text)
        if name == 'Товары' and rows and rows[0][0] == 'КМ':
            ws.set_column(0, 0, 75, text)
            ws.set_column(1, 1, 28, text)
            ws.set_column(2, 2, 22, text)
        for r, row in enumerate(rows):
            for col, value in enumerate(row):
                fmt = head if r == 0 else text
                if isinstance(value, str):
                    if len(value) > 32767:
                        raise WarehouseError('Слишком длинная строка для Excel')
                    ws.write_string(r, col, value, fmt)
                elif value is not None:
                    ws.write(r, col, value, fmt)
    book.close()
    return stream.getvalue()


def template(kind, default_org=''):
    if kind not in ('shipment', 'receipt'):
        raise WarehouseError('Неизвестный тип документа')
    header = [('Поле', 'Значение'), ('Номер документа', ''), ('Дата документа', date.today().isoformat()),
              ('ИНН организации', default_org)]
    if kind == 'shipment':
        header += [('Получатель', ''), ('ИНН получателя', '')]
    columns = ['PN', 'GTIN', 'Количество'] if kind == 'shipment' else ['КМ', 'PN', 'Количество']
    return make_xlsx({'Документ': header, 'Товары': [columns]})


def import_xlsx(content, kind, org_override=None, document_number=None, document_date=None, *, append=False, fallback_org=None):
    if kind not in ('shipment', 'receipt'):
        raise WarehouseError('Неизвестный тип документа')
    if len(content) > MAX_FILE_SIZE:
        raise WarehouseError('Размер файла превышает 10 МБ')
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as z:
            if sum(i.file_size for i in z.infolist()) > 80 * 1024 * 1024:
                raise WarehouseError('Слишком большой распакованный Excel')
        original_strings = read_excel_strings(content)
        book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except WarehouseError:
        raise
    except Exception as exc:
        raise WarehouseError('Не удалось прочитать XLSX-файл') from exc
    try:
        standard_sheets = {'Документ', 'Товары'} <= set(book.sheetnames)
        flat_datamatrix = kind == 'receipt' and not standard_sheets and 'DataMatrix' in book.sheetnames
        if not standard_sheets and not flat_datamatrix:
            raise WarehouseError('Используйте шаблон: листы «Документ» и «Товары» или лист «DataMatrix» для приёмки')
        meta = {}
        if flat_datamatrix:
            org_override = org_override or fallback_org
            if not document_number or not document_number.strip() or not document_date or not org_override:
                raise WarehouseError('Для файла DataMatrix укажите номер, дату накладной и нашу организацию в форме загрузки')
            if len(document_number.strip()) > 300:
                raise WarehouseError('Номер накладной слишком длинный')
            meta = {'Номер документа': document_number.strip(),
                    'Дата документа': document_date,
                    'ИНН организации': org_override}
        else:
            for row in book['Документ'].iter_rows(min_row=2, max_row=20, max_col=2):
                key = row[0].value
                if key is not None:
                    try:
                        if key == 'Дата документа' and isinstance(row[1].value, (date, datetime)):
                            meta[key] = row[1].value.date().isoformat() if isinstance(row[1].value, datetime) else row[1].value.isoformat()
                        else:
                            meta[key] = text_cell(row[1], str(key), required=False, strings=original_strings.get('Документ', {}))
                    except ValueError as exc:
                        raise WarehouseError(f'Документ, строка {row[0].row}: {exc}') from exc
        for key in ['Номер документа', 'Дата документа'] + (['Получатель', 'ИНН получателя'] if kind == 'shipment' else []):
            if not meta.get(key):
                raise WarehouseError(f'Документ: не заполнено поле «{key}»')
        try:
            date.fromisoformat(meta['Дата документа'])
        except ValueError as exc:
            raise WarehouseError('Дата документа: используйте ГГГГ-ММ-ДД') from exc
        inn = org_override or meta.get('ИНН организации', '')
        org = registry.get(inn)
        if not org:
            raise WarehouseError('ИНН нашей организации отсутствует в справочнике')
        header = dict(kind=kind, number=meta['Номер документа'], date=meta['Дата документа'],
                      org_inn=inn, org_name=org.name, recipient_name=meta.get('Получатель', ''),
                      recipient_inn=meta.get('ИНН получателя', ''))
        ws = book['DataMatrix'] if flat_datamatrix else book['Товары']
        shipment_columns = ['PN', 'GTIN', 'Количество']
        legacy_receipt_columns = ['PN', 'GTIN', 'Код маркировки', 'Количество в КМ']
        first = next(ws.iter_rows(min_row=1, max_row=1, max_col=4 if kind == 'receipt' else 3))
        headers = [c.value for c in first]
        legacy_receipt = kind == 'receipt' and not flat_datamatrix and headers == legacy_receipt_columns
        modern_receipt = (kind == 'receipt' and not flat_datamatrix
                          and headers[0] in ('КМ', 'Код маркировки')
                          and headers[1] == 'PN' and headers[2] in ('Количество', 'Кол-во')
                          and headers[3] is None)
        if flat_datamatrix:
            if headers != ['Полный DM', 'GTIN', 'PN', 'Кол-во']:
                raise WarehouseError('DataMatrix, строка 1: ожидаются столбцы Полный DM / GTIN / PN / Кол-во')
        elif kind == 'shipment':
            if headers != shipment_columns:
                raise WarehouseError('Товары, строка 1: ожидаются столбцы ' + ' / '.join(shipment_columns))
        elif not (legacy_receipt or modern_receipt):
            raise WarehouseError('Товары, строка 1: ожидаются столбцы КМ / PN / Количество')
        columns_count = 4 if legacy_receipt or flat_datamatrix else 3
        sheet_label = 'DataMatrix' if flat_datamatrix else 'Товары'
        strings = original_strings.get(sheet_label, {})
        lines, expected, seen = {}, [], set()
        for n, row in enumerate(ws.iter_rows(min_row=2, max_col=columns_count), 2):
            if n > MAX_ROWS + 1:
                raise WarehouseError('В файле больше 50000 строк')
            if all(c.value is None for c in row):
                continue
            try:
                if flat_datamatrix:
                    raw_code = text_cell(row[0], 'Код маркировки', False, strings)
                    pn = text_cell(row[2], 'PN', False, strings)
                    code = scan_data(raw_code) if raw_code else None
                    gtin = code['gtin'] if code else ''
                    file_gtin = shipment_gtin_cell(row[1], strings)
                    if file_gtin and (not code or file_gtin != gtin):
                        raise ValueError('GTIN не соответствует коду маркировки')
                elif kind == 'receipt' and modern_receipt:
                    raw_code = text_cell(row[0], 'Код маркировки', False, strings)
                    pn = text_cell(row[1], 'PN', False, strings)
                    code = scan_data(raw_code) if raw_code else None
                    gtin = code['gtin'] if code else ''
                else:
                    pn = text_cell(row[0], 'PN', False, strings)
                    if kind == 'shipment':
                        gtin = shipment_gtin_cell(row[1], strings)
                    else:
                        gtin = text_cell(row[1], 'GTIN', False, strings)
                        if gtin and not gtin_checksum_valid(gtin):
                            raise ValueError('GTIN должен содержать 14 цифр с верной контрольной цифрой')
                    code = (scan_data(text_cell(row[2], 'Код маркировки', strings=strings))
                            if legacy_receipt and gtin else None)
                if row[-1].data_type == 'f':
                    raise ValueError('Количество: формулы не допускаются')
                qty = positive_integer(row[-1].value)
                if not gtin:
                    if not pn:
                        raise ValueError('Для позиции без маркировки заполните PN')
                    if legacy_receipt and text_cell(row[2], 'Код маркировки', False, strings).strip():
                        raise ValueError('Указан КМ без GTIN: заполните GTIN или удалите КМ для немаркируемого товара')
                    # Keep invoice rows separate, including repeated unmarked PN.
                    lines[f'unmarked:{n}'] = dict(gtin='', pn=pn, pn_source='excel', quantity=qty)
                    continue
                if gtin in lines and lines[gtin]['pn'] and pn and lines[gtin]['pn'] != pn:
                    raise ValueError('У одного GTIN указаны разные PN')
                if kind == 'receipt':
                    if code['gtin'] != gtin:
                        raise ValueError('GTIN не соответствует коду маркировки')
                    if code['cis'] in seen:
                        if append:
                            continue
                        raise ValueError('Дубликат КМ в документе')
                    seen.add(code['cis'])
                    expected.append({**code, 'quantity': qty})
                if gtin not in lines:
                    lines[gtin] = dict(gtin=gtin, pn=pn, pn_source='excel' if pn else '', quantity=0)
                if pn and not lines[gtin]['pn']:
                    lines[gtin].update(pn=pn, pn_source='excel')
                lines[gtin]['quantity'] += qty
            except (ValueError, WarehouseError) as exc:
                raise WarehouseError(f'{sheet_label}, строка {n}: {exc}') from exc
        if not lines:
            raise WarehouseError('Товары: нет заполненных строк')
        return header, list(lines.values()), expected
    finally:
        book.close()


def export_shipment(doc):
    if doc['kind'] != 'shipment' or doc['status'] != 'completed':
        raise WarehouseError('Выгрузка доступна только после завершения отгрузки', 409)
    pns = {l['gtin']: l['pn'] for l in doc['lines'] if l['gtin']}
    if any(not v for v in pns.values()):
        raise WarehouseError('Заполните PN для всех позиций перед выгрузкой')
    if any(not s['has_crypto'] for s in doc['scans']):
        raise WarehouseError('КМ без криптографической части: требуется полное сканирование')
    # raw_code is deliberately used, never api_cis/normalized_cis.
    return make_xlsx({'Коды маркировки': [['PN', 'GTIN', 'Код маркировки']] +
                     [[pns[s.get('document_gtin') or s['gtin']], s['gtin'], s['raw_code']] for s in doc['scans']]})


def flarp_rows(doc):
    """One invoice, one row per scan using saved quantities only; no API calls."""
    if doc.get('deleted_at'):
        raise WarehouseError('Документ удалён', 409)
    pns = {line['gtin']: line['pn'] for line in doc['lines'] if line['gtin']}
    checked = {code['scan_id']: code for code in (doc.get('result') or {}).get('codes', [])}
    expected = {item['cis']: item.get('quantity') for item in doc.get('expected', [])}
    for split in doc.get('splits', []):
        if split['state'] in ('ready_to_rescan', 'done'):
            expected.update({item['cis']: item.get('quantity') for item in split.get('expected_codes', [])})
    current_pns = {line['pn'] for line in doc['lines'] if line['pn']}
    rows = [['PN', 'Кол-во', 'КМ', 'InvoiceId']]
    for scan in doc['scans']:
        pn = (scan.get('confirmed_pn') if doc.get('receipt_mode')=='pn' else None) or pns.get(scan.get('document_gtin') or scan['gtin'])
        # Reloading the invoice can replace its GTIN while retaining the PN
        # already confirmed by the warehouse. Export that saved association
        # only while the same PN is still in the current invoice composition.
        if not pn and scan.get('confirmed_pn') in current_pns:
            pn = scan['confirmed_pn']
        if not pn:
            raise WarehouseError('Заполните PN для всех отсканированных позиций перед выгрузкой')
        parsed = parse(scan['full_code'])
        if not parsed.structure_valid or parsed.normalized_cis != scan['cis']:
            raise WarehouseError('Не удалось определить КМ для Flarp; повторите полное сканирование', 409)
        detail = checked.get(scan['id']) or {}
        validation = scan.get('validation') or {}
        # A document-level result may be stale after adding more scans, but its
        # quantity still belongs to this exact saved scan. Never use row totals.
        saved = [item.get('quantity') for item in (detail, validation)
                 if item.get('cis') == scan['cis']]
        saved.extend([expected.get(parsed.api_cis), expected.get(scan['cis'])])
        quantity = next((value for value in saved if value is not None), None)
        try:
            quantity = positive_integer(quantity)
        except ValueError as exc:
            raise WarehouseError(f'Для PN {pn}, КМ …{scan["cis"][-8:]} нет сохранённого количества. '
                                 'Выполните проверку накладной, затем повторите выгрузку.', 409) from exc
        rows.append([pn, quantity, parsed.api_cis, doc.get('invoice_id') or None])
    if len(rows) == 1:
        raise WarehouseError('В накладной нет отсканированных КМ', 409)
    return rows



def export_flarp(doc):
    return make_xlsx({'Для перегрузки в Flarp': flarp_rows(doc)})


def export_flarp_many(documents, file_format='xlsx'):
    tables = []
    total = 0
    for doc in documents:
        try:
            if doc.get('deleted_at'):
                raise WarehouseError('Документ удалён', 409)
            if not doc['scans']:
                raise WarehouseError('В накладной нет отсканированных КМ', 409)
            rows = [['InvoiceId', 'КМ']]
            for scan in doc['scans']:
                parsed = parse(scan['full_code'])
                if not parsed.structure_valid or parsed.normalized_cis != scan['cis']:
                    raise WarehouseError('Не удалось определить КМ для Flarp; повторите полное сканирование', 409)
                rows.append([doc.get('invoice_id') or None, parsed.api_cis])
        except WarehouseError as exc:
            raise WarehouseError(f'Накладная № {doc["number"]}: {exc.message}', exc.status) from exc
        total += len(rows) - 1
        if total > MAX_ROWS:
            raise WarehouseError('В выбранных накладных больше 50000 КМ; уменьшите выборку')
        tables.append((doc, rows))
    if not tables:
        raise WarehouseError('Выберите накладные для выгрузки')
    if file_format == 'xlsx':
        rows = tables[0][1][:1] + [row for _, table in tables for row in table[1:]]
        return make_xlsx({'Для перегрузки в Flarp': rows})
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, 'w', zipfile.ZIP_DEFLATED) as archive:
        for index, (doc, rows) in enumerate(tables, 1):
            number = re.sub(r'[^\w.-]', '_', doc['number'])[:100]
            archive.writestr(f'{index:03d}_Flarp_{number}.xlsx', make_xlsx({'Для перегрузки в Flarp': rows}))
    return stream.getvalue()
