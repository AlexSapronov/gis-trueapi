from concurrent.futures import ThreadPoolExecutor
from itertools import permutations
import sqlite3

import pytest

from reconcile_shipments import reconcile
from shipment_bulk import import_bulk, parse_bulk
from shipment_report import latest_accounting_items
from test_shipment_bulk import row, excel, gtd_book
from test_warehouse import store, svc
from test_xml_ready_report import imported, finish, queue
from warehouse_gtd import parse_gtd_file
from warehouse_store import WarehouseError
from shipment_binding import check_single_xml
from test_upd_batch import content


def task(n, qty=100):
    return row(invoice=n, number=f'TASK{n}', quantity=qty)


def line(name, qty=100, dt='DT-1', good=10):
    return [name, good, qty, dt, *task(1)[-2:]]


def history(store):
    with store.connection() as c:
        return latest_accounting_items(c)


@pytest.mark.asyncio
@pytest.mark.parametrize('ids', [(2,), (1, 2), (2, 1)])
@pytest.mark.parametrize('numbers', [('OLD', 'NEW'), ('NEW', 'OLD'), ('NEW',)])
async def test_closed_never_reallocated(store, svc, ids, numbers):
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    report, d = imported(store, 1, 'OLD')
    doc = await finish(store, svc, d)
    store.set_shipped(d, doc['version'], doc['revision'], True)
    old = history(store)[d]
    results = import_bulk(store, excel(*(task(i) for i in ids)), gtd_book(*(line(n) for n in numbers)))[
        'results'
    ]
    assert history(store)[d] == old
    new = results[ids.index(2)]
    assert [l['number'] for l in new['accounting_links']] == ['NEW']
    with store.connection(True) as db:
        db.execute("UPDATE warehouse_documents SET date='2026-12-10' WHERE id=?", (new['document_id'],))
    await finish(store, svc, new['document_id'])
    assert [r[:3] for r in queue(store, report)] == [['NEW', 'TASK2', '2']]


def test_document_composition_includes_unmarked_and_is_order_independent(store):
    extra = row(invoice=2, good=12, quantity=2, number='TASK2', gtin='', flag='Нет')
    for ids in permutations([task(1), task(2), extra]):
        result = import_bulk(store, excel(*ids), gtd_book(line('B'), line('A'), line('B', 2, good=12)))
        assert {x['number']: x['accounting_links'][0]['number'] for x in result['results']} == {
            'TASK1': 'A',
            'TASK2': 'B',
        }


def test_ambiguous_documents_do_not_use_file_order(store):
    result = import_bulk(store, excel(task(1), task(2)), gtd_book(line('A'), line('B')))
    assert all(x['gtd_state'] == 'invalid' and not x['accounting_links'] for x in result['results'])


def test_concurrent_reuse_reserves_quantity_once(store):
    files = [excel(task(i)) for i in (1, 2)]
    accounting = gtd_book(line('A'))
    with ThreadPoolExecutor(2) as pool:
        results = list(pool.map(lambda f: import_bulk(store, f, accounting), files))
    assert sum(len(x['results'][0]['accounting_links']) for x in results) == 1


def test_atomic_rollback(store, monkeypatch):
    def fail(_):
        raise RuntimeError('write failure')

    monkeypatch.setattr(store, 'save_bulk_report', fail)
    with pytest.raises(RuntimeError):
        import_bulk(store, excel(task(1)), gtd_book(line('A')))
    assert not store.list(admin=True)


@pytest.mark.asyncio
async def test_stale_xml_and_archive(store, svc):
    report, d = imported(store, 1, 'A')
    doc = await finish(store, svc, d)
    upload = store.upd_create(doc, b'<xml/>')
    imported(store, 1, 'B')
    with pytest.raises(WarehouseError):
        store.upd_get(d, upload)
    doc = store.get(d)
    with pytest.raises(WarehouseError):
        check_single_xml(store, doc, content('A'))
    store.archive(d, doc['version'], doc['revision'], doc['number'])
    assert not queue(store, report)


@pytest.mark.asyncio
async def test_repair_legacy_collision_only_after_backup(store, svc):
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],['1234567890','Передача КМ']]}),'buyers.xlsx')
    report, d = imported(store, 1, 'OLD')
    doc = await finish(store, svc, d)
    store.set_shipped(d, doc['version'], doc['revision'], True)
    _, new = imported(store, 2, 'OTHER')
    ready = await finish(store, svc, new)
    # Recreate the effect of legacy metadata reassignment on an open document.
    old = history(store)[new]
    old['accounting_links'][0]['number'] = 'OLD'
    store.save_bulk_report(dict(results=[old]))
    assert not queue(store, report)
    conflict = import_bulk(store, excel(task(2)), gtd_book(line('NEW')))
    assert conflict['counts']['error'] == 1
    assert history(store)[new] == old
    args = (store.path, parse_bulk(excel(task(2))), parse_gtd_file(gtd_book(line('NEW', 100, 'DT-2'))))
    fix = ['2', 'TASK2', 'OLD', 'NEW']
    reconcile(*args, [fix])
    assert store.get(new) == ready
    with pytest.raises(WarehouseError):
        reconcile(*args, [fix, ['1', 'TASK1', 'OLD', 'OTHER']], True)
    assert store.get(new) == ready
    reconcile(*args, [fix], True)
    (backup,) = store.path.parent.glob('before_rebind_*.sqlite3')
    with sqlite3.connect(backup) as db:
        assert (
            db.execute('SELECT status FROM warehouse_documents WHERE id=?', (new,)).fetchone()[0]
            == 'completed'
        )
    assert history(store)[d]['accounting_links'][0]['number'] == 'OLD'
    assert history(store)[new]['accounting_links'][0]['number'] == 'NEW'
    after = store.get(new)
    assert (
        after['scans'] == ready['scans'] and not after['check_current'] and after['status'] == 'active'
    )
    assert after['gtd_rows'][0]['declaration'] == 'DT-2'
    with pytest.raises(WarehouseError):
        reconcile(*args, [fix], True)


def test_manual_selection_cannot_bypass_binding(tmp_path):
    from test_upd_batch import completed, link, DT1
    from upd_batch import analyse
    from warehouse_store import WarehouseStore

    db = WarehouseStore(tmp_path / 'batch.db')
    a = completed(db, 'A')
    b = completed(db, 'B')
    link(db, a, [('OLD', 3, DT1)])
    with pytest.raises(WarehouseError):
        analyse(db, content('OLD'), [b['id']])
    with db.connection(True) as c:
        c.execute("UPDATE warehouse_documents SET shipped_at='2026-12-01' WHERE id=?", (a['id'],))
    assert not analyse(db, content('OLD'))['selection']
    with pytest.raises(WarehouseError):
        analyse(db, content('OLD'), [b['id']])
