"""Reproducible, disposable SQLite list benchmark; never uses production data."""
from __future__ import annotations

import argparse
import json
import statistics
import sys
import tempfile
import time
from contextlib import contextmanager
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from warehouse_store import WarehouseStore


def measure(count=100, repeats=7):
    with tempfile.TemporaryDirectory() as folder:
        store = WarehouseStore(Path(folder) / 'warehouse.sqlite3')
        for index in range(count):
            store.create(dict(kind='shipment', number=f'TEST-{index:05}', date='2026-12-09',
                org_inn='0000000001', org_name='Benchmark', recipient_name='Recipient',
                recipient_inn='1234567890', strict_owner=True),
                [dict(gtin='04640638345218', pn='PN', pn_source='file', quantity=100)], [])
        original = store.connection
        selects = []

        @contextmanager
        def traced(write=False):
            with original(write) as connection:
                connection.set_trace_callback(lambda sql: selects.append(sql) if sql.lstrip().upper().startswith(('SELECT', 'WITH')) else None)
                yield connection

        store.connection = traced
        timings = []
        for _ in range(repeats):
            selects.clear()
            started = time.perf_counter()
            if hasattr(store, 'list_page'):
                result = store.list_page(admin=True, page_size=100, summary=True)
            else:
                result = {'documents': store.list(admin=True)}
            timings.append((time.perf_counter() - started) * 1000)
        return dict(documents=count, page_size=100, returned=len(result['documents']),
                    repeats=repeats, selects=len(selects), median_ms=round(statistics.median(timings), 3),
                    min_ms=round(min(timings), 3), python=sys.version.split()[0],
                    sqlite=__import__('sqlite3').sqlite_version)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--documents', type=int, default=100)
    options = parser.parse_args()
    print(json.dumps(measure(options.documents), indent=2))
