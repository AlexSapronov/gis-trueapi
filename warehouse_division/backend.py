"""In-process division backend; all durable state lives in the warehouse database."""
from local_work import run_local
from operation_diagnostics import safe_failure
import asyncio
import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import time
from pathlib import Path
from uuid import UUID, uuid4, uuid5

from warehouse_division.errors import DivisionError
from .config import Settings
from .db import Store, now
from .clients import Gateway
from .service import Service
from .codes import parse, with_quantity, GS
from .labels import render_labels
from .auto_workflow import advance_before_print


class SharedGateway(Gateway):
    def __init__(self, settings, store, tokens, transport=None):
        super().__init__(settings,store,transport)
        self.shared_tokens=tokens

    def token(self, inn, kind):
        if kind=='true' and self.shared_tokens and self.shared_tokens.has(inn):
            return self.shared_tokens.get(inn)
        return super().token(inn,kind)


class DivisionBackend:
    def _save_configuration(self, organizations):
        with self.store.transaction() as db:
            db.execute('INSERT OR REPLACE INTO division_configuration VALUES(1,?)',(json.dumps(organizations,ensure_ascii=False),))

    def _claim_signer_lease(self, body, job_id):
        with self.store.transaction() as db:
            lease=db.execute('SELECT * FROM division_signer_leases WHERE job_id=?',(job_id,)).fetchone()
            if not lease or lease['expires']<time.time() or not hmac.compare_digest(lease['token'],body.lease):
                raise ValueError('Истёк срок задания подписи')
            if not hmac.compare_digest(lease['sha256'],body.sha256):
                raise ValueError('Подписаны другие байты')
            db.execute('DELETE FROM division_signer_leases WHERE job_id=?',(job_id,))

    def _reserve_batch(self, batch_id, code, fingerprint, parts, report_before_print, request_id):
        with self.store.transaction() as db:
            db.execute('''INSERT INTO division_auto_split_batches
                (id,request_id,fingerprint,source_cis,source_code,parts,state,created,updated,report_before_print)
                VALUES (?,?,?,?,?,?,'creating',?,?,?)''',
                (batch_id,request_id,fingerprint,code.cis,code.full,json.dumps(parts),now(),now(),int(report_before_print)))

    def __init__(self, warehouse, tokens, mode='live', transport=None):
        self.warehouse=warehouse
        self.store=Store(warehouse.path)
        saved=self.store.one('SELECT organizations FROM division_configuration WHERE id=1')
        orgs=json.loads(saved['organizations']) if saved else []
        if mode=='mock':
            orgs=[dict(inn='7700000000',name='Демо · склад',template_id=36)]
        data=Path(warehouse.path).parent/'division'
        data.mkdir(parents=True,exist_ok=True)
        self.settings=Settings(data,'demo' if mode=='mock' else 'live','','',orgs)
        self.service=Service(self.settings,self.store,SharedGateway(self.settings,self.store,tokens,transport))
        self.lock=asyncio.Lock()
        self.task=None
        self.initialized=False

    async def initialize(self):
        async with self.lock:
            if not self.initialized:
                await run_local(self.service.recover_interrupted)
                self.initialized=True

    @property
    def enabled(self):
        return bool(self.settings.organizations)

    async def aclose(self):
        if self.task:
            self.task.cancel()
            try: await self.task
            except asyncio.CancelledError: pass
            self.task=None
        self.initialized=False

    def start(self):
        if not self.task or self.task.done():
            self.task=asyncio.create_task(self._worker())

    def update_batch(self, batch_id, **values):
        allowed = {'operation_ids', 'expected_codes', 'report_job_ids', 'state', 'error'}
        if set(values) - allowed:
            raise ValueError('Недопустимое поле состояния разделения')
        assignments, args = [], []
        for key, value in values.items():
            if key in ('operation_ids', 'expected_codes', 'report_job_ids'):
                value = json.dumps(value, ensure_ascii=False)
            assignments.append(key + '=?')
            args.append(value)
        assignments.append('updated=?')
        args.extend([now(), batch_id])
        with self.store.transaction() as db:
            db.execute('UPDATE division_auto_split_batches SET ' + ','.join(assignments) + ' WHERE id=?', args)

    @staticmethod
    def batch_payload(row):
        expected = json.loads(row['expected_codes'] or '[]')
        return {
            'id': row['id'], 'state': row['state'], 'error': row['error'],
            'report_before_print': bool(row['report_before_print']),
            'parts': json.loads(row['parts']), 'operation_ids': json.loads(row['operation_ids']),
            'expected_codes': [{'cis': item['cis'], 'quantity': item['quantity'], 'role': item['role']}
                               for item in expected],
            'labels_url': row['id'] if expected and (not row['report_before_print'] or row['state'] in ('ready_to_rescan','done')) else None,
        }

    async def _refresh(self, batch_id):
        row = (await run_local(self.store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?', (batch_id,)))
        if not row:
            raise ValueError('Задание разделения не найдено')
        if row['state'] in ('failed', 'done', 'creating', 'cancelled'):
            return self.batch_payload(row)
        if row['report_before_print']:
            return self.batch_payload(await advance_before_print(self.store,self.service,row,self.update_batch))
        operation_ids = json.loads(row['operation_ids'])
        report_job_ids = json.loads(row['report_job_ids'])
        if row['state'] in ('ordering', 'ready_to_rescan'):
            operations = []
            try:
                for op_id in operation_ids:
                    op = (await run_local(self.service.operation, op_id))
                    if op['state'] == 'order_pending':
                        op = await self.service.poll_order(op_id)
                    operations.append(op)
            except Exception as exc:
                (await run_local(self.update_batch, batch_id, error=str(exc)[:1000]))
                return self.batch_payload((await run_local(self.store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?', (batch_id,))))
            if any(op['state'] in ('order_rejected','order_unknown','codes_unknown') for op in operations):
                (await run_local(self.update_batch, batch_id, state='failed', error='Заказ КМ требует разбора ответственным'))
            if operations and all(op['state'] == 'ready' for op in operations):
                source = parse(row['source_code'])
                source_row = (await run_local(self.store.one, 'SELECT baseline FROM division_sources WHERE cis=?', (row['source_cis'],)))
                if not source_row:
                    (await run_local(self.update_batch, batch_id, state='failed', error='Не найден исходный КМ в журнале разделений'))
                else:
                    completed = (await run_local(self.store.one, "SELECT COALESCE(SUM(quantity),0) quantity FROM division_operations WHERE source=? AND state='done'", (row['source_cis'],)))
                    remainder = source_row['baseline'] - completed['quantity'] - sum(json.loads(row['parts']))
                    if remainder < 1:
                        (await run_local(self.update_batch, batch_id, state='failed', error='После разделения должен остаться положительный остаток'))
                    else:
                        base_code = source.full.rsplit(GS + '30', 1)[0] if source.quantity is not None else source.full
                        updated_source = with_quantity(base_code, remainder)
                        entries = []
                        for op in operations:
                            entries.append({'code': op['new_code'], 'cis': parse(op['new_code']).cis,
                                            'quantity': op['quantity'], 'role': 'new', 'pn': op['pn']})
                        entries.append({'code': updated_source, 'cis': parse(updated_source).cis,
                                        'quantity': remainder, 'role': 'source', 'pn': operations[0]['pn']})
                        (await run_local(self.update_batch, batch_id, expected_codes=entries, state='ready_to_rescan', error=None))
        if row['state'] == 'reporting':
            jobs = []
            for job_id in report_job_ids:
                job = (await run_local(self.service.job, job_id))
                if job['state'] == 'accepted':
                    try:
                        job = await self.service.poll_report(job_id)
                    except Exception:
                        safe_failure(logging.getLogger(__name__), 'Division report check failed: %s', job_id)
                jobs.append(job)
            if jobs and all(job['state'] == 'done' for job in jobs):
                (await run_local(self.update_batch, batch_id, state='done', error=None))
            elif any(job['state'] in ('rejected', 'unknown') for job in jobs):
                detail = next((job.get('error') for job in jobs if job.get('error')), '')
                (await run_local(self.update_batch, batch_id, state='failed', error=detail or 'DIVISIONMARK не подтверждён'))
        return self.batch_payload((await run_local(self.store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?', (batch_id,))))

    async def _ensure_access(self):
        if self.settings.mode=='demo':
            return
        for org in self.settings.organizations:
            for kind in ('true','oms'):
                try:
                    self.service.gateway.token(org['inn'],kind)
                    continue
                except ValueError:
                    pass
                pending=(await run_local(self.store.one, "SELECT id FROM division_jobs WHERE inn=? AND kind=? AND state IN ('prepared','sending','unknown')",
                                       (org['inn'],'auth_'+kind)))
                if not pending:
                    await self.service.prepare_auth(org['inn'],kind)

    async def _create(self, raw, parts, request_id, report_before_print=False):
        code=parse(raw)
        if not parts or len(parts)>1000 or any(type(q) is not int or not 1<=q<=99999999 for q in parts):
            raise ValueError('Укажите положительные количества частей')
        fingerprint=hashlib.sha256(json.dumps([code.full,parts]+([True] if report_before_print else []),
                                             ensure_ascii=False,separators=(',',':')).encode()).hexdigest()
        existing=(await run_local(self.store.one, 'SELECT * FROM division_auto_split_batches WHERE request_id=?',(request_id,)))
        if existing:
            if existing['fingerprint']!=fingerprint:
                raise ValueError('Идентификатор запроса уже использован с другими данными')
            if existing['state']!='creating':
                return await self._refresh(existing['id'])
            batch_id=existing['id'];operation_ids=json.loads(existing['operation_ids'])
        else:
            # Never restart a legacy reservation locally without a stopped-service import.
            if (await run_local(self.store.one, "SELECT id FROM warehouse_splits WHERE backend='external' AND state!='done' LIMIT 1")):
                raise ValueError('Сначала перенесите незавершённые операции из KM Split в GIS')
            pending=(await run_local(self.store.one, "SELECT id FROM division_auto_split_batches WHERE source_cis=? AND state IN ('creating','ordering','ready_to_rescan','reporting','introducing','failed')",(code.cis,)))
            if pending:
                raise ValueError('Для исходного КМ уже выполняется разделение или требуется разбор')
            await self._ensure_access()
            info=await self.service.gateway.info(code.full)
            if info['status']!='INTRODUCED' or sum(parts)>=info['quantity']:
                raise ValueError('Разделение возможно только для КМ в обороте с положительным остатком')
            # Obtain OMS access before reserving a partially created batch.
            if self.settings.mode=='live':self.service.gateway.token(info['inn'],'oms')
            batch_id=str(uuid4());operation_ids=[]
            await run_local(self._reserve_batch, batch_id, code, fingerprint, parts, report_before_print, request_id)
        try:
            for index in range(len(operation_ids),len(parts)):
                op=await self.service.create(code.full,parts[index],str(uuid5(UUID(request_id),str(index))))
                operation_ids.append(op['id'])
                # Keep 'creating' until every part is reserved. A crash can safely resume.
                (await run_local(self.update_batch, batch_id,operation_ids=operation_ids,state='creating'))
            (await run_local(self.update_batch, batch_id,state='ordering'))
        except Exception as exc:
            (await run_local(self.update_batch, batch_id,operation_ids=operation_ids,state='failed',
                              error=('Разделение требует разбора; повторный заказ запрещён: '+str(exc))[:1000]))
        return await self._refresh(batch_id)

    async def create(self, raw, parts, request_id, report_before_print=False):
        async with self.lock:
            try:return await self._create(raw,parts,request_id,report_before_print)
            except Exception as exc:
                raise DivisionError(str(exc)) from exc

    async def status(self, batch_id):
        async with self.lock:
            try:return await self._refresh(batch_id)
            except Exception as exc:raise DivisionError(str(exc)) from exc

    async def confirm(self, batch_id, scanned_cis):
        async with self.lock:
            try:
                current=await self._refresh(batch_id)
                if current['state']=='done' or (current['state']=='reporting' and not current['report_before_print']):
                    return current
                if current['state']!='ready_to_rescan':
                    raise ValueError('Разделение ещё не готово к подтверждению этикеток')
                row=(await run_local(self.store.one, 'SELECT * FROM division_auto_split_batches WHERE id=?',(batch_id,)))
                expected={item['cis'] for item in json.loads(row['expected_codes'])}
                if len(scanned_cis)!=len(set(scanned_cis)) or set(scanned_cis)!=expected:
                    raise ValueError('Повторно отсканируйте все подготовленные этикетки')
                if row['report_before_print']:
                    (await run_local(self.update_batch, batch_id,state='done',error=None))
                else:
                    jobs=await self.service.prepare_reports(json.loads(row['operation_ids']),True)
                    (await run_local(self.update_batch, batch_id,state='reporting',report_job_ids=[j['id'] for j in jobs],error=None))
                return await self._refresh(batch_id)
            except Exception as exc:raise DivisionError(str(exc)) from exc

    async def labels(self, batch_id):
        async with self.lock:
            try:
                current=await self._refresh(batch_id)
                allowed=('ready_to_rescan','done') if current['report_before_print'] else ('ready_to_rescan','reporting','done')
                if current['state'] not in allowed:
                    raise ValueError('Ожидайте готовности КМ')
                row=(await run_local(self.store.one, 'SELECT expected_codes FROM division_auto_split_batches WHERE id=?',(batch_id,)))
                return (await run_local(render_labels, json.loads(row['expected_codes']),self.settings.mode=='demo'))
            except Exception as exc:raise DivisionError(str(exc)) from exc

    def jobs(self):
        rows = self.store.all("""SELECT j.id,j.kind,j.target,j.inn,j.state,j.remote_id,j.error,
            j.remote_status,j.last_checked,j.check_error,j.created,
            EXISTS(SELECT 1 FROM division_receipts r WHERE r.job_id=j.id) receipt_available
            FROM division_jobs j WHERE j.kind IN ('order','report')
            ORDER BY j.created DESC LIMIT 500""")
        for job in rows:
            ops = self.service._job_ops(job)
            job['can_retry'] = job['kind']=='report' and job['state']=='rejected' and bool(ops) and all(o['state']=='ready' for o in ops)
            job['can_cancel'] = job['kind']=='order' and job['state']=='rejected' and all(o['state']=='order_rejected' and not o['new_code'] for o in ops)
        return {'jobs': rows}

    async def retry_report(self, job_id):
        async with self.lock:
            jobs = await self.service.retry_report(job_id)
            return {'jobs': [{'id': j['id'], 'state': j['state']} for j in jobs]}

    async def cancel_order(self, job_id):
        async with self.lock:
            job = (await run_local(self.service.job, job_id))
            if job['kind'] != 'order' or job['state'] != 'rejected':
                raise ValueError('Можно отменить только отклонённый заказ')
            # Keep batch reservations while any sibling has an issued code or
            # an unknown submission result. No remote cancellation is guessed.
            result = (await run_local(self.service.cancel, job_id))
            (await run_local(self._release_cancelled_batches))
            return {'id': result['id'], 'state': result['state']}

    def _release_cancelled_batches(self):
        with self.store.transaction() as db:
            for batch in db.execute('SELECT * FROM division_auto_split_batches').fetchall():
                ids = json.loads(batch['operation_ids'])
                states = [db.execute('SELECT state FROM division_operations WHERE id=?',(key,)).fetchone()['state'] for key in ids]
                if not states or any(state != 'cancelled' for state in states):
                    continue
                db.execute("UPDATE division_auto_split_batches SET state='cancelled',error=NULL,updated=? WHERE id=?",(now(),batch['id']))
                for split in db.execute('SELECT * FROM warehouse_splits WHERE external_batch_id=?',(batch['id'],)).fetchall():
                    self.warehouse._event(db,split['document_id'],'gtd_split_cancelled',dict(split))
                    db.execute('DELETE FROM warehouse_splits WHERE id=?',(split['id'],))
                    self.warehouse._bump(db,split['document_id'])

    async def advance_once(self):
        async with self.lock:
            (await run_local(self._release_cancelled_batches))
            for pending in (await run_local(self.store.all, """SELECT j.id FROM division_jobs j
                WHERE j.kind='report' AND j.state='accepted' AND NOT EXISTS (
                    SELECT 1 FROM division_auto_split_batches b,json_each(b.report_job_ids) r
                    WHERE r.value=j.id AND b.state NOT IN ('done','failed'))""")):
                try:
                    await self.service.poll_report(pending['id'])
                except Exception:
                    safe_failure(logging.getLogger(__name__), 'Division independent report check failed: %s',pending['id'])
            reservations=(await run_local(self.store.all, "SELECT * FROM warehouse_splits WHERE backend='local' AND external_batch_id IS NULL AND state='ordering'"))
            for row in reservations:
                try:
                    batch=await self._create(row['source_raw_code'],json.loads(row['parts']),row['request_id'],row['workflow']=='selected')
                    (await run_local(self.warehouse.update_split, row['document_id'],row['id'],batch))
                except Exception:
                    safe_failure(logging.getLogger(__name__), 'Division reservation recovery failed: %s',row['id'])
            for batch in (await run_local(self.store.all, "SELECT * FROM division_auto_split_batches WHERE state NOT IN ('done','failed','cancelled')")):
                try:
                    if batch['state']=='creating':
                        await self._create(batch['source_code'],json.loads(batch['parts']),batch['request_id'],bool(batch['report_before_print']))
                    else:
                        await self._refresh(batch['id'])
                except Exception:
                    safe_failure(logging.getLogger(__name__), 'Division status update failed: %s',batch['id'])

    async def _worker(self):
        await self.initialize()
        while True:
            try:await self.advance_once()
            except Exception:safe_failure(logging.getLogger(__name__), 'Division worker failed')
            await asyncio.sleep(3)

    def signer_next(self, thumbprint):
        with self.store.transaction() as db:
            db.execute('DELETE FROM division_signer_leases WHERE expires<?',(time.time(),))
            row=db.execute('''SELECT j.* FROM division_jobs j WHERE j.state='prepared'
                AND NOT EXISTS(SELECT 1 FROM division_signer_leases l WHERE l.job_id=j.id)
                AND (j.kind IN ('auth_true','auth_oms') OR EXISTS(
                    SELECT 1 FROM division_auto_split_batches b,json_each(b.operation_ids) op
                    WHERE b.state NOT IN ('failed','creating') AND (op.value=j.target OR EXISTS(
                        SELECT 1 FROM division_report_items ri WHERE ri.job_id=j.id AND ri.operation_id=op.value))))
                AND NOT EXISTS(SELECT 1 FROM division_auto_split_batches b,json_each(b.operation_ids) op
                    WHERE b.state='failed' AND (op.value=j.target OR EXISTS(
                        SELECT 1 FROM division_report_items ri WHERE ri.job_id=j.id AND ri.operation_id=op.value)))
                ORDER BY j.created,j.id LIMIT 1''').fetchone()
            if not row:return None
            job=self.service.job_view(row['id']);lease=secrets.token_urlsafe(32)
            db.execute('INSERT OR REPLACE INTO division_signer_leases VALUES(?,?,?,?)',
                       (row['id'],lease,job['sha256'],time.time()+180))
            return {key:job[key] for key in ('kind','inn','payload_base64','sha256','detached')} | {
                'id':'division:'+row['id'],'lease':lease,'thumbprint':thumbprint}

    async def signer_result(self, body):
        async with self.lock:
            job_id=body.id.removeprefix('division:')
            await run_local(self._claim_signer_lease, body, job_id)
            result=await self.service.submit(job_id,body.signature)
            # Authentication issued by the division engine also refreshes GIS access.
            if result['kind']=='auth_true' and result['state']=='done' and self.service.gateway.shared_tokens:
                (await run_local(self.service.gateway.shared_tokens.set, result['inn'],(await run_local(self.store.one,
                    "SELECT token FROM division_tokens WHERE inn=? AND kind='true'",(result['inn'],)))['token']))
            return {'id':body.id,'state':result['state'],'error':result.get('error')}

    def receipt_payload(self, job_id):
        row = self.store.one('SELECT payload FROM division_receipts WHERE job_id=?', (str(job_id),))
        return row['payload'] if row else None

    def configuration(self):
        return {'organizations':self.settings.organizations,'configured':self.enabled,
                'access':self.store.all('SELECT inn,kind,updated FROM division_tokens')}

    async def configure(self, organizations):
        async with self.lock:
            Settings.validate_organizations(organizations)
            if (await run_local(self.store.one, "SELECT id FROM division_auto_split_batches WHERE state NOT IN ('done','failed') LIMIT 1")):
                raise ValueError('Сначала завершите текущие разделения')
            await run_local(self._save_configuration, organizations)
            self.settings.organizations=organizations
            return (await run_local(self.configuration))

    async def auth_oms(self, inn):
        async with self.lock:
            existing=(await run_local(self.store.one, "SELECT id FROM division_jobs WHERE inn=? AND kind='auth_oms' AND state='prepared' ORDER BY created DESC LIMIT 1",(inn,)))
            job=(await run_local(self.service.job_view, existing['id'])) if existing else await self.service.prepare_auth(inn,'oms')
            return {'id':'division:'+job['id'],'state':job['state'],'inn':inn}

    def auth_job(self, job_id):
        job=self.service.job(job_id.removeprefix('division:'))
        return {key:job[key] for key in ('id','kind','inn','state','error')}
