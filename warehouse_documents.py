"""Document list read model: snapshot reads, bulk side tables, shared domain rules.

All selection/visibility/stage conditions are applied before slicing. SQLite
connections and their transactions belong to a complete synchronous operation.
"""
from __future__ import annotations

import json
import re
import time
from collections import defaultdict
from typing import Any, TYPE_CHECKING

from marking_policy import normalize_inn, policy_for_document
from warehouse_status import attach_stage, visible_to_worker
from warehouse_state import locked_splits

if TYPE_CHECKING:
    from warehouse_store import WarehouseStore

MAX_PAGE_SIZE = 200


class DocumentQueries:
    def __init__(self, store: WarehouseStore) -> None:
        self.store = store

    def page(self, *, page: int = 1, page_size: int = 50, sort: str = 'priority', **filters: Any) -> dict[str, Any]:
        if page < 1 or not 1 <= page_size <= MAX_PAGE_SIZE:
            from warehouse_store import WarehouseError
            raise WarehouseError('Недопустимый размер или номер страницы')
        rows = self.list(**filters)
        # Sorting is global, before pagination. Stable ties retain attention priority.
        if sort == 'number':
            rows.sort(key=lambda d: natural_number(d['number']))
        elif sort == 'date':
            rows.sort(key=lambda d: d['date'], reverse=True)
        elif sort == 'unscanned':
            rows.sort(key=lambda d: bool(d['scan_count']))
        elif sort != 'priority':
            from warehouse_store import WarehouseError
            raise WarehouseError('Неизвестный порядок списка')
        total = len(rows)
        offset = (page - 1) * page_size
        return dict(documents=rows[offset:offset + page_size], total=total,
                    page=page, page_size=page_size, pages=(total + page_size - 1) // page_size)

    def list(self, admin=False, kind=None, org_inn=None, scan_state='all', status=None,
             query='', date_from=None, date_to=None, issue_state='all', trash=False, archived=False, warehouse_state=None, shipped=False, receipt_state=None) -> list[dict[str, Any]]:
        from warehouse_store import _check_current
        with self.store.connection() as c:
            c.create_function('casefold', 1, lambda value: (value or '').casefold(), deterministic=True)
            if admin and trash:
                section = 'deleted_at IS NOT NULL'
            elif admin and shipped:
                section = 'deleted_at IS NULL AND shipped_at IS NOT NULL'
            elif admin and archived:
                section = 'deleted_at IS NULL AND archived_at IS NOT NULL'
            else:
                section = 'deleted_at IS NULL AND archived_at IS NULL AND shipped_at IS NULL'
            clauses, args = [section], []
            if not admin:
                clauses.append("(status = 'active' OR (kind='shipment' AND status='completed'))")
            for field, value in [('kind',kind),('org_inn',org_inn),('status',status)]:
                if value:
                    clauses.append(field+'=?'); args.append(value)
            if scan_state != 'all':
                clauses.append('scan_count=0' if scan_state=='unscanned' else 'scan_count>0')
            if query.strip():
                if admin:
                    clauses.append("instr(casefold(number || ' ' || recipient_name || ' ' || recipient_inn || ' ' || org_name || ' ' || org_inn),?)>0")
                else:
                    clauses.append('instr(casefold(number),?)>0')
                args.append(query.strip().casefold())
            if date_from:
                clauses.append('date>=?'); args.append(str(date_from))
            if date_to:
                clauses.append('date<=?'); args.append(str(date_to))
            if admin:
                if issue_state != 'all':
                    clauses.append({'open':'open_issues>0','closed':'issue_count>0 AND open_issues=0','none':'issue_count=0'}[issue_state])
            sql = '''SELECT * FROM (SELECT d.*,
                (SELECT count(*) FROM warehouse_scans s WHERE s.document_id=d.id) AS scan_count,
                CASE WHEN d.kind='receipt' THEN EXISTS(SELECT 1 FROM warehouse_events e WHERE e.document_id=d.id AND e.action='scan_added') ELSE 0 END AS receipt_has_scanned,
                (SELECT count(*) FROM warehouse_issues i WHERE i.document_id=d.id) AS issue_count,
                (SELECT count(*) FROM warehouse_issues i WHERE i.document_id=d.id AND i.resolved_at IS NULL) AS open_issues
                ,(SELECT count(*) FROM warehouse_returns r WHERE r.document_id=d.id AND r.acknowledged_at IS NULL) AS pending_returns
                ,(SELECT count(*) FROM warehouse_unmarked_lines u WHERE u.document_id=d.id) AS unmarked_count
                FROM warehouse_documents d) WHERE '''
            columns = ','.join('d.' + row[1] for row in c.execute('PRAGMA table_info(warehouse_documents)') if row[1] != 'result')
            compact = """CASE WHEN d.result IS NULL THEN NULL ELSE json_object(
                'ok',json_extract(d.result,'$.ok'),
                'owner_mismatch_warnings',json_extract(d.result,'$.owner_mismatch_warnings'),
                'policy',json_object('owner_mismatch_until',json_extract(d.result,'$.policy.owner_mismatch_until')),
                'gtd',json_object('ok',json_extract(d.result,'$.gtd.ok'),
                    'split_required',json_extract(d.result,'$.gtd.split_required')),
                'rows',json((SELECT json_group_array(json_object('remaining',json_extract(value,'$.remaining')))
                    FROM json_each(d.result,'$.rows'))),
                'codes',json((SELECT json_group_array(json_object('cis',json_extract(value,'$.cis'),
                    'status',json_extract(value,'$.status'),'quantity',json_extract(value,'$.quantity'),
                    'errors',json_extract(value,'$.errors'))) FROM json_each(d.result,'$.codes')))) END AS result"""
            sql = sql.replace('d.*', columns + ',' + compact)
            values=self.store._settings(c)['values']
            features={'reports':values['report_issues'],'returns':values['report_issues'] and values['return_to_warehouse']}
            rows = c.execute(sql + ' AND '.join(clauses) + ' ORDER BY CASE WHEN ? THEN pending_returns>0 ELSE 0 END DESC,CASE WHEN ? THEN open_issues>0 ELSE 0 END DESC,created_at DESC,id', args+[int(admin or features['returns']),int(admin or features['reports'])]).fetchall()
            # Bulk read side tables once, using the same SQL candidate set. Never
            # query from the projection loop and never LIMIT before stage/visibility.
            splits = defaultdict(list)
            for row in c.execute("SELECT s.document_id,s.state,s.expected_codes FROM warehouse_splits s JOIN (" + sql + ' AND '.join(clauses) + ") d ON d.id=s.document_id", args):
                splits[row['document_id']].append(dict(row))
            rejections = {row[0] for row in c.execute('SELECT DISTINCT document_id FROM warehouse_scan_rejections WHERE acknowledged_at IS NULL')}
            policies = {row['inn']: dict(row) for row in c.execute('SELECT * FROM warehouse_marking_policies')}
            result = []
            for r in rows:
                d = dict(r)
                d['workflow_features']=features
                d['awaiting_invoice_inn'] = self.store._awaiting_invoice_inn(d)
                d['marking_policy'] = policy_for_document(d, policies.get(normalize_inn(d.get('recipient_inn'))))
                d.pop('recipient_choice_key', None)
                d['result'] = json.loads(d['result']) if d['result'] else None
                d['check_current'] = _check_current(d)
                d['checking'] = bool(d['check_id'] and (d['check_until'] or 0) > time.time())
                d['splits'] = splits[d['id']]
                d['split_locked'] = bool(locked_splits(d['splits'], d['result']))
                d['scan_rejection'] = d['id'] in rejections
                attach_stage(d)
                d.pop('splits',None);d.pop('scan_rejection',None)
                d.pop('check_id', None); d.pop('check_until', None)
                if warehouse_state and d['warehouse_state'] != warehouse_state:
                    continue
                if receipt_state and d['receipt_state'] != receipt_state:
                    continue
                if not admin and not visible_to_worker(d):
                    continue
                d.pop('result', None)
                result.append(d)
            return result



def natural_number(value: str) -> list[tuple[int, Any]]:
    return [(1, int(part)) if part.isdigit() else (0, part.casefold())
            for part in re.split(r'(\d+)', value)]
