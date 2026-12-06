"""Read-only lookup of visible warehouse jobs and printable task QR labels."""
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


def resolve_document(store, code, kind, org_inn=None):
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
        ids=c.execute('''SELECT d.id FROM warehouse_documents d
            LEFT JOIN warehouse_shipment_sources s ON s.document_id=d.id
            WHERE d.kind=? AND (casefold(d.number)=? OR casefold(s.invoice_id)=?)
              AND d.deleted_at IS NULL AND d.archived_at IS NULL AND d.shipped_at IS NULL
              AND d.worker_hidden_at IS NULL AND (d.status='active' OR (d.kind='shipment' AND d.status='completed'))'''
            +organization+' ORDER BY d.date DESC,d.id LIMIT 21',args).fetchall()
    documents=[]
    for row in ids:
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
