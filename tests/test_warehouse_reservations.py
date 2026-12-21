from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
import json

from test_warehouse import store, svc, document, code, scan_data, ORG, ORG2, workbook
from warehouse_store import WarehouseStore, WarehouseError
from warehouse_excel import import_xlsx
from warehouse_service import add_warehouse_scan, check_document


def test_two_devices_cannot_reserve_one_package_for_different_shipments(store):
    docs=[document(store),document(store)]
    def scan(doc):
        try:
            return WarehouseStore(store.path).add_scan(doc['id'],scan_data(code()))
        except WarehouseError as exc:
            return exc.code
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(scan,docs))
    assert sum(isinstance(item,dict) for item in results)==1
    assert 'scan_reserved' in results
    assert sum(len(store.get(doc['id'])['scans']) for doc in docs)==1


def test_receipt_and_other_organization_do_not_conflict(store):
    shipment=document(store)
    store.add_scan(shipment['id'],scan_data(code()))
    receipt=document(store,'receipt')
    store.add_scan(receipt['id'],scan_data(code()))
    other=store.create(*import_xlsx(workbook(org=ORG2),'shipment'))
    store.start(other['id'])
    assert not store.add_scan(other['id'],scan_data(code()))['duplicate']


def test_delete_scan_releases_reservation_and_restore_rechecks(store):
    first,second=document(store),document(store)
    scan=store.add_scan(first['id'],scan_data(code()))['scan']
    store.delete_scan(first['id'],scan['id'])
    store.add_scan(second['id'],scan_data(code()))
    current=store.get(second['id'])
    store.delete(second['id'],current['version'],current['revision'])
    store.add_scan(first['id'],scan_data(code()))
    deleted=store.get(second['id'],include_deleted=True)
    with pytest.raises(WarehouseError,match='закреплена'):
        store.restore(second['id'],deleted['version'],deleted['revision'])
    assert store.get(second['id'],include_deleted=True)['deleted_at']


@pytest.mark.asyncio
async def test_handoff_keeps_reservation_but_shipping_releases_it(store,svc):
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    first,second=document(store),document(store)
    store.add_scan(first['id'],scan_data(code()))
    current=await check_document(store,svc,first['id'])
    current=store.complete(first['id'])
    with pytest.raises(WarehouseError):
        store.add_scan(second['id'],scan_data(code()))
    store.set_shipped(first['id'],current['version'],current['revision'],True)
    store.add_scan(second['id'],scan_data(code()))
    shipped=store.get(first['id'])
    with pytest.raises(WarehouseError):
        store.set_shipped(first['id'],shipped['version'],shipped['revision'],False)
    assert store.get(first['id'])['shipped_at']


@pytest.mark.asyncio
@pytest.mark.parametrize('category',['timeout','api_unavailable','rate_limit','token_invalid','api_error'])
async def test_api_failure_keeps_scan_retryable_without_quarantine(store,svc,category):
    doc=document(store)
    store.set_check_on_scan(doc['id'],True)
    async def unavailable(*args):
        return [SimpleNamespace(error_category=category,api_checked=True,raw_api={},
            status=None,owner_inn=None,owner_name=None,quantity_in_pack=None,
            error_message='ЧЗ недоступен',as_dict=lambda **kwargs:{})]
    svc.scan_batch=unavailable
    with pytest.raises(WarehouseError) as failure:
        await add_warehouse_scan(store,svc,doc['id'],code())
    assert failure.value.status==503 and failure.value.code=='scan_verification_unavailable'
    current=store.get(doc['id'])
    assert not current['scan_rejection'] and not current['scans']


@pytest.mark.asyncio
async def test_timeout_does_not_require_physical_isolation(store,svc):
    doc=document(store)
    store.set_check_on_scan(doc['id'],True)
    async def timeout(*args):raise TimeoutError()
    svc.scan_batch=timeout
    with pytest.raises(WarehouseError) as failure:
        await add_warehouse_scan(store,svc,doc['id'],code())
    assert failure.value.code=='scan_verification_unavailable'
    assert not store.get(doc['id'])['scan_rejection']


def test_archived_and_split_packages_remain_reserved(store):
    first,second=document(store),document(store)
    scan=store.add_scan(first['id'],scan_data(code()))['scan']
    new=scan_data(code('INTRODUCEDQ40NEW'))
    with store.connection(True) as c:
        c.execute('UPDATE warehouse_documents SET archived_at=? WHERE id=?',('2026-12-06',first['id']))
        c.execute('''INSERT INTO warehouse_splits
            (id,document_id,source_scan_id,request_id,source_cis,parts,expected_codes,state,created_at,updated_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)''',('split',first['id'],scan['id'],'request',scan['cis'],'[40]',
                json.dumps([{'cis':new['cis'],'quantity':40}]),'ready_to_rescan','now','now'))
        c.execute('DELETE FROM warehouse_scans WHERE id=?',(scan['id'],))
    for raw in (code(),new['raw_code']):
        with pytest.raises(WarehouseError) as error:
            store.add_scan(second['id'],scan_data(raw))
        assert error.value.code=='scan_reserved'


@pytest.mark.asyncio
async def test_preexisting_conflicting_data_cannot_be_completed(store,svc):
    first,second=document(store),document(store)
    store.add_scan(first['id'],scan_data(code()))
    checked=await check_document(store,svc,first['id'])
    # Simulate data written by a release predating reservations.
    with store.connection(True) as c:
        c.execute('''INSERT INTO warehouse_scans SELECT 'legacy',?,cis,raw_code,full_code,gtin,has_crypto,scanned_at
            FROM warehouse_scans WHERE document_id=?''',(second['id'],first['id']))
    with pytest.raises(WarehouseError,match='закреплена'):
        store.complete(first['id'])
    with pytest.raises(WarehouseError,match='закреплена'):
        await check_document(store,svc,second['id'])
    assert len(store.get(first['id'])['scans'])==len(store.get(second['id'])['scans'])==1
