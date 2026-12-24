from copy import deepcopy
from datetime import date
from io import BytesIO
from types import SimpleNamespace
from zipfile import ZipFile

from lxml import etree as E
import openpyxl
import pytest

from intercompany_xml import build_archive, build_archive_with_counts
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
    result, added, expected = build_archive_with_counts(data, [upload(E.tostring(root, encoding='UTF-8')),
                                  upload(xml().replace(b'T1', b'T2'))])
    assert added == expected == 3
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
    data = book(('T1', 2, 'A', DT1), ('T1', 1, 'B', DT1), ('T2', 3, 'C', DT1))
    files = {'file': ('acc.xlsx', data), 'xml_files': ('upd.xml', xml())}
    assert client.post(path, files=files).status_code == 403
    response = client.post(path, files=files, headers={'X-Admin-Key': 'xml-test'})
    assert response.status_code == 200 and response.headers['content-type'] == 'application/zip'
    assert response.headers['cache-control'] == 'no-store'

    assert response.headers['X-KM-Added'] == response.headers['X-KM-Expected'] == '2'


def test_wrong_output_codes_block_download(monkeypatch):
    import intercompany_xml

    original = intercompany_xml.fill

    def change_code(*args):
        data, name, summary = original(*args)
        return data.replace((GTIN+'21A').encode(), (GTIN+'21B').encode()), name, summary

    monkeypatch.setattr(intercompany_xml, 'fill', change_code)
    with pytest.raises(WarehouseError, match='не совпадают с TRS'):
        build_archive(book(('T1', 3, 'A', DT1)), [upload(xml())])


@pytest.mark.parametrize('placeholder', [False, True])
def test_intercompany_missing_or_diadoc_signer(placeholder):
    root = parse_xml(xml())
    document = root.find('Документ')
    signer = document.find('Подписант')
    document.remove(signer)
    if placeholder:
        E.SubElement(document, 'Подписант', ТипПодпис='3')
    missing = E.tostring(root, encoding='UTF-8')
    with pytest.raises(WarehouseError):
        parse_xml(missing)  # Ordinary UPD processing stays strict.
    data = book(('T1', 3, 'A', DT1), ('T2', 3, 'B', DT1))
    result = build_archive(data, [upload(missing), upload(xml().replace(b'T1', b'T2'))])
    with ZipFile(BytesIO(result)) as archive:
        first, second = [parse_xml(archive.read(name)) for name in archive.namelist()]
    added, = first.findall('Документ/Подписант')
    assert dict(added.attrib) == {'Должн': 'Бухгалтер', 'ТипПодпис': '1', 'СпосПодтПолном': '6'}
    assert dict(added.find('ФИО').attrib) == {
        'Фамилия': 'Пятковская', 'Имя': 'Ксения', 'Отчество': 'Юрьевна'}
    existing, = second.findall('Документ/Подписант')
    assert E.tostring(existing, with_tail=False) == E.tostring(signer, with_tail=False)
    assert first.find('.//КИЗ').text == '01'+GTIN+'21A'


@pytest.mark.parametrize('attrs', [{}, {'ТипПодпис': '1'}, {'ТипПодпис': '3', 'Должн': 'Директор'}])
def test_intercompany_rejects_incomplete_signer(attrs):
    root = parse_xml(xml())
    signer = root.find('Документ/Подписант')
    signer.clear()
    signer.attrib.update(attrs)
    with pytest.raises(WarehouseError, match='XML не соответствует'):
        build_archive(book(('T1', 3, 'A', DT1)), [upload(E.tostring(root, encoding='UTF-8'))])


def test_intercompany_keeps_named_type_three_signer():
    root = parse_xml(xml())
    signer = root.find('Документ/Подписант')
    signer.set('ТипПодпис', '3')
    data = book(('T1', 3, 'A', DT1))
    result = build_archive(data, [upload(E.tostring(root, encoding='windows-1251'))])
    with ZipFile(BytesIO(result)) as archive:
        saved = parse_xml(archive.read(archive.namelist()[0]))
    existing, = saved.findall('Документ/Подписант')
    assert E.tostring(existing, with_tail=False) == E.tostring(signer, with_tail=False)


def test_description_typo_requires_unique_pn_declaration_and_total():
    from intercompany_xml import accounting, fill

    root = parse_xml(xml())
    row = root.find('.//СведТов')
    row.set('НаимТов', 'ABC123 microSIM holde hinged type (Соединитель)')
    source = next(iter(accounting(book(('T1', 1, 'A', DT1+'/3'),
                                       ('T1', 2, 'B', DT1+'/3'))).values()))
    for _, values in source:
        values['GoodName'] = 'ABC123 microSIM holder hinged type (Соединитель)'
    data, _, _ = fill(deepcopy(root), source)
    assert len(parse_xml(data).findall('.//КИЗ')) == 2
    with pytest.raises(WarehouseError, match='в XML 3 шт., в TRS 1'):
        fill(root, source[:1])
    for name in ('ABC124 microSIM holde hinged type (Соединитель)',
                 'ABC123 microSIM holde hinged other (Соединитель)'):
        other = deepcopy(root)
        other.find('.//СведТов').set('НаимТов', name)
        with pytest.raises(WarehouseError, match='нет подходящей'):
            fill(other, source)
    for dt in ('', DT1+'/4'):
        other = deepcopy(root)
        other.find('.//СвДТ').set('НомерДТ', dt)
        with pytest.raises(WarehouseError, match='нет подходящей'):
            fill(other, source)
    duplicate = deepcopy(row)
    duplicate.set('НомСтр', '2')
    root.find('.//ТаблСчФакт').insert(1, duplicate)
    with pytest.raises(WarehouseError, match='неоднозначное'):
        fill(root, source)


def test_all_quantity_errors_and_unmatched_rows_in_one_invoice():
    root = parse_xml(xml())
    other = deepcopy(root.find('.//СведТов'))
    other.set('НомСтр', '2')
    other.find('СвДТ').set('НомерДТ', DT1+'/2')
    root.find('.//ТаблСчФакт').insert(1, other)
    data = book(('T1', 1, 'A', DT1), ('T1', 2, 'B', DT1+'/2'), ('T1', 3, 'C', 'OTHER'))
    with pytest.raises(WarehouseError) as error:
        build_archive(data, [upload(E.tostring(root, encoding='UTF-8'))])
    message = str(error.value)
    assert 'Накладная T1' in message and 'нет подходящей' in message
    assert 'Стр. 1, XML-PN' in message and 'Стр. 2, XML-PN' in message
    assert 'в TRS 1 шт.' in message and 'в TRS 2 шт.' in message
