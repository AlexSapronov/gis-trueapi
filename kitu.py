"""One XLS per transport unit, one signed aggregation document per batch."""
import asyncio
import logging
from contextlib import suppress
import base64
import hashlib
import hmac
import io
import json
import re
import secrets
import sqlite3
import time
from uuid import uuid4

import xlrd
from fastapi import APIRouter, Depends, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response
from reportlab.graphics.barcode.code128 import Code128
from reportlab.lib.units import mm
from reportlab.pdfgen.canvas import Canvas

from admin_auth import authorized
from local_work import run_local


def read_files(files, inn):
    seen = set()
    units = []
    names = []
    for name, raw in files:
        if not name.lower().endswith('.xls') or len(raw) > 1024 * 1024:
            raise HTTPException(422, 'Ожидается .xls до 1 МБ: ' + name)
        try:
            book = xlrd.open_workbook(file_contents=raw)
            sheet = book.sheet_by_index(0)
            if book.nsheets != 1 or sheet.ncols != 1 or not 1 <= sheet.nrows <= 100:
                raise ValueError()
            codes = sheet.col_values(0)
        except Exception as exc:
            raise HTTPException(422, name + ': нужен один лист, один столбец, 1–100 КИ') from exc
        for line, code in enumerate(codes, 1):
            if not isinstance(code, str) or not re.fullmatch(r'01[0-9]{14}21[!-~]{20}', code):
                raise HTTPException(422, f'{name}, строка {line}: нужен КИ РЭП без крипточасти')
            if code in seen:
                raise HTTPException(422, f'{name}, строка {line}: повтор КИ в пакете')
            seen.add(code)
        # Internal numeric KITU, not a GS1 SSCC. Even length for compact Code 128.
        number = inn + str(secrets.randbelow(10**14)).zfill(14)
        names.append(name)
        units.append(dict(unitSerialNumber=number, unitSerialNumberType='BOX',
                          aggregationType='AGGREGATION', sntins=codes))
    return names, dict(participantId=inn, aggregationUnits=units)


def labels(units):
    buf = io.BytesIO()
    pdf = Canvas(buf, pagesize=(58*mm, 40*mm))
    for unit in units:
        code = unit['unitSerialNumber']
        bar = Code128(code, barWidth=0.25*mm, barHeight=22*mm, quiet=False)
        bar.drawOn(pdf, (58*mm-bar.width)/2, 9*mm)
        pdf.showPage()
    pdf.save()
    return buf.getvalue()


def encoded(body):
    return base64.b64encode(body.encode()).decode()


