import asyncio
import io
import openpyxl
import pytest
from test_warehouse import store, svc, clients, code, GTIN, ORG
from warehouse_excel import make_xlsx
from warehouse_pn_receipt import import_pn_receipt, save_scan
from warehouse_service import add_warehouse_scan, check_document
from warehouse_store import WarehouseError, WarehouseStore


def create(store, rows=None):
    data=import_pn_receipt(make_xlsx({'Товары':[['PN','Кол-во']]+(rows or [['PN-1',100]])}),ORG,'RF-001','2026-12-02')
    doc=store.create(*data)
    return store.start(doc['id'])


def test_pn_receipt_import_no_gtins_or_expected_codes(store):
    doc=create(store,[['PN-1',40],['PN-1',60],['PN-2',50]])
    assert doc['receipt_mode']=='pn' and doc['check_on_scan']
    assert not doc['expected'] and not doc['scans']
    assert [line['quantity'] for line in doc['lines']]==[100,50]
    assert not any(line['gtin'] for line in doc['lines'])
    assert WarehouseStore(store.path).get(doc['id'])==doc
    with pytest.raises(WarehouseError):store.set_check_on_scan(doc['id'],False)


@pytest.mark.parametrize('rows',[[['',1]],[['PN',0]],[['PN',1.5]],[[123,1]],[]])
def test_pn_receipt_rejects_bad_excel(rows):
    with pytest.raises(WarehouseError):
        import_pn_receipt(make_xlsx({'Товары':[['PN','Кол-во']]+rows}),ORG,'RF-001','2026-12-02')


@pytest.mark.asyncio
async def test_first_scan_selects_pn_then_same_gtin_automatic_and_complete(store,svc):
    doc=create(store,[['PN-1',100],['PN-2',70]])
    key=doc['id'];line=doc['lines'][0]['pn_line_id']
    with pytest.raises(WarehouseError) as error:await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ40'))
    assert error.value.code=='pn_selection_required' and not store.get(key)['scans']
    result=await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ40'),pn_line_id=line)
    assert result['validated'] and not result['duplicate']
    await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ60'))
    other=code('INTRODUCEDQ70').replace(GTIN,'04630750320507')
    await add_warehouse_scan(store,svc,key,other,pn_line_id=doc['lines'][1]['pn_line_id'])
    checked=await check_document(store,svc,key)
    assert checked['can_complete'] and [r['actual'] for r in checked['result']['rows']]==[100,70]
    assert not checked['result']['missing']
    assert store.complete(key)['status']=='completed'


@pytest.mark.asyncio
async def test_pn_receipt_overscan_is_rejected_and_isolation_required(store,svc):
    d=create(store);key=d['id'];line=d['lines'][0]['pn_line_id']
    await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ80'),pn_line_id=line)
    rejected=await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ40'))
    assert rejected['rejected'] and len(store.get(key)['scans'])==1
    with pytest.raises(WarehouseError):await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ20'))
    rejection=store.get(key)['scan_rejection']
    store.acknowledge_isolation(key,rejection['id'],True)
    await add_warehouse_scan(store,svc,key,code('INTRODUCEDQ20'))
    assert (await check_document(store,svc,key))['can_complete']


@pytest.mark.asyncio
async def test_pn_receipt_duplicate_no_api_and_binding_released_after_last_delete(store,svc,monkeypatch):
    d=create(store);key=d['id'];raw=code()
    added=await add_warehouse_scan(store,svc,key,raw,pn_line_id=d['lines'][0]['pn_line_id'])
    async def unavailable(*args):raise AssertionError('No duplicate API')
    monkeypatch.setattr(svc,'scan_batch',unavailable)
    assert (await add_warehouse_scan(store,svc,key,raw))['duplicate']
    store.delete_scan(key,added['scan']['id'])
    assert not store.get(key)['pn_bindings']
    with pytest.raises(WarehouseError) as error:await add_warehouse_scan(store,svc,key,raw)
    assert error.value.code=='pn_selection_required'


@pytest.mark.asyncio
async def test_pn_receipt_checks_api_status_and_quantity_always(store,svc):
    d=create(store);line=d['lines'][0]['pn_line_id']
    result=await add_warehouse_scan(store,svc,d['id'],code('EMITTEDQ100'),pn_line_id=line)
    assert result['rejected'] and not store.get(d['id'])['scans']
    assert not (await check_document(store,svc,d['id']))['can_complete']


def test_pn_receipt_http_admin_import_and_selection(clients,store):
    admin,worker=clients;headers={'X-Admin-Key':'test-admin'}
    files={'file':('receipt.xlsx',make_xlsx({'Товары':[['PN','Кол-во'],['PN-1',100]]}))}
    data={'org_inn':ORG,'document_number':'RF-001','document_date':'2026-12-02'}
    assert worker.post('/api/admin/warehouse/pn-receipts',data=data,files=files).status_code==403
    response=admin.post('/api/admin/warehouse/pn-receipts',headers=headers,data=data,files=files)
    assert response.status_code==200,response.text
    doc=response.json();key=doc['id'];line=doc['lines'][0]['pn_line_id']
    assert admin.post('/api/admin/warehouse/documents/'+key+'/start',headers=headers).status_code==200
    path='/api/warehouse/documents/'+key
    assert worker.post(path+'/scans',json={'code':code()}).json()['code']=='pn_selection_required'
    assert worker.post(path+'/scans',json={'code':code(),'pn_line_id':line}).status_code==200
    assert worker.post(path+'/check').json()['can_complete']
    assert worker.post(path+'/complete').json()['status']=='completed'


@pytest.mark.asyncio
async def test_pn_receipt_api_failure_never_adds_scan(store,svc,monkeypatch):
    d=create(store)
    async def unavailable(*args):raise RuntimeError('API unavailable')
    monkeypatch.setattr(svc,'scan_batch',unavailable)
    with pytest.raises(WarehouseError) as failure:
        await add_warehouse_scan(store,svc,d['id'],code(),pn_line_id=d['lines'][0]['pn_line_id'])
    assert failure.value.code=='scan_verification_unavailable'
    assert not store.get(d['id'])['scans']
    assert not store.get(d['id'])['scan_rejection']


@pytest.mark.asyncio
async def test_pn_receipt_parallel_scans_cannot_overfill(store,svc):
    d=create(store);line=d['lines'][0]['pn_line_id']
    await asyncio.gather(*[add_warehouse_scan(store,svc,d['id'],code(serial),pn_line_id=line)
                          for serial in ['INTRODUCEDQ80A','INTRODUCEDQ80B']],return_exceptions=True)
    saved=store.get(d['id'])
    assert len(saved['scans'])==1
    assert sum(scan['validation']['quantity'] for scan in saved['scans'])==80
