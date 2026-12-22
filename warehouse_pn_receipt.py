"""Domestic receipts: planned PN quantities, discovered GTINs and mandatory API checks."""
from local_work import run_local
import asyncio
import io
import json
import uuid
from datetime import date

import openpyxl

from organizations import registry
from warehouse_excel import MAX_FILE_SIZE, MAX_ROWS, make_xlsx, positive_integer, scan_data, read_excel_strings
from warehouse_store import WarehouseError, now
from warehouse_verification import pending, unavailable


def import_pn_receipt(content, org_inn, number, document_date):
    if len(content)>MAX_FILE_SIZE:
        raise WarehouseError('Размер файла превышает 10 МБ')
    if not number or not number.strip() or len(number)>300:
        raise WarehouseError('Укажите номер накладной')
    try:document_date=date.fromisoformat(document_date).isoformat()
    except (ValueError,TypeError):raise WarehouseError('Укажите дату накладной')
    org=registry.get(org_inn)
    if not org:raise WarehouseError('Выберите нашу организацию из справочника')
    import zipfile
    try:
        with zipfile.ZipFile(io.BytesIO(content)) as archive:
            if sum(item.file_size for item in archive.infolist())>80*1024*1024:
                raise WarehouseError('Слишком большой распакованный Excel')
        strings=read_excel_strings(content)
        book=openpyxl.load_workbook(io.BytesIO(content),read_only=True,data_only=False)
    except WarehouseError:raise
    except Exception as exc:raise WarehouseError('Не удалось прочитать XLSX-файл') from exc
    try:
        if len(book.sheetnames)!=1:raise WarehouseError('Используйте один лист с колонками PN / Кол-во')
        sheet=book.active
        rows=sheet.iter_rows()
        first=next(rows,None)
        if not first or any(c.value is not None for c in first[2:]) or [c.value for c in first][:2] not in (['PN','Кол-во'],['PN','Количество']):
            raise WarehouseError('Строка 1: ожидаются колонки PN / Кол-во')
        totals={}
        for index,row in enumerate(rows,2):
            if index>MAX_ROWS+1:raise WarehouseError('В файле больше 50000 строк')
            if all(cell.value is None for cell in row):continue
            if len(row)<2 or any(c.value is not None for c in row[2:]):
                raise WarehouseError(f'Строка {index}: допускаются только PN / Кол-во')
            pn=strings.get(sheet.title,{}).get(row[0].coordinate,row[0].value)
            if row[0].data_type=='f' or not isinstance(pn,str) or not pn.strip() or len(pn)>1000:
                raise WarehouseError(f'Строка {index}: заполните PN текстом')
            try:
                if row[1].data_type=='f':raise ValueError('Формулы не допускаются')
                qty=positive_integer(row[1].value)
                totals[pn.strip()]=positive_integer(totals.get(pn.strip(),0)+qty)
            except ValueError as exc:raise WarehouseError(f'Строка {index}: {exc}') from exc
        if not totals:raise WarehouseError('В файле нет позиций')
        header=dict(kind='receipt',receipt_mode='pn',number=number.strip(),date=document_date,
                    org_inn=org_inn,org_name=org.name)
        return header,[dict(gtin='',pn=pn,pn_source='excel',quantity=qty) for pn,qty in totals.items()],[]
    finally:book.close()


async def verify_codes(service, doc, scans):
    results=await service.scan_batch([scan['raw_code'] for scan in scans],doc['org_inn']) if scans else []
    details=[]
    for index,scan in enumerate(scans):
        result=results[index] if index<len(results) else None
        errors=[];quantity=None
        if result is None or result.error_category or not result.api_checked:
            errors.append('Проверка КМ через API ЧЗ не выполнена')
        else:
            if (result.raw_api or {}).get('gtin') not in (None,scan['gtin']):
                errors.append('GTIN ответа API не совпадает с отсканированным')
            if result.status!='INTRODUCED':errors.append('КМ должен иметь статус «В обороте» (INTRODUCED)')
            try:quantity=positive_integer(result.quantity_in_pack)
            except ValueError:errors.append('Нет достоверного положительного количества в КМ')
        if not scan['has_crypto'] and not (scan.get('validation') or {}).get('kitu'):errors.append('Требуется полное сканирование КМ с криптографической частью')
        details.append(dict(scan_id=scan['id'],cis=scan['cis'],gtin=scan['gtin'],
            pn_line_id=scan.get('document_gtin'),quantity=quantity,errors=errors,
            status=result.status if result else None,owner_inn=result.owner_inn if result else None,
            owner_name=result.owner_name if result else None))
        details[-1]['verification_pending'] = pending(result)
    return details


async def check_pn_receipt(service, doc):
    details=await verify_codes(service,doc,doc['scans'])
    totals={line['pn_line_id']:0 for line in doc['lines']}
    for detail in details:
        if detail['pn_line_id'] not in totals:detail['errors'].append('Не выбран PN из задания')
        if not detail['errors']:totals[detail['pn_line_id']]+=detail['quantity']
    rows=[dict(gtin='',pn=line['pn'],pn_line_id=line['pn_line_id'],required=line['quantity'],
               actual=totals[line['pn_line_id']],remaining=line['quantity']-totals[line['pn_line_id']]) for line in doc['lines']]
    return dict(ok=bool(rows) and all(row['remaining']==0 for row in rows) and not any(d['errors'] for d in details),
                rows=rows,codes=details,missing=[],checked_count=len(details),accepted_count=sum(not d['errors'] for d in details))