class Batches:
    def __init__(self, store, service, enabled):
        self.store = store
        self.service = service
        self.enabled = enabled
    async def initialize(self):
        await run_local(self.init)

    def start(self):
        self.task = asyncio.create_task(self.watch())

    async def aclose(self):
        self.task.cancel()
        with suppress(asyncio.CancelledError):
            await self.task

    def pending(self):
        with self.store().connection() as db:
            return [dict(r) for r in db.execute("SELECT * FROM kitu_batches WHERE state='accepted'")]

    async def watch(self):
        while True:
            await asyncio.sleep(10)
            try:
                if self.enabled():
                    for row in await run_local(self.pending):
                        try:
                            await self.poll(row)
                        except Exception:
                            logging.warning('КИТУ %s: не удалось обновить статус ЧЗ', row['id'])
            except Exception:
                logging.exception('Не удалось получить очередь КИТУ')


    def init(self):
        with self.store().connection(True) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS kitu_batches(
                id TEXT PRIMARY KEY, names TEXT, body TEXT, state TEXT, lease TEXT,
                expiry REAL, remote TEXT, message TEXT DEFAULT '')""")
            db.execute("""CREATE TABLE IF NOT EXISTS kitu_claims(
                code TEXT PRIMARY KEY, batch TEXT NOT NULL)""")
            db.execute("UPDATE kitu_batches SET state='unknown' WHERE state='sending'")

    def draft(self, names, document):
        key = uuid4().hex
        with self.store().connection(True) as db:
            db.execute("""INSERT INTO kitu_batches(id,names,body,state)
                          VALUES(?,?,?,'draft')""",
                       (key, json.dumps(names), json.dumps(document, separators=(',', ':'))))
        return key

    def get(self, key):
        with self.store().connection() as db:
            row = db.execute('SELECT * FROM kitu_batches WHERE id=?', (key,)).fetchone()
            if not row:
                raise HTTPException(404, 'Пакет не найден')
            return dict(row)

    def history(self):
        with self.store().connection() as db:
            return [dict(row) for row in db.execute(
                "SELECT id,state,json_extract(names,'$[0]') AS first_name FROM kitu_batches ORDER BY rowid DESC LIMIT 50")]

    def queue(self, key):
        if not self.enabled():
            raise HTTPException(409, 'Проведение доступно только с настроенным подписантом в рабочем режиме')
        try:
            with self.store().connection(True) as db:
                if not db.execute("UPDATE kitu_batches SET state='queued' WHERE id=? AND state='draft'",
                                  (key,)).rowcount:
                    raise HTTPException(409, 'Пакет уже передан на подпись')
                body = db.execute('SELECT body FROM kitu_batches WHERE id=?', (key,)).fetchone()[0]
                for unit in json.loads(body)['aggregationUnits']:
                    for code in [unit['unitSerialNumber'], *unit['sntins']]:
                        db.execute('INSERT INTO kitu_claims VALUES(?,?)', (code, key))
        except sqlite3.IntegrityError as exc:
            raise HTTPException(409, 'КИ или КИТУ уже зарезервирован в другом пакете') from exc

    def signer_next(self, thumbprint):
        if not self.enabled():
            return None
        with self.store().connection(True) as db:
            row = db.execute("""SELECT * FROM kitu_batches WHERE state='queued'
                OR (state='leased' AND expiry<?) ORDER BY rowid LIMIT 1""", (time.time(),)).fetchone()
            if not row:
                return None
            lease = secrets.token_urlsafe(32)
            db.execute("UPDATE kitu_batches SET state='leased',lease=?,expiry=? WHERE id=?",
                       (lease, time.time()+180, row['id']))
            body = row['body']
            return dict(id='kitu:'+row['id'], kind='report', inn=json.loads(body)['participantId'],
                        payload_base64=encoded(body), sha256=hashlib.sha256(body.encode()).hexdigest(),
                        detached=True, thumbprint=thumbprint, lease=lease)

    def change(self, key, old, state, message='', remote=None, lease=None):
        with self.store().connection(True) as db:
            done = db.execute("""UPDATE kitu_batches SET state=?, message=?, remote=coalesce(?,remote)
                WHERE id=? AND state=? AND (? IS NULL OR (lease=? AND expiry>=?))""",
                (state, message, remote, key, old, lease, lease, time.time())).rowcount
            if not done:
                raise HTTPException(409, 'Статус пакета изменился')
            if state == 'failed':
                db.execute('DELETE FROM kitu_claims WHERE batch=?', (key,))

    async def check(self, doc):
        from service import _pair_info_records
        svc = self.service()
        token = await run_local(svc._org_token, doc['participantId'])
        for index, unit in enumerate(doc['aggregationUnits'], 1):
            codes = unit['sntins']
            records = _pair_info_records(await svc.client.info(codes, token), codes)
            for line, code in enumerate(codes, 1):
                rec = records.get(code) or {}
                ci = rec.get('cisInfo') or {}
                if (rec.get('errorCode') or rec.get('errorMessage') or ci.get('status') != 'INTRODUCED'
                        or ci.get('parent') or ci.get('parentCis') or ci.get('parentCode')
                        or ci.get('ownerInn') != doc['participantId']):
                    raise HTTPException(409, f'Файл {index}, строка {line}: проверьте статус, владельца и вложенность КИ')
        return token

    async def signer_result(self, result):
        from paper_withdrawal import receipt_document_id
        key = result.id[5:]
        row = await run_local(self.get, key)
        body = row['body']
        if (not self.enabled() or row['state'] != 'leased'
                or not hmac.compare_digest(row['lease'], result.lease)
                or not hmac.compare_digest(hashlib.sha256(body.encode()).hexdigest(), result.sha256)):
            raise HTTPException(409, 'Задание подписи недействительно')
        await run_local(self.change, key, 'leased', 'sending', lease=result.lease)
        try:
            token = await self.check(json.loads(body))
        except Exception as exc:
            msg = exc.detail if isinstance(exc, HTTPException) else 'Не удалось проверить КИ и токен организации'
            await run_local(self.change, key, 'sending', 'failed', msg)
            return dict(id=result.id, state='failed', message=msg)
        client = self.service().client
        try:
            response = await client.http.post(client._url('/api/v3/true-api/lk/documents/create'),
                params={'pg': 'radio'}, headers={'Authorization': 'Bearer '+token},
                json=dict(document_format='MANUAL', type='AGGREGATION_DOCUMENT',
                          product_document=encoded(body), signature=result.signature), timeout=60)
            if response.status_code in (400, 401, 403, 413, 415, 422):
                msg = f'ЧЗ HTTP {response.status_code}: '+response.text[:600]
                await run_local(self.change, key, 'sending', 'failed', msg)
                return dict(id=result.id, state='failed', message=msg)
            response.raise_for_status()
            remote = receipt_document_id(response)
        except Exception:
            await run_local(self.change, key, 'sending', 'unknown')
            return dict(id=result.id, state='unknown', message='Сверьте с ЛК ЧЗ')
        await run_local(self.change, key, 'sending', 'accepted', remote=remote)
        return dict(id=result.id, state='accepted')

    async def poll(self, row):
        from paper_withdrawal import same_document_id
        svc = self.service()
        remote = row['remote']
        token = await run_local(svc._org_token, json.loads(row['body'])['participantId'])
        response = await svc.client.http.get(svc.client._url('/api/v4/true-api/doc/'+remote+'/info'),
            params={'pg': 'radio'}, headers={'Authorization': 'Bearer '+token}, timeout=30)
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, list) or len(data) != 1 or not same_document_id(data[0].get('number'), remote):
            raise ValueError('Неоднозначный статус')
        info = data[0]
        errors = info.get('errors') or info.get('commonErrors')
        if info.get('status') == 'CHECKED_OK' and not errors:
            await run_local(self.change, row['id'], 'accepted', 'done')
        elif errors or info.get('status') in ('CHECKED_NOT_OK','PROCESSING_ERROR','PARSE_ERROR','CANCELLED'):
            await run_local(self.change, row['id'], 'accepted', 'review', str(errors or info['status'])[:800])


def install_kitu(app, templates, store, service, registry, settings):
    def require_admin(request: Request):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Войдите в админку')

    router = APIRouter(prefix='/admin/kitu', dependencies=[Depends(require_admin)])
    batches = Batches(store, service, lambda: bool(settings.signer_token and
                      settings.signer_thumbprint and not settings.is_mock and settings.environment != 'test'))

    @router.get('')
    async def page(request: Request, batch: str = ''):
        row = await run_local(batches.get, batch) if batch else None
        units = json.loads(row['body'])['aggregationUnits'] if row else []
        return templates.TemplateResponse(request=request, name='kitu.html', context=dict(
            orgs=registry.all(), row=row, history=await run_local(batches.history),
            pairs=list(zip(json.loads(row['names']), units)) if row else [],
            inn=json.loads(row['body'])['participantId'] if row else '',
            total=sum(len(u['sntins']) for u in units), states=STATES),
            headers={'Cache-Control': 'no-store'})

    @router.post('/preview')
    async def preview(files: list[UploadFile], inn: str = Form(...)):
        if not registry.has(inn) or not re.fullmatch('[0-9]{10}([0-9]{2})?', inn) or not 1 <= len(files) <= 50:
            raise HTTPException(422, 'Выберите организацию и от 1 до 50 файлов')
        raw = [(f.filename or '', await f.read(1024*1024+1)) for f in files]
        names, doc = await run_local(read_files, raw, inn)
        return {'id': await run_local(batches.draft, names, doc)}

    @router.post('/{key}/send')
    async def send(key: str):
        await run_local(batches.queue, key)
        return {'id': key}

    @router.get('/{key}/labels.pdf')
    async def download(key: str):
        row = await run_local(batches.get, key)
        if row['state'] != 'done':
            raise HTTPException(409, 'Пакет ещё не подтверждён ЧЗ')
        content = await run_local(labels, json.loads(row['body'])['aggregationUnits'])
        return Response(content, media_type='application/pdf', headers={'Cache-Control': 'no-store',
            'Content-Disposition': f'attachment; filename="KITU-{key}.pdf"'})

    app.include_router(router)
    return batches


STATES = dict(draft='Предпросмотр', queued='В очереди на подпись', leased='На подписи',
              sending='Проверка КИ и отправка', accepted='ЧЗ обрабатывает документ',
              done='Подтверждено ЧЗ', failed='Не отправлено или отклонено при приёме',
              unknown='Ответ не получен. Проверьте документ в ЛК ЧЗ. Повтор заблокирован.',
              review='Ошибка обработки. Сверьте состав в ЛК ЧЗ. Повтор заблокирован.')
