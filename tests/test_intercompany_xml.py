from copy import deepcopy
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

from lxml import etree as E
import openpyxl
import pytest

from intercompany_xml import build_archive
from test_upd import BUYER, DT1, GTIN, ORG, xml
from upd_xml import parse_xml
from warehouse_store import WarehouseError


def book(*items):
    wb = openpyxl.Workbook()
    wb.active.append([None, 'Number', 'FromINN', 'ToINN', 'Date', 'GoodId', 'GoodName',
                      'Amount', 'Declaration', 'TRS'])
    for number, qty, serial, dt in items:
        wb.active.append([None, number, int(ORG), int(BUYER), date(2026, 11, 5), 123,
                          'XML-PN (Светодиод)', qty, dt, '01'+GTIN+'21'+serial if serial else None])
    out = BytesIO()
    wb.save(out)
    return out.getvalue()


def upload(data):
    return SimpleNamespace(filename='upd.xml', file=BytesIO(data))


def test_repeat_across_invoices_and_unmarked():
    root = parse_xml(xml())
    other = deepcopy(root.find('.//СведТов'))
    other.set('НомСтр', '2')
    other.set('НаимТов', 'BOLT')
    root.find('.//ТаблСчФакт').insert(1, other)
    data = book(('T1', 1, 'A&<', DT1+'/3'), ('T1', 2, 'B', DT1+'/3'),
                ('T1', 1, '', DT1), ('T2', 3, 'B', DT1))
    result = build_archive(data, [upload(E.tostring(root, encoding='UTF-8')),
                                  upload(xml().replace(b'T1', b'T2'))])
    with ZipFile(BytesIO(result)) as archive:
        assert len(archive.namelist()) == 2
        first, second = [parse_xml(archive.read(name)) for name in archive.namelist()]
        assert [n.text for n in first.findall('.//КИЗ')] == ['01'+GTIN+'21A&<', '01'+GTIN+'21B']
        assert first.findall('.//СведТов')[1].find('.//КИЗ') is None
        assert first.find('.//СвДТ').get('НомерДТ') == DT1
        assert second.find('.//КИЗ').text == '01'+GTIN+'21B'


@pytest.mark.parametrize('items, message', [
    ([('T1', 1, 'A', DT1), ('T1', 2, 'A', DT1)], 'повтор КМ'),
    ([('T1', 1, 'A', DT1)], 'в XML 3'),
    ([('T1', 3, 'A', 'OTHER')], 'ГТД'),
    ([('T2', 3, 'A', DT1)], 'Нет TRS'),
    ([('T1', 3, 'A', DT1+'/1'), ('T1', 3, 'B', DT1+'/2')], 'неоднозначные'),
])
def test_bad_accounting(items, message):
    with pytest.raises(WarehouseError, match=message):
        build_archive(book(*items), [upload(xml())])


def test_batch_is_atomic():
    data = book(('T1', 3, 'A', DT1))
    with pytest.raises(WarehouseError, match='Повтор накладной'):
        build_archive(data, [upload(xml()), upload(xml())])
    with pytest.raises(WarehouseError, match='Нет TRS'):
        build_archive(data, [upload(xml()), upload(xml().replace(ORG.encode(), b'1111111111'))])


def test_admin_endpoint(monkeypatch):
    from fastapi.testclient import TestClient
    import main

    monkeypatch.setattr(main.settings, 'admin_key', 'xml-test')
    client = TestClient(main.app)
    path = '/api/admin/intercompany-xml.zip'
    files = {'file': ('acc.xlsx', book(('T1', 3, 'A', DT1))), 'xml_files': ('upd.xml', xml())}
    assert client.post(path, files=files).status_code == 403
    response = client.post(path, files=files, headers={'X-Admin-Key': 'xml-test'})
    assert response.status_code == 200 and response.headers['content-type'] == 'application/zip'
    assert response.headers['cache-control'] == 'no-store'
