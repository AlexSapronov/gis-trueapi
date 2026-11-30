import asyncio
import tempfile
from types import SimpleNamespace
from warehouse_service import shipment_results
import unittest
from pathlib import Path
from warehouse_store import WarehouseStore, WarehouseError
from warehouse_excel import make_xlsx, import_xlsx, scan_data


class PnConfirmationTests(unittest.TestCase):
    def test_explicit_confirmation_preserves_code_and_survives_restart(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'warehouse.sqlite3'
            store = WarehouseStore(path)
            expected, actual = '04646063126927', '04646063126934'
            content = make_xlsx({'Документ': [('Поле','Значение'),('Номер документа','PN-1'),
                ('Дата документа','2026-11-30'),('ИНН организации','0000000001'),
                ('Получатель','Клиент'),('ИНН получателя','1234567890')],
                'Товары': [('PN','GTIN','Количество'),('PART-1',expected,100)]})
            doc = store.create(*import_xlsx(content, 'shipment'))
            store.start(doc['id'])
            scan = scan_data('01'+actual+'21INTRODUCEDQ100\x1d91EE12\x1d92ABCDcrypto+/=')
            with self.assertRaises(WarehouseError):
                store.add_scan(doc['id'], scan)
            with self.assertRaises(WarehouseError):
                store.add_scan(doc['id'], scan, expected, False)
            store.add_scan(doc['id'], scan, expected, True)
            saved = WarehouseStore(path).get(doc['id'])['scans'][0]
            self.assertEqual(saved['gtin'], actual)
            self.assertEqual(saved['document_gtin'], expected)
            self.assertEqual(saved['confirmed_pn'], 'PART-1')
            self.assertEqual(saved['raw_code'], scan['raw_code'])
            self.assertTrue(store.add_scan(doc['id'], scan, expected, True)['duplicate'])

    def test_quantity_uses_confirmed_pn_but_trueapi_checks_actual_gtin(self):
        expected, actual = '04646063126927', '04646063126934'
        result = SimpleNamespace(error_category=None, api_checked=True, owner_inn='0000000001',
            owner_name='Организация', raw_api={'gtin': actual}, status='INTRODUCED', quantity_in_pack=100,
            as_dict=lambda **kwargs: {})
        class Service:
            tokens = SimpleNamespace(has=lambda inn: False)
            async def scan_batch(self, codes, inn):
                return [result]
        doc = dict(org_inn='0000000001', strict_owner=True, kind='shipment', gtd_required=False,
            lines=[dict(gtin=expected, pn='PART-1', quantity=100)],
            scans=[dict(id='s1', cis='actual-code', raw_code='actual-code', gtin=actual,
                document_gtin=expected, confirmed_pn='PART-1', has_crypto=True, scanned_at='2026-11-30')])
        checked, _ = asyncio.run(shipment_results(Service(), doc))
        self.assertTrue(checked['ok'], checked)
        self.assertEqual(checked['rows'][0]['actual'], 100)
        self.assertEqual(checked['codes'][0]['gtin'], actual)
        result.raw_api = {'gtin': expected}
        checked, _ = asyncio.run(shipment_results(Service(), doc))
        self.assertFalse(checked['ok'])


if __name__ == '__main__':
    unittest.main()
