"""Marking-default imports and HTTP boundaries, runnable without the pytest runner."""
import io
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import openpyxl
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config import settings
from marking_policy import parse_policies
from warehouse_routes import install_warehouse
from warehouse_store import WarehouseError, WarehouseStore


def workbook(rows, title='ALL', extra=False):
    book = openpyxl.Workbook()
    book.active.title = title
    for row in rows:
        book.active.append(row)
    if extra:
        # Department data must not override the summary, even when contradictory.
        sheet = book.create_sheet('Отдел')
        sheet.append(['ИНН', 'Действия с КМ'])
        sheet.append(['1234567890', 'Вывод'])
    output = io.BytesIO()
    book.save(output)
    book.close()
    return output.getvalue()


def policies(rows):
    return workbook([['ИНН ЮЛ клиента', 'ПЛ']] + rows)


class MarkingPolicyTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / 'warehouse.db'
        self.store = WarehouseStore(self.path)

    def shipment(self, inn='1234567890', kind='shipment'):
        return self.store.create(dict(kind=kind, number='1', date='2026-11-30', org_inn='0000000001',
                                      org_name='Test', recipient_inn=inn, strict_owner=False),
                                 [dict(gtin='04640638345218', pn='TEST', pn_source='excel', quantity=1)], [])

    def test_summary_precedes_department_notes(self):
        data = workbook([['ИНН ЮЛ клиента', 'ПЛ'], ['1234567890', 'Передача']], extra=True)
        sheet, rows, duplicate_count = parse_policies(data)
        self.assertEqual((sheet, rows[0]['action'], duplicate_count), ('ALL', 'transfer', 0))

    def test_leading_zeroes_multiline_and_duplicates(self):
        _, rows, duplicates = parse_policies(policies([[276123539, 'Вывод'],
             ['7734536302\n7730126680', 'Передача'], ['0276123539', 'Вывод из оборота']]))
        self.assertEqual({r['inn'] for r in rows}, {'0276123539', '7734536302', '7730126680'})
        self.assertEqual(duplicates, 1)

    def test_plain_single_sheet_and_unresolved_action(self):
        _, rows, _ = parse_policies(workbook([['ИНН', 'Действия с КМ'], ['1234567890', 'Пока под вопросом']], title='Клиенты'))
        self.assertEqual(rows[0]['action'], 'clarify')

    def test_invalid_imports_are_atomic(self):
        self.store.import_marking_policies(policies([['1234567890', 'Передача']]), 'old.xlsx')
        for data in [b'bad zip', policies([]), policies([['bad', 'Вывод']]),
                     policies([['1234567890', '=A2']]),
                     policies([['1234567890', 'Передача'], ['1234567890', 'Вывод']]),
                     policies([['1234567890', 'Вывод'], [None, 'Передача']])]:
            with self.subTest(size=len(data)), self.assertRaises(WarehouseError):
                self.store.import_marking_policies(data, 'bad.xlsx')
            self.assertEqual(self.store.marking_policy_summary()['last_import']['filename'], 'old.xlsx')
            self.assertEqual(self.shipment()['marking_policy']['action'], 'transfer')

    def test_replacement_applies_to_existing_documents_and_survives_restart(self):
        doc = self.shipment()
        self.assertIn('Уточните у менеджера', doc['marking_policy']['warning'])
        self.store.import_marking_policies(policies([['1234567890', 'Вывод']]), 'one.xlsx')
        self.assertEqual(self.store.get(doc['id'])['marking_policy']['action'], 'withdraw')
        self.assertEqual(self.store.list(kind='shipment', admin=True)[0]['marking_policy']['action'], 'withdraw')
        self.store.import_marking_policies(policies([['9999999999', 'Передача']]), 'two.xlsx')
        restarted = WarehouseStore(self.path)
        self.assertFalse(restarted.get(doc['id'])['marking_policy']['found'])
        self.assertEqual(restarted.marking_policy_summary()['count'], 1)
        self.assertEqual(restarted.marking_policy_summary()['last_import']['revision'], 2)

    def test_unresolved_known_inn_and_receipts(self):
        self.store.import_marking_policies(policies([['1234567890', '-']]), 'pending.xlsx')
        policy = self.shipment()['marking_policy']
        self.assertTrue(policy['found'])
        self.assertIn('не согласовано', policy['warning'])
        self.assertIsNone(self.shipment(kind='receipt')['marking_policy'])

    def test_http_upload_auth_and_feedback(self):
        app = FastAPI()
        install_warehouse(app, lambda: None, lambda: self.store, None)
        with patch.object(settings, 'admin_key', 'test-admin'), TestClient(app) as client:
            url = '/api/admin/warehouse/marking-policies'
            self.assertEqual(client.get(url).status_code, 403)
            content = policies([['1234567890', 'Передача']])
            self.assertEqual(client.post(url, files={'file': ('a.xlsx', content)}).status_code, 403)
            headers = {'X-Admin-Key': 'test-admin'}
            result = client.post(url, files={'file': ('a.xlsx', content)}, headers=headers)
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()['count'], 1)
            self.assertEqual(client.get(url, headers=headers).json()['last_import']['sheet'], 'ALL')
            self.assertEqual(client.post(url, files={'file': ('a.xls', content)}, headers=headers).status_code, 422)
            self.assertEqual(client.post(url, files={'file': ('a.xlsx', b'bad')}, headers=headers).status_code, 422)


if __name__ == '__main__':
    unittest.main()
