"""Import the unmodified Flarp invoice list; synchronize shipment tasks by InvoiceId."""
from __future__ import annotations

import io
import zipfile
from datetime import datetime
from zoneinfo import ZoneInfo

import openpyxl

from organizations import registry
from warehouse_excel import MAX_FILE_SIZE, MAX_ROWS, positive_integer, shipment_gtin_cell
from warehouse_store import WarehouseError
from warehouse_gtd import parse_gtd_file
from shipment_binding import ImportPlan, conflicts, signature

BASE_COLUMNS = ('InvoiceId', 'GoodId', 'Наименование', 'Количество шт.',
            'Номер накладной', 'GTIN', 'Требуется маркировка')
REQUIRED = BASE_COLUMNS + ('ИНН отправителя', 'ИНН получателя')


def open_book(content):
    if len(content) > MAX_FILE_SIZE:
        raise WarehouseError('Размер файла превышает 10 МБ')
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist()) > 80 * 1024 * 1024:
                raise WarehouseError('Слишком большой распакованный Excel')
        book = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=False)
    except WarehouseError:
        raise
    except Exception as exc:
        raise WarehouseError('Не удалось прочитать XLSX-файл') from exc
    return book


def inn_text(value):
    # Client tax identifiers are opaque: foreign identifiers need not use Russian INN length.
    if isinstance(value, bool) or not isinstance(value, (str, int, float)):
        raise ValueError('Заполните ИНН / налоговый идентификатор')
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if isinstance(value, float) and not value.is_integer():
            raise ValueError('ИНН должен быть целым числом')
        value = str(int(value))
    inn = str(value or '').strip()
    if not inn:
        raise ValueError('Заполните ИНН / налоговый идентификатор')
    return inn


def parse_bulk(content, *, samples=False):
    book = open_book(content)
    groups = {}
    try:
        if len(book.sheetnames) != 1:
            raise WarehouseError('Ожидается однолистная выгрузка списка накладных')
        sheet = book.active
        headers = next(sheet.iter_rows(min_row=1, max_row=1), ())
        heads = [str(c.value or '').strip() for c in headers]
        required = BASE_COLUMNS + ('ИНН отправителя',) if samples else REQUIRED
        missing = [name for name in required if name not in heads]
        if missing:
            raise WarehouseError('Выгрузите список накладных с обязательными столбцами. Не найдены: ' + ', '.join(missing))
        columns = required + tuple(name for name in ('Получатель', 'ИНН получателя') if name in heads and name not in required)
        repeated = [name for name in columns if heads.count(name) > 1]
        if repeated:
            raise WarehouseError('В выгрузке повторяются столбцы: ' + ', '.join(repeated))
        indices = {name: heads.index(name) for name in columns}
        for n, row in enumerate(sheet.iter_rows(min_row=2), 2):
            if n > MAX_ROWS + 1:
                raise WarehouseError('В файле больше 50000 строк')
            if all(c.value is None for c in row):
                continue
            cells = {name: row[i] for name, i in indices.items()}
            try:
                invoice_id = str(positive_integer(cells['InvoiceId'].value))
                if cells['InvoiceId'].data_type == 'f':
                    raise ValueError('InvoiceId: формулы не допускаются')
            except ValueError as exc:
                # An unidentifiable row cannot safely be excluded from any invoice.
                raise WarehouseError(f'Строка {n}: {exc}') from exc
            group = groups.setdefault(invoice_id, dict(invoice_id=invoice_id, number='', lines=[], errors=[],
                                                      org_inn='', recipient_inn='', recipient_name=''))
            try:
                if any(c.data_type == 'f' for c in cells.values()):
                    raise ValueError('Формулы в используемых столбцах не допускаются')
                number = str(cells['Номер накладной'].value or '').strip()
                if not number or len(number) > 300:
                    raise ValueError('Не заполнен номер накладной или он длиннее 300 символов')
                if group['number'] and group['number'] != number:
                    raise ValueError('У одного InvoiceId разные номера накладной')
                group['number'] = number
                for column, field in (('ИНН отправителя', 'org_inn'), ('ИНН получателя', 'recipient_inn')):
                    if samples and field == 'recipient_inn':
                        if column in cells and cells[column].value not in (None, ''):
                            raise ValueError('У образцов ИНН получателя должен быть пустым')
                        continue
                    try:
                        inn = inn_text(cells[column].value)
                    except ValueError as exc:
                        raise ValueError(f'{column}: {exc}') from exc
                    if group[field] and group[field] != inn:
                        raise ValueError(f'{column}: разные значения в одной накладной')
                    group[field] = inn
                if 'Получатель' in cells and not group['recipient_name']:
                    group['recipient_name'] = str(cells['Получатель'].value or '').strip()
                good_id = str(positive_integer(cells['GoodId'].value))
                pn = str(cells['Наименование'].value or '').strip()
                if not pn or len(pn) > 1000:
                    raise ValueError('Не заполнено наименование или оно длиннее 1000 символов')
                qty = positive_integer(cells['Количество шт.'].value)
                flag = str(cells['Требуется маркировка'].value or '').strip().casefold()
                gtin = '' if flag == '??' else shipment_gtin_cell(cells['GTIN'])
                if flag not in ('да', 'нет', '??'):
                    raise ValueError('Не определена маркировка (ожидается Да/Нет/??)')
                if flag == 'да' and not gtin:
                    raise ValueError('Для маркируемой позиции отсутствует GTIN')
                if flag == 'нет' and gtin:
                    raise ValueError('GTIN указан при признаке маркировки Нет')
                group['lines'].append(dict(good_id=good_id, gtin=gtin, pn=pn,
                                           pn_source='excel', quantity=qty))
            except ValueError as exc:
                group['errors'].append(f'Строка {n}: {exc}')
        if not groups:
            raise WarehouseError('В файле нет накладных')
        return list(groups.values())
    finally:
        book.close()


