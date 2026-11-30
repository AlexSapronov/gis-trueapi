"""Offline, one-time import of KM Split state into the GIS warehouse database."""
import hashlib
import json
import sqlite3
from pathlib import Path

from .config import Settings
from .db import Store, now

TABLES=('sources','operations','jobs','report_items','tokens','auto_split_batches','events')


def source_paths(root, fallback_mode='live'):
    root=Path(root).resolve()
    saved=json.loads((root/'configuration.json').read_text()) if (root/'configuration.json').exists() else {}
    mode=saved.get('mode',fallback_mode)
    if mode not in ('live','demo'):raise ValueError('Неизвестный режим исходной базы')
    marker=root/'mode'
    data=root if marker.is_file() and marker.read_text()==mode else root/mode
    config=saved.get('organizations')
    if config is None:
        config=json.loads((root/'organizations.json').read_text()) if (root/'organizations.json').exists() else []
    if mode=='live':Settings.validate_organizations(config)
    return data,mode,config


def import_state(source_root, warehouse, expected_mode='live'):
    data,mode,organizations=source_paths(source_root,expected_mode)
    if mode!=expected_mode:raise ValueError('Режимы исходного KM Split и GIS различаются')
    source=data/'split.sqlite3'
    if not source.is_file():raise ValueError('Исходная база split.sqlite3 не найдена')
    old=sqlite3.connect(source.as_uri()+'?mode=ro',uri=True)
    old.row_factory=sqlite3.Row
    try:
        old.execute('BEGIN')
        if old.execute('PRAGMA quick_check').fetchone()[0]!='ok':raise ValueError('Ошибка целостности исходной базы')
        names={r[0] for r in old.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not set(TABLES).issubset(names):raise ValueError('Исходная база не содержит журнала автоматических разделений')
        rows={name:[dict(r) for r in old.execute('SELECT * FROM '+name)] for name in TABLES}
    finally:old.close()
    digest=hashlib.sha256(json.dumps(rows,sort_keys=True,ensure_ascii=False).encode()).hexdigest()
    source_id=str(source)+':'+digest
    store=Store(warehouse.path)
    existing=store.one('SELECT summary FROM division_migrations WHERE source_id=?',(source_id,))
    if existing:return {**json.loads(existing['summary']),'already_imported':True}
    batches={r['request_id']:r for r in rows['auto_split_batches']}
    summary={name:len(items) for name,items in rows.items()}
    with store.transaction() as db:
        if db.execute('SELECT 1 FROM division_operations LIMIT 1').fetchone():
            raise ValueError('В GIS уже есть операции разделения. Повторный импорт другой базы запрещён')
        if db.execute('SELECT 1 FROM division_auto_split_batches LIMIT 1').fetchone():
            raise ValueError('В GIS уже есть зарезервированные разделения')
        references=[dict(r) for r in db.execute("SELECT * FROM warehouse_splits WHERE backend='external'")]
        for ref in references:
            batch=batches.get(ref['request_id'])
            if ref['external_batch_id'] and (not batch or batch['id']!=ref['external_batch_id']):
                raise ValueError('Исходная база не содержит операции, на которую ссылается GIS: '+ref['id'])
        for table in TABLES:
            target='division_'+table
            columns={r[1] for r in db.execute('PRAGMA table_info('+target+')')}
            for row in rows[table]:
                fields=[key for key in row if key in columns]
                db.execute('INSERT INTO '+target+' ('+','.join(fields)+') VALUES ('+','.join('?' for _ in fields)+')',
                           [row[key] for key in fields])
        db.execute('INSERT OR REPLACE INTO division_configuration VALUES(1,?)',
                   (json.dumps(organizations,ensure_ascii=False),))
        for job in rows['jobs']:
            receipt=data/'receipts'/(job['id']+'.json')
            if receipt.is_file():
                payload=json.loads(receipt.read_text())
                db.execute('INSERT INTO division_receipts VALUES(?,?,?)',
                           (job['id'],json.dumps(payload,ensure_ascii=False),now()))
        for ref in references:
            batch=batches.get(ref['request_id'])
            db.execute("UPDATE warehouse_splits SET backend='local',external_batch_id=COALESCE(external_batch_id,?) WHERE id=?",
                       (batch['id'] if batch else None,ref['id']))
            db.execute('INSERT INTO warehouse_events(document_id,created_at,actor,action,details) VALUES(?,?,?,?,?)',
                       (ref['document_id'],now(),'migration','division_backend_migrated',json.dumps({'split_id':ref['id']})))
        summary['warehouse_splits']=len(references)
        db.execute('INSERT INTO division_migrations VALUES(?,?,?)',(source_id,now(),json.dumps(summary)))
    return {**summary,'already_imported':False}
