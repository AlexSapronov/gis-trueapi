"""Print only artificial test codes; verify every rendered symbol byte for byte."""
import argparse
import json
from pathlib import Path
import subprocess
import sys
import tempfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


def generate(manifest, output):
    from reportlab.pdfgen.canvas import Canvas
    from reportlab.lib.units import mm
    from reportlab.pdfbase import pdfmetrics
    from reportlab.pdfbase.ttfonts import TTFont
    from reportlab.graphics.barcode import qr
    from reportlab.graphics.shapes import Drawing
    from reportlab.graphics import renderPDF
    from marking_bm_pdf.labels import GS1Matrix
    from home_test_seed import GTIN, code
    import zxingcpp
    from PIL import Image

    output = Path(output)
    output.parent.mkdir(parents=True, exist_ok=True)
    font_paths = [Path('/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'), Path('C:/Windows/Fonts/arial.ttf')]
    font = next((p for p in font_paths if p.exists()), None)
    if font is None:
        raise RuntimeError('Install DejaVu Sans for Cyrillic labels')
    pdfmetrics.registerFont(TTFont('HomeTestSans', str(font)))
    rows = []
    for doc in manifest:
        for raw in doc['codes']:
            rows.append({**doc, 'raw': raw})
    base = next((d for d in manifest if d['number']=='TEST-REJECT'), None)
    if base:
        rows.append({**base, 'raw': code('INTRODUCEDQ100EXTRA').replace(GTIN, '04640638345225'),
                     'expected': 'Лишний GTIN: отклонение либо выбор PN согласно политике сервера'})
    canvas = Canvas(str(output), pagesize=(210*mm, 297*mm))
    expected_pages = []
    for start in range(0, len(rows), 4):
        canvas.setFont('HomeTestSans', 14)
        canvas.drawString(12*mm, 282*mm, 'ТЕСТ · складской пилот S55')
        canvas.setFont('HomeTestSans', 8)
        canvas.drawString(12*mm, 275*mm, 'Искусственные КМ. Криптографическая часть недействительна для ЧЗ.')
        expected = []
        for position, row in enumerate(rows[start:start+4]):
            top = (265-position*62)*mm
            raw = row['raw']
            symbol = GS1Matrix(raw); symbol.validate(); matrix = symbol.encode()
            module = 28*mm / len(matrix)
            for y, line in enumerate(matrix):
                for x, bit in enumerate(line):
                    if bit:
                        canvas.rect(14*mm+x*module, top-34*mm+y*module, module, module, fill=1, stroke=0)
            canvas.setFont('HomeTestSans', 10)
            canvas.drawString(49*mm, top-5*mm, row['number'] + ' · ' + row['operation'])
            canvas.setFont('HomeTestSans', 9)
            import re
            amount = re.search(r'Q([0-9]+)', raw)
            canvas.drawString(49*mm, top-12*mm, row['pn'] + ' · КМ ' + (amount[1] if amount else '?') + ' шт. · план ' + str(row['quantity']))
            words=row['expected'].split(); line=''; yy=top-19*mm
            for word in words:
                if pdfmetrics.stringWidth(line+' '+word, 'HomeTestSans', 9)>113*mm:
                    canvas.drawString(49*mm, yy, line); yy-=4.5*mm; line=''
                line=(line+' '+word).lstrip()
            canvas.drawString(49*mm, yy, line)
            canvas.setFont('HomeTestSans', 7)
            canvas.drawString(49*mm, top-39*mm, 'Скан устройства != сохранение сервером != успешная проверка')
            canvas.drawString(14*mm, top-46*mm, 'КМ · GS=0x1D · длина: '+str(len(raw))+' · хвост искусственный')
            task='GIS-WH:'+row['document_id']
            widget=qr.QrCodeWidget(task)
            x0,y0,x1,y1=widget.getBounds()
            drawing=Drawing(20*mm,20*mm,transform=[20*mm/(x1-x0),0,0,20*mm/(y1-y0),0,0]); drawing.add(widget)
            renderPDF.draw(drawing,canvas,174*mm,top-30*mm)
            canvas.setFont('HomeTestSans',7);canvas.drawString(173*mm,top-35*mm,'QR задания')
            canvas.line(12*mm,top-52*mm,198*mm,top-52*mm)
            expected.extend([raw.encode('ascii'), task.encode('ascii')])
        canvas.setFont('HomeTestSans',8)
        canvas.drawRightString(198*mm,10*mm,f'ТЕСТ · страница {start//4+1}')
        canvas.showPage();expected_pages.append(expected)
    canvas.save()
    with tempfile.TemporaryDirectory(prefix='home-label-check-') as temp:
        prefix=Path(temp)/'page'
        subprocess.run(['pdftoppm','-r','203','-png',str(output),str(prefix)],check=True,capture_output=True)
        images=sorted(Path(temp).glob('page-*.png'))
        if len(images)!=len(expected_pages):raise AssertionError('Rendered page count differs')
        for path, expected in zip(images,expected_pages):
            decoded=zxingcpp.read_barcodes(Image.open(path))
            if sorted(d.bytes for d in decoded)!=sorted(expected):
                raise AssertionError(f'Barcode round trip failed on {path.name}')
    return len(rows)


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('--manifest',type=Path)
    parser.add_argument('--output',type=Path,required=True)
    args=parser.parse_args()
    if args.manifest is None:
        from config import settings
        if settings.environment!='test' or not settings.is_mock:raise SystemExit('Use only test/mock or provide an artificial manifest')
        args.manifest=settings.warehouse_db.parent/'test-manifest.json'
    count=generate(json.loads(args.manifest.read_text(encoding='utf-8')),args.output)
    print(f'{count} artificial code labels verified byte for byte')
