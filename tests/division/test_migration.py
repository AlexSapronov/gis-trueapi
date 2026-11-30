import json
import sqlite3
from pathlib import Path
from uuid import uuid4

import pytest
from test_warehouse import document
from warehouse_excel import scan_data
from warehouse_store import WarehouseStore
from warehouse_division.backend import DivisionBackend
from warehouse_division.errors import DivisionError
from warehouse_division.migration import TABLES, import_state
from .test_backend import CODE, THUMB, signed


def legacy_snapshot(backend, root):
    root.mkdir()
    (root/'configuration.json').write_text(json.dumps({'mode':'demo','organizations':backend.settings.organizations}))
    data=root/'demo';data.mkdir()
    with sqlite3.connect(data/'split.sqlite3') as db:
        for name in TABLES:
            sql=backend.store.one("SELECT sql FROM sqlite_master WHERE name=?",('division_'+name,))['sql']
            db.execute(sql.replace('division_',''))
            rows=backend.store.all('SELECT * FROM division_'+name)
            if rows:
                fields=list(rows[0]);sql='INSERT INTO '+name+' ('+','.join(fields)+') VALUES('+','.join('?' for _ in fields)+')'
                for row in rows:db.execute(sql,[row[key] for key in fields])
    return data


@pytest.mark.asyncio
@pytest.mark.parametrize('before_print',[False,True])
@pytest.mark.parametrize('stage',['ordering','reporting','ready_to_rescan','done'])
async def test_import_preserves_orders_reports_and_warehouse_links(tmp_path,before_print,stage):
    original=DivisionBackend(WarehouseStore(tmp_path/'source.sqlite3'),None,'mock')
    request_id=str(uuid4())
    batch=await original.create(CODE,[30],request_id,before_print)
    if stage!='ordering':
        await original.signer_result(signed(original.signer_next(THUMB)))
        batch=await original.status(batch['id'])
        if not before_print and stage in ('reporting','done'):
            batch=await original.confirm(batch['id'],[item['cis'] for item in batch['expected_codes']])
        if before_print and stage in ('ready_to_rescan','done'):
            await original.signer_result(signed(original.signer_next(THUMB)))
            batch=await original.status(batch['id'])
        if stage=='done':
            if before_print:
                batch=await original.confirm(batch['id'],[item['cis'] for item in batch['expected_codes']])
            else:
                await original.signer_result(signed(original.signer_next(THUMB)))
                batch=await original.status(batch['id'])
    root=tmp_path/'km-data';legacy_snapshot(original,root)
    target=WarehouseStore(tmp_path/'gis.sqlite3')
    doc=document(target)
    scan=target.add_scan(doc['id'],scan_data(CODE))['scan']
    target.create_split(doc['id'],scan['id'],request_id,[30],batch)
    with target.connection(True) as db:
        db.execute("UPDATE warehouse_splits SET backend='external' WHERE document_id=?",(doc['id'],))
    summary=import_state(root,target,'demo')
    assert summary['operations']==1 and summary['warehouse_splits']==1
    assert import_state(root,target,'demo')['already_imported']
    migrated=DivisionBackend(target,None,'mock')
    assert migrated.store.one('SELECT * FROM division_auto_split_batches WHERE id=?',(batch['id'],))['state']==batch['state']
    assert migrated.store.one('SELECT * FROM division_operations')['request_id']==original.store.one('SELECT * FROM division_operations')['request_id']
    assert target.get(doc['id'])['splits'][0]['backend']=='local'
    # Replaying the warehouse reservation resolves the imported batch, never another order.
    repeated=await migrated.create(CODE,[30],request_id,before_print)
    assert repeated['id']==batch['id']
    assert migrated.store.one('SELECT count(*) n FROM division_operations')['n']==1
    assert migrated.store.one('SELECT count(*) n FROM division_jobs')['n']==original.store.one('SELECT count(*) n FROM division_jobs')['n']