def import_bulk(store, content=None, gtd_content=None, *, samples=False):
    if content is None and gtd_content is None:
        raise WarehouseError('Выберите складскую или бухгалтерскую выгрузку')
    if samples and gtd_content is not None:
        raise WarehouseError("Для образцов бухгалтерская накладная не используется")
    groups = parse_bulk(content, samples=samples) if content is not None else []
    gtd_rows = parse_gtd_file(gtd_content) if gtd_content is not None else None
    with store.database.atomic_import() as db:
        return _apply_bulk(store, db, groups, gtd_rows, samples)


def _apply_bulk(store, db, groups, gtd_rows, samples):
    from shipment_report import latest_accounting_items
    # Snapshot report history before warehouse sync can change the current task identity.
    # ImportPlan later uses this history to reserve old accounting rows without replaying
    # them onto a task whose warehouse number or recipient has changed.
    previous_accounting = latest_accounting_items(db) if not samples else {}
    report = _sync_warehouse(store, groups, samples, previous_accounting)
    warehouse_counts = {k: sum(r['status'] == k for r in report)
                        for k in ('created', 'updated', 'unchanged', 'skipped', 'error')}
    plan = None
    if gtd_rows is not None:
        plan = _apply_accounting(store, db, report, gtd_rows, previous_accounting)
    for item in report:
        if item.get('recipient_inn') and not item.get('marking_policy'):
            item['marking_policy'] = store._marking_policy(db, {
                'kind': 'shipment', 'recipient_inn': item['recipient_inn']})
    result = dict(results=report, counts={key: sum(r['status'] == key for r in report)
                                       for key in ('created', 'updated', 'unchanged', 'skipped', 'error')})
    result['warehouse_counts'] = warehouse_counts
    result['accounting_counts'] = {
        key: sum(r.get('accounting_status') == key for r in report)
        for key in ('linked_existing', 'corrected', 'ambiguous', 'waiting', 'conflict', 'invalid')
    }
    if not samples and not plan:
        for item in report:
            if item.get('gtd_state') == 'pending' and item.get('status') != 'skipped':
                item['accounting_status'] = 'waiting'
                result['accounting_counts']['waiting'] += 1
    report_id = store.save_bulk_report(result)
    if plan:
        from paper_withdrawal import backfill_legacy_accounting
        excluded = {item['document_id'] for item in report if item.get('document_id')}
        plan.release_for_backfill(excluded)
        result['accounting_refreshed'] = backfill_legacy_accounting(store, plan.pool, excluded)
    result['report_url'] = '/api/admin/warehouse/shipment-invoices/reports/' + report_id
    return result


