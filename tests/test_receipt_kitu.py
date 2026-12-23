from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

import warehouse_mobile
from kitu import Batches
from warehouse_excel import scan_data
from warehouse_pn_receipt import check_pn_receipt
from warehouse_service import add_warehouse_scan, receipt_results
from warehouse_store import WarehouseError, WarehouseStore


NUMBER = '000000000100000000000001'
GTIN = '04640638345218'
CODES = ['01'+GTIN+'21'+str(i).zfill(20) for i in range(10)]


def setup_receipt(tmp_path, pn=False, limit=1500):
    store = WarehouseStore(tmp_path/'receipt.sqlite')
    warehouse_mobile.initialize(store)
    batches = Batches(lambda:store, lambda:None, lambda:True)
    batches.init()
    key = batches.draft(['one.xls'], dict(participantId=NUMBER[:10], aggregationUnits=[
        dict(unitSerialNumber=NUMBER, sntins=CODES)]))
    batches.queue(key)
    batches.change(key, 'queued', 'done')
    header = dict(kind='receipt', number='A1', date='2026-12-22', org_inn='0000000001',
                  org_name='Test', receipt_mode='pn' if pn else 'codes')
    expected = [dict(scan_data(c+'\x1d91EE12\x1d92ABCcrypto'), quantity=150) for c in CODES]
    doc = store.create(header, [dict(pn='PN-1', quantity=limit, gtin=GTIN, pn_source='excel')],
                       [] if pn else expected)
    doc = store.start(doc['id'])
    if not pn:
        with store.connection(True) as db:
            db.execute('UPDATE warehouse_documents SET check_on_scan=0')
    info = AsyncMock(return_value=[dict(cisInfo=dict(cis=NUMBER, status='INTRODUCED', child=CODES))])
    item = SimpleNamespace(raw_api={'gtin':GTIN}, error_category=None, api_checked=True,
                           owner_inn=NUMBER[:10],owner_name='Test',status='INTRODUCED',quantity_in_pack=150)
    service = SimpleNamespace(client=SimpleNamespace(info=info), _org_token=lambda inn:'token',
                              scan_batch=AsyncMock(return_value=[item]*10))
    return store, service, store.get(doc['id'])


@pytest.mark.asyncio
async def test_transport_mobile_receipt(tmp_path):
    store, svc, doc = setup_receipt(tmp_path)
    key = doc['id']
    ctx = warehouse_mobile.ScanRequest(str(uuid4()), 'terminal', 'fingerprint', key,
                                       'receipt', doc['version'], doc['revision'])
    token = warehouse_mobile.current_scan.set(ctx)
    try:
        result = await add_warehouse_scan(store, svc, key, ']C0'+NUMBER)
        assert result['added'] == 10 and result['quantity'] == 1500
        assert result['mobile']['quantity'] == 1500
        with pytest.raises(warehouse_mobile.ReplayScan) as replay:
            await add_warehouse_scan(store, svc, key, NUMBER)
        assert replay.value.result == result
    finally:
        warehouse_mobile.current_scan.reset(token)
    saved = store.get(key)
    assert result['mobile']['version'] == saved['version']
    assert len(saved['scans']) == 10 and receipt_results(saved)['ok']
    assert all(not s['has_crypto'] and s['validation']['kitu']==NUMBER for s in saved['scans'])
    assert (await add_warehouse_scan(store, svc, key, NUMBER))['duplicate']


@pytest.mark.asyncio
async def test_changed_contents_and_partial_overlap(tmp_path):
    store, svc, doc = setup_receipt(tmp_path)
    key = doc['id']
    svc.client.info.return_value[0]['cisInfo']['child'] = CODES[:-1]
    with pytest.raises(WarehouseError, match='состав'):
        await add_warehouse_scan(store, svc, key, NUMBER)
    assert not store.get(key)['scans']
    store.add_scan(key, scan_data(doc['expected'][0]['full_code']))
    with pytest.raises(WarehouseError, match='уже есть'):
        await add_warehouse_scan(store, svc, key, NUMBER)
    assert len(store.get(key)['scans']) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize('limit', [1499, 1500])
