"""FIFO customs-declaration rows attached to bulk warehouse shipments."""
from __future__ import annotations

import io
import zipfile
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

import openpyxl

from warehouse_excel import MAX_FILE_SIZE, positive_integer
from warehouse_store import WarehouseError


REQUIRED = {'GoodId', 'Amount', 'Declaration', 'FromINN', 'ToINN'}
OPTIONAL = {'FromINN', 'ToINN', 'GoodName'}


def identifier(value, label):
    if value is None or isinstance(value, bool):
        raise ValueError(label + ': значение не заполнено')
    if isinstance(value, (int, float)):
        if isinstance(value, float) and not value.is_integer():
            raise ValueError(label + ': ожидается целое значение')
        value = str(int(value))
    value = str(value).strip()
    if not value:
        raise ValueError(label + ': значение не заполнено')
    return value


def withdrawal_metadata(cells, epoch):
    """Optional paper-UPD fields never prevent the original GTD-only workflow."""
    result = {}
    for key in ('Date', 'Price', 'PriceRUB', 'Number', 'FromINN', 'ToINN', 'IsReturn', 'CurrencyCode'):
        cell = cells.get(key)
        if cell is not None and cell.data_type == 'f':
            return {'withdrawal_error': key + ': замените формулу значением'}
    try:
        raw = cells.get('Date')
        value = raw.value if raw else None
        if value is not None:
            if isinstance(value,(int,float)) and not isinstance(value,bool):
                value = openpyxl.utils.datetime.from_excel(value,epoch)
            if isinstance(value, datetime): value = value.date()
            if not isinstance(value, date):
                value = str(value).strip()
                try: value = datetime.strptime(value, '%d.%m.%Y').date()
                except ValueError: value = datetime.fromisoformat(value).date()
            result['document_date'] = value.isoformat()
        raw = cells.get('Price')
        if raw is not None and raw.value is not None:
            value = Decimal(str(raw.value).strip().replace(' ', '').replace(',', '.'))
            if isinstance(raw.value, bool) or not value.is_finite() or value < 0 or value >= Decimal('1000000000000000'):
                raise ValueError('Некорректная цена Price')
            result['unit_price'] = format(value, 'f')
        raw = cells.get('PriceRUB')
        if raw is not None and raw.value is not None:
            value = Decimal(str(raw.value).strip().replace(' ', '').replace(',', '.'))
            if isinstance(raw.value,bool) or not value.is_finite() or value < 0 or value >= Decimal('1000000000000000'):
                raise ValueError('Некорректная цена PriceRUB')
            result['rub_unit_price'] = format(value, 'f')
        result['currency'] = str(cells['CurrencyCode'].value).strip() if 'CurrencyCode' in cells else '643'
        result['is_return'] = str(cells['IsReturn'].value or '0').strip() if 'IsReturn' in cells else '0'
    except (ValueError, InvalidOperation, TypeError):
        result['withdrawal_error'] = 'Некорректные Date, Price или PriceRUB в бухгалтерской накладной'
    return result


def parse_gtd_file(content: bytes, *, allowed_keys=None) -> list[dict]:
    if not content or len(content) > MAX_FILE_SIZE:
        raise WarehouseError('Файл разбивки ГТД должен быть XLSX размером до 10 МБ')
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 80 * 1024 * 1024:
                raise WarehouseError('Слишком большой распакованный файл разбивки ГТД')
        book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except WarehouseError:
        raise
    except Exception as exc:
        raise WarehouseError('Не удалось прочитать XLSX с разбивкой ГТД') from exc
    result = []
    filtered = False
    try:
        for sheet in book:
            header_row = None
            columns = None
            for row_number, row in enumerate(sheet.iter_rows(min_row=1, max_row=min(20, sheet.max_row)), 1):
                names = {str(cell.value).strip(): i for i, cell in enumerate(row) if cell.value is not None}
                if REQUIRED <= names.keys():
                    header_row, columns = row_number, names
                    break
            if header_row is None:
                continue
            if sheet.max_row > 10001 or sheet.max_column > 200:
                raise WarehouseError('Файл разбивки ГТД: не более 10000 строк и 200 столбцов на лист')
            for number, row in enumerate(sheet.iter_rows(min_row=header_row + 1), header_row + 1):
                cells = {key: row[index] for key, index in columns.items()}
                if all(cell.value is None for cell in cells.values()):
                    continue
                try:
                    if allowed_keys is not None:
                        key = tuple(identifier(cells[k].value, k) for k in ('FromINN','ToINN','GoodId'))
                        if key not in allowed_keys:
                            filtered = True
                            continue
                    if any(cells[key].data_type == 'f' for key in REQUIRED):
                        raise ValueError('Формулы в ключевых полях не поддерживаются')
                    invoice_number = str(cells['Number'].value or '').strip() if 'Number' in cells else ''
                    good_id = identifier(cells['GoodId'].value, 'GoodId')
                    amount = positive_integer(cells['Amount'].value)
                    declaration = identifier(cells['Declaration'].value, 'Declaration')
                    from_inn = identifier(cells['FromINN'].value, 'FromINN')
                    to_inn = identifier(cells['ToINN'].value, 'ToINN')
                    result.append(dict(number=invoice_number, good_id=good_id, quantity=amount,
                                        declaration=declaration, from_inn=from_inn, to_inn=to_inn,
                                        source_sheet=sheet.title, source_row=number, position=len(result) + 1,
                                        **withdrawal_metadata(cells,book.epoch)))
                except (ValueError, WarehouseError) as exc:
                    raise WarehouseError(f'Разбивка ГТД, лист «{sheet.title}», строка {number}: {exc}') from exc
        if not result and not filtered:
            raise WarehouseError('Не найдены столбцы FromINN, ToINN, GoodId, Amount и Declaration')
        return result
    finally:
        book.close()


