"""Warehouse-facing shipment stages and Moscow-day visibility."""
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

MOSCOW = ZoneInfo('Europe/Moscow')
LABELS = {
    'collecting':'В сборке',
    'checking':'Проверка КМ',
    'waiting_invoice':'Ожидает бух. накладной',
    'split_required':'Требуется разбивка кодов',
    'waiting_codes':'Ожидайте КМ',
    'rescan_codes':'Напечатайте и отсканируйте новые КМ',
    'packing_ready':'Можно паковать, коды сверены',
    'needs_check':'Требуется проверка КМ',
}


def utc_now():
    return datetime.now(timezone.utc)


def timestamp(value):
    try:
        parsed = datetime.fromisoformat(value)
        return parsed.replace(tzinfo=timezone.utc) if parsed.tzinfo is None else parsed
    except (ValueError,TypeError):
        return None


def stage(document):
    if document['kind'] != 'shipment' or document['status'] == 'draft':
        return None
    if document.get('checking'):
        return 'checking'
    if document.get('scan_rejection') or document.get('open_issues') or document.get('pending_returns'):
        return 'needs_check'
    splits = document.get('splits', [])
    pending = [item for item in splits if item['state'] != 'done']
    if any(item['state'] in ('failed','unknown') for item in pending):
        return 'needs_check'
    if any(item['state'] == 'ready_to_rescan' for item in pending):
        return 'rescan_codes'
    if pending:
        return 'waiting_codes'
    if not document.get('check_current'):
        return 'needs_check' if document['status']=='completed' else 'collecting'
    result = document.get('result') or {}
    if any(item.get('errors') for item in result.get('codes', [])):
        return 'needs_check'
    rows = result.get('rows', [])
    if not rows and document['status']=='completed':
        return None
    if any(row.get('remaining',0) < 0 for row in rows):
        return 'needs_check'
    full = bool(rows) and all(row.get('remaining') == 0 for row in rows)
    if not full:
        return 'collecting'
    if document.get('gtd_required'):
        if document.get('gtd_state') != 'ready':
            return 'waiting_invoice'
        gtd = result.get('gtd') or {}
        if gtd.get('split_required'):
            return 'split_required'
        if not gtd.get('ok'):
            return 'needs_check'
    if result.get('ok') and not document.get('split_locked'):
        return 'packing_ready'
    return 'needs_check'


def attach_stage(document):
    value = stage(document)
    document['warehouse_state'] = value
    document['warehouse_status'] = LABELS.get(value)
    document['packing_ready_at'] = ((document.get('completed_at') or document.get('result_at'))
                                     if value == 'packing_ready' else None)
    document['warehouse_visible'] = visible_to_worker(document)
    return document


def visible_to_worker(document, at=None):
    if document.get('shipped_at') or document.get('deleted_at') or document.get('archived_at') or document['status'] == 'draft':
        return False
    if document['kind'] == 'receipt':
        return document['status'] == 'active'
    if document.get('warehouse_state') == 'packing_ready':
        ready = timestamp(document.get('packing_ready_at'))
        return ready is None or ready.astimezone(MOSCOW).date() == (at or utc_now()).astimezone(MOSCOW).date()
    return document['status'] == 'active' or bool(document.get('open_issues') or document.get('pending_returns'))
