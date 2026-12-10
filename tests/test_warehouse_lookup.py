"""An invoice scan must identify an exact visible task without changing it."""
import io
import shutil
import subprocess

from PIL import Image
from pypdf import PdfReader
import pytest
import zxingcpp

from test_warehouse import clients, store, svc, document, ORG, ORG2
from warehouse_lookup import resolve_document
from warehouse_store import WarehouseError


def test_product_discovery_all_operations_paged_read_only(clients, store):
    from test_warehouse import code, GTIN
    client, _ = clients
    docs = [document(store, 'receipt' if i % 2 else 'shipment') for i in range(23)]
    for state in ('draft', 'completed', 'deleted_at', 'archived_at', 'worker_hidden_at', 'shipped_at'):
        doc = document(store)
        with store.connection(True) as c:
            if state in ('draft', 'completed'):
                c.execute('UPDATE warehouse_documents SET status=? WHERE id=?', (state, doc['id']))
            else:
                c.execute(f'UPDATE warehouse_documents SET {state}=? WHERE id=?', ('2026-12-10', doc['id']))
    before = [store.get(d['id']) for d in docs]
    ids = []
    for page in (1, 2, 3):
        r = client.post('/api/warehouse/resolve-scan', json={
            'code': code('INTRODUCEDQ100AbC"\\'), 'kind': 'receipt', 'org_inn': ORG2,
            'page': page, 'page_size': 10})
        assert r.status_code == 200, r.text
        data = r.json()
        assert data['type'] == 'product' and data['gtin'] == GTIN and data['can_add']
        assert data['total'] == 23 and data['pages'] == 3
        ids.extend(d['id'] for d in data['documents'])
    assert len(ids) == len(set(ids)) == 23
    assert set(ids) == {d['id'] for d in docs}
    assert before == [store.get(d['id']) for d in docs]
    raw_gtin = client.post('/api/warehouse/resolve-scan', json={'code': GTIN[1:]}).json()
    assert raw_gtin['gtin'] == GTIN and not raw_gtin['can_add']
    other = client.post('/api/warehouse/resolve-scan', json={'code': '04607012345677'}).json()
    assert other['total'] == 0 and other['documents'] == []


def test_product_discovery_approved_pn_and_document_lookup(clients, store):
    from test_warehouse import code
    client, _ = clients
    doc = document(store)
    foreign = '04607012345677'
    approved = store.approve_shipment_pn(doc['id'], doc['version'], doc['revision'], foreign, doc['lines'][0]['gtin'])
    data = client.post('/api/warehouse/resolve-scan', json={'code': code().replace('04640638345218', foreign)}).json()
    assert data['can_add'] and data['documents'][0]['id'] == doc['id']
    assert data['documents'][0]['pn'] == doc['lines'][0]['pn']
    assert store.get(doc['id']) == approved
    rename(store, doc, 'DISCOVER-001')
    by_number = client.post('/api/warehouse/resolve-scan', json={'code': 'DISCOVER-001'}).json()
    assert by_number['type'] == 'document' and by_number['documents'][0]['id'] == doc['id']
    by_qr = client.post('/api/warehouse/resolve-scan', json={'code': 'GIS-WH:'+doc['id'], 'kind': 'receipt'}).json()
    assert by_qr['documents'][0]['id'] == doc['id']
    for change in ({'page': 0}, {'page_size': 51}, {'code': 'X'*4097}):
        assert client.post('/api/warehouse/resolve-scan', json={'code': code(), **change}).status_code == 422


def rename(store, doc, number, org=ORG):
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET number=?,org_inn=? WHERE id=?',(number,org,doc['id']))


