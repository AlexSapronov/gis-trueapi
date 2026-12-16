"""Document list read model: snapshot reads, bulk side tables, shared domain rules.

All selection/visibility/stage conditions are applied before slicing. SQLite
connections and their transactions belong to a complete synchronous operation.
"""
from __future__ import annotations

import builtins
import json
import re
import sqlite3
from datetime import date
import time
from collections import defaultdict
from typing import Any, TYPE_CHECKING, TypeVar
from collections.abc import Callable

from marking_policy import normalize_inn, policy_for_document
from warehouse_status import attach_stage, visible_to_worker
from warehouse_state import locked_splits

if TYPE_CHECKING:
    from warehouse_store import WarehouseStore

MAX_PAGE_SIZE = 200
T = TypeVar('T')


class DocumentQueries:
    def __init__(self, store: WarehouseStore) -> None:
        self.store = store

    def coordinator_candidates(self) -> builtins.list[sqlite3.Row]:
        store = self.store
        with store.connection() as connection:
            features=store._settings(connection)['values']
            reports=features['report_issues'];returns=reports and features['return_to_warehouse']
            rows=connection.execute("""SELECT id,updated_at FROM warehouse_documents d
                WHERE kind='shipment' AND status='active' AND deleted_at IS NULL AND archived_at IS NULL AND shipped_at IS NULL
                  AND (EXISTS(SELECT 1 FROM warehouse_scans s WHERE s.document_id=d.id)
                       OR EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id))
                  AND NOT EXISTS(SELECT 1 FROM warehouse_scan_rejections r WHERE r.document_id=d.id AND r.acknowledged_at IS NULL)
                  AND (?=0 OR NOT EXISTS(SELECT 1 FROM warehouse_issues i WHERE i.document_id=d.id AND i.resolved_at IS NULL))
                  AND (?=0 OR NOT EXISTS(SELECT 1 FROM warehouse_returns r WHERE r.document_id=d.id AND r.acknowledged_at IS NULL))
                  AND NOT EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id AND s.state IN ('failed','unknown'))
                  AND (result IS NULL OR result_version IS NULL OR result_version!=version
                       OR json_extract(result,'$.ok')=1
                       OR EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id))
                ORDER BY updated_at,id""",(int(reports),int(returns))).fetchall()
        return rows

    def get(self, document_id: str, include_deleted: bool = False) -> dict[str, Any]:
        with self.store.connection() as connection:
            return self.snapshot(connection, document_id, include_deleted)

    def snapshot(self, c: sqlite3.Connection, document_id: str, include_deleted: bool = False) -> dict[str, Any]:
        from warehouse_store import _check_current
        d = self.store._doc(c, document_id, include_deleted)
        invoice = c.execute('SELECT invoice_id FROM warehouse_shipment_sources WHERE document_id=?', (document_id,)).fetchone()
        d['invoice_id'] = invoice['invoice_id'] if invoice else None
        d['awaiting_invoice_inn'] = self.store._awaiting_invoice_inn(d)
        d['marking_policy'] = self.store._marking_policy(c, d)
        d.pop('recipient_choice_key', None)
        self.store._issue_counts(c, d)
        source = c.execute('SELECT metadata,revision FROM warehouse_receipt_sources WHERE document_id=?', (document_id,)).fetchone()
        d['receipt_source'] = {**json.loads(source['metadata']), 'revision': source['revision']} if source else None
        d['lines'] = [dict(r) for r in c.execute(
            'SELECT gtin,pn,pn_source,quantity FROM warehouse_lines WHERE document_id=? ORDER BY gtin', (document_id,))]
        if d['receipt_mode'] == 'pn':
            d['lines'] = [dict(row) for row in c.execute("SELECT id AS pn_line_id,'' AS gtin,pn,quantity,'excel' AS pn_source FROM warehouse_receipt_pn_lines WHERE document_id=? ORDER BY rowid",(document_id,))]
        d['pn_bindings'] = [dict(row) for row in c.execute('SELECT gtin,line_id FROM warehouse_receipt_pn_bindings WHERE document_id=?',(document_id,))]
        d['approved_pn_bindings']=[dict(row) for row in c.execute('SELECT gtin,document_gtin,pn FROM warehouse_shipment_pn_bindings WHERE document_id=?',(document_id,))]
        d['gtd_required'] = bool(d.get('gtd_required'))
        d['gtd_rows'] = [dict(r) for r in c.execute(
            'SELECT good_id,gtin,quantity,declaration,source_sheet,source_row FROM warehouse_gtd_rows WHERE document_id=? ORDER BY position',
            (document_id,))]
        d['shipment_items'] = [dict(r) for r in c.execute(
            'SELECT good_id,gtin,pn,quantity FROM warehouse_shipment_items WHERE document_id=? ORDER BY good_id,gtin',
            (document_id,))]
        d['splits'] = []
        for split in c.execute(
                'SELECT id,backend,workflow,request_id,source_scan_id,source_scanned_at,source_cis,source_raw_code,parts,external_batch_id,expected_codes,state,error,created_at,updated_at '
                'FROM warehouse_splits WHERE document_id=? ORDER BY created_at,id', (document_id,)):
            item = dict(split)
            item['parts'] = json.loads(item['parts'])
            item['expected_codes'] = json.loads(item['expected_codes'])
            d['splits'].append(item)
        d['lines'] += [dict(r) for r in c.execute(
            "SELECT id AS line_id,'' AS gtin,pn,'excel' AS pn_source,quantity FROM warehouse_unmarked_lines WHERE document_id=? ORDER BY rowid",
            (document_id,))]
        d['unmarked_count']=sum(bool(line.get('line_id')) for line in d['lines'])
        d['scans'] = [dict(r) for r in c.execute(
            '''SELECT s.*,p.document_gtin,p.pn AS confirmed_pn,p.confirmed_at AS pn_confirmed_at,v.result AS verification_result
               FROM warehouse_scans s LEFT JOIN warehouse_scan_pn_confirmations p ON p.scan_id=s.id
               LEFT JOIN warehouse_scan_verifications v ON v.scan_id=s.id
               WHERE s.document_id=? ORDER BY s.scanned_at,s.id''', (document_id,))]
        d['receipt_has_scanned'] = d['kind']=='receipt' and bool(d['scans'] or c.execute(
            "SELECT 1 FROM warehouse_events WHERE document_id=? AND action='scan_added' LIMIT 1",(document_id,)).fetchone())
        for scan in d['scans']:
            verification=scan.pop('verification_result',None)
            scan['validation']=json.loads(verification) if verification else None
        d['source_confirmations'] = [dict(r) for r in c.execute(
            'SELECT scan_id,document_gtin,confirmed_pn FROM (SELECT scan_id,document_gtin,pn AS confirmed_pn FROM warehouse_scan_pn_confirmations WHERE document_id=?)', (document_id,))]
        d['expected'] = [dict(r) for r in c.execute(
            'SELECT * FROM warehouse_expected WHERE document_id=? ORDER BY cis', (document_id,))]
        d['result'] = json.loads(d['result']) if d['result'] else None
        if d['gtd_required'] and d['gtd_state'] == 'pending':
            d['gtd_message'] = d['gtd_message'] or 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.'
            if d['result'] and (d['result'].get('gtd') or {}).get('state') == 'pending':
                d['result']['gtd']['message'] = d['gtd_message']
        d['runtime_settings'] = self.store._settings(c)
        d['workflow_features']={'reports':d['runtime_settings']['values']['report_issues'],
            'returns':d['runtime_settings']['values']['report_issues'] and d['runtime_settings']['values']['return_to_warehouse']}
        d['checking'] = bool(d['check_id'] and (d['check_until'] or 0) > time.time())
        d['check_current'] = _check_current(d)
        d['check_on_scan'] = bool(d.get('check_on_scan'))
        rejection=c.execute('SELECT id,cis,message,created_at FROM warehouse_scan_rejections WHERE document_id=? AND acknowledged_at IS NULL', (document_id,)).fetchone()
        d['scan_rejection'] = dict(rejection) if rejection else None
        d['split_selection'] = ((d['result'].get('gtd') or {}).get('selection')
                                if d['check_current'] and d['result'] else None)

        locked_splits = self.store._locked_splits(c, document_id)
        split_blocked = bool(locked_splits)
        d['split_locked'] = split_blocked
        d['split_rescan_allowed'] = (any(item['state'] == 'ready_to_rescan' for item in locked_splits)
                                     and not any(item['state'] == 'failed' for item in locked_splits))
        gtd_ok = (not d['gtd_required'] or
                  (d['result'] and (d['result'].get('gtd') or {}).get('ok') and
                   (d['gtd_state'] == 'ready' or (d['result'].get('gtd') or {}).get('legacy_transition'))))
        d['can_complete'] = (not d['scan_rejection'] and d['status'] == 'active' and not d['deleted_at'] and not d['archived_at'] and not d['shipped_at'] and not d['checking'] and
                             d['check_current'] and d['result']['ok'] and gtd_ok and not split_blocked)
        d.pop('check_id', None)
        d.pop('check_until', None)
        from paper_withdrawal import latest, public_job
        d['paper_withdrawal'] = public_job(latest(c,document_id))
        return attach_stage(d)

    def page(self, *, page: int = 1, page_size: int = 50, sort: str = 'priority',
             summary: bool = False, **filters: Any) -> dict[str, Any]:
        if page < 1 or not 1 <= page_size <= MAX_PAGE_SIZE:
            from warehouse_store import WarehouseError
            raise WarehouseError('Недопустимый размер или номер страницы')

        def finalize(connection: sqlite3.Connection, rows: builtins.list[dict[str, Any]]) -> dict[str, Any]:
            # Sorting and pagination share the same read snapshot as ALL filters.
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
            documents = rows[offset:offset + page_size]
            if not summary:
                self._restore_results(connection, documents)
            return dict(documents=documents, total=total, page=page, page_size=page_size,
                        pages=(total + page_size - 1) // page_size)
        return self._read(finalize, **filters)

    def list(self, **filters: Any) -> builtins.list[dict[str, Any]]:
        def finalize(connection: sqlite3.Connection, rows: builtins.list[dict[str, Any]]) -> builtins.list[dict[str, Any]]:
            self._restore_results(connection, rows)
            return rows
        return self._read(finalize, **filters)

    @staticmethod
    def _restore_results(connection: sqlite3.Connection, documents: builtins.list[dict[str, Any]]) -> None:
        # Preserve the existing API result payload for callers that did not opt
        # into summaries. The browser requests summaries and opens the full card.
        for start in range(0, len(documents), MAX_PAGE_SIZE):
            batch = {doc['id']: doc for doc in documents[start:start + MAX_PAGE_SIZE]}
            if batch:
                placeholders = ','.join('?' for _ in batch)
                for row in connection.execute('SELECT id,result FROM warehouse_documents WHERE id IN (' + placeholders + ')', tuple(batch)):
                    batch[row['id']]['result'] = json.loads(row['result']) if row['result'] else None

    def _read(self, finalize: Callable[[sqlite3.Connection, builtins.list[dict[str, Any]]], T], admin: bool = False, kind: str | None = None, org_inn: str | None = None,
             scan_state: str = 'all', status: str | None = None, query: str = '',
             date_from: str | date | None = None, date_to: str | date | None = None,
             issue_state: str = 'all', trash: bool = False, archived: bool = False,
             warehouse_state: str | None = None, shipped: bool = False, receipt_state: str | None = None) -> T:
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
                'legacy_transition',json_extract(d.result,'$.legacy_transition'),
                'owner_mismatch_warnings',json_extract(d.result,'$.owner_mismatch_warnings'),
                'policy',json_object('owner_mismatch_until',json_extract(d.result,'$.policy.owner_mismatch_until')),
                'gtd',json_object('ok',json_extract(d.result,'$.gtd.ok'),
                    'legacy_transition',json_extract(d.result,'$.gtd.legacy_transition'),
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
            splits: dict[str, builtins.list[dict[str, Any]]] = defaultdict(list)
            for row in c.execute("SELECT s.document_id,s.state,s.expected_codes FROM warehouse_splits s JOIN (" + sql + ' AND '.join(clauses) + ") d ON d.id=s.document_id", args):
                splits[row['document_id']].append(dict(row))
            rejections = {row[0] for row in c.execute('SELECT DISTINCT document_id FROM warehouse_scan_rejections WHERE acknowledged_at IS NULL')}
            policies = {row['inn']: dict(row) for row in c.execute('SELECT * FROM warehouse_marking_policies')}
            result: builtins.list[dict[str, Any]] = []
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
            return finalize(c, result)



def natural_number(value: str) -> builtins.list[tuple[int, Any]]:
    return [(1, int(part)) if part.isdigit() else (0, part.casefold())
            for part in re.split(r'(\d+)', value)]
