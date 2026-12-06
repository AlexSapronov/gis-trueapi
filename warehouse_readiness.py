"""Physical confirmation and explicit approval of document-local product bindings."""


class WarehouseReadiness:
    def confirm_unmarked(self, document_id, version, revision, quantities):
        from warehouse_store import WarehouseError, now
        with self.connection(True) as c:
            self._assert_split_unlocked(c,document_id)
            self._require_isolation_ack(c,document_id)
            doc=self._snapshot(c,document_id)
            if (doc['version'],doc['revision'])!=(version,revision):raise WarehouseError('Состав изменился. Сверьте товар заново.',409)
            if doc['kind']!='shipment' or doc['shipped_at'] or doc['archived_at'] or not doc['check_current'] or not doc['result']['ok']:
                raise WarehouseError('Сначала завершите актуальную проверку маркировки.',409)
            expected={line['line_id']:line['quantity'] for line in doc['lines'] if not line['gtin']}
            if not expected or quantities!=expected or any(type(value) is not int for value in quantities.values()):raise WarehouseError('Подтвердите фактическое количество каждой немаркируемой позиции. Количество должно совпасть с планом.',409)
            ts=now()
            c.execute('UPDATE warehouse_documents SET unmarked_confirmed_version=?,unmarked_confirmed_at=?,revision=revision+1,updated_at=? WHERE id=?',
                      (version,ts,ts,document_id))
            self._event(c,document_id,'unmarked_goods_confirmed',{'quantities':quantities,'version':version})
        return self.get(document_id)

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
    document['unmarked_pending']=bool(document.get('unmarked_count') and document.get('unmarked_confirmed_version')!=document['version'])
    document['packing_allowed']=(document.get('warehouse_state')=='packing_ready' and not document['unmarked_pending']
        and (document.get('marking_policy') or {}).get('action') in ('transfer','withdraw')
        and not document.get('archived_at') and not document.get('shipped_at'))
    document['shipping_allowed']=bool(document['kind']=='shipment' and document['status']=='completed' and document['packing_allowed'])
    if document.get('warehouse_state')=='packing_ready' and document['unmarked_pending']:
        document['warehouse_status']='Маркировка проверена · подтвердите прочий товар'
        document['packing_ready_at']=None
    elif document.get('warehouse_state')=='packing_ready' and document.get('unmarked_confirmed_at'):
        document['packing_ready_at']=max(document.get('packing_ready_at') or '',document['unmarked_confirmed_at'])
    return document
