"""Warehouse source selection and mandatory isolation acknowledgement."""
import json
import uuid
from datetime import datetime, timezone
from uuid import NAMESPACE_URL, uuid5


def now():
    return datetime.now(timezone.utc).isoformat()


def split_selection(doc, result):
    plans = (result.get('gtd') or {}).get('split_required') or []
    if (not plans or not result.get('rows') or any(row['remaining'] != 0 for row in result['rows'])
            or any(code.get('errors') for code in result.get('codes', [])) or doc.get('scan_rejection')):
        return None
    plan = plans[0]
    candidates = [item['scan_id'] for item in result['codes']
                  if (item.get('document_gtin') or item['gtin']) == plan['gtin']
                  and item.get('quantity') == plan['original_quantity'] and not item['errors']]
    line = next(line for line in doc['lines'] if line['gtin'] == plan['gtin'])
    selection = dict(gtin=plan['gtin'], pn=line['pn'], source_quantity=plan['original_quantity'],
                     parts=plan['parts'], remaining_quantity=plan['remaining_quantity'],
                     anchor_scan_id=plan['scan_id'], candidate_scan_ids=candidates, version=doc['version'])
    selection['id'] = str(uuid5(NAMESPACE_URL, doc['id']+json.dumps(selection,sort_keys=True)))
    return selection


class WarehouseWorkflow:
    @staticmethod
    def _require_isolation_ack(c, document_id):
        from warehouse_store import WarehouseError
        if c.execute('SELECT 1 FROM warehouse_scan_rejections WHERE document_id=? AND acknowledged_at IS NULL',
                     (document_id,)).fetchone():
            raise WarehouseError('Подтвердите, что ошибочная позиция изъята для проверки.',409,code='isolation_required')

    def set_receipt_requires_scanning(self, document_id, enabled, *, version, revision, actor='warehouse'):
        from warehouse_store import WarehouseError
        with self.connection(True) as c:
            doc = self._doc(c,document_id)
            if doc['kind'] != 'receipt':
                raise WarehouseError('Признак склада несоответствий доступен только для приёмки',409)
            self._active(doc)
            if (doc['version'],doc['revision']) != (version,revision):
                raise WarehouseError('Задание изменилось. Обновите карточку.',409)
            if bool(doc['receipt_requires_scanning']) != enabled:
                c.execute('UPDATE warehouse_documents SET receipt_requires_scanning=?,revision=revision+1,updated_at=? WHERE id=?',
                          (int(enabled),now(),document_id))
                self._event(c,document_id,'receipt_requires_scanning_changed',{'enabled':enabled},actor=actor)
        return self.get(document_id)

    def set_check_on_scan(self, document_id, enabled, *, version=None,revision=None):
        from warehouse_store import WarehouseError
        with self.connection(True) as c:
            doc=self._doc(c,document_id)
            if version is not None and (doc['version'],doc['revision'])!=(version,revision):
                raise WarehouseError('Задание изменилось. Обновите карточку.',409)
            if self._doc(c,document_id).get('receipt_mode')=='pn' and not enabled:
                raise WarehouseError('Для приёмки по PN проверка каждого КМ обязательна',409)
            self._active(self._doc(c,document_id))
            self._require_isolation_ack(c,document_id)
            self._assert_split_unlocked(c,document_id)
            c.execute('UPDATE warehouse_documents SET check_on_scan=?,revision=revision+1 WHERE id=?',
                      (int(enabled),document_id))
            self._event(c,document_id,'check_on_scan_changed',{'enabled':bool(enabled)},actor='admin')
        return self.get(document_id)

    def reject_scan(self, document_id, raw_code, message, cis=None):
        from warehouse_mobile import begin, finish
        with self.connection(True) as c:
            begin(c, document_id)
            self._active(self._doc(c,document_id))
            prior=c.execute('SELECT * FROM warehouse_scan_rejections WHERE document_id=? AND acknowledged_at IS NULL',
                            (document_id,)).fetchone()
            if not prior:
                rejection_id=uuid.uuid4().hex
                c.execute('INSERT INTO warehouse_scan_rejections VALUES (?,?,?,?,?,?,NULL)',
                          (rejection_id,document_id,raw_code,cis or '',message,now()))
                c.execute('UPDATE warehouse_documents SET revision=revision+1 WHERE id=?',(document_id,))
                self._event(c,document_id,'scan_rejected_requires_isolation',{'id':rejection_id,'cis':cis,'message':message})
            rejection=dict(c.execute('SELECT * FROM warehouse_scan_rejections WHERE document_id=? AND acknowledged_at IS NULL',(document_id,)).fetchone())
            return finish(c, document_id, {'rejected':True,'rejection':rejection})

    def acknowledge_isolation(self, document_id, rejection_id, confirmed):
        from warehouse_store import WarehouseError
        if confirmed is not True:
            raise WarehouseError('Необходимо явно подтвердить изъятие позиции для проверки')
        with self.connection(True) as c:
            self._active(self._doc(c,document_id))
            row=c.execute('SELECT * FROM warehouse_scan_rejections WHERE id=? AND document_id=?',
                          (rejection_id,document_id)).fetchone()
            if not row:
                raise WarehouseError('Отклонённый скан не найден',404)
            if not row['acknowledged_at']:
                c.execute('UPDATE warehouse_scan_rejections SET acknowledged_at=? WHERE id=?',(now(),rejection_id))
                c.execute('UPDATE warehouse_documents SET revision=revision+1 WHERE id=?',(document_id,))
                self._event(c,document_id,'position_isolated_for_inspection',{'id':rejection_id,'cis':row['cis']})
        return self.get(document_id)