async def test_transport_pn_atomic(tmp_path, limit):
    store, svc, doc = setup_receipt(tmp_path, True, limit)
    key = doc['id']
    with pytest.raises(WarehouseError, match='Выберите PN'):
        await add_warehouse_scan(store, svc, key, NUMBER)
    op = add_warehouse_scan(store, svc, key, NUMBER, pn_line_id=doc['lines'][0]['pn_line_id'])
    if limit < 1500:
        with pytest.raises(WarehouseError, match='превышает'):
            await op
        assert not store.get(key)['scans']
    else:
        assert (await op)['added']==10
        assert (await check_pn_receipt(svc, store.get(key)))['ok']
    with store.connection() as db:
        assert db.execute('SELECT count(*) FROM warehouse_receipt_trs').fetchone()[0] == (10 if limit==1500 else 0)


@pytest.mark.asyncio
async def test_live_check_and_unknown_number(tmp_path):
    store, svc, doc = setup_receipt(tmp_path)
    svc.tokens = SimpleNamespace(has=lambda inn:False)
    item = svc.scan_batch.return_value[0]
    item.as_dict = lambda **kwargs: dict(raw_api=item.raw_api)
    with pytest.raises(WarehouseError, match='не найден'):
        await add_warehouse_scan(store, svc, doc['id'], '9'*24)
    item.quantity_in_pack = 149
    with pytest.raises(WarehouseError, match='Количество ЧЗ'):
        await add_warehouse_scan(store, svc, doc['id'], NUMBER, live_check=True)
    assert not store.get(doc['id'])['scans']
    item.quantity_in_pack = 150
    assert (await add_warehouse_scan(store, svc, doc['id'], NUMBER, live_check=True))['added']==10


@pytest.mark.asyncio
async def test_transport_parent_fallback(tmp_path):
    store, svc, doc = setup_receipt(tmp_path)
    parent = [dict(cisInfo=dict(cis=NUMBER, status='FORMED'))]
    rows = [dict(cisInfo=dict(cis=c, status='INTRODUCED', parent=NUMBER)) for c in reversed(CODES)]
    svc.client.info.side_effect = [parent, rows[:-1], parent, rows]
    with pytest.raises(WarehouseError, match='состав'):
        await add_warehouse_scan(store, svc, doc['id'], NUMBER)
    assert not store.get(doc['id'])['scans']
    assert (await add_warehouse_scan(store, svc, doc['id'], NUMBER))['added']==10


@pytest.mark.asyncio
@pytest.mark.parametrize('missing', [[], [{'errorCode': 'NOT_FOUND'}], [{'requestedCis': NUMBER, 'errorCode': 'NOT_FOUND'}],
                                     [{'cisInfo': {'cis': NUMBER}}]])
async def test_box_hidden_from_receiver_requires_all_links(tmp_path, missing):
    store, svc, doc = setup_receipt(tmp_path)
    rows = [dict(cisInfo=dict(cis=c, status='INTRODUCED', parent=NUMBER)) for c in CODES]
    conflict = [*rows[:-1], dict(cisInfo=dict(cis=CODES[-1], status='INTRODUCED', parent='other'))]
    svc.client.info.side_effect = [missing, conflict, missing, rows]
    with pytest.raises(WarehouseError, match='9 из 10'):
        await add_warehouse_scan(store, svc, doc['id'], NUMBER)
    assert not store.get(doc['id'])['scans']
    assert (await add_warehouse_scan(store, svc, doc['id'], NUMBER))['added'] == 10


@pytest.mark.asyncio
async def test_dissolved_kitu_never_falls_back(tmp_path):
    store, svc, doc = setup_receipt(tmp_path)
    svc.client.info.return_value = [dict(cisInfo=dict(cis=NUMBER, status='DISAGGREGATION'))]
    with pytest.raises(WarehouseError, match='DISAGGREGATION'):
        await add_warehouse_scan(store, svc, doc['id'], NUMBER)
    svc.client.info.assert_awaited_once()
    assert not store.get(doc['id'])['scans']


