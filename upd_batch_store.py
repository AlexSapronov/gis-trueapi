"""Durable batch XML files and immutable download manifests."""
import json
import time
import uuid


class BatchUpdStore:
    @staticmethod
    def init_upd_batch(c):
        c.executescript('''
        CREATE TABLE IF NOT EXISTS upd_batches(id TEXT PRIMARY KEY,created_at TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS upd_batch_files(
          id TEXT PRIMARY KEY,batch_id TEXT NOT NULL REFERENCES upd_batches(id),name TEXT NOT NULL,
          source BLOB NOT NULL,meta TEXT NOT NULL DEFAULT '{}',status TEXT NOT NULL DEFAULT 'pending',
          message TEXT NOT NULL DEFAULT '',output BLOB,filename TEXT,claims TEXT,lease TEXT,lease_until REAL);
        CREATE INDEX IF NOT EXISTS upd_batch_files_batch ON upd_batch_files(batch_id);
        CREATE TABLE IF NOT EXISTS upd_batch_downloads(
          id TEXT PRIMARY KEY,batch_id TEXT NOT NULL,manifest TEXT NOT NULL,
          acknowledged_at TEXT,shipped_at TEXT);
        ''')

    def upd_batch_create(self, files):
        from warehouse_store import now
        batch_id = uuid.uuid4().hex
        with self.connection(True) as c:
            c.execute('INSERT INTO upd_batches VALUES (?,?)', (batch_id, now()))
            for name, content in files:
                c.execute('INSERT INTO upd_batch_files(id,batch_id,name,source) VALUES (?,?,?,?)',
                          (uuid.uuid4().hex,batch_id,name[:300],content))
        return batch_id

    def upd_batch_get(self, batch_id, files=False):
        from warehouse_store import WarehouseError
        with self.connection() as c:
            if not c.execute('SELECT 1 FROM upd_batches WHERE id=?',(batch_id,)).fetchone():
                raise WarehouseError('Пакет XML не найден',404)
            result=[]
            columns='*' if files else 'id,batch_id,name,meta,status,message,filename,lease,lease_until'
            for row in c.execute('SELECT '+columns+' FROM upd_batch_files WHERE batch_id=? ORDER BY rowid',(batch_id,)):
                item=dict(row)
                item['meta']=json.loads(item['meta']);item['claims']=json.loads(item.get('claims') or '[]')
                if item['status']=='processing' and (item['lease_until'] or 0)<time.time():
                    item['status']='error';item['message']='Подготовка прервана. Повторите заполнение.'
                if not files:
                    for key in ('source','output','claims','lease','lease_until'):item.pop(key,None)
                result.append(item)
            return dict(id=batch_id,files=result)

    def upd_batch_file(self,batch_id,file_id):
        from warehouse_store import WarehouseError
        with self.connection() as c:
            row=c.execute('SELECT * FROM upd_batch_files WHERE batch_id=? AND id=?',(batch_id,file_id)).fetchone()
            if not row:raise WarehouseError('XML не найден в пакете',404)
            item=dict(row);item['meta']=json.loads(item['meta'])
            return item

    def upd_batch_info(self, batch_id, file_id, meta, message='', status='matched'):
        from warehouse_store import WarehouseError
        with self.connection(True) as c:
            row=c.execute('SELECT * FROM upd_batch_files WHERE id=? AND batch_id=?',(file_id,batch_id)).fetchone()
            if not row:raise WarehouseError('XML не найден в пакете',404)
            if row['status']=='ready' or (row['status']=='processing' and (row['lease_until'] or 0)>time.time()):
                raise WarehouseError('XML уже заполнен или обрабатывается',409)
            c.execute('UPDATE upd_batch_files SET meta=?,message=?,status=? WHERE id=?',
                      (json.dumps(meta,ensure_ascii=False),message,status,file_id))

    def upd_batch_begin(self,batch_id,file_id):
        from warehouse_store import WarehouseError
        with self.connection(True) as c:
            row=c.execute('SELECT * FROM upd_batch_files WHERE id=? AND batch_id=?',(file_id,batch_id)).fetchone()
            if not row:raise WarehouseError('XML не найден в пакете',404)
            if row['status']=='ready':return None
            if row['status']=='processing' and (row['lease_until'] or 0)>time.time():
                raise WarehouseError('Этот XML уже обрабатывается',409)
            lease=uuid.uuid4().hex
            c.execute("UPDATE upd_batch_files SET status='processing',lease=?,lease_until=?,message='' WHERE id=?",
                      (lease,time.time()+600,file_id))
            return lease

    def upd_batch_finish(self,batch_id,file_id,lease,meta,output,filename,claims,aliases,message=''):
        from warehouse_store import WarehouseError
        from upd_batch import validate_sources
        with self.connection(True) as c:
            row=c.execute('SELECT lease FROM upd_batch_files WHERE id=? AND batch_id=?',(file_id,batch_id)).fetchone()
            if not row or row['lease']!=lease:raise WarehouseError('Попытка подготовки XML устарела',409)
            if output is not None:
                validate_sources(self,c,meta['selection'])
                used={claim['cis'] for claim in claims}
                for other in c.execute("SELECT claims FROM upd_batch_files WHERE batch_id=? AND id!=? AND status='ready'",(batch_id,file_id)):
                    if used & {item['cis'] for item in json.loads(other['claims'])}:
                        raise WarehouseError('Коды этой отгрузки уже вошли в другой XML пакета. Проверьте совпадения.',409)
                for pn,target in aliases.items():
                    c.execute('INSERT INTO upd_pn_aliases VALUES (?,?,?) ON CONFLICT(org_inn,xml_pn) DO UPDATE SET scan_pn=excluded.scan_pn',
                              (meta['seller_inn'],pn,target))
            c.execute('''UPDATE upd_batch_files SET status=?,meta=?,output=?,filename=?,claims=?,message=?,lease=NULL,lease_until=NULL
                         WHERE id=?''',('ready' if output is not None else 'needs_mapping',json.dumps(meta,ensure_ascii=False),
                        output,filename,json.dumps(claims),message,file_id))

    def upd_batch_fail(self,file_id,lease,message):
        with self.connection(True) as c:
            c.execute("UPDATE upd_batch_files SET status='error',message=?,lease=NULL,lease_until=NULL WHERE id=? AND lease=?",
                      (message,file_id,lease))

    def upd_batch_draft(self,file_id,lease,meta):
        with self.connection(True) as c:
            c.execute('UPDATE upd_batch_files SET meta=? WHERE id=? AND lease=?',
                      (json.dumps(meta,ensure_ascii=False),file_id,lease))

    def upd_batch_ack(self,batch_id,download_id):
        from warehouse_store import WarehouseError,now
        from upd_batch import validate_sources
        with self.connection(True) as c:
            row=c.execute('SELECT * FROM upd_batch_downloads WHERE id=? AND batch_id=?',(download_id,batch_id)).fetchone()
            if not row:raise WarehouseError('Скачивание пакета не найдено',404)
            manifest=json.loads(row['manifest'])
            if row['shipped_at']:return {**manifest,'shipped':True}
            validate_sources(self,c,manifest['documents'])
            if not row['acknowledged_at']:
                c.execute('UPDATE upd_batch_downloads SET acknowledged_at=? WHERE id=?',(now(),download_id))
                for document in manifest['eligible']:
                    self._event(c,document['document_id'],'upd_prepared',{'batch_id':batch_id,'download_id':download_id},actor='admin')
            return {**manifest,'shipped':False}

    def upd_batch_ship(self,batch_id,download_id):
        from warehouse_store import WarehouseError,now
        from upd_batch import validate_sources
        with self.connection(True) as c:
            row=c.execute('SELECT * FROM upd_batch_downloads WHERE id=? AND batch_id=?',(download_id,batch_id)).fetchone()
            if not row or not row['acknowledged_at']:
                raise WarehouseError('Сначала скачайте заполненные XML и подтвердите получение',409)
            manifest=json.loads(row['manifest'])
            if row['shipped_at']:return dict(marked=len(manifest['eligible']))
            eligible=manifest['eligible']
            if not eligible:raise WarehouseError('Нет полностью заполненных отгрузок для отметки',409)
            validate_sources(self,c,eligible)
            for item in eligible:
                self._set_shipped(c,item['document_id'],item['version'],item['revision'],True)
            c.execute('UPDATE upd_batch_downloads SET shipped_at=? WHERE id=?',(now(),download_id))
            return dict(marked=len(eligible))