def _sync_warehouse(store, groups, samples, previous_accounting):
    from shipment_report import matching_accounting_links
    report = []
    for group in groups:
        base = dict(invoice_id=group['invoice_id'], number=group['number'],
                    recipient_name=group['recipient_name'], recipient_inn=group['recipient_inn'], org_inn=group['org_inn'],
                    has_marked_goods=any(line['gtin'] for line in group['lines']))
        if group['errors']:
            report.append({**base, 'status': 'error', 'message': '; '.join(group['errors'])})
            continue
        # Consolidate by GTIN for the existing scanner; preserve distinct unmarked goods.
        merged = {}
        for line in group['lines']:
            key = line['gtin'] or 'good:' + line['good_id']
            if key in merged and merged[key]['pn'] != line['pn']:
                group['errors'].append('У одного GTIN/GoodId разные наименования')
            elif key in merged:
                merged[key]['quantity'] += line['quantity']
                if merged[key]['quantity'] > 2**31 - 1:
                    group['errors'].append('Суммарное количество превышает 2147483647')
            else:
                merged[key] = dict(line)
        if group['errors']:
            report.append({**base, 'status': 'error', 'message': '; '.join(group['errors'])})
            continue
        org = registry.get(group['org_inn'])
        if not org:
            report.append({**base, 'status': 'error', 'message': 'ИНН отправителя отсутствует в наших организациях'})
            continue
        header = dict(kind='shipment', number=group['number'],
                      date=datetime.now(ZoneInfo('Europe/Moscow')).date().isoformat(),
                      org_inn=org.inn, org_name=org.name, recipient_inn=group['recipient_inn'],
                      recipient_name=group['recipient_name'] or ('Образцы' if samples else ''),
                      shipment_mode='samples' if samples else 'sale')
        try:
            source_items = []
            source_map = {}
            for item in group['lines']:
                key = (item['good_id'], item['gtin'])
                if key not in source_map:
                    source_map[key] = dict(good_id=item['good_id'], gtin=item['gtin'],
                                           pn=item['pn'], quantity=0)
                    source_items.append(source_map[key])
                source_map[key]['quantity'] += item['quantity']
            result = store.sync_shipment_invoice(
                group['invoice_id'], header, list(merged.values()),
                source_items=source_items)
            current = store.get(result['document_id']) if result.get('document_id') else None
            accounting_links = []
            if not samples and current and result['status'] == 'unchanged':
                accounting_links = matching_accounting_links(current, previous_accounting.get(current['id']))
            report.append({**base, **result, 'accounting_links': accounting_links,
                           'accounting_file_uploaded': False, 'warehouse_status': result['status'],
                           'accounting_metadata_only': False,
                           'marking_policy': current['marking_policy'] if current else None,
                           'gtd_state': current['gtd_state'] if current else 'none',
                           'gtd_message': current['gtd_message'] if current else result.get('message', '')})
        except WarehouseError as exc:
            report.append({**base, 'status': 'error', 'message': exc.message})
    return report


