"""Historical PDF reprints preserve the exact KM and never mutate documents."""
import io
import shutil
import subprocess
from urllib.parse import quote

from PIL import Image
from pypdf import PdfReader
import pytest
import zxingcpp

from test_warehouse import clients, store, svc, document, code, GTIN
from warehouse_excel import scan_data, make_xlsx
from warehouse_pn_receipt import import_pn_receipt, save_scan

HEADERS = {'X-Admin-Key': 'test-admin'}


def radio(serial='A', quantity=40, template='93'):
    tail = '93Aa+1' if template == '93' else '91EE12\x1d92' + 'a' * 44
    if quantity is not None:
        tail += '\x1d30' + str(quantity)
    return code(serial * 20, tail)


def paths(doc, scan_id):
    base = f"/api/admin/warehouse/documents/{doc['id']}"
    return base + '/scan-history', base + '/scan-labels/' + scan_id


@pytest.mark.parametrize('kind', ['receipt', 'shipment'])
@pytest.mark.parametrize('state', ['active', 'draft', 'completed', 'archived', 'deleted', 'shipped'])
def test_all_document_states_allow_reprint_without_changes(clients, store, kind, state):
    client, _ = clients
    raw = radio()
    rows = [['PN-1', GTIN, raw, 100]] if kind == 'receipt' else None
    doc = document(store, kind, rows=rows)
    scan = store.add_scan(doc['id'], scan_data(raw))['scan']
    with store.connection(True) as c:
        if state in ('archived', 'deleted', 'shipped'):
            c.execute(f'UPDATE warehouse_documents SET {state}_at=? WHERE id=?', ('2026-12-03', doc['id']))
        else:
            c.execute('UPDATE warehouse_documents SET status=? WHERE id=?', (state, doc['id']))
    before = store.get(doc['id'], include_deleted=True)
    history, label = paths(doc, scan['id'])
    info = client.get(label, headers=HEADERS).json()
    assert info['available'] and info['quantity'] == 40
    assert '_full_code' not in info
    result = client.post(label + '/pdf', json={}, headers=HEADERS)
    assert result.status_code == 200, result.text
    assert result.headers['content-type'] == 'application/pdf'
    assert result.headers['cache-control'] == 'no-store'
    assert result.headers['content-disposition'].endswith('.pdf')
    pdf = PdfReader(io.BytesIO(result.content))
    assert len(pdf.pages) == 1 and 'PN-1' in pdf.pages[0].extract_text()
    assert '40' in pdf.pages[0].extract_text()
    assert float(pdf.pages[0].mediabox.width) == pytest.approx(58 * 72 / 25.4, abs=.001)
    assert float(pdf.pages[0].mediabox.height) == pytest.approx(40 * 72 / 25.4, abs=.001)
    assert client.get(history, headers=HEADERS).json()['total'] == 1
    assert store.get(doc['id'], include_deleted=True) == before


@pytest.mark.parametrize('template', ['93', '91'])
def test_roundtrip_retains_crypto_separators_and_ai30(clients, store, tmp_path, template):
    client, _ = clients
    raw = radio(template=template)
    doc = document(store)
    scan = store.add_scan(doc['id'], scan_data(']d2' + raw.replace('\x1d', '{GS}')))['scan']
    _, label = paths(doc, scan['id'])
    response = client.post(label + '/pdf', headers=HEADERS, json={})
    assert response.status_code == 200, response.text
    if not shutil.which('pdftoppm'):
        pytest.skip('pdftoppm is required for PDF barcode round-trip')
    source = tmp_path / 'label.pdf'
    source.write_bytes(response.content)
    target = tmp_path / 'rendered'
    subprocess.run(['pdftoppm', '-r', '203', '-png', '-singlefile', str(source), str(target)], check=True, capture_output=True)
    decoded = zxingcpp.read_barcodes(Image.open(target.with_suffix('.png')))
    assert len(decoded) == 1
    assert decoded[0].bytes == raw.encode('ascii')
    assert decoded[0].symbology_identifier == ']d2'


