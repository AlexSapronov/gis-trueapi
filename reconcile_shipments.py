"""One-off repair of explicitly named open shipments. Default mode is read-only."""

import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
import tempfile
import uuid

from paper_withdrawal import latest
from shipment_binding import ImportPlan, numbers
from shipment_bulk import parse_bulk
from shipment_report import latest_accounting_items, matching_accounting_links
from warehouse_gtd import parse_gtd_file
from warehouse_store import WarehouseStore, WarehouseError, now


def require(condition, message):
    if not condition:
        raise WarehouseError(message, 409)


def inspect_changes(db, groups, rows, fixes):
    history = latest_accounting_items(db)
    plan = ImportPlan(db, groups, rows, history)
    changes = {}
    for invoice, task, old, new in fixes:
        selected = [g for g in groups if g['invoice_id'] == invoice and g['number'] == task]
        require(
            len(selected) == 1 and not selected[0]['errors'], f'{task}: проверьте складскую выгрузку'
        )
        g = selected[0]
        ref = plan.document(g)
        require(ref and ref['id'] not in changes, f'{task}: задание отсутствует или повторяется')
        doc = WarehouseStore._doc(db, ref['id'])
        key = doc['id']
        require(
            doc['number'] == task
            and doc['recipient_inn'] == g['recipient_inn']
            and doc['kind'] == 'shipment'
            and doc['shipment_mode'] == 'sale'
            and doc['status'] == 'completed'
            and not any(doc[k] for k in ('shipped_at', 'archived_at', 'deleted_at', 'check_id')),
            f'{task}: изменилось состояние задания',
        )
        require(
            not latest(db, key)
            and not db.execute(
                """SELECT 1 FROM warehouse_events
            WHERE document_id=? AND action IN ('shipped','upd_uploaded','upd_prepared')""",
                (key,),
            ).fetchone()
            and not db.execute('SELECT 1 FROM warehouse_splits WHERE document_id=?', (key,)).fetchone(),
            f'{task}: обнаружена история отгрузки, разделения или УПД, нужна ручная сверка',
        )
        require(
            not db.execute(
                """SELECT 1 FROM upd_batch_files f,json_each(f.meta,'$.selection') j
            WHERE json_extract(j.value,'$.document_id')=? AND f.status IN ('ready','processing')""",
                (key,),
            ).fetchone(),
            f'{task}: уже есть подготовленный пакет УПД',
        )
        actual = Counter(
            tuple(r)
            for r in db.execute(
                """SELECT good_id,gtin,pn,quantity
            FROM warehouse_shipment_items WHERE document_id=?""",
                (key,),
            )
        )
        expected = Counter((r['good_id'], r['gtin'], r['pn'], r['quantity']) for r in g['lines'])
        require(actual == expected, f'{task}: состав БД отличается от Excel')
        doc['invoice_id'] = invoice
        doc['gtd_rows'] = list(
            db.execute('SELECT * FROM warehouse_gtd_rows WHERE document_id=?', (key,))
        )
        item = history.get(key, {})
        require(
            matching_accounting_links(doc, item) and numbers(item) == {old} and old != new,
            f'{task}: исходная связь не подтверждена, повторная запись запрещена',
        )
        require(
            (doc['org_inn'], doc['recipient_inn'], old) in plan.closed,
            f'{task}: старая связь не подтверждена как использованная',
        )
        require(invoice in plan.exact, f'{task}: нет однозначного полного совпадения')
        result, taken = plan.plan(g)
        require(
            result['state'] == 'ready'
            and taken
            and all(
                rows[i]['number'] == new
                and rows[i]['quantity'] == q
                and not rows[i].get('withdrawal_error')
                and rows[i].get('is_return') in ('0', '0.0', 'False')
                for i, q in taken
            ),
            f'{task}: новый документ не подтверждён',
        )
        require(
            not any(
                (x.get('org_inn'), x.get('recipient_inn')) == (doc['org_inn'], doc['recipient_inn'])
                and new in numbers(x)
                for x in history.values()
            ),
            f'{task}: новый номер уже занят',
        )
        links = [dict(rows[i]) for i, _ in taken]
        print(
            task,
            invoice,
            old,
            '→',
            new,
            [(x['good_id'], x['quantity'], x['declaration']) for x in links],
        )
        changes[key] = (item, result, links)
    return changes


def reconcile(path, groups, rows, fixes, apply=False):
    uri = path.resolve(strict=True).as_uri()
    db = sqlite3.connect(uri + ('?mode=rw' if apply else '?mode=ro'), uri=True, timeout=15)
    db.row_factory = sqlite3.Row
    try:
        db.execute('PRAGMA foreign_keys=ON')
        db.execute('BEGIN IMMEDIATE' if apply else 'BEGIN')
        changes = inspect_changes(db, groups, rows, fixes)
        if not apply:
            print('Проверено без изменений:', len(changes))
            return
        # The writer lock prevents other commits between the backup and repair.
        with tempfile.NamedTemporaryFile(
            dir=path.parent, prefix='before_rebind_', suffix='.sqlite3', delete=False
        ) as f:
            backup = f.name
        src = sqlite3.connect(uri + '?mode=ro', uri=True)
        dst = sqlite3.connect(backup)
        try:
            src.backup(dst)
            require(dst.execute('PRAGMA quick_check').fetchone()[0] == 'ok', 'Ошибка резервной копии')
        finally:
            dst.close()
            src.close()
        print('Резервная копия:', backup)
        report = []
        for key, (item, result, links) in changes.items():
            WarehouseStore._replace_shipment_gtd(
                db, key, gtd_rows=result['rows'], gtd_state='ready', gtd_message=result['message']
            )
            db.execute(
                """UPDATE warehouse_documents SET status='active',completed_at=NULL,
                          result=NULL,result_at=NULL,result_version=NULL WHERE id=?""",
                (key,),
            )
            WarehouseStore._bump(db, key)
            WarehouseStore._event(
                db,
                key,
                'accounting_rebound',
                dict(before=item['accounting_links'], after=links),
                actor='admin',
            )
            report.append(
                dict(
                    item,
                    accounting_links=links,
                    accounting_file_uploaded=True,
                    accounting_metadata_only=False,
                    status='updated',
                    accounting_source='reconciliation',
                )
            )
        db.execute(
            'INSERT INTO warehouse_bulk_reports VALUES (?,?,?)',
            (uuid.uuid4().hex, now(), json.dumps(dict(results=report), ensure_ascii=False)),
        )
        db.commit()
        print('Обновлено:', len(changes), 'Сканы сохранены. Повторите проверку КМ и завершение заданий.')
    finally:
        db.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('database', type=Path)
    parser.add_argument('warehouse', type=Path)
    parser.add_argument('accounting', type=Path)
    parser.add_argument(
        '--fix', action='append', nargs=4, required=True, metavar=('InvoiceId', 'Task', 'Old', 'New')
    )
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args()
    try:
        reconcile(
            args.database,
            parse_bulk(args.warehouse.read_bytes()),
            parse_gtd_file(args.accounting.read_bytes()),
            args.fix,
            args.apply,
        )
    except (OSError, WarehouseError, sqlite3.Error) as exc:
        raise SystemExit(str(exc))
