import sqlite3
import unittest
from datetime import date

from warehouse_history import history


class WarehouseHistoryTest(unittest.TestCase):
    def setUp(self):
        self.db = sqlite3.connect(':memory:')
        self.addCleanup(self.db.close)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            CREATE TABLE warehouse_documents(id,number,date,org_name,recipient_name,kind,status,
                deleted_at,archived_at,worker_hidden_at,shipped_at);
            CREATE TABLE warehouse_shipment_sources(document_id,invoice_id);
            CREATE TABLE warehouse_lines(document_id,pn,gtin,quantity);
            CREATE TABLE warehouse_unmarked_lines(document_id,pn,quantity);
            CREATE TABLE warehouse_scans(document_id,id,cis,scanned_at,raw_code);
            INSERT INTO warehouse_documents VALUES
              ('a','8BYB9','2026-12-27','Org','АЛОКОМ','shipment','active',
               NULL,NULL,'2026-12-27T21:10:00+00:00',NULL),
              ('b','123','2026-12-27','Org','B','shipment','active',
               NULL,NULL,'2026-12-27T20:10:00+00:00',NULL);
            INSERT INTO warehouse_shipment_sources VALUES ('a','П006262');
            INSERT INTO warehouse_lines VALUES ('a','PN','01',3);
            INSERT INTO warehouse_unmarked_lines VALUES ('a','PN2',2);
            INSERT INTO warehouse_scans VALUES ('a',1,'cis',1,'private');
        """)

    def test_search_and_detail(self):
        self.db.execute('PRAGMA query_only=ON')
        day = date(2026, 12, 28)
        for q in ('8by', 'алоком', 'п006262'):
            result = history(self.db, q, day, day, 1, '')
            self.assertEqual([d['id'] for d in result['docs']], ['a'])
        result = history(self.db, '', None, None, 1, 'a')
        self.assertEqual(result['codes'], ['cis'])
        self.assertEqual(sum(r['quantity'] for r in result['lines']), 5)
        docs = history(self.db, '', None, None, 1, '')['docs']
        self.assertEqual([d['id'] for d in docs], ['a', 'b'])

    def test_admin_shipment_removes_packed_document(self):
        self.db.execute("UPDATE warehouse_documents SET shipped_at=? WHERE id='a'",
                        ('2026-12-28T10:00:00+00:00',))
        for selected in ('', 'a'):
            result = history(self.db, '8by', None, None, 1, selected)
            self.assertEqual(result['docs'], [])
            self.assertNotIn('codes', result)
        self.db.execute("UPDATE warehouse_documents SET worker_hidden_at=NULL WHERE id='a'")
        self.assertEqual(history(self.db, '', None, None, 1, 'a')['docs'], [])

    def test_hidden_from_history_even_by_id(self):
        for field, value in [('kind','receipt'), ('status','draft'), ('archived_at','x'),
                             ('deleted_at','x'), ('worker_hidden_at',None)]:
            self.db.execute(f'UPDATE warehouse_documents SET {field}=? WHERE id="a"', (value,))
            result = history(self.db, '', None, None, 1, 'a')
            self.assertEqual(result['docs'], [])
            self.assertNotIn('codes', result)
            self.db.rollback()