def test_removed_and_rescanned_same_cis_have_separate_quantities(clients, store):
    client, _ = clients
    doc = document(store)
    old = store.add_scan(doc['id'], scan_data(radio(quantity=100)))['scan']
    store.delete_scan(doc['id'], old['id'])
    new = store.add_scan(doc['id'], scan_data(radio(quantity=40)))['scan']
    history, old_label = paths(doc, old['id'])
    response = client.get(history + '?limit=1', headers=HEADERS).json()
    assert response['total'] == 2 and response['next_offset'] == 1
    assert response['scans'][0]['id'] == new['id'] and not response['scans'][0]['removed']
    older = client.get(history + '?limit=1&offset=1', headers=HEADERS).json()['scans'][0]
    assert older['id'] == old['id'] and older['removed'] and older['quantity'] == 100
    assert client.get(history + '?query=PN-1', headers=HEADERS).json()['total'] == 2
    assert client.get(history + '?query=' + quote(']d2' + radio()), headers=HEADERS).json()['total'] == 2
    assert client.get(history + '?query=missing', headers=HEADERS).json()['total'] == 0
    result = client.post(old_label + '/pdf', json={}, headers=HEADERS)
    assert result.status_code == 200
    assert '100' in PdfReader(io.BytesIO(result.content)).pages[0].extract_text()
    # It is impossible to accidentally reprint the source using its new quantity.
    assert client.post(old_label + '/pdf', json={'quantity': 40}, headers=HEADERS).status_code == 409


def test_source_removed_for_split_remains_printable(clients, store):
    client, _ = clients
    doc = document(store)
    scan = store.add_scan(doc['id'], scan_data(radio(quantity=100)))['scan']
    store.create_split(doc['id'], scan['id'], 'label-test-split', [40], {'id': 'external', 'state': 'ordering'})
    before = store.get(doc['id'])
    assert before['split_locked'] and not before['scans']
    history, label = paths(doc, scan['id'])
    entry = client.get(history, headers=HEADERS).json()['scans'][0]
    assert entry['removal_reason'] == 'Передан на разделение'
    assert client.post(label + '/pdf', headers=HEADERS, json={}).status_code == 200
    assert store.get(doc['id']) == before


def test_saved_check_quantity_survives_scan_deletion(clients, store):
    client, _ = clients
    doc = document(store)
    scan = store.add_scan(doc['id'], scan_data(radio(quantity=None)))['scan']
    check_id, snapshot = store.begin_check(doc['id'])
    store.finish_check(doc['id'], check_id, snapshot['version'], dict(ok=False, rows=[], missing=[],
        codes=[dict(scan_id=scan['id'], quantity=37, errors=['Ошибка статуса'])]))
    store.delete_scan(doc['id'], scan['id'])
    history, label = paths(doc, scan['id'])
    assert client.get(label, headers=HEADERS).json()['quantity'] == 37
    assert client.get(history + '?errors_only=true', headers=HEADERS).json()['total'] == 1
    assert client.post(label + '/pdf', headers=HEADERS, json={}).status_code == 200


def test_pn_receipt_confirmation_and_verification_survive_removal(clients, store):
    client, _ = clients
    payload = make_xlsx({'Товары': [['PN', 'Кол-во'], ['LOCAL-PN', 100]]})
    doc = store.create(*import_pn_receipt(payload, '0000000001', 'RF-1', '2026-12-03'))
    doc = store.start(doc['id'])
    scan = save_scan(store, doc, scan_data(radio(quantity=None)), doc['lines'][0]['pn_line_id'],
                     {'quantity': 40, 'errors': []})['scan']
    store.delete_scan(doc['id'], scan['id'])
    _, label = paths(doc, scan['id'])
    info = client.get(label, headers=HEADERS).json()
    assert info['pn'] == 'LOCAL-PN' and info['quantity'] == 40
    assert client.post(label + '/pdf', headers=HEADERS, json={}).status_code == 200