class GtdAllocator:
    """Allocate declaration rows from one already-identified accounting Number."""
    def __init__(self, rows):
        self.rows = rows
        self.remaining = [row['quantity'] for row in rows]
        self.indices = defaultdict(list)
        for index, row in enumerate(rows):
            self.indices[(row['from_inn'], row['to_inn'], row['good_id'])].append(index)

    def plan(self, group):
        source = defaultdict(list)
        for item in group['lines']:
            source[item['good_id']].append(item)

        # Never combine different accounting invoices to make the quantities fit.
        # Several Declaration rows are valid, but they must belong to one Number.
        candidates = set()
        has_numberless_match = False
        for good_id, items in source.items():
            if not any(item['gtin'] for item in items):
                continue
            indices = self.indices.get((group['org_inn'], group['recipient_inn'], good_id), [])
            for index in indices:
                if not self.remaining[index]:
                    continue
                number = str(self.rows[index].get('number') or '').strip()
                if number:
                    candidates.add(number)
                else:
                    has_numberless_match = True
        if has_numberless_match:
            return dict(state='invalid', rows=[],
                        message='В бухгалтерской строке не заполнен Number.'), []
        if len(candidates) > 1:
            return dict(state='invalid', rows=[],
                        reason='ambiguous',
                        message='Нельзя объединять строки разных бухгалтерских Number. '
                                'Найдите одну накладную по полному составу товаров и количествам.'), []
        if not candidates:
            return dict(state='pending', rows=[],
                        message='Ожидается бухгалтерская накладная с разбивкой по ГТД. '
                                'Груз пока не упаковывать.'), []
        selected_number = next(iter(candidates))

        matched, taken = [], []
        for good_id, items in source.items():
            gtins = {item['gtin'] for item in items}
            if len(gtins) != 1:
                return dict(state='invalid', rows=[],
                            message=f'GoodId {good_id}: неоднозначный GTIN'), []
            gtin = next(iter(gtins))
            if not gtin:
                continue
            expected = sum(item['quantity'] for item in items)
            indices = [
                i for i in self.indices.get((group['org_inn'], group['recipient_inn'], good_id), [])
                if str(self.rows[i].get('number') or '').strip() == selected_number
            ]
            available = sum(self.remaining[i] for i in indices)
            if available < expected:
                if not indices:
                    return dict(state='pending', rows=[],
                                message='В выбранной бухгалтерской накладной отсутствует '
                                        f'GoodId {good_id}. Груз пока не упаковывать.'), []
                return dict(state='invalid', rows=[],
                            message=(f'GoodId {good_id}: нужно {expected} шт., '
                                     f'в бухгалтерской накладной {selected_number} доступно {available} шт. '
                                     'Груз пока не упаковывать.')), []
            left = expected
            for index in indices:
                quantity = min(left, self.remaining[index])
                if not quantity:
                    continue
                row = self.rows[index]
                matched.append(dict(good_id=good_id, gtin=gtin, quantity=quantity,
                    declaration=row['declaration'], source_sheet=row['source_sheet'],
                    source_row=row['source_row'], position=row['position']))
                taken.append((index, quantity))
                left -= quantity
                if not left:
                    break
        matched.sort(key=lambda item: item['position'])
        return dict(state='ready', rows=matched,
                    message='ГТД распределены по одной бухгалтерской накладной и её строкам ГТД; '
                            'ожидается сверка сканов'), taken

    def commit(self, taken):
        for index, quantity in taken:
            self.remaining[index] -= quantity


def match_gtd_rows(group, rows, **_legacy):
    return GtdAllocator(rows).plan(group)[0]