@pytest.mark.asyncio
async def test_legacy_pending_reservation_blocks_new_orders_until_import(tmp_path):
    target=WarehouseStore(tmp_path/'gis.sqlite3');doc=document(target)
    scan=target.add_scan(doc['id'],scan_data(CODE))['scan']
    target.create_split(doc['id'],scan['id'],str(uuid4()),[30],{'state':'ordering'})
    with target.connection(True) as db:db.execute("UPDATE warehouse_splits SET backend='external'")
    backend=DivisionBackend(target,None,'mock')
    with pytest.raises(DivisionError,match='перенесите'):
        await backend.create(CODE,[30],str(uuid4()),True)
    assert not backend.store.all('SELECT * FROM division_operations')


@pytest.mark.asyncio
async def test_missing_source_reference_rolls_back_import(tmp_path):
    source=DivisionBackend(WarehouseStore(tmp_path/'source.sqlite3'),None,'mock')
    await source.create(CODE,[30],str(uuid4()),True)
    root=tmp_path/'km-data';legacy_snapshot(source,root)
    target=WarehouseStore(tmp_path/'gis.sqlite3');doc=document(target)
    scan=target.add_scan(doc['id'],scan_data(CODE))['scan']
    target.create_split(doc['id'],scan['id'],str(uuid4()),[30],{'id':str(uuid4()),'state':'ordering'})
    with target.connection(True) as db:db.execute("UPDATE warehouse_splits SET backend='external'")
    with pytest.raises(ValueError,match='не содержит операции'):import_state(root,target,'demo')
    backend=DivisionBackend(target,None,'mock')
    assert not backend.store.all('SELECT * FROM division_operations')
    assert target.get(doc['id'])['splits'][0]['backend']=='external'


@pytest.mark.asyncio
async def test_unknown_paid_request_is_not_reissued_after_import(tmp_path):
    source=DivisionBackend(WarehouseStore(tmp_path/'source.sqlite3'),None,'mock')
    request_id=str(uuid4())
    batch=await source.create(CODE,[30],request_id,True)
    with source.store.transaction() as db:
        db.execute("UPDATE division_jobs SET state='unknown',error='timeout'")
        db.execute("UPDATE division_operations SET state='order_unknown',error='timeout'")
    source.update_batch(batch['id'],state='failed',error='timeout')
    root=tmp_path/'km-data';legacy_snapshot(source,root)
    target=WarehouseStore(tmp_path/'gis.sqlite3')
    import_state(root,target,'demo')
    backend=DivisionBackend(target,None,'mock')
    await backend.advance_once()
    assert (await backend.create(CODE,[30],request_id,True))['state']=='failed'
    assert backend.signer_next(THUMB) is None
    assert backend.store.one('SELECT state FROM division_jobs')['state']=='unknown'
    assert backend.store.one('SELECT count(*) n FROM division_jobs')['n']==1


@pytest.mark.asyncio
async def test_unsubmitted_external_reservation_can_continue_only_after_import(tmp_path):
    source=DivisionBackend(WarehouseStore(tmp_path/'source.sqlite3'),None,'mock')
    root=tmp_path/'km-data';legacy_snapshot(source,root)
    target=WarehouseStore(tmp_path/'gis.sqlite3');doc=document(target)
    scan=target.add_scan(doc['id'],scan_data(CODE))['scan'];request_id=str(uuid4())
    target.create_split(doc['id'],scan['id'],request_id,[30],{'state':'ordering'})
    with target.connection(True) as db:db.execute("UPDATE warehouse_splits SET backend='external'")
    import_state(root,target,'demo')
    backend=DivisionBackend(target,None,'mock')
    await backend.advance_once()
    split=target.get(doc['id'])['splits'][0]
    assert split['backend']=='local' and split['external_batch_id']
    assert backend.store.one('SELECT count(*) n FROM division_operations')['n']==1
