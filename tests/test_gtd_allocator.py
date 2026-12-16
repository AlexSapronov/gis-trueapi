import unittest
import tempfile
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from shipment_bulk import import_bulk, REQUIRED
from warehouse_excel import make_xlsx
from warehouse_store import WarehouseStore
from warehouse_gtd import GtdAllocator


def group(qty, good='1', sender='A', recipient='B'):
    return dict(number='WAREHOUSE', org_inn=sender, recipient_inn=recipient,
                lines=[dict(good_id=good, gtin='GTIN', quantity=qty)])


def row(qty, number='ACCOUNTING', good='1', sender='A', recipient='B', position=1, declaration=None):
    return dict(number=number, from_inn=sender, to_inn=recipient, good_id=good,
                quantity=qty, declaration=declaration or number, source_sheet='Sheet', source_row=position+1, position=position)


class GtdAllocatorTests(unittest.TestCase):
    def test_many_accounting_rows_to_one_task(self):
        pool = GtdAllocator([row(30, 'A1', position=1, declaration='D1'),
                             row(70, 'A1', position=2, declaration='D2')])
        result, taken = pool.plan(group(100))
        self.assertEqual(result['state'], 'ready')
        self.assertEqual([r['quantity'] for r in result['rows']], [30,70])
        pool.commit(taken)
        self.assertEqual(pool.remaining, [0,0])

    def test_allocator_refuses_to_combine_different_accounting_numbers(self):
        pool = GtdAllocator([row(40, 'A1'), row(60, 'A2', position=2)])
        result, taken = pool.plan(group(100))
        self.assertEqual(result['state'], 'invalid')
        self.assertEqual(taken, [])

    def test_one_accounting_row_to_many_tasks_without_double_use(self):
        pool = GtdAllocator([row(100)])
        first, taken = pool.plan(group(40)); pool.commit(taken)
        second, taken = pool.plan(group(60)); pool.commit(taken)
        self.assertEqual([first['rows'][0]['quantity'],second['rows'][0]['quantity']], [40,60])
        self.assertNotEqual(pool.plan(group(1))[0]['state'], 'ready')

    def test_failed_plan_does_not_consume_any_goods(self):
        pool = GtdAllocator([row(100)])
        task = group(100)
        task['lines'].append(dict(good_id='missing', gtin='OTHER', quantity=1))
        result, taken = pool.plan(task)
        self.assertNotEqual(result['state'], 'ready')
        self.assertEqual(taken, [])
        self.assertEqual(pool.remaining, [100])
        self.assertEqual(pool.plan(group(100))[0]['state'], 'ready')

    def test_sender_recipient_and_good_must_match(self):
        for bad in [group(10,sender='X'),group(10,recipient='X'),group(10,good='X')]:
            self.assertNotEqual(GtdAllocator([row(100)]).plan(bad)[0]['state'], 'ready')

    def test_bulk_import_shares_one_row_and_reimport_is_stable(self):
        with tempfile.TemporaryDirectory() as directory:
            store = WarehouseStore(Path(directory) / 'warehouse.sqlite3')
            gtin = '04646063126927'
            source = make_xlsx({'Export': [REQUIRED,
                [1,10,'PART',40,'W1',gtin,'Да','0000000001','1234567890'],
                [2,10,'PART',60,'W2',gtin,'Да','0000000001','1234567890']]})
            customs = make_xlsx({'Customs': [
                ['Number','FromINN','ToINN','GoodId','Amount','Declaration'],
                ['BUH-99','0000000001','1234567890',10,100,'DT-1']]})
            org = SimpleNamespace(inn='0000000001', name='Our company')
            with patch('shipment_bulk.registry.get', return_value=org):
                report = import_bulk(store, source, customs)
                self.assertEqual(report['counts']['created'], 2, report)
                self.assertEqual([r['accounting_links'][0]['number'] for r in report['results']], ['BUH-99','BUH-99'])
                self.assertEqual([r['accounting_links'][0]['quantity'] for r in report['results']], [40,60])
                saved = store.get_bulk_report(report['report_url'].rsplit('/',1)[1])
                self.assertEqual(saved['results'], report['results'])
                ids = [r['document_id'] for r in report['results']]
                self.assertEqual([store.get(i)['gtd_rows'][0]['quantity'] for i in ids], [40,60])
                report = import_bulk(store, source, customs)
                self.assertEqual(report['counts']['unchanged'], 2, report)


if __name__ == '__main__': unittest.main()
