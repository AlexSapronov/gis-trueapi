"""Read-only reconstruction of labels from document-local scan evidence."""
import json

from datamatrix import canonical_full, parse, radio_label_payload
from marking_bm_pdf.codes import parse as parse_label
from marking_bm_pdf.labels import render_label
from warehouse_store import WarehouseError


def _positive(value):
    return value if type(value) is int and 0 < value <= 2147483647 else None


def scan_history(store, document_id, scan_id=None):
    """One consistent snapshot, including removed scans and pre-migration splits.

    A scan ID identifies an occurrence, not a CIS: the same CIS can be scanned
    again after division with a different AI 30. Never merge these occurrences.
    """
    with store.connection() as c:
        doc = store._snapshot(c, document_id, include_deleted=True)
        records = {}
        for event in c.execute('''SELECT action,details,created_at FROM warehouse_events
                WHERE document_id=? AND action IN
                ('scan_added','scan_removed','scan_removed_for_gtd_split')
                AND (? IS NULL OR COALESCE(json_extract(details,'$.id'),json_extract(details,'$.scan.id'))=?)
                ORDER BY id''', (document_id, scan_id, scan_id)):
            details = json.loads(event['details'])
            scan = details.get('scan', {}) if event['action'] == 'scan_removed_for_gtd_split' else details
            if not scan.get('id'):
                continue
            record = records.setdefault(scan['id'], {})
            record.update(scan)
            record['removed'] = event['action'] != 'scan_added'
            record['removal_reason'] = ('Передан на разделение' if event['action'] == 'scan_removed_for_gtd_split'
                                        else 'Удалён из документа' if record['removed'] else '')
        for split in doc['splits']:
            if scan_id is not None and split['source_scan_id'] != scan_id:
                continue
            if split['source_scan_id'] not in records and split['source_raw_code']:
                records[split['source_scan_id']] = dict(id=split['source_scan_id'],
                    raw_code=split['source_raw_code'], cis=split['source_cis'],
                    scanned_at=split['source_scanned_at'], removed=True,
                    removal_reason='Передан на разделение')
        for scan in doc['scans']:
            if scan_id is not None and scan['id'] != scan_id:
                continue
            records.setdefault(scan['id'], {}).update(scan, removed=False, removal_reason='')

        # Per-scan confirmations/verifications intentionally survive deletion.
        confirmations = {item['scan_id']: item for item in doc['source_confirmations']}
        evidence = {}
        ids = list(records)
        for start in range(0, len(ids), 500):
            batch = ids[start:start + 500]
            placeholders = ','.join('?' for _ in batch)
            for row in c.execute(f'SELECT scan_id,result FROM warehouse_scan_verifications WHERE scan_id IN ({placeholders})', batch):
                evidence[row['scan_id']] = json.loads(row['result'])
        for row in c.execute('''SELECT json_extract(code.value,'$.scan_id') AS scan_id,
                json_extract(code.value,'$.quantity') AS quantity,json_extract(code.value,'$.errors') AS errors
                FROM warehouse_checks checks,json_each(checks.result,'$.codes') code
                WHERE checks.document_id=? AND (? IS NULL OR json_extract(code.value,'$.scan_id')=?)
                ORDER BY checks.created_at,checks.id''', (document_id, scan_id, scan_id)):
            if row['scan_id'] in records:
                evidence[row['scan_id']] = dict(quantity=row['quantity'], errors=json.loads(row['errors'] or '[]'))
        for detail in (doc['result'] or {}).get('codes', []):
            if detail.get('scan_id') in records and detail['scan_id'] not in evidence:
                evidence[detail['scan_id']] = detail

        pns = {line.get('pn_line_id') or line['gtin']: line['pn'] for line in doc['lines'] if line.get('pn_line_id') or line['gtin']}
        expected = {item['cis']: item for item in doc['expected']}
        entries = []
        for scan_id, record in records.items():
            confirmation = confirmations.get(scan_id, {})
            pn = (record.get('confirmed_pn') or confirmation.get('confirmed_pn') or
                  pns.get(record.get('document_gtin') or confirmation.get('document_gtin') or record.get('gtin'), ''))
            detail = evidence.get(scan_id) or record.get('validation') or {}
            full, reason, quantity, gtin = '', '', None, record.get('gtin', '')
            try:
                full = radio_label_payload(canonical_full(record.get('full_code') or record.get('raw_code', '')))
                parsed = parse_label(full)
                if record.get('cis') not in (parsed.cis, parse(full).normalized_cis):
                    raise ValueError('Сохранённый КМ не совпадает с идентификатором скана')
                gtin = parsed.gtin
                pn = pn or pns.get(gtin, '')
                quantity = (parsed.quantity or _positive(detail.get('quantity'))
                            or _positive(expected.get(record.get('cis'), {}).get('quantity')))
            except ValueError as exc:
                reason = str(exc)
            entries.append(dict(id=scan_id, cis=record.get('cis', ''), gtin=gtin,
                scanned_at=record.get('scanned_at', ''), removed=bool(record.get('removed')),
                removal_reason=record.get('removal_reason', ''), pn=pn, quantity=quantity,
                errors=detail.get('errors') or [], available=not reason, reason=reason,
                _full_code=full))
        entries.sort(key=lambda item: (item['scanned_at'], item['id']), reverse=True)
        return doc, entries


def public_entry(entry):
    return {key: value for key, value in entry.items() if not key.startswith('_')}


def find_scan_label(store, document_id, scan_id):
    doc, entries = scan_history(store, document_id, scan_id=scan_id)
    entry = next((item for item in entries if item['id'] == scan_id), None)
    if entry is None:
        raise WarehouseError('Скан не найден в истории этого документа', 404)
    return doc, entry


def scan_label_pdf(entry, pn=None, quantity=None):
    if not entry['available']:
        raise WarehouseError(entry['reason'], 409)
    pn = (pn if pn is not None else entry['pn']).strip()
    quantity = quantity if quantity is not None else entry['quantity']
    if not pn:
        raise WarehouseError('Укажите PN для этикетки')
    if not _positive(quantity):
        raise WarehouseError('Количество не сохранилось. Укажите положительное целое количество для этикетки')
    if entry['quantity'] is not None and quantity != entry['quantity']:
        raise WarehouseError('Количество не совпадает с сохранёнными данными скана. Выберите нужный скан из истории', 409)
    try:
        # Print the saved bytes, including the original AI 30. No status changes,
        # API calls, new codes or inferred quantity from a document's plan.
        return render_label(entry['_full_code'], pn, quantity)
    except ValueError as exc:
        raise WarehouseError(str(exc)) from exc