def shipment(store, plan=1500, number='S1', gtin=GTIN):
    header = dict(kind='shipment', number=number, date='2026-12-23', org_inn=NUMBER[:10],
                  org_name='Test', recipient_inn='1234567890', recipient_name='Buyer', strict_owner=True)
    doc = store.create(header, [dict(pn='PN-1', quantity=plan, gtin=gtin, pn_source='excel')], [])
    return store.start(doc['id'])['id']


def sales_service(svc):
    svc.tokens = SimpleNamespace(has=lambda inn:False)
    item = svc.scan_batch.return_value[0]
    item.as_dict = lambda **kwargs: dict(raw_api=item.raw_api)
    return svc


@pytest.mark.asyncio
async def test_ship_kitu(tmp_path):
    store, svc, _ = setup_receipt(tmp_path)
    sales_service(svc)
    key = shipment(store)
    response = await add_warehouse_scan(store, svc, key, NUMBER)
    assert response['added'] == 10 and response['quantity'] == 1500
    doc = store.get(key)
    assert len(doc['scans']) == 10
    assert all(s['validation']['kitu'] == NUMBER and not s['has_crypto'] for s in doc['scans'])
    assert doc['result']['ok']
    assert (await add_warehouse_scan(store, svc, key, NUMBER))['duplicate']
    other = shipment(store, number='S2')
    with pytest.raises(WarehouseError, match='закреплена'):
        await add_warehouse_scan(store, svc, other, NUMBER)
    assert not store.get(other)['scans']


@pytest.mark.asyncio
async def test_ship_kitu_overflow_and_late_conflict(tmp_path):
    store, svc, _ = setup_receipt(tmp_path)
    sales_service(svc)
    key = shipment(store, 1499)
    with pytest.raises(WarehouseError, match='превышает'):
        await add_warehouse_scan(store, svc, key, NUMBER)
    assert not store.get(key)['scans']
    store.add_scan(key, scan_data(CODES[-1]+'\x1d93abcd'), checked_version=store.get(key)['version'])
    other = shipment(store, number='S2')
    with pytest.raises(WarehouseError, match='закреплена'):
        await add_warehouse_scan(store, svc, other, NUMBER)
    assert not store.get(other)['scans']
    with pytest.raises(WarehouseError, match='уже есть'):
        await add_warehouse_scan(store, svc, key, NUMBER)


@pytest.mark.asyncio
async def test_ship_kitu_mobile_bcib_and_recheck(tmp_path):
    from accounting_export import collect_scans, utc_now
    from warehouse_service import check_document
    store, svc, _ = setup_receipt(tmp_path)
    sales_service(svc)
    key = shipment(store)
    with store.connection(True) as db:
        db.execute('INSERT INTO warehouse_shipment_sources VALUES(?,?,?)', (NUMBER[:10], '1234567', key))
    doc = store.get(key)
    ctx = warehouse_mobile.ScanRequest(str(uuid4()), 'terminal', 'fingerprint', key,
                                       'shipment', doc['version'], doc['revision'])
    token = warehouse_mobile.current_scan.set(ctx)
    try:
        result = await add_warehouse_scan(store, svc, key, NUMBER)
        assert result['mobile']['quantity'] == 1500
        with pytest.raises(warehouse_mobile.ReplayScan):
            await add_warehouse_scan(store, svc, key, NUMBER)
    finally:
        warehouse_mobile.current_scan.reset(token)
    rows, _ = await collect_scans(store, utc_now())
    assert sorted(row['Code'] for row in rows) == CODES
    assert all(row['QuantityInPack'] == 150 for row in rows)
    svc.client.info.return_value[0]['cisInfo']['child'] = CODES[:-1]
    with pytest.raises(WarehouseError, match='Состав'):
        await check_document(store, svc, key)
    assert not store.get(key)['can_complete']