def test_exact_number_ambiguity_organization_and_source_id(store):
    a,b=document(store),document(store)
    rename(store,a,'INV-001');rename(store,b,'INV-001',ORG2)
    assert {d['id'] for d in resolve_document(store,' ]C1inv-001 ','shipment')['documents']}=={a['id'],b['id']}
    assert resolve_document(store,'INV-001','shipment',ORG)['documents'][0]['id']==a['id']
    for value in ['001','INV-01','INV-001 extra']:
        with pytest.raises(WarehouseError):resolve_document(store,value,'shipment')
    with store.connection(True) as c:
        c.execute('INSERT INTO warehouse_shipment_sources VALUES (?,?,?)',(ORG,'internal-invoice-id',a['id']))
    assert resolve_document(store,'internal-invoice-id','shipment')['documents'][0]['id']==a['id']


@pytest.mark.parametrize('kind',['shipment','receipt'])
def test_unique_qr_ignores_other_kind_and_organization_without_mutating(store,kind):
    doc=document(store,kind);before=store.get(doc['id'])
    found=resolve_document(store,']Q3GIS-WH:'+doc['id'],'receipt' if kind=='shipment' else 'shipment',ORG2)
    assert found['documents'][0]['id']==doc['id'] and found['documents'][0]['kind']==kind
    assert store.get(doc['id'])==before
    with pytest.raises(WarehouseError):resolve_document(store,'GIS-WH:not-a-task',kind)


@pytest.mark.parametrize('state',['draft','completed_receipt','worker_hidden','shipped','archived','deleted'])
def test_unavailable_tasks_never_resolve_or_print_for_worker(clients,store,state):
    client,_=clients;doc=document(store,'receipt' if state=='completed_receipt' else 'shipment')
    with store.connection(True) as c:
        if state in ('draft','completed_receipt'):
            c.execute('UPDATE warehouse_documents SET status=? WHERE id=?',('draft' if state=='draft' else 'completed',doc['id']))
        else:c.execute(f'UPDATE warehouse_documents SET {state}_at=? WHERE id=?',('2026-12-06',doc['id']))
    for value in [doc['number'],'GIS-WH:'+doc['id']]:
        response=client.post('/api/warehouse/resolve-document',json={'code':value,'kind':doc['kind']})
        assert response.status_code==404,response.text
    assert client.get(f"/api/warehouse/documents/{doc['id']}/task-label.pdf").status_code==404


def test_lookup_limit_and_input_validation(clients,store):
    client,_=clients
    for _ in range(21):document(store)
    response=client.post('/api/warehouse/resolve-document',json={'code':'Тест/001','kind':'shipment'})
    assert response.status_code==200
    assert len(response.json()['documents'])==20 and response.json()['truncated']
    for change in [{'org_inn':'12345678901'},{'code':''},{'kind':'unknown'}]:
        assert client.post('/api/warehouse/resolve-document',json={'code':'Тест/001','kind':'shipment',**change}).status_code==422


def test_task_pdf_roundtrip_and_admin_draft_access(clients,store,tmp_path):
    client,_=clients;doc=document(store,start=False);before=store.get(doc['id'])
    path=f"/api/admin/warehouse/documents/{doc['id']}/task-label.pdf"
    assert client.get(path).status_code==403
    response=client.get(path,headers={'X-Admin-Key':'test-admin'})
    assert response.status_code==200 and response.headers['cache-control']=='no-store'
    page=PdfReader(io.BytesIO(response.content)).pages[0]
    assert float(page.mediabox.width)==pytest.approx(100*72/25.4,abs=.001)
    assert float(page.mediabox.height)==pytest.approx(80*72/25.4,abs=.001)
    assert doc['number'] in page.extract_text() and 'не код маркировки' in page.extract_text()
    assert store.get(doc['id'])==before
    if not shutil.which('pdftoppm'):pytest.skip('pdftoppm required for QR round-trip')
    source=tmp_path/'task.pdf';source.write_bytes(response.content);target=tmp_path/'rendered'
    subprocess.run(['pdftoppm','-r','203','-png','-singlefile',str(source),str(target)],check=True,capture_output=True)
    codes=zxingcpp.read_barcodes(Image.open(target.with_suffix('.png')))
    assert len(codes)==1 and codes[0].text=='GIS-WH:'+doc['id']
    store.start(doc['id'])
    assert client.get(f"/api/warehouse/documents/{doc['id']}/task-label.pdf").status_code==200
