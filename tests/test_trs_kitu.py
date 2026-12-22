import xml.etree.ElementTree as ET
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from accounting_export import collect, xml_bytes, ExportError
from kitu import Batches
from warehouse_store import WarehouseStore


BOX = '000000000100000000000001'
ORG = BOX[:10]
CODES = ['010464063834521821' + str(i).zfill(20) for i in range(10)]


def setup_export(tmp_path):
    store = WarehouseStore(tmp_path/'warehouse.sqlite')
    boxes = Batches(lambda: store, lambda: None, lambda: True)
    boxes.init()
    service = SimpleNamespace(tokens={ORG:'token'}, _org_token=lambda inn:'token')
    service.client = SimpleNamespace(product_info=AsyncMock(return_value=[]),
                                     short_info=AsyncMock(return_value=[]))
    return store, boxes, service


@pytest.mark.asyncio
@pytest.mark.parametrize('local,overlap', [(True, False), (True, True), (False, True)])
async def test_kitu_inventory(tmp_path, local, overlap):
    store, boxes, service = setup_export(tmp_path)
    if local:
        key = boxes.draft(['one.xls'], dict(participantId=ORG, aggregationUnits=[
            dict(unitSerialNumber=BOX, sntins=CODES)]))
        boxes.queue(key)
        boxes.change(key, 'queued', 'done')
    rows = [dict(requestedCis=BOX)]
    if overlap:
        rows.extend(dict(requestedCis=c, declaration=dict(declarationRegNumber='DT')) for c in CODES)
    async def info(codes, token):
        if codes == [BOX]:
            assert not local
            return [dict(cisInfo=dict(cis=BOX, child=CODES, status='INTRODUCED'))]
        assert sorted(codes) == CODES
        return [dict(cisInfo=dict(cis=c, status='INTRODUCED', ownerInn=ORG, quantityInPack=150))
                for c in reversed(codes)]
    service.client.info = info
    inventory, scans, _ = await collect(store, service, [ORG], [28],
        inventory_client=SimpleNamespace(owned=AsyncMock(return_value=rows)))
    assert not scans
    for full in (False, True):
        root = ET.fromstring(xml_bytes('Inventory', inventory, 'test', '2026-12-22', full))
        assert [x.text for x in root.findall('Item/Code')] == CODES
        assert sum(int(x.text) for x in root.findall('Item/QuantityInPack')) == 1500
        if overlap:
            assert all(x.text == 'DT' for x in root.findall('Item/DeclarationNumber'))


@pytest.mark.asyncio
async def test_unknown_box_never_publishes_empty_inventory(tmp_path):
    store, _, service = setup_export(tmp_path)
    service.client.info = AsyncMock(return_value=[])
    with pytest.raises(ExportError, match='КИТУ'):
        await collect(store, service, [ORG], [28],
                      inventory_client=SimpleNamespace(owned=AsyncMock(return_value=[dict(requestedCis=BOX)])))