def test_missing_metadata_requires_input_not_document_plan(clients, store, monkeypatch):
    import warehouse_scan_labels
    client, _ = clients
    doc = document(store)
    scan = store.add_scan(doc['id'], scan_data(radio(quantity=None)))['scan']
    _, label = paths(doc, scan['id'])
    assert client.get(label, headers=HEADERS).json()['quantity'] is None
    assert client.post(label + '/pdf', headers=HEADERS, json={}).status_code == 422
    calls = []
    original = warehouse_scan_labels.render_label
    def capture(full, pn, quantity):
        calls.append((full, pn, quantity))
        return original(full, pn, quantity)
    monkeypatch.setattr(warehouse_scan_labels, 'render_label', capture)
    assert client.post(label + '/pdf', headers=HEADERS, json={'pn': 'NEW-PN', 'quantity': 17}).status_code == 200
    assert calls == [(radio(quantity=None), 'NEW-PN', 17)]
    for value in [False, '17', 1.5, 0, -1, 2147483648]:
        assert client.post(label + '/pdf', headers=HEADERS, json={'quantity': value}).status_code == 422


def test_incomplete_km_does_not_get_fabricated_crypto(clients, store):
    client, _ = clients
    doc = document(store)
    scan = store.add_scan(doc['id'], scan_data('01' + GTIN + '21' + 'A' * 20))['scan']
    _, label = paths(doc, scan['id'])
    assert not client.get(label, headers=HEADERS).json()['available']
    assert client.post(label + '/pdf', headers=HEADERS, json={'quantity': 40}).status_code == 409


def test_auth_and_document_scoping(clients, store):
    client, _ = clients
    doc, other = document(store), document(store)
    scan = store.add_scan(doc['id'], scan_data(radio()))['scan']
    history, label = paths(doc, scan['id'])
    assert client.get(history).status_code == 403
    assert client.get(label).status_code == 403
    assert client.post(label + '/pdf', json={}).status_code == 403
    _, foreign = paths(other, scan['id'])
    assert client.get(foreign, headers=HEADERS).status_code == 404
    assert client.post(foreign + '/pdf', headers=HEADERS, json={}).status_code == 404
    assert client.get('/api/admin/warehouse/documents/missing/scan-history', headers=HEADERS).status_code == 404


def test_missing_pn_can_be_supplied_without_editing_document(clients, store):
    client, _ = clients
    doc = document(store, rows=[['', GTIN, 100]])
    scan = store.add_scan(doc['id'], scan_data(radio()))['scan']
    _, label = paths(doc, scan['id'])
    before = store.get(doc['id'])
    assert client.get(label, headers=HEADERS).json()['pn'] == ''
    assert client.post(label + '/pdf', headers=HEADERS, json={}).status_code == 422
    assert client.post(label + '/pdf', headers=HEADERS, json={'pn': 'MANUAL-PN'}).status_code == 200
    assert store.get(doc['id']) == before


def test_migrated_split_source_without_audit_event_is_available(clients, store):
    client, _ = clients
    doc = document(store)
    scan = store.add_scan(doc['id'], scan_data(radio()))['scan']
    store.create_split(doc['id'], scan['id'], 'migrated-split', [10], {'id': 'external', 'state': 'ordering'})
    with store.connection(True) as c:
        c.execute("DELETE FROM warehouse_events WHERE document_id=? AND action IN ('scan_added','scan_removed_for_gtd_split')", (doc['id'],))
    _, label = paths(doc, scan['id'])
    entry = client.get(label, headers=HEADERS).json()
    assert entry['removed'] and entry['available'] and entry['quantity'] == 40
    assert client.post(label + '/pdf', headers=HEADERS, json={}).status_code == 200
