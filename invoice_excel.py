"""Read-only, invoice-atomic enrichment from the saved packing-ready snapshot."""
from collections import Counter, defaultdict, deque
from copy import copy
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from openpyxl.utils import get_column_letter
import io
import json

from gtd_excel import identifier, load_book
from datamatrix import parse
from warehouse_excel import positive_integer, MAX_ROWS
from warehouse_service import split_scan_identity
from warehouse_status import stage
from warehouse_store import WarehouseError

REQUIRED = {'Number', 'FromINN', 'ToINN', 'GoodId', 'Amount', 'Declaration'}


def invoice_key(doc, number):
    return doc['org_inn'], doc['recipient_inn'], identifier(number)


def link_key(link):
    return identifier(link['good_id']), identifier(link['declaration']), link['quantity']


def document_codes(doc, links):
    """Replay the checked FIFO (including split order), without dividing any KI."""
    if (doc.get('deleted_at') or doc.get('archived_at') or stage(doc) != 'packing_ready'):
        raise WarehouseError('Складское задание не в статусе «Можно паковать»')
    if not links or Counter(map(link_key, links)) != Counter(map(link_key, doc['gtd_rows'])):
        raise WarehouseError('Связи бухгалтерских накладных не соответствуют актуальной разбивке ГТД')
    linked = defaultdict(deque)
    for link in links:
        if not identifier(link.get('number')):
            raise WarehouseError('В сохранённой связи отсутствует Number; повторите загрузку бух. накладных')
        linked[link_key(link)].append(link)
    targets = defaultdict(list)
    for row in doc['gtd_rows']:
        targets[row['gtin']].append((row, linked[link_key(row)].popleft()))
    checked = {item['scan_id']: item for item in doc['result']['codes']}
    order = {}
    for split in doc.get('splits', []):
        for index, item in enumerate(split.get('expected_codes') or []):
            order[split_scan_identity(item['cis'])] = (
                split.get('source_scanned_at') or split.get('created_at') or '',
                split.get('created_at') or '', index)
    scans = defaultdict(list)
    seen = set()
    for scan in doc['scans']:
        detail = checked.get(scan['id'], {})
        parsed = parse(scan['full_code'])
        quantity = detail.get('quantity')
        if (not parsed.structure_valid or parsed.normalized_cis != scan['cis']
                or detail.get('cis') != scan['cis'] or detail.get('errors')
                or type(quantity) is not int or quantity <= 0):
            raise WarehouseError('Нет достоверного количества или КИ для скана; повторите проверку задания')
        if parsed.api_cis in seen:
            raise WarehouseError('Повторный КИ в складском задании')
        seen.add(parsed.api_cis)
        gtin = scan.get('document_gtin') or scan['gtin']
        scans[gtin].append((scan, parsed.api_cis, quantity))
    result = defaultdict(list)
    for gtin, rows in targets.items():
        pool = deque(sorted(scans.pop(gtin, []), key=lambda x: order.get(
            x[0]['cis'], (x[0].get('scanned_at') or '', '', -1))))
        for row, link in rows:
            remaining = row['quantity']
            while remaining:
                if not pool or pool[0][2] > remaining:
                    raise WarehouseError('Количество КИ не соответствует строкам ГТД; требуется проверка или разделение КМ')
                _, cis, quantity = pool.popleft()
                key = (*invoice_key(doc, link['number']), identifier(row['good_id']), identifier(row['declaration']))
                result[key].append((cis, quantity))
                remaining -= quantity
        if pool:
            raise WarehouseError('В складском задании есть лишние сканы')
    if scans or not result:
        raise WarehouseError('Сканы не соответствуют полному составу бухгалтерских строк')
    return result


