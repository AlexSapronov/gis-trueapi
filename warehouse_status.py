"""Warehouse-facing shipment stages and explicit warehouse dismissal."""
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
    'packing_ready':'Можно паковать',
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


def workflow_features(document):
    if 'workflow_features' in document:return document['workflow_features']
    settings=(document.get('runtime_settings') or {}).get('values',{})
    reports=settings.get('report_issues',True)
    return {'reports':reports,'returns':reports and settings.get('return_to_warehouse',True)}


def attention_blocked(document):
    features=workflow_features(document)
    return bool((features['reports'] and document.get('open_issues'))
                or (features['returns'] and document.get('pending_returns')))


def stage(document):
    if document['kind'] != 'shipment' or document['status'] == 'draft':
        return None
    if document.get('checking'):
        return 'checking'
    if document.get('scan_rejection') or attention_blocked(document):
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
    if not rows:
        return 'packing_ready' if document.get('unmarked_count') and result.get('ok') else None
    if any(row.get('remaining',0) < 0 for row in rows):
        return 'needs_check'
    full = bool(rows) and all(row.get('remaining') == 0 for row in rows)
    if not full:
        return 'collecting'
    if document.get('gtd_required'):
        gtd = result.get('gtd') or {}
        if document.get('gtd_state') != 'ready':
            return 'waiting_invoice'
        if gtd.get('split_required'):
            return 'split_required'
        if not gtd.get('ok'):
            return 'needs_check'
    if result.get('ok') and not document.get('split_locked'):
        return 'packing_ready'
    return 'needs_check'


RECEIPT_LABELS = {
    'receipt_pending':'К приёмке',
    'receipt_in_progress':'В работе',
    'receipt_needs_scanning':'Требуется сканирование',
    'receipt_completed':'Принят',
}


def receipt_stage(document):
    if document['kind'] != 'receipt':
        return None
    if document['status'] == 'completed':
        return 'receipt_completed'
    if document.get('receipt_requires_scanning'):
        return 'receipt_needs_scanning'
    if document.get('receipt_has_scanned') or document.get('scan_count') or document.get('scans'):
        return 'receipt_in_progress'
    return 'receipt_pending'


def attach_stage(document):
    # A previously saved successful transition must not advertise packing
    # after deployment of the stricter accounting requirement.
    result = document.get('result') or {}
    gtd = result.get('gtd') or {}
    if document.get('gtd_required') and document.get('gtd_state') != 'ready':
        if result.get('legacy_transition') or gtd.get('legacy_transition'):
            result.update(ok=False, legacy_transition=False)
            gtd.update(ok=False, legacy_transition=False, state=document.get('gtd_state') or 'pending',
                       message=document.get('gtd_message') or 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.')
            result['gtd'] = gtd
            for code in result.get('codes', []):
                code.pop('legacy_transition', None)
    document['legacy_transition'] = bool(document.get('check_current') and
                                         (not document.get('gtd_required') or document.get('gtd_state') == 'ready') and
                                         result.get('legacy_transition'))
    value = stage(document)
    document['warehouse_state'] = value
    document['warehouse_status'] = LABELS.get(value)
    receipt = receipt_stage(document)
    document['receipt_state'] = receipt
    document['receipt_status'] = RECEIPT_LABELS.get(receipt)
    document['receipt_requires_scanning'] = bool(document.get('receipt_requires_scanning'))
    document['packing_ready_at'] = ((document.get('completed_at') or document.get('result_at'))
                                     if value == 'packing_ready' else None)
    document['warehouse_visible'] = visible_to_worker(document)
    from warehouse_readiness import readiness
    return readiness(document)


def visible_to_worker(document, at=None):
    if document.get('worker_hidden_at') or document.get('shipped_at') or document.get('deleted_at') or document.get('archived_at') or document['status'] == 'draft':
        return False
    if document['kind'] == 'receipt':
        return document['status'] == 'active'
    if document.get('warehouse_state') == 'packing_ready':
        return True
    return document['status'] == 'active' or attention_blocked(document)
