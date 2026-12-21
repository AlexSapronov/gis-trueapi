"""Checked marking readiness and approval of document-local product bindings."""


class WarehouseReadiness:
    def approve_shipment_pn(self, document_id, version, revision, gtin, document_gtin):
        from warehouse_store import WarehouseError
        from datamatrix import gtin_checksum_valid
        with self.connection(True) as c:
            doc=self._doc(c,document_id)
            self._active(doc);self._assert_split_unlocked(c,document_id)
            if doc['kind']!='shipment' or (doc['version'],doc['revision'])!=(version,revision):
                raise WarehouseError('Задание изменилось или не является отгрузкой.',409)
            if not gtin_checksum_valid(gtin):raise WarehouseError('Некорректный GTIN')
            if c.execute('SELECT 1 FROM warehouse_lines WHERE document_id=? AND gtin=?',(document_id,gtin)).fetchone():
                raise WarehouseError('Этот GTIN уже есть в составе')
            line=c.execute('SELECT pn FROM warehouse_lines WHERE document_id=? AND gtin=?',(document_id,document_gtin)).fetchone()
            if not line or not line['pn'].strip():raise WarehouseError('Выберите PN из задания')
            used=c.execute('SELECT 1 FROM warehouse_scans WHERE document_id=? AND gtin=?',(document_id,gtin)).fetchone()
            binding=self._remembered_shipment_pn(c,document_id,gtin)
            if used and binding and binding['document_gtin']!=document_gtin:
                raise WarehouseError('Сначала изымите уже отсканированные упаковки этого GTIN.',409)
            c.execute('''INSERT INTO warehouse_shipment_pn_bindings VALUES (?,?,?,?)
                ON CONFLICT(document_id,gtin) DO UPDATE SET document_gtin=excluded.document_gtin,pn=excluded.pn''',
                (document_id,gtin,document_gtin,line['pn']))
            self._bump(c,document_id)
            self._event(c,document_id,'shipment_pn_approved',{'gtin':gtin,'document_gtin':document_gtin,'pn':line['pn']},actor='admin')
        return self.get(document_id)


def readiness(document):
    allowed=bool(document.get('warehouse_state')=='packing_ready'
        and not document.get('deleted_at') and not document.get('archived_at')
        and not document.get('shipped_at'))
    action = (document.get('marking_policy') or {}).get('action')
    document['packing_allowed'] = allowed and action in ('transfer', 'withdraw')
    # Administrative dispatch is independent of warehouse handoff.
    document['shipping_allowed']=bool(document['kind']=='shipment' and allowed)
    return document