def saved_pools(store):
    """Use one SQLite read transaction for links, states, quantities and scan order."""
    pools, errors, unmarked = defaultdict(list), defaultdict(list), defaultdict(set)
    latest = {}
    # A warehouse-only reload does not erase the last accounting association.
    # document_codes still reconciles it against the current GTD snapshot.
    with store.connection() as db:
        for batch in db.execute('SELECT report FROM warehouse_bulk_reports ORDER BY rowid DESC'):
            for item in json.loads(batch['report']).get('results', []):
                if (item.get('document_id') and item.get('accounting_links') and (item.get('status') in ('created', 'updated', 'unchanged')
                        or item.get('accounting_metadata_only'))):
                    latest.setdefault(item['document_id'], item)
        for document_id, item in latest.items():
            links = item.get('accounting_links') or []
            keys = {(identifier(item.get('org_inn')), identifier(item.get('recipient_inn')), identifier(x.get('number'))) for x in links}
            try:
                doc = store._snapshot(db, document_id, include_deleted=True)
                if (doc['org_inn'], doc['recipient_inn']) != (item.get('org_inn'), item.get('recipient_inn')):
                    raise WarehouseError('ИНН сторон изменились; повторите загрузку бухгалтерских накладных')
                planned = document_codes(doc, links)
                for key, values in planned.items():
                    pools[key].extend(values)
                for key in keys:
                    unmarked[key].update(identifier(x['good_id']) for x in doc['shipment_items'] if not x['gtin'])
            except WarehouseError as exc:
                for key in keys:
                    errors[key].append(f'{item.get("number", document_id)}: {exc.message}')
    owners = defaultdict(set)
    occurrences = Counter()
    for key, values in pools.items():
        for cis, _ in values:
            owners[cis].add(key)
            occurrences[cis] += 1
    for cis, keys in owners.items():
        if occurrences[cis] > 1:
            for key in keys:
                errors[key[:3]].append('Один КИ найден в нескольких складских строках или заданиях')
    return pools, errors, unmarked


def read_table(book):
    sheet = book.worksheets[0]
    if sheet.max_row > MAX_ROWS + 20 or sheet.max_column > 200:
        raise WarehouseError('Поддерживается до 50000 строк и 200 столбцов')
    for row in sheet.iter_rows(max_row=min(20, sheet.max_row)):
        names = [str(cell.value).strip() if cell.value is not None else '' for cell in row]
        if REQUIRED <= set(names):
            if any(names.count(key) != 1 for key in REQUIRED | ({'КИ'} if 'КИ' in names else set())):
                raise WarehouseError('В таблице есть повторяющиеся обязательные заголовки')
            return sheet, row[0].row, {name: i + 1 for i, name in enumerate(names) if name}
    raise WarehouseError('На первом листе нужны Number, FromINN, ToINN, GoodId, Amount и Declaration')


def split_totals(value, quantities):
    if value in (None, ''):
        return [value] * len(quantities)
    try:
        total = Decimal(str(value))
        if not total.is_finite():
            raise InvalidOperation
    except (InvalidOperation, ValueError):
        raise WarehouseError('Некорректная сумма GoodsItemTotal') from None
    quantum = Decimal(1).scaleb(-max(2, -total.as_tuple().exponent))
    parts, cumulative, previous = [], 0, Decimal(0)
    total_quantity = sum(quantities)
    for qty in quantities:
        cumulative += qty
        upto = (total * cumulative / total_quantity).quantize(quantum, rounding=ROUND_HALF_UP)
        parts.append(float(upto - previous))
        previous = upto
    return parts


