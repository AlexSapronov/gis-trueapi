#!/usr/bin/env python3
"""Read-only report of domestic receipt TRS registrations and deferred KMs."""
import argparse
import csv
import json
from pathlib import Path
import sqlite3


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--db', required=True, type=Path)
    parser.add_argument('--csv', type=Path, help='Optional per-KM CSV report path')
    parser.add_argument('--gtin-map-csv', type=Path, help='Distinct actual GTIN / confirmed PN pairs for MIND catalogue mapping')
    args = parser.parse_args()
    with sqlite3.connect(args.db.resolve().as_uri() + '?mode=ro', uri=True) as db:
        db.row_factory = sqlite3.Row
        counts = {row[0]: row[1] for row in db.execute('SELECT state,count(*) FROM warehouse_receipt_trs GROUP BY state')}
        unseen = db.execute('''SELECT count(DISTINCT s.cis) FROM warehouse_scans s
            JOIN warehouse_documents d ON d.id=s.document_id
            WHERE d.kind='receipt' AND d.receipt_mode='pn' AND d.deleted_at IS NULL
            AND NOT EXISTS(SELECT 1 FROM warehouse_receipt_trs q WHERE q.cis=s.cis)''').fetchone()[0]
        print(json.dumps(dict(states=counts, not_queued=unseen), ensure_ascii=False, sort_keys=True))
        if args.csv:
            with args.csv.open('w', newline='', encoding='utf-8-sig') as stream:
                writer = csv.writer(stream)
                writer.writerow(['DocumentId', 'ScanId', 'KI', 'GTIN', 'QuantityInPack', 'PN', 'OwnerINN',
                                 'DeclarationNumber', 'Status', 'State', 'RunId', 'PublishedAt', 'Error'])
                for row in db.execute('SELECT * FROM warehouse_receipt_trs ORDER BY document_id,cis'):
                    payload = json.loads(row['payload'])
                    payload = payload[0] if isinstance(payload, list) and payload else {}
                    writer.writerow([row['document_id'], row['scan_id'], row['cis'], payload.get('GTIN', row['cis'][:14]),
                                     payload.get('QuantityInPack', ''), payload.get('PN', ''), payload.get('owner_inn', ''),
                                     payload.get('DeclarationNumber', ''), payload.get('status', ''), row['state'], row['run_id'] or '',
                                     row['published_at'] or '', row['error']])
        if args.gtin_map_csv:
            mappings = {}
            for row in db.execute('''SELECT q.payload,d.number FROM warehouse_receipt_trs q
                JOIN warehouse_documents d ON d.id=q.document_id WHERE q.state<>'cancelled' '''):
                saved = json.loads(row['payload'])
                for item in saved if isinstance(saved, list) else []:
                    gtin, pn = item.get('GTIN'), item.get('PN')
                    if gtin and pn:
                        mapping = mappings.setdefault((gtin, pn), dict(receipts=set(), codes=0))
                        mapping['receipts'].add(row['number'])
                        mapping['codes'] += 1
            with args.gtin_map_csv.open('w', newline='', encoding='utf-8-sig') as stream:
                writer = csv.writer(stream)
                writer.writerow(['ActualGTIN', 'ConfirmedPN', 'GoodId', 'ReceiptNumbers', 'Codes'])
                for (gtin, pn), item in sorted(mappings.items()):
                    writer.writerow([gtin, pn, '', '; '.join(sorted(item['receipts'])), item['codes']])


if __name__ == '__main__':
    main()
