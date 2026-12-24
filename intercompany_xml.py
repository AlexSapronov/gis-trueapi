"""Fill intercompany UPDs from accounting TRS rows without warehouse state."""
from collections import Counter, defaultdict
from datetime import date, datetime
from io import BytesIO
import re
from zipfile import ZIP_DEFLATED, ZipFile

import openpyxl
from lxml import etree as E

from datamatrix import gtin_checksum_valid
from upd_xml import MAX_XML_SIZE, enrich_root, parse_xml, parties, pn_of, withdrawal_nodes
from warehouse_excel import MAX_FILE_SIZE, MAX_ROWS, positive_integer, read_excel_strings
from warehouse_service import _assign_whole_codes_to_gtd_bins
from warehouse_store import WarehouseError

FIELDS = 'Number FromINN ToINN Date GoodId GoodName Amount Declaration TRS'.split()


def clean(value):
    return ' '.join(str(value if value is not None else '').split())


def invoice_date(value):
    if isinstance(value, date):
        return value.strftime('%d.%m.%Y')
    for fmt in ('%d.%m.%Y', '%Y-%m-%d'):
        try:
            return datetime.strptime(clean(value), fmt).strftime('%d.%m.%Y')
        except ValueError:
            pass
    return ''


def accounting(content):
    if len(content) > MAX_FILE_SIZE:
        raise WarehouseError('Размер XLSX превышает 10 МБ')
    try:
        with ZipFile(BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 80 * 1024**2:
                raise WarehouseError('Слишком большой распакованный Excel')
        strings = read_excel_strings(content)
        book = openpyxl.load_workbook(BytesIO(content), read_only=True)
        try:
            sheet = book.worksheets[0]
            return index_rows(sheet, strings.get(sheet.title, {}))
        finally:
            book.close()
    except WarehouseError:
        raise
    except Exception as exc:
        raise WarehouseError('Не удалось прочитать XLSX со списком бухнакладных') from exc


def index_rows(sheet, strings):
    invoices = defaultdict(list)
    sheet.reset_dimensions()
    rows = sheet.iter_rows()
    header = [clean(cell.value).lower() for cell in next(rows, ())]
    for field in FIELDS:
        if header.count(field.lower()) != 1:
            raise WarehouseError(f'В первой строке XLSX нужна одна колонка {field}')
    columns = {f: header.index(f.lower()) for f in FIELDS + ['IsReturn', 'UnitCode']
               if f.lower() in header}
    for line, row in enumerate(rows, 2):
        if line > MAX_ROWS + 1:
            raise WarehouseError(f'В XLSX больше {MAX_ROWS} строк')
        values = {f: strings.get(getattr(row[i], 'coordinate', ''), row[i].value)
                  if i < len(row) else None for f, i in columns.items()}
        if not clean(values['TRS']):
            continue
        key = (clean(values['Number']), clean(values['FromINN']), clean(values['ToINN']),
               invoice_date(values['Date']))
        if not all(key):
            raise WarehouseError(f'XLSX, строка {line}: проверьте номер, дату и ИНН')
        invoices[key].append((line, values))
    if not invoices:
        raise WarehouseError('В столбце TRS нет кодов маркировки')
    return invoices


def description_typo(left, right):
    """Allow one letter edit in a descriptive word, never in the leading PN."""
    a, b = left.split(), right.split()
    if not a or len(a) != len(b) or a[0] != b[0] or not re.search(r'[0-9]', a[0]):
        return False
    changes = [(x, y) for x, y in zip(a, b) if x != y]
    if len(changes) != 1:
        return False
    short, long = sorted(changes[0], key=len)
    if len(short) < 4 or not short.isalpha() or not long.isalpha():
        return False
    if len(short) == len(long):
        return sum(x != y for x, y in zip(short, long)) == 1
    if len(long) != len(short) + 1:
        return False
    pos = next((i for i, c in enumerate(short) if c != long[i]), len(short))
    return short[pos:] == long[pos+1:]


def matches(rows, values, label):
    name = clean(values['GoodName']).casefold()
    pn = re.sub(r'\s+\([^()]*\)$', '', name)
    candidates = [i for i, row in enumerate(rows) if clean(row.get('НаимТов')).casefold() == name]
    if not candidates:
        candidates = [i for i, row in enumerate(rows) if clean(pn_of(row)).casefold() == pn]
    dt = clean(values['Declaration'])
    if not candidates and dt:
        # Never guess across declarations, explicit article conflicts or multiple rows.
        allowed = {dt}
        if len(dt.split('/')) == 4:
            allowed.add(dt.rsplit('/', 1)[0])
        possible = []
        for i, row in enumerate(rows):
            declarations = row.findall('СвДТ')
            if len(declarations) != 1 or clean(declarations[0].get('НомерДТ')) not in allowed:
                continue
            extra = row.find('ДопСведТов')
            article = clean(extra.get('АртикулТов')).casefold() if extra is not None else ''
            if article and article != name.split()[0]:
                continue
            if description_typo(name, clean(row.get('НаимТов')).casefold()):
                possible.append(i)
        if len(possible) == 1:
            return possible
        if possible:
            raise WarehouseError(f'{label}: неоднозначное сопоставление для {name}, ГТД {dt}')
    by_dt = defaultdict(list)
    for i in candidates:
        numbers = [clean(n.get('НомерДТ')) for n in rows[i].findall('СвДТ')]
        if len(numbers) <= 1:
            by_dt[numbers[0] if numbers else ''].append(i)
    if dt in by_dt:
        return by_dt[dt]
    # 1C may omit the fourth component (customs item number).
    if len(dt.split('/')) == 4 and dt.rsplit('/', 1)[0] in by_dt:
        return by_dt[dt.rsplit('/', 1)[0]]
    if set(by_dt) == {''}:
        return by_dt['']
    raise WarehouseError(f'{label}: нет подходящей строки XML для {name}, ГТД {dt or "—"}')


def intercompany_signer():
    signer = E.Element('Подписант', Должн='Бухгалтер', ТипПодпис='1', СпосПодтПолном='6')
    E.SubElement(signer, 'ФИО', Фамилия='Пятковская', Имя='Ксения', Отчество='Юрьевна')
    return signer


def fill(root, source):
    rows = root.findall('Документ/ТаблСчФакт/СведТов')
    if root.findall('.//НомСредИдентТов') or withdrawal_nodes(root):
        raise WarehouseError('В XML уже есть маркировка или указан вывод из оборота')
    allocated = [[] for _ in rows]
    mapping, groups, owners, seen = {}, defaultdict(list), {}, set()
    errors = []
    for line, values in source:
        label = f'XLSX, строка {line}'
        code = str(values['TRS']).strip()
        if not re.fullmatch(r'01[0-9]{14}21[!-~]{1,20}', code) or not gtin_checksum_valid(code[2:16]):
            raise WarehouseError(f'{label}: некорректный КИ в TRS')
        if code in seen:
            raise WarehouseError(f'{label}: повтор КМ в накладной')
        seen.add(code)
        if clean(values.get('IsReturn')) not in ('', '0', 'False') or clean(values.get('UnitCode')) not in ('', '796'):
            raise WarehouseError(f'{label}: нужна продажа в штуках')
        if not clean(values['GoodName']) or not clean(values['GoodId']):
            raise WarehouseError(f'{label}: нет GoodName или GoodId')
        try:
            qty = positive_integer(values['Amount'])
        except ValueError as exc:
            raise WarehouseError(f'{label}: {exc}') from exc
        try:
            indices = tuple(matches(rows, values, label))
        except WarehouseError as exc:
            errors.append(exc.message)
            continue
        group = (clean(values['GoodId']), clean(values['Declaration']), indices)
        for i in indices:
            if owners.setdefault(i, group) != group:
                raise WarehouseError(f'{label}: неоднозначные GoodId или ГТД для строки XML {i+1}')
        groups[group].append(dict(cis=code, gtin=code[2:16], quantity=qty))

    ready = []
    for (good_id, dt, indices), packs in groups.items():
        sizes = []
        for i in indices:
            row = rows[i]
            try:
                sizes.append(positive_integer(row.get('КолТов')))
            except ValueError as exc:
                raise WarehouseError(f'Строка XML {i+1}: {exc}') from exc
            if row.get('ОКЕИ_Тов') != '796':
                raise WarehouseError(f'Строка XML {i+1}: ожидаются штуки (796)')
            mapping[str(i)] = pn_of(row)
        total = sum(p['quantity'] for p in packs)
        numbers = ', '.join(rows[i].get('НомСтр', str(i+1)) for i in indices)
        label = f'Стр. {numbers}, {mapping[str(indices[0])]}, GoodId {good_id}, ГТД {dt or "—"}'
        if sum(sizes) != total:
            errors.append(f'{label}: в XML {sum(sizes)} шт., в TRS {total} шт.')
            continue
        ready.append((indices, packs, sizes, label))
    if errors:
        invoice = root.find('Документ/СвСчФакт').get('НомерДок')
        raise WarehouseError(f'Накладная {invoice}\n' + '\n'.join(errors))

    for indices, packs, sizes, label in ready:
        assignment, remaining = _assign_whole_codes_to_gtd_bins(packs, sizes)
        if any(remaining) or len(assignment) != len(packs):
            raise WarehouseError(f'{label}: нельзя разделить упаковку между строками XML')
        for k, pack in enumerate(packs):
            i = indices[assignment[k]]
            extra = rows[i].find('ДопСведТов')
            if extra is not None and extra.get('ГТИН') and extra.get('ГТИН') != pack['gtin']:
                raise WarehouseError(f'Строка XML {i+1}: ГТИН не совпадает с TRS')
            allocated[i].append(pack)
    return enrich_root(root, mapping, allocated)


def build_archive(xlsx, files):
    return build_archive_with_counts(xlsx, files)[0]


def build_archive_with_counts(xlsx, files):
    added = expected = 0
    if not 1 <= len(files) <= 100:
        raise WarehouseError('Выберите от 1 до 100 XML')
    invoices = accounting(xlsx)
    output, used, size, errors = BytesIO(), set(), 0, []
    with ZipFile(output, 'w', ZIP_DEFLATED) as archive:
        for upload in files:
            content = upload.file.read(MAX_XML_SIZE + 1)
            size += len(content)
            if size > 50 * 1024**2:
                raise WarehouseError('Общий размер XML превышает 50 МБ')
            try:
                root = parse_xml(content, default_signer=intercompany_signer)
                invoice = root.find('Документ/СвСчФакт')
                key = (clean(invoice.get('НомерДок')), *parties(root), invoice.get('ДатаДок'))
                if key in used:
                    raise WarehouseError(f'Повтор накладной {key[0]} в пакете')
                used.add(key)
                if key not in invoices:
                    raise WarehouseError(f'Нет TRS для {key[0]} от {key[3]}, {key[1]} → {key[2]}')
                data, name, _ = fill(root, invoices[key])
                if any(c in name for c in '/\\:'):
                    raise WarehouseError('Недопустимый ИдФайл')
                # Reconcile each document separately. The same KI can travel through several sales.
                target = Counter(str(v['TRS']).strip() for _, v in invoices[key])
                actual = Counter(node.text for node in E.fromstring(data).iter('КИЗ'))
                if actual != target:
                    raise WarehouseError(f'Накладная {key[0]}: коды в готовом XML не совпадают с TRS')
                archive.writestr(name, data)
                added += sum(actual.values())
                expected += sum(target.values())
            except WarehouseError as exc:
                errors.append(f'{upload.filename}: {exc.message}')
    if errors:
        raise WarehouseError('Пакет не сформирован.\n' + '\n'.join(errors))
    return output.getvalue(), added, expected
