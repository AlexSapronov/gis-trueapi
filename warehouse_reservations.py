"""Document-backed reservations; callers hold BEGIN IMMEDIATE for all mutations."""


def conflict(c, document, cis):
    if document['kind'] != 'shipment':
        return None
    return c.execute('''SELECT d.id,d.number FROM warehouse_documents d
        WHERE d.kind='shipment' AND d.org_inn=? AND d.id!=?
          AND d.deleted_at IS NULL AND d.shipped_at IS NULL
          AND (EXISTS(SELECT 1 FROM warehouse_scans s WHERE s.document_id=d.id AND s.cis=?)
            OR EXISTS(SELECT 1 FROM warehouse_splits s WHERE s.document_id=d.id AND s.source_cis=?)
            OR EXISTS(SELECT 1 FROM warehouse_splits s,json_each(s.expected_codes) k
                WHERE s.document_id=d.id AND json_extract(k.value,'$.cis') IN (?,?)))
        ORDER BY d.created_at,d.id LIMIT 1''',
        (document['org_inn'],document['id'],cis,cis,cis,'01'+cis[:14]+'21'+cis[14:])).fetchone()


def require_available(c, document, cis):
    from warehouse_store import WarehouseError
    other = conflict(c, document, cis)
    if other:
        raise WarehouseError(f'Упаковка уже закреплена за отгрузкой № {other["number"]}. '
                             'Отложите её отдельно и сообщите ответственному.',409,
                             code='scan_reserved')


def require_document_available(c, document):
    if document['kind'] != 'shipment':
        return
    for row in c.execute('''SELECT cis FROM warehouse_scans WHERE document_id=?
        UNION SELECT source_cis FROM warehouse_splits WHERE document_id=?
        UNION SELECT json_extract(k.value,'$.cis') AS cis
            FROM warehouse_splits s,json_each(s.expected_codes) k WHERE s.document_id=?''',
        (document['id'],document['id'],document['id'])).fetchall():
        cis=row['cis']
        if len(cis)==38 and cis.startswith('01') and cis[16:18]=='21':
            cis=cis[2:16]+cis[18:]
        require_available(c,document,cis)