def save_scan(store, doc, scan, line_id, detail):
    from warehouse_mobile import begin, finish
    with store.connection(True) as c:
        begin(c, doc['id'])
        current=store._doc(c,doc['id']);store._active(current);store._require_isolation_ack(c,doc['id'])
        prior=c.execute('SELECT * FROM warehouse_scans WHERE document_id=? AND cis=?',(doc['id'],scan['cis'])).fetchone()
        if prior:return finish(c, doc['id'], {'duplicate':True,'scan':dict(prior)})
        if current['version']!=doc['version']:
            raise WarehouseError('Задание изменилось во время проверки. Повторите скан.',409)
        line=c.execute('SELECT * FROM warehouse_receipt_pn_lines WHERE document_id=? AND id=?',(doc['id'],line_id)).fetchone()
        if not line:raise WarehouseError('Выберите PN из задания')
        binding=c.execute('SELECT line_id FROM warehouse_receipt_pn_bindings WHERE document_id=? AND gtin=?',(doc['id'],scan['gtin'])).fetchone()
        if binding and binding['line_id']!=line_id:raise WarehouseError('Этот GTIN уже привязан к другому PN')
        used=c.execute('''SELECT COALESCE(SUM(json_extract(v.result,'$.quantity')),0) FROM warehouse_scans s
            JOIN warehouse_scan_pn_confirmations p ON p.scan_id=s.id
            JOIN warehouse_scan_verifications v ON v.scan_id=s.id
            WHERE s.document_id=? AND p.document_gtin=?''',(doc['id'],line_id)).fetchone()[0]
        if used+detail['quantity']>line['quantity']:
            raise WarehouseError(f'PN {line["pn"]}: количество КМ превышает остаток по заданию ({line["quantity"]-used} шт.)')
        scan_id=uuid.uuid4().hex;ts=now()
        c.execute('INSERT INTO warehouse_scans VALUES (?,?,?,?,?,?,?,?)',
                  (scan_id,doc['id'],scan['cis'],scan['raw_code'],scan['full_code'],scan['gtin'],int(scan['has_crypto']),ts))
        c.execute('INSERT INTO warehouse_scan_pn_confirmations VALUES (?,?,?,?,?)',(scan_id,doc['id'],line_id,line['pn'],ts))
        c.execute('INSERT INTO warehouse_scan_verifications VALUES (?,?,?)',(scan_id,json.dumps({**detail,'scan_id':scan_id}),ts))
        c.execute('INSERT OR IGNORE INTO warehouse_receipt_pn_bindings VALUES (?,?,?)',(doc['id'],scan['gtin'],line_id))
        store._bump(c,doc['id'])
        row={**scan,'id':scan_id,'scanned_at':ts,'confirmed_pn':line['pn'],'document_gtin':line_id}
        store._event(c,doc['id'],'scan_added',row)
        store._event(c,doc['id'],'scan_pn_confirmed',row,actor='warehouse')
        from receipt_trs import enqueue
        enqueue(store, c, row, doc['id'], detail)
        return finish(c, doc['id'], {'duplicate':False,'scan':row,'validated':True})


async def add_pn_receipt_scan(store, service, doc, raw, selected=None):
    (await run_local(store._active, doc))
    if doc.get('scan_rejection'):raise WarehouseError('Подтвердите изъятие ошибочной позиции для проверки.',409,code='isolation_required')
    try:scan=scan_data(raw)
    except WarehouseError as exc:return (await run_local(store.reject_scan, doc['id'],raw,exc.message))
    prior=next((item for item in doc['scans'] if item['cis']==scan['cis']),None)
    if prior:return {'duplicate':True,'scan':prior}
    binding=next((item for item in doc['pn_bindings'] if item['gtin']==scan['gtin']),None)
    line_id=selected or (binding['line_id'] if binding else None)
    if not line_id:raise WarehouseError('Выберите PN фактически принимаемого товара',422,code='pn_selection_required')
    try:
        async with asyncio.timeout(doc['runtime_settings']['values']['check_timeout_seconds']):
            detail=(await verify_codes(service,doc,[{**scan,'id':'candidate','document_gtin':line_id}]))[0]
        if detail.get('verification_pending'):raise unavailable()
        if detail['errors']:raise WarehouseError('; '.join(detail['errors']))
        return await run_local(save_scan, store, doc, scan, line_id, detail)
    except WarehouseError as exc:
        if exc.status in (409,503):raise
        return (await run_local(store.reject_scan, doc['id'],raw,exc.message,scan['cis']))
    except Exception as exc:
        from warehouse_mobile import ReplayScan
        if isinstance(exc, ReplayScan):
            raise
        raise unavailable()