def fill_invoice(items, expected, unmarked):
    actual = Counter()
    for item in items:
        if item['good'] not in unmarked:
            actual[(item['good'], item['dt'])] += item['quantity']
        elif item['ki']:
            raise WarehouseError('КИ указан для позиции без маркировки')
    totals = Counter({key: sum(q for _, q in values) for key, values in expected.items()})
    if actual != totals:
        raise WarehouseError('Полный состав накладной (GoodId, ГТД, количество) не совпадает с сохранёнными сканами')
    available = {key: dict(values) for key, values in expected.items()}
    replacements = {}
    # Reserve ALL existing KIs first, even those following blank rows.
    for item in items:
        if not item['ki']:
            continue
        pool = available.get((item['good'], item['dt']), {})
        if pool.pop(item['ki'], None) != item['quantity']:
            raise WarehouseError('Уже заполненный КИ повторяется либо не соответствует позиции, ГТД или количеству')
    available = {key: deque(values.items()) for key, values in available.items()}
    for item in items:
        if item['ki'] or item['good'] in unmarked:
            continue
        pool = available[(item['good'], item['dt'])]
        remaining, parts = item['quantity'], []
        while pool and remaining:
            cis, quantity = pool[0]
            if quantity > remaining:
                raise WarehouseError('Целый КИ пересекает границу строк файла; требуется разделение КМ или исправление строк')
            parts.append((cis, quantity))
            pool.popleft()
            remaining -= quantity
            if not remaining:
                break
        if remaining:
            raise WarehouseError('Не хватает КИ для полного заполнения строки')
        totals = split_totals(item['data'].get('GoodsItemTotal'), [q for _, q in parts])
        replacements[item['row']] = [(cis, qty, total) for (cis, qty), total in zip(parts, totals)]
    if any(available.values()):
        raise WarehouseError('После распределения остались неиспользованные КИ')
    return replacements


