"""Atomic scan commands. Each command owns one complete write transaction.

The facade supplies existing availability, isolation and split policies. No
connection or transaction crosses the synchronous command boundary.
"""
from __future__ import annotations
import json
import uuid
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from warehouse_store import WarehouseStore


class ScanCommands:
    def __init__(self, store: WarehouseStore) -> None:
        self.store = store

    def add_scan(self, document_id: str, scan: dict[str, Any], document_gtin: str | None = None,
                 pn_confirmed: bool = False, checked_version: int | None = None,
                 verification: dict[str, Any] | None = None) -> dict[str, Any]:
        from warehouse_store import WarehouseError, now, _check_current
        from warehouse_mobile import begin, finish
        with self.store.connection(True) as c:
            begin(c, document_id)
            doc = self.store._doc(c, document_id)
            self.store._active(doc)
            self.store._require_isolation_ack(c,document_id)
            self.store._assert_split_unlocked(c, document_id, scan)
            existing = c.execute('SELECT * FROM warehouse_scans WHERE document_id=? AND cis=?',
                                 (document_id, scan['cis'])).fetchone()
            if existing:
                return finish(c, document_id, {'duplicate': True, 'scan': dict(existing)})
            from warehouse_reservations import require_available
            require_available(c,doc,scan['cis'])
            if doc.get('check_on_scan') and checked_version is None:
                raise WarehouseError('Скан должен пройти немедленную проверку',409,code='scan_requires_check')
            if checked_version is not None and doc['version'] != checked_version:
                raise WarehouseError('Документ изменился во время проверки скана',409,code='scan_version_changed')
            if doc['receipt_mode']=='pn':
                raise WarehouseError('Для приёмки по PN требуется проверка скана через API',409)
            prior_result = json.loads(doc['result']) if doc['result'] else {}
            if _check_current({**doc,'result':prior_result}) and (prior_result.get('gtd') or {}).get('selection'):
                raise WarehouseError('Считайте исходный КМ, выбранный для разделения',409,code='split_source_required')
            # Preserve the already-confirmed PN binding for expected replacement labels.
            inherited = None
            for split in c.execute("SELECT source_scan_id,expected_codes FROM warehouse_splits WHERE document_id=? AND state='ready_to_rescan'",(document_id,)):
                if any(item['cis'] in (scan['cis'],scan.get('full_code','')[:38]) for item in json.loads(split['expected_codes'])):
                    inherited=c.execute('SELECT * FROM warehouse_scan_pn_confirmations WHERE scan_id=?',(split['source_scan_id'],)).fetchone()
                    if inherited:
                        document_gtin=inherited['document_gtin']; pn_confirmed=True
                        break
            if doc['kind']=='shipment' and document_gtin is None:
                remembered=self.store._remembered_shipment_pn(c,document_id,scan['gtin'])
                if remembered:
                    document_gtin=remembered['document_gtin'];pn_confirmed=True
            confirmation = None
            if document_gtin is not None:
                line = c.execute('SELECT * FROM warehouse_lines WHERE document_id=? AND gtin=?',
                                 (document_id, document_gtin)).fetchone()
                if doc['kind'] != 'shipment' or not pn_confirmed or not line or not line['pn'].strip():
                    raise WarehouseError('Выберите PN из состава отгрузки и подтвердите соответствие')
                if c.execute('SELECT 1 FROM warehouse_lines WHERE document_id=? AND gtin=?',
                             (document_id, scan['gtin'])).fetchone():
                    raise WarehouseError('GTIN уже есть в документе; используйте обычное сканирование')
                if verification is not None and 'confirmed_pn' in verification and verification['confirmed_pn'] != line['pn']:
                    raise WarehouseError('PN изменился во время проверки скана. Повторите подтверждение.',409,code='scan_version_changed')
                confirmation = dict(document_gtin=document_gtin, confirmed_pn=line['pn'], pn_confirmed_at=now())
            if not confirmation and not c.execute('SELECT 1 FROM warehouse_lines WHERE document_id=? AND gtin=?',
                             (document_id, scan['gtin'])).fetchone():
                raise WarehouseError(
                    f"GTIN {scan['gtin']} отсутствует в составе документа. "
                    'КМ не добавлен. Проверьте товар и продолжайте сканирование.',
                    code='gtin_not_in_document')
            row = {**scan, 'id': uuid.uuid4().hex, 'scanned_at': now()}
            c.execute('INSERT INTO warehouse_scans VALUES (?,?,?,?,?,?,?,?)',
                      (row['id'], document_id, row['cis'], row['raw_code'], row['full_code'],
                       row['gtin'], int(row['has_crypto']), row['scanned_at']))
            if verification is not None:
                verification={**verification,'scan_id':row['id']}
                c.execute('INSERT INTO warehouse_scan_verifications VALUES (?,?,?)',
                          (row['id'],json.dumps(verification,ensure_ascii=False),now()))
            self.store._bump(c, document_id)
            if confirmation:
                c.execute('''INSERT INTO warehouse_shipment_pn_bindings VALUES (?,?,?,?)
                    ON CONFLICT(document_id,gtin) DO UPDATE SET document_gtin=excluded.document_gtin,pn=excluded.pn''',
                    (document_id,scan['gtin'],document_gtin,confirmation['confirmed_pn']))
                c.execute('INSERT INTO warehouse_scan_pn_confirmations VALUES (?,?,?,?,?)',
                          (row['id'], document_id, document_gtin, confirmation['confirmed_pn'], confirmation['pn_confirmed_at']))
                row.update(confirmation)
                self.store._event(c, document_id, 'scan_pn_confirmed', row, actor='warehouse')
            self.store._event(c, document_id, 'scan_added', row)
            return finish(c, document_id, {'duplicate': False, 'scan': row, 'validated': verification is not None})

    def delete_scan(self, document_id: str, scan_id: str) -> dict[str, Any]:
        from warehouse_store import WarehouseError, now, _check_current
        with self.store.connection(True) as c:
            self.store._assert_split_unlocked(c, document_id)
            self.store.require_feature(c, 'worker_delete_scans')
            self.store._active(self.store._doc(c, document_id))
            prior = c.execute('SELECT * FROM warehouse_scans WHERE document_id=? AND id=?', (document_id,scan_id)).fetchone()
            changed = c.execute('DELETE FROM warehouse_scans WHERE document_id=? AND id=?',
                                (document_id, scan_id)).rowcount
            if changed:
                if not c.execute('SELECT 1 FROM warehouse_scans WHERE document_id=? AND gtin=?',(document_id,prior['gtin'])).fetchone():
                    c.execute('DELETE FROM warehouse_receipt_pn_bindings WHERE document_id=? AND gtin=?',(document_id,prior['gtin']))
                    c.execute('DELETE FROM warehouse_shipment_pn_bindings WHERE document_id=? AND gtin=?',(document_id,prior['gtin']))
                self.store._bump(c, document_id)
                self.store._event(c, document_id, 'scan_removed', dict(prior))
        return self.store.get(document_id)


    def delete_all_scans(self, document_id: str, version: int, revision: int) -> dict[str, Any]:
        """Admin-only atomic reset; retain individual removal events and historical checks."""
        from warehouse_store import WarehouseError
        with self.store.connection(True) as c:
            doc = self.store._doc(c, document_id)
            self.store._active(doc)
            self.store._assert_split_unlocked(c, document_id)
            if (doc['version'], doc['revision']) != (version, revision):
                raise WarehouseError('Документ изменён. Обновите карточку.', 409)
            rows = list(c.execute('SELECT * FROM warehouse_scans WHERE document_id=?', (document_id,)))
            if rows:
                c.execute('DELETE FROM warehouse_scans WHERE document_id=?', (document_id,))
                for row in rows:
                    # Same binding lifecycle and audit format as ordinary single deletion.
                    c.execute('DELETE FROM warehouse_receipt_pn_bindings WHERE document_id=? AND gtin=?',
                              (document_id, row['gtin']))
                    c.execute('DELETE FROM warehouse_shipment_pn_bindings WHERE document_id=? AND gtin=?',
                              (document_id, row['gtin']))
                    self.store._event(c, document_id, 'scan_removed', dict(row), actor='admin')
                self.store._bump(c, document_id)
        return self.store.get(document_id)
