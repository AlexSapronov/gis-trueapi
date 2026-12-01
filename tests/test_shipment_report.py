import io
import tempfile
import unittest
from pathlib import Path

import openpyxl

from shipment_report import export_report, report_sheets
from warehouse_store import WarehouseStore


class ShipmentReportTests(unittest.TestCase):
    def test_three_tabs_clients_deduplicated_and_only_real_tasks_linked(self):
        common = dict(recipient_name='=Клиент', recipient_inn='0123456789', org_inn='0000000001',
            marking_policy=dict(action='clarify', warning='Уточните у менеджера'))
        report = {'results': [
            dict(common, number='AB123', invoice_id='1', document_id='d1', status='created', gtd_state='ready',
                 accounting_links=[dict(number='BUH-100',good_id='10',declaration='DT-1',quantity=30),
                                   dict(number='BUH-200',good_id='10',declaration='DT-2',quantity=70)]),
            dict(common, number='CD456', invoice_id='2', document_id='d2', status='unchanged', gtd_state='pending',
                 gtd_message='Ожидается бухгалтерская накладная'),
            dict(common, number='SKIP', invoice_id='3', status='skipped', gtd_state='none'),
        ]}
        report['xml_ready_shipments'] = [report['results'][0]]
        book = openpyxl.load_workbook(io.BytesIO(export_report(report)))
        self.assertEqual(book.sheetnames, ['Уточнить действия с КМ','Готовы к XML УПД','Ожидают бухнакладных'])
        first, links, missing = book.worksheets
        self.assertEqual(first.max_row,2)
        self.assertEqual(first['A2'].value,'=Клиент')
        self.assertEqual(first['A2'].data_type,'s')
        self.assertEqual(first['B2'].value,'0123456789')
        self.assertEqual(links.max_row,3)
        self.assertEqual([links.cell(i,1).value for i in [2,3]], ['BUH-100','BUH-200'])
        self.assertEqual([links.cell(i,9).value for i in [2,3]], [30,70])
        self.assertEqual(missing['A2'].value,'CD456')
        self.assertEqual(missing.max_row,2)

    def test_client_list_excludes_unmarked_unknown_failed_and_uncreated_shipments(self):
        def entry(inn, **fields):
            return dict(recipient_name='Клиент '+inn,recipient_inn=inn,
                        marking_policy={'action':'clarify','warning':'Уточните действие'}, **fields)
        result = {'results':[
            entry('1',status='skipped',has_marked_goods=False),
            entry('2',status='error',has_marked_goods=True),
            entry('3',status='created',has_marked_goods=True),
            entry('4',status='updated',document_id='existing-now-unmarked',has_marked_goods=False),
            entry('5',status='created',document_id='new',has_marked_goods=True),
            entry('6',status='updated',document_id='updated',has_marked_goods=True),
            entry('7',status='unchanged',document_id='unchanged'),
            entry('8',status='error',document_id='old-task',has_marked_goods=True),
            entry('9',status='skipped',document_id='old-task',has_marked_goods=False),
        ]}
        rows = report_sheets(result)['Уточнить действия с КМ']
        self.assertEqual([r[1] for r in rows[1:]],['5','6','7'])
        book = openpyxl.load_workbook(io.BytesIO(export_report(result)))
        self.assertEqual(book.worksheets[0].max_row,4)

    def test_saved_snapshot_survives_restart_and_missing_id_is_rejected(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory)/'test.sqlite3'
            report = {'results':[]}
            report_id = WarehouseStore(path).save_bulk_report(report)
            self.assertEqual(WarehouseStore(path).get_bulk_report(report_id), report)
            self.assertEqual(len(report_sheets(report)),3)
            with self.assertRaisesRegex(Exception,'не найден'):
                WarehouseStore(path).get_bulk_report('missing')


if __name__ == '__main__': unittest.main()
