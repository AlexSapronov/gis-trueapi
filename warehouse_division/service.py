from local_work import run_local
from operation_diagnostics import timed_async, safe_failure
import asyncio
import base64
import hashlib
import json
from uuid import uuid4
from .codes import parse, with_quantity, division_entry
from .db import now
from .clients import RemoteError, error_detail
from .labels import render_label, display_pn


def canonical(value):
    return json.dumps(value, ensure_ascii=False, separators=(',', ':'))


class Service:
    def _mark_conflicting_report(self, job_id):
        with self.store.transaction() as db:
            db.execute("UPDATE division_jobs SET error=?,updated=? WHERE id=? AND state='accepted'",
                       ('Противоречивая квитанция ЧЗ: требуется разбор; повтор заблокирован', now(), job_id))

    def _mark_incomplete_report(self, detail, job_id):
        with self.store.transaction() as db:
            db.execute('UPDATE division_jobs SET error=?,updated=? WHERE id=? AND state=\'accepted\'',
                       ('Полное успешное нанесение не подтверждено' + (': ' + detail if detail else ''), now(), job_id))

    def _mark_codes_unknown(self, exc, op_id):
        with self.store.transaction() as db:
            db.execute("UPDATE division_operations SET state='codes_unknown',error=?,updated=? WHERE id=? AND state='codes_fetching'", (str(exc), now(), op_id))

    def _save_received_code(self, new_code, op_id, result):
        with self.store.transaction() as db:
            db.execute("UPDATE division_operations SET state='ready',new_code=?,block_id=?,error=NULL,updated=? WHERE id=?", (new_code, result['blockId'], now(), op_id))
            self.store.event(db, op_id, 'code_received', result['blockId'])

    def _reject_order(self, error, op_id, status):
        with self.store.transaction() as db:
            db.execute("UPDATE division_operations SET state='order_rejected',error=?,updated=? WHERE id=? AND state='order_pending'", (error, now(), op_id))
            db.execute("UPDATE division_jobs SET state='rejected',error=?,remote_status=?,last_checked=?,updated=? WHERE kind='order' AND target=? AND state='accepted'", (error, status, now(), now(), op_id))

    def _save_submission_failure(self, exc, job, job_id, ops, state, uncertain):
        with self.store.transaction() as db:
            db.execute('UPDATE division_jobs SET state=?,error=?,updated=? WHERE id=?', (state, str(exc), now(), job_id))
            for op in ops:
                op_state = ('order_unknown' if uncertain else 'order_rejected') if job['kind'] == 'order' else ('report_unknown' if uncertain else 'ready')
                db.execute('UPDATE division_operations SET state=?,error=?,updated=? WHERE id=?', (op_state, str(exc), now(), op['id']))
            self.store.event(db, job_id, state, str(exc))

    def _save_access(self, job, job_id, token):
        with self.store.transaction() as db:
            db.execute('INSERT OR REPLACE INTO division_tokens(inn,kind,token,updated) VALUES(?,?,?,?)',
                       (job['inn'], job['kind'][5:], token, now()))
            db.execute("UPDATE division_jobs SET state='done',updated=? WHERE id=?", (now(), job_id))

    def _reserve_reports(self, groups, job_ids, ops, replaces_job):
        with self.store.transaction() as db:
            for op in ops:
                actual = db.execute('SELECT state FROM division_operations WHERE id=?', (op['id'],)).fetchone()
                if actual['state'] != 'ready':
                    raise ValueError('Операцию уже включили в другой отчёт; обновите список')
                if db.execute("SELECT 1 FROM division_operations WHERE source=? AND state IN ('report_prepared','report_sending','report_unknown','report_pending')", (op['source'],)).fetchone():
                    raise ValueError('По исходному КМ есть незавершённый отчёт')
            for inn, group in groups.items():
                body = canonical({'productGroup': 'radio', 'utilisationType': 'DIVISIONMARK',
                                  'sntins': [division_entry(o['new_code'], o['source_code']) for o in group],
                                  'attributes': {'participantId': inn}})
                job_id = self._insert_job(db, 'report', inn, None, body)
                for op in group:
                    db.execute('INSERT INTO division_report_items(job_id,operation_id) VALUES(?,?)', (job_id, op['id']))
                    db.execute("UPDATE division_operations SET state='report_prepared',error=NULL,updated=? WHERE id=?", (now(), op['id']))
                job_ids.append(job_id)
            if replaces_job:
                for batch in db.execute('SELECT id,report_job_ids FROM division_auto_split_batches').fetchall():
                    reports = json.loads(batch['report_job_ids'])
                    if replaces_job in reports:
                        reports = [j for j in reports if j != replaces_job] + job_ids
                        db.execute("UPDATE division_auto_split_batches SET state='reporting',report_job_ids=?,error=NULL,updated=? WHERE id=?",
                                   (canonical(reports),now(),batch['id']))
                        if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='warehouse_splits'").fetchone():
                            db.execute("UPDATE warehouse_splits SET state='reporting',error='',updated_at=? WHERE external_batch_id=?",
                                       (now(),batch['id']))
                        self.store.event(db,batch['id'],'report_retry',replaces_job)

    def _validate_available(self, info):
        with self.store.transaction() as db:
            available = self._available(db, info)
            if available < 1:
                raise ValueError('Недостаточный остаток после разделений')

    def _reserve_division(self, code, fingerprint, info, op_id, order, quantity, request_id):
        with self.store.transaction() as db:
            existing = db.execute('SELECT id,fingerprint FROM division_operations WHERE request_id=?', (request_id,)).fetchone()
            if existing:
                if existing['fingerprint'] != fingerprint:
                    raise ValueError('Идентификатор запроса уже использован')
                op_id = existing['id']
            else:
                available = self._available(db, info)
                if quantity >= available:
                    raise ValueError(f'Можно отделить от 1 до {max(0, available-1)} шт. с учётом ожидающих операций')
                if db.execute("SELECT 1 FROM division_operations WHERE source=? AND state IN ('report_prepared','report_sending','report_unknown','report_pending')", (code.cis,)).fetchone():
                    raise ValueError('По исходному КМ уже готовится или обрабатывается отчёт; дождитесь результата')
                db.execute('INSERT OR IGNORE INTO division_sources(cis,full,gtin,inn,pn,baseline) VALUES(?,?,?,?,?,?)',
                           (code.cis, code.full, code.gtin, info['inn'], info['pn'], info['quantity']))
                db.execute('INSERT INTO division_operations(id,request_id,fingerprint,source,inn,quantity,pn,state,created,updated) VALUES(?,?,?,?,?,?,?,?,?,?)',
                           (op_id, request_id, fingerprint, code.cis, info['inn'], quantity, info['pn'], 'awaiting_signature', now(), now()))
                self._insert_job(db, 'order', info['inn'], op_id, canonical(order))
                self.store.event(db, op_id, 'reserved', str(quantity))
        return op_id

    def _save_auth_job(self, challenge, inn, kind):
        with self.store.transaction() as db:
            job_id = self._insert_job(db, 'auth_' + kind, inn, None, canonical(challenge))
        return job_id

    def _available_quantity(self, info):
        with self.store.transaction() as db:
            available = self._available(db, info)
        return available

    def recover_interrupted(self, job_id=None):
        # A dispatch or consuming GET may have reached OMS before cancellation.
        # Preserve its reservation; only reconciliation may resolve uncertainty.
        with self.store.transaction() as db:
            condition, args = (' AND id=?', (job_id,)) if job_id else ('', ())
            jobs = list(db.execute("SELECT id,kind,target FROM division_jobs WHERE state='sending'" + condition, args))
            for job in jobs:
                db.execute("UPDATE division_jobs SET state='unknown',error=?,updated=? WHERE id=?",
                    ('Process stopped during dispatch; automatic replay blocked', now(), job['id']))
                for op in self._job_ops(job):
                    db.execute("UPDATE division_operations SET state=?,error=?,updated=? WHERE id=? AND state IN ('order_sending','report_sending')",
                        ('order_unknown' if job['kind']=='order' else 'report_unknown',
                         'Dispatch outcome unknown', now(), op['id']))
            if job_id is None:
                db.execute("UPDATE division_operations SET state='codes_unknown',error=?,updated=? WHERE state='codes_fetching'",
                    ('Code retrieval interrupted; automatic replay blocked', now()))

    def __init__(self, settings, store, gateway):
        self.settings, self.store, self.gateway = settings, store, gateway

    def operation(self, operation_id):
        op = self.store.one('SELECT o.*,s.gtin,s.full source_code FROM division_operations o JOIN division_sources s ON s.cis=o.source WHERE o.id=?', (operation_id,))
        if not op:
            raise ValueError('Операция не найдена')
        return {**op, 'pn': display_pn(op['pn'])}

    def job(self, job_id):
        job = self.store.one('SELECT * FROM division_jobs WHERE id=?', (job_id,))
        if not job:
            raise ValueError('Задание не найдено')
        return job

    def _available(self, db, info):
        source = db.execute('SELECT * FROM division_sources WHERE cis=?', (info['cis'],)).fetchone()
        if source is None:
            return info['quantity']
        if source['inn'] != info['inn'] or source['pn'] != info['pn']:
            raise ValueError('Изменились владелец или PN исходного КМ; требуется разбор')
        sums = db.execute("SELECT COALESCE(SUM(CASE WHEN state='done' THEN quantity ELSE 0 END),0) done, COALESCE(SUM(CASE WHEN state NOT IN ('done','cancelled') THEN quantity ELSE 0 END),0) pending FROM division_operations WHERE source=?", (info['cis'],)).fetchone()
        expected = source['baseline'] - sums['done']
        if info['quantity'] != expected:
            raise ValueError(f'Остаток ЧЗ ({info["quantity"]}) отличается от ожидаемого ({expected}). Дождитесь обновления ЧЗ или разберите изменение через ЛК')
        return expected - sums['pending']

    async def scan(self, raw):
        if self.settings.mode == 'live' and not self.settings.organizations:
            raise ValueError('Сначала добавьте вашу организацию в «Настройки» и подключите Windows-подписант')
        info = await self.gateway.info(raw)
        available = await run_local(self._available_quantity, info)
        return {**info, 'pn': display_pn(info['pn']), 'available': available, 'reserved': info['quantity'] - available,
                'max_quantity': max(0, available - 1),
                'organization': self.gateway.org(info['inn'])['name']}

    def _insert_job(self, db, kind, inn, target, body):
        job_id = str(uuid4())
        db.execute('INSERT INTO division_jobs(id,kind,inn,target,body,state,created,updated) VALUES(?,?,?,?,?,?,?,?)',
                   (job_id, kind, inn, target, body, 'prepared', now(), now()))
        self.store.event(db, job_id, 'prepared', kind)
        return job_id

    async def prepare_auth(self, inn, kind):
        if kind not in ('true', 'oms'):
            raise ValueError('Некорректный вид доступа')
        challenge = await self.gateway.challenge(inn)
        job_id = await run_local(self._save_auth_job, challenge, inn, kind)
        return (await run_local(self.job_view, job_id))

    def job_view(self, job_id):
        job = self.job(job_id)
        auth = job['kind'].startswith('auth_')
        payload = json.loads(job['body'])['data'] if auth else job['body']
        return {**job, 'payload_base64': base64.b64encode(payload.encode('utf-8')).decode('ascii'),
                'detached': not auth, 'sha256': hashlib.sha256(payload.encode('utf-8')).hexdigest(),
                'organization': self.gateway.org(job['inn'])['name']}

    async def create(self, raw, quantity, request_id):
        if type(quantity) is not int or quantity < 1:
            raise ValueError('Введите положительное целое количество')
        code = parse(raw)
        if self.settings.mode == 'live' and code.gtin.startswith('029'):
            raise ValueError('Эмиссия REAPPLY недоступна для технического GTIN диапазона 029')
        fingerprint = hashlib.sha256(canonical([code.full, quantity]).encode()).hexdigest()
        existing = (await run_local(self.store.one, 'SELECT id,fingerprint FROM division_operations WHERE request_id=?', (request_id,)))
        if existing:
            if existing['fingerprint'] != fingerprint:
                raise ValueError('Идентификатор запроса уже использован с другими данными')
            return (await run_local(self.operation, existing['id']))
        info = await self.gateway.info(raw)
        # Validate the printable PN/quantity BEFORE any paid emission starts.
        dummy = '01' + code.gtin + '215' + 'X' * 19 + '\x1d93dGVz'
        (await run_local(render_label, with_quantity(dummy, quantity), info['pn'], quantity, self.settings.mode == 'demo'))
        org = self.gateway.org(info['inn'])
        if self.settings.mode == 'live':
            (await run_local(self.gateway.token, info['inn'], 'oms'))
        op_id = str(uuid4())
        order = {'productGroup': 'radio', 'products': [{'gtin': code.gtin, 'quantity': 1,
                 'serialNumberType': 'OPERATOR', 'templateId': org['template_id'], 'cisType': 'UNIT'}],
                 'attributes': {'releaseMethodType': 'REAPPLY', 'paymentType': 1, 'productionOrderId': op_id}}
        # Optional for global-range GTINs whose cards require owner identification.
        if org.get('producer_inn'):
            order['products'][0]['attributes'] = {'producer': org['producer_inn']}
        op_id = await run_local(self._reserve_division, code, fingerprint, info, op_id, order, quantity, request_id)
        return (await run_local(self.operation, op_id))

    async def _validate_sources(self, ops):
        checked = set()
        for op in ops:
            if op['source'] in checked:
                continue
            checked.add(op['source'])
            info = await self.gateway.info(op['source_code'], op['inn'])
            await run_local(self._validate_available, info)

    async def _validate_new_codes(self, ops):
        for op in ops:
            if not op['new_code']:
                raise ValueError('Новый КМ ещё не получен')
            await self.gateway.registered_code(op['new_code'], op['inn'])


    def _record_check(self, table, entity, status=None, error=None, kind=None, payload=None):
        with self.store.transaction() as db:
            db.execute(f'UPDATE {table} SET last_checked=?,check_error=? WHERE id=?', (now(), error, entity))
            if status is not None:
                db.execute(f'UPDATE {table} SET remote_status=? WHERE id=?', (status, entity))
            if payload is not None:
                db.execute('INSERT INTO division_remote_checks(entity,kind,checked_at,payload) VALUES(?,?,?,?)',
                           (entity, kind, now(), canonical(payload)))


    async def retry_report(self, job_id):
        job = (await run_local(self.job, job_id))
        if job['kind'] != 'report' or job['state'] != 'rejected':
            raise ValueError('Повтор доступен только для отклонённого отчёта')
        # A fresh signature/job, using exactly the already issued codes. The old
        # report and its remote ID/receipts remain immutable for reconciliation.
        return await self.prepare_reports([op['id'] for op in (await run_local(self._job_ops, job))], True, replaces_job=job_id)


    def _save_receipts(self, job_id, receipts):
        with self.store.transaction() as db:
            db.execute('INSERT OR REPLACE INTO division_receipts VALUES (?,?,?)', (job_id, canonical(receipts), now()))
        self._record_check('division_jobs', job_id, kind='receipt', payload=receipts)

    async def prepare_reports(self, ids, confirmed, replaces_job=None):
        if confirmed is not True or not ids or len(ids) != len(set(ids)) or len(ids) > 1000:
            raise ValueError('Выберите до 1000 разных операций и подтвердите нанесение этикеток')
        ops = [(await run_local(self.operation, i)) for i in ids]
        if any(o['state'] != 'ready' for o in ops):
            raise ValueError('В отчёт можно включить только операции с готовой этикеткой')
        await self._validate_sources(ops)
        await self._validate_new_codes(ops)
        groups = {}
        for op in ops:
            groups.setdefault(op['inn'], []).append(op)
        job_ids = []
        await run_local(self._reserve_reports, groups, job_ids, ops, replaces_job)
        return [(await run_local(self.job_view, i)) for i in job_ids]

    def _job_ops(self, job):
        if job['kind'] == 'order':
            return [self.operation(job['target'])]
        if job['kind'] == 'report':
            return [self.operation(r['operation_id']) for r in self.store.all('SELECT operation_id FROM division_report_items WHERE job_id=?', (job['id'],))]
        return []

    def _claim_submission(self, job_id, job, ops):
        with self.store.transaction() as db:
            changed = db.execute("UPDATE division_jobs SET state='sending',updated=? WHERE id=? AND state='prepared'", (now(), job_id)).rowcount
            if not changed:
                return False
            for op in ops:
                db.execute('UPDATE division_operations SET state=?,updated=? WHERE id=?',
                           ('order_sending' if job['kind'] == 'order' else 'report_sending', now(), op['id']))
            self.store.event(db, job_id, 'sending')
        return True

    @timed_async('division.submit', id_arg=1)
    async def submit(self, job_id, signature):
        job = (await run_local(self.job, job_id))
        if job['state'] != 'prepared':
            # Idempotent UI retries never perform a second external POST.
            return (await run_local(self.job_view, job_id))
        if self.settings.mode == 'live':
            try:
                decoded = base64.b64decode(''.join(signature.split()), validate=True)
                if len(decoded) < 64:
                    raise ValueError()
            except Exception:
                raise ValueError('Некорректная CMS-подпись в Base64')
        ops = (await run_local(self._job_ops, job))
        if ops:
            await self._validate_sources(ops)
            if job['kind'] == 'report':
                await self._validate_new_codes(ops)
        try:
            if not await run_local(self._claim_submission, job_id, job, ops):
                return await run_local(self.job_view, job_id)
            if job['kind'].startswith('auth_'):
                token = await self.gateway.sign_in(job, signature)
                await run_local(self._save_access, job, job_id, token)
            else:
                result = await self.gateway.oms(job['inn'], '/api/v3/order' if job['kind'] == 'order' else '/api/v3/utilisation',
                                                body=job['body'], signature=''.join(signature.split()))
                remote_id = result.get('orderId' if job['kind'] == 'order' else 'reportId')
                if not remote_id:
                    raise RemoteError('ЧЗ не вернул идентификатор; автоматический повтор запрещён', uncertain=True)
                (await run_local(self._accepted, job, remote_id))
        except asyncio.CancelledError:
            await run_local(self.recover_interrupted, job_id)
            raise
        except (RemoteError, ValueError) as exc:
            # ValueError after dispatch is uncertain too (e.g. malformed response).
            uncertain = not isinstance(exc, RemoteError) or exc.uncertain
            state = 'unknown' if uncertain else 'rejected'
            await run_local(self._save_submission_failure, exc, job, job_id, ops, state, uncertain)
        return (await run_local(self.job_view, job_id))

    def _accepted(self, job, remote_id):
        from uuid import UUID
        try:
            UUID(remote_id)
        except (ValueError, TypeError):
            raise RemoteError('Некорректный идентификатор ЧЗ; проверьте ЛК', uncertain=True)
        with self.store.transaction() as db:
            db.execute("UPDATE division_jobs SET state='accepted',remote_id=?,error=NULL,updated=? WHERE id=?", (remote_id, now(), job['id']))
            for op in self._job_ops(job):
                if job['kind'] == 'order':
                    db.execute("UPDATE division_operations SET state='order_pending',order_id=?,error=NULL,updated=? WHERE id=?", (remote_id, now(), op['id']))
                else:
                    db.execute("UPDATE division_operations SET state='report_pending',report_id=?,error=NULL,updated=? WHERE id=?", (remote_id, now(), op['id']))
            self.store.event(db, job['id'], 'accepted', remote_id)

    async def recover(self, job_id, remote_id):
        job = (await run_local(self.job, job_id))
        if job['state'] not in ('unknown', 'sending') or job['kind'] not in ('order', 'report'):
            raise ValueError('Восстановление доступно только при неизвестном результате отправки')
        from uuid import UUID
        UUID(remote_id)
        if job['kind'] == 'order':
            op = (await run_local(self.operation, job['target']))
            result = await self.gateway.oms(job['inn'], '/api/v3/order/status', {'orderId': remote_id, 'gtin': op['gtin']})
            if not isinstance(result, list) or not result or any(r.get('gtin', op['gtin']) != op['gtin'] for r in result):
                raise ValueError('Заказ не найден для этого GTIN')
        else:
            # A report ID alone cannot prove it belongs to this signed payload.
            # Require manual administrator reconciliation rather than hiding data.
            raise ValueError('Неизвестный результат отчёта: нужен разбор квитанции в ЛК; повторная отправка заблокирована')
        (await run_local(self._accepted, job, remote_id))
        return (await run_local(self.job_view, job_id))

    def _claim_codes(self, op_id):
        with self.store.transaction() as db:
            if not db.execute("UPDATE division_operations SET state='codes_fetching',updated=? WHERE id=? AND state='order_pending'", (now(), op_id)).rowcount:
                return False
        return True

    @timed_async('division.poll_order', id_arg=1)
    async def poll_order(self, op_id):
        op = (await run_local(self.operation, op_id))
        if op['state'] != 'order_pending':
            return op
        try:
            result = await self.gateway.oms(op['inn'], '/api/v3/order/status', {'orderId': op['order_id'], 'gtin': op['gtin']})
            if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
                raise ValueError('Неожиданный ответ статуса заказа')
        except (RemoteError, ValueError) as exc:
            (await run_local(self._record_check, 'division_operations', op_id, error=str(exc)))
            raise
        status = result[0].get('bufferStatus')
        order_job = (await run_local(self.store.one, "SELECT id FROM division_jobs WHERE kind='order' AND target=? ORDER BY created DESC LIMIT 1", (op_id,)))
        if order_job:
            (await run_local(self._record_check, 'division_jobs', order_job['id'], status=status))
        (await run_local(self._record_check, 'division_operations', op_id, status=status, kind='order', payload=result))
        if status in ('REJECTED', 'FAILED'):
            error = error_detail(result) or ('СУЗ: ' + status)
            await run_local(self._reject_order, error, op_id, status)
            return (await run_local(self.operation, op_id))
        if result[0].get('bufferStatus') != 'ACTIVE' or result[0].get('availableCodes', 0) < 1:
            return op
        # GET /codes consumes the buffer. Claim it durably; never retry blindly.
        try:
            if not await run_local(self._claim_codes, op_id):
                return await run_local(self.operation, op_id)
            result = await self.gateway.oms(op['inn'], '/api/v3/codes', {'orderId': op['order_id'], 'gtin': op['gtin'], 'quantity': 1})
            codes = result.get('codes', [])
            if len(codes) != 1 or parse(codes[0]).gtin != op['gtin'] or not result.get('blockId'):
                raise ValueError('Неожиданные данные полученного КМ; требуется разбор')
            new_code = with_quantity(codes[0], op['quantity'])
            # Persist raw issued code even if a later PDF generation fails.
            await run_local(self._save_received_code, new_code, op_id, result)
        except asyncio.CancelledError:
            await run_local(self._mark_codes_unknown, ValueError('Code retrieval interrupted; automatic replay blocked'), op_id)
            raise
        except (RemoteError, ValueError) as exc:
            await run_local(self._mark_codes_unknown, exc, op_id)
            raise
        return (await run_local(self.operation, op_id))

    def label(self, op_id):
        op = self.operation(op_id)
        if not op['new_code']:
            raise ValueError('Новый КМ ещё не получен')
        labels = self.settings.data / 'labels'
        labels.mkdir(mode=0o700, exist_ok=True)
        # Bump the PDF cache version when label rendering changes: previously
        # generated v4 PDFs can still contain the "Модель / Артикул" prefix.
        path = labels / (op_id + '-v5.pdf')
        if not path.exists():
            payload = render_label(op['new_code'], op['pn'], op['quantity'], self.settings.mode == 'demo')
            temporary = path.with_suffix('.tmp-' + uuid4().hex)
            temporary.write_bytes(payload)
            temporary.chmod(0o600)
            temporary.replace(path)
        with self.store.transaction() as db:
            self.store.event(db, op_id, 'pdf_download')
        return path

    def _finish_report(self, job_id, job, status, error):
        with self.store.transaction() as db:
            if not db.execute("UPDATE division_jobs SET state=?,error=?,updated=? WHERE id=? AND state='accepted'",
                ('done' if status == 'SUCCESS' else 'rejected', error, now(), job_id)).rowcount:
                return
            for op in self._job_ops(job):
                db.execute('UPDATE division_operations SET state=?,error=?,updated=? WHERE id=?',
                    ('done' if status == 'SUCCESS' else 'ready', error, now(), op['id']))
            self.store.event(db, job_id, 'report_' + status.lower(), error or '')

    @timed_async('division.poll_report', id_arg=1)
    async def poll_report(self, job_id):
        job = (await run_local(self.job, job_id))
        if job['kind'] != 'report' or job['state'] != 'accepted':
            return (await run_local(self.job_view, job_id))
        try:
            result = await self.gateway.oms(job['inn'], '/api/v3/report/info', {'reportId': job['remote_id']})
            if not isinstance(result, dict) or not isinstance(result.get('reportStatus'), str):
                raise ValueError('Неожиданный ответ статуса отчёта')
        except (RemoteError, ValueError) as exc:
            (await run_local(self._record_check, 'division_jobs', job_id, error=str(exc)))
            raise
        status = result['reportStatus']
        (await run_local(self._record_check, 'division_jobs', job_id, status=status, kind='report', payload=result))
        if status not in ('SUCCESS', 'REJECTED', 'FAILED'):
            return (await run_local(self.job_view, job_id))
        receipts = None
        receipt_error = None
        try:
            receipts = await self.gateway.oms(job['inn'], '/api/v3/receipts/receipt', {'resultDocId': job['remote_id']})
            (await run_local(self._save_receipts, job_id, receipts))
        except (RemoteError, ValueError) as exc:
            receipt_error = str(exc)
            (await run_local(self._record_check, 'division_jobs', job_id, error=receipt_error))
        rows = receipts.get('results') if isinstance(receipts, dict) else None
        relevant = [r for r in rows if isinstance(r, dict) and r.get('resultDocId') == job['remote_id']] if isinstance(rows, list) else []
        if status == 'SUCCESS' and (not relevant or any(r.get('state') != 'SUCCESS' or type(r.get('code')) is not int or r['code'] != 0 for r in relevant)):
            # Partial/conflicting success must never free the codes for a retry.
            detail = '; '.join(filter(None, (error_detail(relevant), receipt_error)))
            await run_local(self._mark_incomplete_report, detail, job_id)
            return (await run_local(self.job_view, job_id))
        if status in ('FAILED', 'REJECTED') and any(r.get('state') in ('SUCCESS', 'PARTIALLY_SUCCESS') for r in relevant):
            await run_local(self._mark_conflicting_report, job_id)
            return (await run_local(self.job_view, job_id))
        error = None if status == 'SUCCESS' else ('СУЗ: ' + status + '. ' + (error_detail(relevant) or error_detail(result) or 'Отчёт отклонён ЧЗ'))
        await run_local(self._finish_report, job_id, job, status, error)
        return (await run_local(self.job_view, job_id))

    def cancel(self, job_id):
        job = self.job(job_id)
        rejected_order = job['kind'] == 'order' and job['state'] == 'rejected'
        if job['state'] != 'prepared' and not rejected_order:
            raise ValueError('Отменить можно неотправленное задание или отклонённый заказ')
        with self.store.transaction() as db:
            if rejected_order:
                op = db.execute('SELECT state,new_code FROM division_operations WHERE id=?', (job['target'],)).fetchone()
                if not op or op['state'] != 'order_rejected' or op['new_code']:
                    raise ValueError('Освобождение резерва не подтверждено: требуется разбор заказа')
            if not db.execute("UPDATE division_jobs SET state='cancelled',updated=? WHERE id=? AND state=?", (now(), job_id, job['state'])).rowcount:
                raise ValueError('Задание уже отправляется')
            for op in self._job_ops(job):
                db.execute('UPDATE division_operations SET state=?,updated=? WHERE id=?',
                           ('cancelled' if job['kind'] == 'order' else 'ready', now(), op['id']))
            self.store.event(db, job_id, 'cancelled')
        return self.job_view(job_id)

    def state(self, history=False):
        organizations = []
        for org in self.settings.organizations:
            tokens = self.store.all('SELECT kind,updated FROM division_tokens WHERE inn=?', (org['inn'],))
            organizations.append({'inn': org['inn'], 'name': org['name'], 'tokens': tokens})
        condition = "o.state IN ('done','cancelled')" if history else "o.state NOT IN ('done','cancelled')"
        condition += ' AND o.id NOT IN (SELECT value FROM division_auto_split_batches,json_each(operation_ids))'
        operations = self.store.all('SELECT o.*,s.gtin FROM division_operations o JOIN division_sources s ON s.cis=o.source WHERE ' + condition + ' ORDER BY o.created DESC LIMIT 500')
        operations = [{**op, 'pn': display_pn(op['pn'])} for op in operations]
        jobs = self.store.all("""
            SELECT j.id,j.kind,j.inn,j.target,j.state,j.remote_id,j.error,j.created
            FROM division_jobs j
            WHERE j.state NOT IN ('done','cancelled')
              AND j.id NOT IN (
                SELECT internal_job.id FROM division_jobs internal_job
                LEFT JOIN division_report_items internal_ri ON internal_ri.job_id=internal_job.id
                WHERE internal_job.target IN (SELECT value FROM division_auto_split_batches,json_each(operation_ids))
                   OR internal_ri.operation_id IN (SELECT value FROM division_auto_split_batches,json_each(operation_ids)))
              AND NOT (
                j.kind='report' AND j.state='rejected'
                AND EXISTS (SELECT 1 FROM division_report_items ri WHERE ri.job_id=j.id)
                AND NOT EXISTS (
                    SELECT 1
                    FROM division_report_items ri
                    JOIN division_operations o ON o.id=ri.operation_id
                    WHERE ri.job_id=j.id AND o.state!='done'
                )
              )
            ORDER BY j.created DESC LIMIT 500
        """)
        return {'mode': self.settings.mode, 'file_signing_enabled': self.settings.file_signing_enabled,
                'organizations': organizations, 'operations': operations, 'jobs': jobs,
                'demo_code': '0104640638345218215DEMO000000000000000\u001d93dGVz\u001d30100' if self.settings.mode == 'demo' else None}