def enrich_invoices(store, content):
    book = load_book(content)
    try:
        sheet, header, columns = read_table(book)
        ki_col = columns.get('КИ') or sheet.max_column + 1
        sheet.cell(header, ki_col, 'КИ')
        if ki_col > 200:
            raise WarehouseError('В результирующем файле больше 200 столбцов')
        pools, errors, unmarked = saved_pools(store)
        by_invoice = defaultdict(dict)
        for key, values in pools.items():
            by_invoice[key[:3]][key[3:]] = values
        groups, problems, existing = defaultdict(list), [], defaultdict(list)
        for n in range(header + 1, sheet.max_row + 1):
            data = {key: sheet.cell(n, col).value for key, col in columns.items()}
            if all(value is None for value in data.values()):
                continue
            # Keep malformed identifiers attached to their invoice for reporting.
            def raw(value):
                return '' if value is None else str(value).strip()
            key = tuple(raw(data.get(x)) for x in ('FromINN', 'ToINN', 'Number'))
            item = dict(row=n, data=data, good=raw(data.get('GoodId')), dt=raw(data.get('Declaration')),
                        ki=raw(sheet.cell(n, ki_col).value), error='')
            try:
                key = tuple(identifier(data.get(x)) for x in ('FromINN', 'ToINN', 'Number'))
                item.update(good=identifier(data.get('GoodId')), dt=identifier(data.get('Declaration')))
                if any(sheet.cell(n, columns[x]).data_type == 'f' for x in REQUIRED) or sheet.cell(n,ki_col).data_type == 'f':
                    raise ValueError('Формулы в ключевых полях и КИ не поддерживаются')
                item['quantity'] = positive_integer(data['Amount'])
                if not all(key) or not item['good'] or not item['dt']:
                    raise ValueError('Не заполнены реквизиты накладной, GoodId или Declaration')
                if identifier(data.get('IsReturn', 0)) not in ('', '0'):
                    raise ValueError('Возвраты не обрабатываются')
                if identifier(data.get('UnitCode', 796)) != '796':
                    raise ValueError('Поддерживается количество в штуках (UnitCode 796)')
            except (ValueError, WarehouseError) as exc:
                item['error'] = str(exc)
            groups[key].append(item)
            if item['ki']:
                existing[item['ki']].append(key)
        replacements = {}
        unsafe = (sheet.merged_cells.ranges or sheet.tables or sheet._charts or sheet._images
                  or sheet.data_validations.count or len(sheet.conditional_formatting)
                  or any(c.data_type == 'f' for tab in book for row in tab for c in row))
        for key, items in groups.items():
            try:
                if any(item['error'] for item in items):
                    raise WarehouseError('; '.join(dict.fromkeys(item['error'] for item in items if item['error'])))
                if any(len(existing[item['ki']]) > 1 for item in items if item['ki']):
                    raise WarehouseError('Повторный КИ в загруженном файле')
                if errors.get(key):
                    raise WarehouseError('; '.join(dict.fromkeys(errors[key])))
                expected = by_invoice.get(key, {})
                if not expected:
                    raise WarehouseError('Не найдена сохранённая связь с готовым складским заданием; проверьте загрузку бух. накладных')
                if any(existing.get(cis) and existing[cis] != [key] for values in expected.values() for cis, _ in values):
                    raise WarehouseError('КИ этой накладной уже указан в другой накладной файла')
                planned = fill_invoice(items, expected, unmarked.get(key, set()))
                if planned and unsafe:
                    raise WarehouseError('Файл содержит формулы или связанные объекты; сохраните таблицу значениями без объектов')
                # Never guess how additional monetary fields should be divided.
                if any(len(planned.get(item['row'], [])) > 1 and (
                    any(item['data'].get(x) not in (None, '', 0, '0') for x in ('CustomTax', 'GoodsMilitaryAmount'))
                    or any(sheet.cell(item['row'], col).value is not None for col in range(1, ki_col)
                           if col not in columns.values())) for item in items):
                    raise WarehouseError('Дополнительные суммы или столбцы без заголовков требуют ручного разбиения')
                replacements.update(planned)
            except WarehouseError as exc:
                for item in items:
                    problems.append([sheet.title, item['row'], key[2], key[0], key[1], item['good'], exc.message])
        output_count = sheet.max_row + sum(len(v) - 1 for v in replacements.values())
        if output_count > MAX_ROWS + 20:
            raise WarehouseError('После разбиения получается больше 50000 строк; уменьшите файл')
        snapshots = [[copy(c) for c in row] for row in sheet]
        dimensions = {n: copy(dim) for n, dim in sheet.row_dimensions.items()}
        target = 1
        for n, cells in enumerate(snapshots, 1):
            for part in replacements.get(n, [None]):
                for source in cells:
                    cell = sheet.cell(target, source.column)
                    cell.value, cell.data_type = source.value, source.data_type
                    cell._style = copy(source._style)
                    cell.comment = copy(source.comment)
                    cell._hyperlink = copy(source.hyperlink)
                    if cell._hyperlink:
                        cell._hyperlink.ref = cell.coordinate
                if n in dimensions:
                    sheet.row_dimensions[target] = copy(dimensions[n])
                    sheet.row_dimensions[target].index = target
                if part:
                    cis, qty, total = part
                    sheet.cell(target, ki_col, cis).data_type = 's'
                    sheet.cell(target, columns['Amount'], qty)
                    if 'GoodsItemTotal' in columns:
                        sheet.cell(target, columns['GoodsItemTotal']).value = total
                target += 1
        if sheet.auto_filter.ref:
            sheet.auto_filter.ref = f'A{header}:{get_column_letter(ki_col)}{target-1}'
        if 'Проблемы' in book.sheetnames:
            del book['Проблемы']
        report = book.create_sheet('Проблемы', 1)
        report.append(['Лист', 'Исходная строка', 'Number', 'FromINN', 'ToINN', 'GoodId', 'Проблема'])
        for row in problems:
            report.append(row)
            for cell in report[report.max_row]:
                if isinstance(cell.value, str):
                    cell.data_type = 's'
        report.freeze_panes = 'A2'
        report.auto_filter.ref = report.dimensions
        report.column_dimensions['G'].width = 100
        from openpyxl.styles import Alignment, Font
        for cell in report[1]:
            cell.font = Font(bold=True)
        for row in report.iter_rows(min_row=2):
            row[-1].alignment = Alignment(wrap_text=True, vertical='top')
        stream = io.BytesIO()
        book.save(stream)
        return stream.getvalue()
    finally:
        book.close()