def _open_groups(db, uploaded, history):
    """Use original GoodIds, including unmarked lines merged by the scanner."""
    groups = {}
    for row in db.execute("""
        SELECT d.id,d.number,d.org_inn,d.recipient_inn,d.recipient_name,s.invoice_id,
               d.gtd_state,i.good_id,i.gtin,i.pn,i.quantity
        FROM warehouse_documents d
        JOIN warehouse_shipment_sources s ON s.document_id=d.id AND s.org_inn=d.org_inn
        JOIN warehouse_shipment_items i ON i.document_id=d.id
        WHERE d.kind='shipment' AND d.shipment_mode='sale' AND d.gtd_required=1
          AND d.status IN ('active','completed') AND d.recipient_inn<>''
          AND d.shipped_at IS NULL AND d.deleted_at IS NULL AND d.archived_at IS NULL
        ORDER BY d.id,i.good_id,i.gtin"""):
        # An incremental workbook cannot revoke another task's accepted breakdown.
        # Its quantities are still reserved from history by ImportPlan.
        if row['id'] not in groups:
            groups[row['id']] = dict(
                preserve=(row['id'] not in uploaded and row['gtd_state'] == 'ready'
                          and bool(history.get(row['id'], {}).get('accounting_links'))),
                invoice_id=row['invoice_id'], number=row['number'], org_inn=row['org_inn'],
                recipient_inn=row['recipient_inn'], recipient_name=row['recipient_name'],
                lines=[], errors=[], uploaded=row['id'] in uploaded)
        groups[row['id']]['lines'].append({k: row[k] for k in ('good_id','gtin','pn','quantity')})
    return {key: g for key, g in groups.items() if any(x['gtin'] for x in g['lines'])}


def _apply_accounting(store, db, report, rows, history):
    uploaded = {r['document_id']: r for r in report if r.get('document_id')
                and r['status'] in ('created', 'updated', 'unchanged')}
    failed = {(r['org_inn'], r['invoice_id']) for r in report if r['status'] == 'error'}
    groups = _open_groups(db, uploaded, history)
    plan = ImportPlan(db, groups.values(), rows, history)
    for key, item in uploaded.items():
        doc = plan.document(item)
        if doc and doc['archived_at'] and (key in plan.partial or key in plan.revised):
            message = 'Данные ГТД архивного задания изменены. Сначала верните его из архива.'
            item.update(status='error', message=message, gtd_message=message, accounting_status='conflict')
    for key, group in groups.items():
        if group['preserve']:
            # Only a complete, uniquely owned correction may change an accepted
            # breakdown outside the warehouse file. Leave manual edits intact.
            if key not in plan.revised or history[key].get('accounting_metadata_only'):
                continue
        item = uploaded.get(key)
        if item is None:
            if (group['org_inn'], group['invoice_id']) in failed:
                continue  # Still counted as a competitor.
            item = {k: v for k, v in group.items() if k not in ('lines', 'errors', 'preserve')}
            item.update(document_id=key, has_marked_goods=True, status='unchanged',
                        warehouse_status=None, accounting_metadata_only=False)
            report.append(item)
        old = history.get(key, {})
        if conflicts(old, plan.closed):
            item.update(status='error', accounting_status='conflict',
                        gtd_message='УПД уже связан с отгруженным заданием. Нужна адресная сверка.')
            item['message'] = item['gtd_message']
            continue
        gtd, taken = plan.plan(group)
        try:
            store._assert_split_unlocked(db, key)
        except WarehouseError as exc:
            item.update(status='error', message=exc.message, gtd_message=exc.message,
                        accounting_status='conflict')
            continue
        changed = store.apply_shipment_gtd(db, key, gtd)
        links = [dict(number=rows[i]['number'], good_id=rows[i]['good_id'],
                      declaration=rows[i]['declaration'], quantity=quantity,
                      **{k: rows[i][k] for k in ('from_inn','to_inn','document_date','unit_price',
                         'rub_unit_price','currency','is_return','withdrawal_error') if k in rows[i]})
                 for i, quantity in taken]
        if not changed and signature(old.get('accounting_links', [])) != signature(links):
            db.execute('UPDATE warehouse_documents SET revision=revision+1 WHERE id=?', (key,))
        if key not in plan.reserved and not plan.is_exact(group):
            plan.pool.commit(taken)
        if changed and item['status'] == 'unchanged':
            item['status'] = 'updated'
        outcome = gtd.get('reason', {'ready': 'linked', 'pending': 'waiting', 'invalid': 'invalid'}[gtd['state']])
        if links and key not in uploaded:
            outcome = 'corrected' if group['preserve'] else 'linked_existing'
        item.update(accounting_links=links, accounting_file_uploaded=True,
                    accounting_status=outcome, gtd_state=gtd['state'], gtd_message=gtd['message'])
    return plan
