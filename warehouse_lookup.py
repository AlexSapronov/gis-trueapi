"""Warehouse lookup, receipt activation and printable task QR labels."""
from io import BytesIO
from pathlib import Path
import re

from reportlab.graphics import renderPDF
from reportlab.graphics.barcode.qr import QrCodeWidget
from reportlab.graphics.shapes import Drawing
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.pdfgen.canvas import Canvas

from warehouse_status import visible_to_worker
from warehouse_store import WarehouseError


def summary(doc):
    return {key:doc.get(key) for key in ('id','kind','number','date','org_inn','org_name',
        'recipient_inn','recipient_name','warehouse_status')}


def resolve_scan(store, code, kind=None, org_inn=None, page=1, page_size=20, include_receipt_drafts=False):
    """Discovery is read-only. Selecting a task still uses the normal scan API."""
    from datamatrix import gtin_checksum_valid
    from warehouse_excel import scan_data
    value = code.strip()
    raw_gtin = ('0' + value) if len(value) == 13 and value.isascii() and value.isdigit() else value
    scan = None
    if len(raw_gtin) == 14 and raw_gtin.isascii() and raw_gtin.isdigit() and gtin_checksum_valid(raw_gtin):
        gtin = raw_gtin
    else:
        try:
            scan = scan_data(code)
        except WarehouseError:
            if kind is None:
                # The native home does not assume an operation before discovery.
                found = []
                for operation in ('receipt', 'shipment'):
                    try:
                        found.extend(resolve_document(store, code, operation, org_inn, include_receipt_drafts)['documents'])
                    except WarehouseError as error:
                        if error.status != 404:
                            raise
                found = list({doc['id']: doc for doc in found}.values())
                if found:
                    return {'type': 'document', 'documents': found, 'truncated': len(found) >= 20}
                raise WarehouseError('Накладная не найдена среди доступных заданий.', 404)
            return {'type': 'document', **resolve_document(store, code, kind, org_inn, include_receipt_drafts)}
        gtin = scan['gtin']
    # Match exact GTIN or an already approved document-local PN binding. Never
    # infer a new binding, change a document or call external services here.
    matched = '''WITH matches AS (
        SELECT document_id,pn,quantity FROM warehouse_lines WHERE gtin=:gtin
        UNION
        SELECT b.document_id,l.pn,l.quantity FROM warehouse_shipment_pn_bindings b
          JOIN warehouse_lines l ON l.document_id=b.document_id AND l.gtin=b.document_gtin
          WHERE b.gtin=:gtin
        UNION
        SELECT b.document_id,l.pn,l.quantity FROM warehouse_receipt_pn_bindings b
          JOIN warehouse_receipt_pn_lines l ON l.document_id=b.document_id AND l.id=b.line_id
          WHERE b.gtin=:gtin
    ), candidates AS (
        SELECT d.id,d.kind,d.number,d.date,d.org_inn,d.org_name,d.recipient_inn,
          d.recipient_name,d.updated_at,MAX(m.pn) AS pn,MAX(m.quantity) AS required_quantity
        FROM warehouse_documents d JOIN matches m ON m.document_id=d.id
        WHERE d.status='active' AND d.deleted_at IS NULL AND d.archived_at IS NULL
          AND d.shipped_at IS NULL AND d.worker_hidden_at IS NULL GROUP BY d.id
    ) '''
    args = {'gtin': gtin, 'limit': page_size, 'offset': (page-1)*page_size}
    with store.connection() as c:
        total = c.execute(matched + 'SELECT count(*) FROM candidates', args).fetchone()[0]
        rows = c.execute(matched + '''SELECT * FROM candidates
            ORDER BY updated_at DESC,id LIMIT :limit OFFSET :offset''', args).fetchall()
    return {'type': 'product', 'gtin': gtin, 'can_add': scan is not None,
            'documents': [dict(row) for row in rows], 'total': total,
            'page': page, 'page_size': page_size, 'pages': (total+page_size-1)//page_size}


# Only bridge deliveries with an expected set can be started by the warehouse.
_STARTABLE = """d.kind='receipt' AND d.status='draft' AND d.deleted_at IS NULL
    AND d.archived_at IS NULL AND d.shipped_at IS NULL AND d.worker_hidden_at IS NULL
    AND EXISTS (SELECT 1 FROM warehouse_receipt_sources r WHERE r.document_id=d.id)
    AND EXISTS (SELECT 1 FROM warehouse_expected e WHERE e.document_id=d.id)"""


def start_receipt(store, document_id, number, version, revision):
    with store.connection(True) as c:
        row = c.execute(f"""SELECT d.id FROM warehouse_documents d
            WHERE d.id=? AND d.number=? AND d.version=? AND d.revision=? AND {_STARTABLE}""",
            (document_id, number, version, revision)).fetchone()
        if not row:
            raise WarehouseError('Приёмка изменилась или недоступна. Повторите поиск по номеру.', 409)
        store._start(c, document_id, actor='warehouse')
    return {'id': document_id}


def resolve_document(store, code, kind, org_inn=None, include_receipt_drafts=False):
    value=re.sub(r'^\](?:C[01]|Q[0-9]|d[0-9])','',code.strip()).strip()
    task=re.fullmatch(r'GIS-WH:([a-f0-9]{32})',value,re.IGNORECASE)
    if value.upper().startswith('GIS-WH:') and not task:
        raise WarehouseError('QR задания не распознан. Считайте его целиком.',422,code='document_scan_invalid')
    if task:
        try:doc=store.get(task[1].lower())
        except WarehouseError:raise WarehouseError('Это задание недоступно складу. Выберите действующую накладную.',404,code='document_scan_not_found')
        if not visible_to_worker(doc):raise WarehouseError('Это задание недоступно складу. Выберите действующую накладную.',404,code='document_scan_not_found')
        return {'documents':[summary(doc)],'truncated':False}
    with store.connection() as c:
        c.create_function('casefold',1,lambda s:str(s or '').casefold())
        args=[kind,value.casefold(),value.casefold()]
        organization=' AND d.org_inn=?' if org_inn else ''
        if org_inn:args.append(org_inn)
        draft_filter = f' OR ({_STARTABLE})' if include_receipt_drafts and kind == 'receipt' else ''
        ids=c.execute(f'''SELECT d.id,d.status,d.number,d.date,d.kind,d.org_name,d.org_inn,
                d.version,d.revision,r.metadata FROM warehouse_documents d
            LEFT JOIN warehouse_receipt_sources r ON r.document_id=d.id
            LEFT JOIN warehouse_shipment_sources s ON s.document_id=d.id
            WHERE d.kind=? AND (casefold(d.number)=? OR casefold(s.invoice_id)=?)
              AND d.deleted_at IS NULL AND d.archived_at IS NULL AND d.shipped_at IS NULL
              AND d.worker_hidden_at IS NULL AND (d.status='active' OR (d.kind='shipment' AND d.status='completed'){draft_filter})'''
            +organization+' ORDER BY d.date DESC,d.id LIMIT 21',args).fetchall()
    documents=[]
    for row in ids:
        if row['status'] == 'draft':
            import json
            documents.append({**summary(dict(row)), 'can_start': True,
                              'supplier': json.loads(row['metadata']).get('supplier'),
                              'version': row['version'], 'revision': row['revision']})
            continue
        try:doc=store.get(row['id'])
        except WarehouseError:continue
        if visible_to_worker(doc):documents.append(summary(doc))
    if not documents:
        raise WarehouseError('Накладная не найдена среди доступных заданий. Проверьте номер, раздел «Приёмка / Отгрузка» и организацию. Считывайте код накладной, а не КМ товара.',404,code='document_scan_not_found')
    return {'documents':documents[:20],'truncated':len(documents)>20}


def task_label_pdf(doc):
    output=BytesIO();width,height=100*mm,80*mm
    canvas=Canvas(output,pagesize=(width,height))
    font_path=Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf')
    font='Helvetica'
    if font_path.exists():
        if 'WarehouseTaskSans' not in pdfmetrics.getRegisteredFontNames():pdfmetrics.registerFont(TTFont('WarehouseTaskSans',str(font_path)))
        font='WarehouseTaskSans'
    canvas.setFont(font,9)
    lines=[('Отгрузка' if doc['kind']=='shipment' else 'Приёмка')+' · '+doc['number'],
           doc['date'],doc['org_name'],doc.get('recipient_name') or doc.get('recipient_inn') or '']
    y=height-6*mm
    for line in lines:
        # Fit a task identifier without clipping; full text remains in the app.
        while line and pdfmetrics.stringWidth(line,font,9)>width-10*mm:line=line[:-1]
        canvas.drawString(5*mm,y,line);y-=5*mm
    qr=QrCodeWidget('GIS-WH:'+doc['id']);x1,y1,x2,y2=qr.getBounds();size=42*mm
    drawing=Drawing(size,size,transform=[size/(x2-x1),0,0,size/(y2-y1),0,0]);drawing.add(qr)
    renderPDF.draw(drawing,canvas,(width-size)/2,10*mm)
    canvas.setFont(font,8);canvas.drawCentredString(width/2,5*mm,'QR задания · не код маркировки товара')
    canvas.save();return output.getvalue()
