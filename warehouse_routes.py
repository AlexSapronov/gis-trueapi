"""Warehouse HTTP boundary; administrator sessions are shared with token management."""
from __future__ import annotations

from local_work import run_local

import asyncio
import re
from uuid import UUID
from datetime import date
from urllib.parse import quote
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import HTMLResponse, Response, RedirectResponse
from pydantic import BaseModel, Field

from admin_auth import authorized
from app_settings import ApplicationSettings, SettingsUpdate, defaults
from models import AppError, ErrorCategory
from buildinfo import get_build_id, get_static_version
from config import settings
from organizations import registry
from datamatrix import parse as parse_km
from warehouse_excel import MAX_FILE_SIZE, export_shipment, export_flarp, export_flarp_many, scan_data, template, import_xlsx
from warehouse_labels import missing_receipt_pdf
from warehouse_scan_labels import scan_history, public_entry, find_scan_label, scan_label_pdf
from warehouse_service import check_document, import_document, split_needs_refresh, select_split_source, add_warehouse_scan
from warehouse_store import WarehouseError
from warehouse_division.errors import DivisionError
from shipment_bulk import import_bulk
from upd_xml import MAX_XML_SIZE, inspect_xml, document_for_xml, check_document as check_upd_document


class ScanBody(BaseModel):
    code: str = Field(min_length=1, max_length=4096)
    document_gtin: str | None = Field(default=None, pattern=r'^[0-9]{14}$')
    pn_confirmed: bool = False
    pn_line_id: str | None = Field(default=None, pattern=r'^[0-9a-f]{32}$')


class MobileScanBody(ScanBody):
    live_check: bool | None = None
    protocol: Literal[1]
    instance_id: str = Field(min_length=36, max_length=36)
    request_id: str = Field(pattern=r'^[0-9a-fA-F-]{36}$')
    document_id: str = Field(pattern=r'^[0-9a-f]{32}$')
    operation: Literal['receipt', 'shipment']
    version: int = Field(ge=0)
    revision: int = Field(ge=0)


class FlarpExportBody(BaseModel):
    document_ids: list[Annotated[str, Field(min_length=1, max_length=100)]] = Field(min_length=1, max_length=200)
    file_format: Literal['xlsx', 'zip'] = 'xlsx'


class ScanSettingsBody(BaseModel):
    enabled: bool


class DocumentLookup(BaseModel):
    code: str = Field(min_length=1,max_length=4096)
    kind: Literal['receipt','shipment']
    org_inn: str | None = Field(default=None,pattern=r'^(?:[0-9]{10}|[0-9]{12})$')


class ScanLookup(BaseModel):
    include_receipt_drafts: bool = False
    code: str = Field(min_length=1, max_length=4096)
    kind: Literal['receipt', 'shipment'] | None = None
    org_inn: str | None = Field(default=None, pattern=r'^(?:[0-9]{10}|[0-9]{12})$')
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)


class ScanLabelBody(BaseModel):
    pn: str | None = Field(default=None, max_length=1000)
    quantity: int | None = Field(default=None, strict=True, ge=1, le=2147483647)


class IsolationBody(BaseModel):
    confirmed: Literal[True]


class SplitSelectionBody(ScanBody):
    selection_id: str = Field(min_length=1,max_length=100)
    version: int = Field(ge=0)


class GtdBody(ScanBody):
    org_inn: str = Field(min_length=10, max_length=12)

class DivisionOrganizations(BaseModel):
    organizations: list[dict] = Field(max_length=30)


class SignerAuthBody(BaseModel):
    inn: str = Field(min_length=10, max_length=12)


class UpdMapping(BaseModel):
    withdrawal_reason: Literal['', '1', '2', '3', '4'] | None = None
    fill_gtd: bool = False
    mapping: dict[str, str | None] = Field(max_length=5000)
    save_links: bool = False


class DocumentVersion(BaseModel):
    version: int = Field(ge=0)
    revision: int = Field(ge=0)


class StartReceiptBody(DocumentVersion):
    number: str = Field(min_length=1, max_length=4096)


class ReceiptScanningBody(DocumentVersion):
    enabled: bool


class ShipmentBody(DocumentVersion):
    shipped: bool


class PnApproval(DocumentVersion):
    gtin: str = Field(pattern=r'^[0-9]{14}$')
    document_gtin: str = Field(pattern=r'^[0-9]{14}$')


class AdminScanSettings(DocumentVersion):
    enabled: bool


class ShippedDocument(DocumentVersion):
    document_id: str = Field(min_length=1, max_length=100)


class BulkShipmentBody(BaseModel):
    documents: list[ShippedDocument] = Field(min_length=1, max_length=200)


class ArchiveBody(DocumentVersion):
    confirmation: str = Field(min_length=1, max_length=300)


class EditBody(DocumentVersion):
    quantities: dict[str, Annotated[int, Field(strict=True, gt=0, le=2147483647)]] = Field(default_factory=dict)
    strict_owner: bool | None = None
    pns: dict[str, str] = Field(default_factory=dict)


class WarehouseFilters(BaseModel):
    summary: bool = False
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=50, ge=1, le=200)
    sort: Literal['priority','number','date','unscanned'] = 'priority'
    kind: Literal['shipment','receipt'] | None = None
    org_inn: str | None = Field(default=None,max_length=12)
    scan_state: Literal['all','unscanned','scanned'] = 'all'
    warehouse_state: Literal['collecting','checking','waiting_invoice','split_required','waiting_codes','rescan_codes','packing_ready','needs_check'] | None = None
    receipt_state: Literal['receipt_pending','receipt_in_progress','receipt_needs_scanning','receipt_completed'] | None = None
    status: Literal['draft','active','completed'] | None = None
    query: str = Field(default='',max_length=300)
    date_from: date | None = None
    date_to: date | None = None


class AdminFilters(WarehouseFilters):
    issue_state: Literal['all','open','closed','none'] = 'all'
    trash: bool = False
    archived: bool = False
    shipped: bool = False


class ReportBody(BaseModel):
    version: int = Field(ge=0)
    result_at: str = Field(min_length=1,max_length=100)
    message: str = Field(default='',max_length=2000)


class HelpBody(DocumentVersion):
    reason: Literal['shortage','label','wrong_product','connection','damaged','other']
    message: str = Field(default='',max_length=2000)
    request_id: str = Field(min_length=1,max_length=64,pattern=r'^[a-zA-Z0-9_-]+$')
    pending_count: int = Field(default=0,ge=0,le=50000)
    pending_code: str = Field(default='',max_length=4096)


class ResolveBody(BaseModel):
    resolution: str = Field(min_length=1,max_length=2000)


class ReturnBody(ResolveBody):
    request_id: str = Field(min_length=1,max_length=64,pattern=r'^[a-zA-Z0-9_-]+$')


def install_warehouse(app, service_getter, store_getter, templates):
    from warehouse_actor import request_actor
    router = APIRouter(dependencies=[Depends(request_actor)])

    def auth(request: Request):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Доступ запрещён')

    def visible(document_id):
        d = store_getter().get(document_id)
        if d['status'] == 'draft' or d['archived_at'] or d['shipped_at'] or d['worker_hidden_at']:
            raise WarehouseError('Документ недоступен складу', 404)
        return d

    @app.exception_handler(WarehouseError)
    async def warehouse_error(request, exc):
        from fastapi.responses import JSONResponse
        body = {'message': exc.message}
        if exc.code:
            body['code'] = exc.code
        return JSONResponse(body, status_code=exc.status)

    @router.get('/api/warehouse/mobile/capabilities')
    def mobile_capabilities():
        from warehouse_mobile import instance_id
        return {'protocol': 1, 'min_apk': 1, 'instance_id': instance_id(store_getter()),
                'environment': settings.environment, 'mode': settings.mode,
                'queue_owner': 'native', 'scan_endpoint': '/api/warehouse/mobile/scans',
                'discovery_protocol': 1, 'live_check': True}

    @router.get('/api/warehouse/mobile/active-tasks')
    def active_mobile_tasks():
        from warehouse_mobile import instance_id
        store = store_getter()
        with store.connection() as c:
            rows = c.execute('''SELECT id,kind,number FROM warehouse_documents
                WHERE status='active' AND deleted_at IS NULL AND archived_at IS NULL
                AND shipped_at IS NULL AND worker_hidden_at IS NULL ORDER BY rowid DESC''')
            tasks = [dict(row) for row in rows]
        return {'instance_id': instance_id(store), 'environment': settings.environment,
                'mode': settings.mode, 'tasks': tasks}

    @router.post('/api/warehouse/mobile/scans')
    async def mobile_scan(body: MobileScanBody, request: Request):
        from warehouse_mobile import prepare, current_scan, begin, finish, claim, ReplayScan
        store = store_getter()
        try:
            context = await run_local(prepare, store, body, request.headers.get('X-Warehouse-Device', ''))
        except ValueError:
            raise WarehouseError('Некорректный UUID запроса', 422)
        token = current_scan.set(context)
        def preflight():
            with store.connection(True) as c:
                begin(c, body.document_id)
        def remember(result):
            with store.connection(True) as c:
                begin(c, body.document_id)
                return finish(c, body.document_id, result)
        try:
            await run_local(claim, store)
            await run_local(preflight)
            await run_local(visible, body.document_id)
            result = await add_warehouse_scan(store, service_getter(), body.document_id, body.code,
                                              body.document_gtin, body.pn_confirmed, body.pn_line_id,
                                              live_check=bool(body.live_check))
            if 'mobile' not in result:
                result = await run_local(remember, result)
            return result
        except ReplayScan as replay:
            return replay.result
        finally:
            current_scan.reset(token)

    @router.get('/warehouse/history', response_class=HTMLResponse)
    def shipment_history(request: Request, q: str = Query('', max_length=150),
                         start: str = '', end: str = '', page: int = Query(1, ge=1, le=1000000),
                         selected: str = ''):
        from datetime import datetime, timedelta
        from warehouse_history import history, MSK
        today = datetime.now(MSK).date()
        if 'start' not in request.query_params:
            start = (today - timedelta(days=6)).isoformat()
        if 'end' not in request.query_params:
            end = today.isoformat()
        try:
            first = date.fromisoformat(start) if start else None
            last = date.fromisoformat(end) if end else None
        except ValueError:
            raise WarehouseError('Некорректная дата', 422)
        if first and last and first > last:
            raise WarehouseError('Начало периода позже окончания', 422)
        with store_getter().connection() as c:
            data = history(c, q, first, last, page, selected)
        return templates.TemplateResponse(
            request=request, name='warehouse_history.html', headers={'Cache-Control': 'no-store'},
            context=dict(data, build_id=get_build_id(), q=q, start=start, end=end,
                         page=page, selected=selected))

    @router.get('/warehouse', response_class=HTMLResponse)
    async def warehouse_page(request: Request):
        return templates.TemplateResponse(request=request, name='warehouse.html',
                                          context={'build_id': get_build_id(), 'admin': False,
                                                   'warehouse_css_version': get_static_version('warehouse.css'),
                                                   'warehouse_js_version': get_static_version('warehouse.js')})

    @router.get('/admin/warehouse')
    async def legacy_admin_page(request: Request):
        kind = 'receipt' if request.query_params.get('kind') == 'receipt' else 'shipment'
        target = '/admin?kind=' + kind
        if request.query_params.get('doc'):
            target += '&doc=' + quote(request.query_params['doc'], safe='')
        return RedirectResponse(target, status_code=307)

    @router.get('/admin', response_class=HTMLResponse)
    async def admin_page(request: Request):
        # This shell contains no data or secrets. Data/actions require a session or API key.
        return templates.TemplateResponse(request=request, name='warehouse.html',
                                          context={'build_id': get_build_id(), 'admin': True,
                                                   'warehouse_css_version': get_static_version('warehouse.css'),
                                                   'warehouse_js_version': get_static_version('warehouse.js')})

    @router.get('/api/warehouse/documents')
    def documents(filters: Annotated[WarehouseFilters, Query()]):
        if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
            raise WarehouseError('Начало периода позже окончания')
        return store_getter().list_page(**filters.model_dump())

    @router.get('/api/warehouse/documents/{document_id}')
    async def document(document_id: str):
        doc = (await run_local(visible, document_id))
        if (doc['status'] == 'active' and not doc['checking']
                and split_needs_refresh(doc)):
            try:
                await check_document(store_getter(), service_getter(), document_id)
            except WarehouseError as exc:
                if exc.status != 409:
                    raise
            doc = (await run_local(visible, document_id))
        return doc

    @router.post('/api/warehouse/resolve-document')
    def resolve_document(body: DocumentLookup):
        from warehouse_lookup import resolve_document
        return resolve_document(store_getter(),body.code,body.kind,body.org_inn)

    @router.post('/api/warehouse/resolve-scan')
    def resolve_scan(body: ScanLookup):
        from warehouse_lookup import resolve_scan
        return resolve_scan(store_getter(), **body.model_dump())

    @router.post('/api/warehouse/documents/{document_id}/start-receipt')
    def start_receipt(document_id: str, body: StartReceiptBody):
        from warehouse_lookup import start_receipt
        return start_receipt(store_getter(), document_id, **body.model_dump())

    @router.get('/api/warehouse/documents/{document_id}/task-label.pdf')
    def task_label(document_id: str):
        from warehouse_lookup import task_label_pdf
        from warehouse_status import visible_to_worker
        doc=visible(document_id)
        if not visible_to_worker(doc):raise WarehouseError('Задание недоступно складу.',404)
        return Response(task_label_pdf(doc),media_type='application/pdf',headers={
            'Content-Disposition':"attachment; filename=warehouse-task-qr.pdf",'Cache-Control':'no-store'})

    @router.post('/api/warehouse/documents/{document_id}/hide-packed')
    def hide_packed(document_id: str, body: DocumentVersion):
        return store_getter().hide_packed_from_worker(document_id,body.version,body.revision)

    @router.post('/api/warehouse/documents/{document_id}/scans')
    async def add_scan(document_id: str, body: ScanBody):
        (await run_local(visible, document_id))
        return await add_warehouse_scan(store_getter(),service_getter(),document_id,body.code,body.document_gtin,body.pn_confirmed,body.pn_line_id)

    @router.post('/api/warehouse/documents/{document_id}/receipt-scanning')
    def receipt_scanning(document_id: str, body: ReceiptScanningBody):
        visible(document_id)
        return store_getter().set_receipt_requires_scanning(document_id,**body.model_dump())

    @router.post('/api/warehouse/documents/{document_id}/scan-settings')
    def scan_settings(document_id: str, body: ScanSettingsBody):
        raise WarehouseError('Режим проверки задаёт администратор в карточке задания.',403)

    @router.post('/api/warehouse/documents/{document_id}/rejections/{rejection_id}/acknowledge')
    def acknowledge_rejection(document_id: str, rejection_id: str, body: IsolationBody):
        visible(document_id)
        return store_getter().acknowledge_isolation(document_id,rejection_id,body.confirmed)

    @router.post('/api/warehouse/documents/{document_id}/split-selection')
    async def select_source(document_id: str, body: SplitSelectionBody):
        (await run_local(visible, document_id))
        return await select_split_source(store_getter(),service_getter(),document_id,body.code,body.selection_id,body.version)

    @router.delete('/api/warehouse/documents/{document_id}/scans/{scan_id}')
    def delete_scan(document_id: str, scan_id: str):
        visible(document_id)
        return store_getter().delete_scan(document_id, scan_id)

    @router.get('/api/warehouse/documents/{document_id}/splits/{split_id}/labels.pdf')
    async def split_labels(document_id: str, split_id: str):
        (await run_local(visible, document_id))
        split = (await run_local(store_getter().split_record, document_id, split_id))
        if (split['state'] not in ('ready_to_rescan', 'reporting', 'done') or not split['external_batch_id']
                or (split.get('workflow')=='selected' and split['state'] not in ('ready_to_rescan','done'))):
            raise WarehouseError('Этикетки ещё не готовы', 409)
        client = getattr(service_getter(), 'division', None)
        if not client or not client.enabled:
            raise WarehouseError('Сервис автоматического разделения недоступен', 503)
        try:
            pdf = await client.labels(split['external_batch_id'])
        except DivisionError as exc:
            raise WarehouseError(str(exc), 502) from exc
        return Response(pdf, media_type='application/pdf', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote('КМ_после_разделения.pdf'),
            'Cache-Control': 'no-store'})

    @router.post('/api/warehouse/documents/{document_id}/check')
    async def check(document_id: str):
        (await run_local(visible, document_id))
        try:
            return await check_document(store_getter(), service_getter(), document_id)
        except TimeoutError:
            raise WarehouseError('Превышено время проверки. Повторите проверку.', 504)

    @router.post('/api/warehouse/documents/{document_id}/complete')
    def complete(document_id: str):
        visible(document_id)
        return store_getter().complete(document_id)

    @router.post('/api/warehouse/documents/{document_id}/issues')
    def report_issue(document_id: str, body: ReportBody):
        visible(document_id)
        return store_getter().report_issue(document_id,body.version,body.result_at,body.message)

    @router.post('/api/warehouse/documents/{document_id}/help')
    def request_help(document_id: str, body: HelpBody):
        visible(document_id)
        return store_getter().request_help(document_id,**body.model_dump())

    @router.post('/api/warehouse/documents/{document_id}/returns/{reply_id}/acknowledge')
    def acknowledge_return(document_id: str,reply_id: str):
        visible(document_id)
        return store_getter().acknowledge_return(document_id,reply_id)

    admin = APIRouter(prefix='/api/admin/warehouse', dependencies=[Depends(auth)])

    @admin.get('/documents/{document_id}/task-label.pdf')
    def admin_task_label(document_id: str):
        from warehouse_lookup import task_label_pdf
        return Response(task_label_pdf(store_getter().get(document_id)),media_type='application/pdf',headers={
            'Content-Disposition':"attachment; filename=warehouse-task-qr.pdf",'Cache-Control':'no-store'})

    @admin.post('/documents/{document_id}/pn-approval')
    def approve_pn(document_id: str,body: PnApproval):
        return store_getter().approve_shipment_pn(document_id,**body.model_dump())

    @admin.post('/documents/{document_id}/receipt-scanning')
    def admin_receipt_scanning(document_id: str, body: ReceiptScanningBody):
        return store_getter().set_receipt_requires_scanning(document_id,**body.model_dump(),actor='admin')

    @admin.post('/documents/{document_id}/scan-settings')
    def admin_scan_settings(document_id: str,body: AdminScanSettings):
        return store_getter().set_check_on_scan(document_id,body.enabled,version=body.version,revision=body.revision)

    @admin.get('/marking-policies')
    def marking_policy_summary():
        return store_getter().marking_policy_summary()

    @admin.post('/marking-policies')
    async def import_marking_policies(file: UploadFile = File(...)):
        if not (file.filename or '').lower().endswith('.xlsx'):
            raise WarehouseError('Справочник должен иметь формат .xlsx')
        content = await file.read(MAX_FILE_SIZE + 1)
        return (await run_local(store_getter().import_marking_policies, content, file.filename))

    @admin.get('/settings')
    def admin_settings():
        runtime = store_getter().application_settings()
        return {'organizations': [{'inn': o.inn, 'name': o.name} for o in registry.all()],
                'receipt_default_org': runtime['values']['receipt_default_org'],
                'runtime': runtime,
                'signer_configured': bool(settings.signer_token and settings.signer_thumbprint),
                'division_configured': bool(getattr(service_getter(), 'division', None) and service_getter().division.enabled),
                'defaults': defaults(), 'schema': ApplicationSettings.model_json_schema(),
                'history': store_getter().settings_history()}

    @admin.put('/settings')
    def save_settings(body: SettingsUpdate):
        return store_getter().update_settings(body.revision, body.values.model_dump())

    @admin.post('/gtd')
    async def lookup_gtd(body: GtdBody):
        try:
            return await service_getter().lookup_gtd(body.code, body.org_inn)
        except AppError as exc:
            client_error = exc.category in {
                ErrorCategory.DM_STRUCTURE, ErrorCategory.GTIN_CHECKSUM,
                ErrorCategory.NOT_FOUND, ErrorCategory.NO_ORG_TOKEN,
            }
            # An upstream HTTP 401/403 is not an expired administrator session.
            raise WarehouseError(exc.message, 422 if client_error else 502) from exc

    @admin.post('/signer/auth')
    async def start_signer_auth(body: SignerAuthBody):
        if not settings.signer_token or not settings.signer_thumbprint:
            raise WarehouseError('Общий Windows-подписант не настроен. Задайте GIS_SIGNER_TOKEN и GIS_SIGNER_THUMBPRINT.', 409)
        try:
            challenge = await service_getter().auth_challenge(body.inn)
        except AppError as exc:
            raise WarehouseError(exc.message, 502) from exc
        return (await run_local(store_getter().signer_job_create, body.inn, challenge['uuid'], challenge['data']))

    @admin.get('/signer/jobs/{job_id}')
    def signer_job(job_id: str):
        return store_getter().signer_job_get(job_id)

    @admin.get('/division/settings')
    def division_settings():
        return service_getter().division.configuration()

    @admin.put('/division/settings')
    async def division_configure(body: DivisionOrganizations):
        try:
            return await service_getter().division.configure(body.organizations)
        except ValueError as exc:
            raise WarehouseError(str(exc),409) from exc

    @admin.post('/division/auth/{inn}')
    async def division_auth(inn: str):
        if not settings.signer_token or not settings.signer_thumbprint:
            raise WarehouseError('Настройте общий Windows-подписант GIS',409)
        try:
            return await service_getter().division.auth_oms(inn)
        except Exception as exc:
            raise WarehouseError(str(exc),422) from exc

    @admin.get('/division/reports')
    def division_reports():
        return service_getter().division.jobs()

    @admin.post('/division/reports/{job_id}/retry')
    async def division_retry_report(job_id: UUID):
        try:
            return await service_getter().division.retry_report(str(job_id))
        except ValueError as exc:
            raise WarehouseError(str(exc),409) from exc

    @admin.post('/division/orders/{job_id}/cancel')
    async def division_cancel_order(job_id: UUID):
        try:
            return await service_getter().division.cancel_order(str(job_id))
        except ValueError as exc:
            raise WarehouseError(str(exc),409) from exc

    @admin.get('/division/reports/{job_id}/receipt.json')
    def division_receipt(job_id: UUID):
        payload = service_getter().division.receipt_payload(job_id)
        if payload is None:
            raise WarehouseError('Квитанция ещё не получена',404)
        return Response(payload,media_type='application/json',headers={
            'Content-Disposition': 'attachment; filename="receipt-' + str(job_id) + '.json"'})

    @admin.get('/division/jobs/{job_id}')
    def division_job(job_id: str):
        try:
            return service_getter().division.auth_job(job_id)
        except ValueError as exc:
            raise WarehouseError(str(exc),404) from exc

    @admin.get('/documents')
    def admin_documents(filters: Annotated[AdminFilters, Query()]):
        if filters.date_from and filters.date_to and filters.date_from > filters.date_to:
            raise WarehouseError('Начало периода позже окончания')
        return store_getter().list_page(admin=True, **filters.model_dump())

    @admin.post('/documents/shipped')
    def mark_selected_shipped(body: BulkShipmentBody):
        return store_getter().set_shipped_many([item.model_dump() for item in body.documents])

    @admin.post('/flarp-export')
    def bulk_flarp_export(body: FlarpExportBody):
        store = store_getter()
        ids = list(dict.fromkeys(body.document_ids))
        documents = [store.get(key) for key in ids]
        content = export_flarp_many(documents, body.file_format)
        for doc in documents:
            latest = store.get(doc['id'])
            if (latest['version'], latest['revision']) != (doc['version'], doc['revision']):
                raise WarehouseError(f'Накладная № {doc["number"]} изменилась; повторите выгрузку', 409)
        if body.file_format == 'xlsx':
            return xlsx_response(content, 'Flarp_выбранные_накладные.xlsx')
        return Response(content, media_type='application/zip', headers={
            'Content-Disposition': "attachment; filename=Flarp_invoices.zip", 'Cache-Control':'no-store'})

    @admin.get('/templates/receipt-pn')
    def pn_receipt_template():
        from warehouse_excel import make_xlsx
        return xlsx_response(make_xlsx({'Товары':[['PN','Кол-во']]}),'Приёмка_РФ_PN.xlsx')

    @admin.post('/pn-receipts')
    async def create_pn_receipt(org_inn: str = Form(''), document_number: str = Form(''),
                                document_date: str = Form(''), file: UploadFile = File(...)):
        from warehouse_pn_receipt import import_pn_receipt
        store=store_getter()
        org=org_inn or (await run_local(store.application_settings))['values']['receipt_default_org']
        data=(await run_local(import_pn_receipt,await file.read(MAX_FILE_SIZE+1),org,document_number,document_date))
        return (await run_local(store.create,*data))

    @admin.get('/templates/{kind}')
    def download_template(kind: str):
        return xlsx_response(template(kind, store_getter().application_settings()['values']['receipt_default_org'] if kind == 'receipt' else ''), kind + '-template.xlsx')

    @admin.post('/documents')
    async def create_document(kind: str = Form(...), org_inn: str = Form(''),
                              document_number: str = Form(''), document_date: str = Form(''),
                              file: UploadFile = File(...)):
        return await import_document(
            store_getter(), service_getter(), await file.read(MAX_FILE_SIZE + 1),
            kind, org_inn, document_number, document_date)

    @admin.get('/shipment-invoices/reports/{report_id}')
    async def download_shipment_report(report_id: str):
        from shipment_report import export_report, current_report
        report = (await run_local(current_report, store_getter(), report_id))
        content = (await run_local(export_report, report))
        return xlsx_response(content, 'shipment-import-report.xlsx')

    @admin.post('/shipment-invoices')
    async def import_shipment_invoices(file: UploadFile | None = File(None),
                                       gtd_file: UploadFile | None = File(None)):
        content = await file.read(MAX_FILE_SIZE + 1) if file is not None else None
        gtd_content = None
        if gtd_file is not None:
            if not (gtd_file.filename or '').lower().endswith('.xlsx'):
                raise WarehouseError('Файл разбивки ГТД должен иметь формат .xlsx')
            gtd_content = await gtd_file.read(MAX_FILE_SIZE + 1)
        return (await run_local(import_bulk, store_getter(), content, gtd_content))

    @admin.get('/documents/{document_id}')
    def admin_document(document_id: str):
        return store_getter().get(document_id,include_deleted=True)

    @admin.post('/documents/{document_id}/append-codes')
    async def append_codes(document_id: str, file: UploadFile = File(...)):
        store = store_getter()
        doc = (await run_local(store.get, document_id))
        content = await file.read(MAX_FILE_SIZE + 1)
        header, lines, expected = (await run_local(
            import_xlsx, content, 'receipt', None, doc['number'], doc['date'],
            append=True, fallback_org=doc['org_inn']))
        return (await run_local(store.append_codes, document_id, header, lines, expected))

    @admin.patch('/documents/{document_id}')
    def edit(document_id: str, body: EditBody):
        if any(len(pn) > 1000 for pn in body.pns.values()):
            raise WarehouseError('PN слишком длинный')
        return store_getter().edit(document_id, body.version, body.strict_owner, body.pns, body.quantities, body.revision)

    @admin.delete('/documents/{document_id}/scans')
    def admin_delete_all_scans(document_id: str, body: DocumentVersion):
        return store_getter().delete_all_scans(document_id, body.version, body.revision)

    @admin.delete('/documents/{document_id}')
    def delete_document(document_id: str, body: DocumentVersion):
        store_getter().delete(document_id, body.version, body.revision)
        return {'deleted': True}

    @admin.post('/documents/{document_id}/restore')
    def restore_document(document_id: str, body: DocumentVersion):
        return store_getter().restore(document_id,body.version,body.revision)

    @admin.post('/documents/{document_id}/shipped')
    def mark_shipped(document_id: str, body: ShipmentBody):
        return store_getter().set_shipped(document_id, body.version, body.revision, body.shipped)

    @admin.post('/documents/{document_id}/archive')
    def archive_document(document_id: str, body: ArchiveBody):
        return store_getter().archive(document_id, body.version, body.revision, body.confirmation)

    @admin.post('/documents/{document_id}/unarchive')
    def unarchive_document(document_id: str, body: ArchiveBody):
        return store_getter().unarchive(document_id, body.version, body.revision, body.confirmation)

    @admin.get('/documents/{document_id}/issues')
    def issues(document_id: str):
        return {'issues':store_getter().issues(document_id)}

    @admin.get('/documents/{document_id}/issues/{issue_id}')
    def issue(document_id: str,issue_id: str):
        return store_getter().issue(document_id,issue_id)

    @admin.get('/documents/{document_id}/issues/{issue_id}/events')
    def issue_events(document_id: str,issue_id: str,before: int | None = Query(None,ge=1)):
        return store_getter().issue_events(document_id,issue_id,before)

    @admin.post('/documents/{document_id}/issues/{issue_id}/resolve')
    def resolve_issue(document_id: str,issue_id: str,body: ResolveBody):
        return store_getter().resolve_issue(document_id,issue_id,body.resolution)

    @admin.post('/documents/{document_id}/issues/{issue_id}/return')
    def return_to_warehouse(document_id: str,issue_id: str,body: ReturnBody):
        return store_getter().return_to_warehouse(document_id,issue_id,body.resolution,body.request_id)

    @admin.post('/documents/{document_id}/start')
    def start(document_id: str):
        return store_getter().start(document_id)

    @admin.post('/documents/{document_id}/reopen')
    def reopen(document_id: str):
        return store_getter().start(document_id, reopen=True)

    @admin.post('/documents/{document_id}/upd')
    async def upload_upd(document_id: str, file: UploadFile = File(...), force_without_invoice: bool = Form(False)):
        content = await file.read(MAX_XML_SIZE + 1)
        store = store_getter()
        doc = document_for_xml((await run_local(store.get, document_id)), force_without_invoice)
        from shipment_binding import check_single_xml
        await run_local(check_single_xml, store, doc, content)
        aliases = await run_local(store.upd_aliases, doc['org_inn'])
        info = await run_local(inspect_xml, content, doc, aliases)
        upload_id = (await run_local(store.upd_create, doc, content, force_without_invoice))
        return {**info, 'upload_id': upload_id, 'marking_policy': doc['marking_policy'], 'force_without_invoice': force_without_invoice}

    @admin.post('/documents/{document_id}/upd/{upload_id}/prepare')
    async def prepare_upd(document_id: str, upload_id: str, body: UpdMapping):
        store = store_getter()
        upload, doc = (await run_local(store.upd_get, document_id, upload_id))
        doc = document_for_xml(doc, bool(upload['force_without_invoice']))
        from shipment_binding import check_single_xml
        await run_local(check_single_xml, store, doc, upload['source'])
        from upd_prepare import prepare_output
        result, output, filename, aliases, _ = await prepare_output(service_getter(), upload['source'], doc,
            body.mapping, body.fill_gtd, body.save_links, body.withdrawal_reason)
        (await run_local(store.upd_finish, document_id, upload_id, output, filename,
                         result['rows'] if result.get('ready') else result, aliases))
        return result

    @admin.get('/documents/{document_id}/upd/{upload_id}/download')
    def download_upd(document_id: str, upload_id: str):
        upload, doc = store_getter().upd_get(document_id, upload_id)
        doc = document_for_xml(doc, bool(upload['force_without_invoice']))
        from shipment_binding import check_single_xml
        check_single_xml(store_getter(), doc, upload['source'])
        check_upd_document(doc)
        if upload['output'] is None:
            raise WarehouseError('Сначала подготовьте XML', 409)
        return Response(upload['output'], media_type='application/xml', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + quote(upload['filename']),
            'Cache-Control': 'no-store'})

    @admin.get('/documents/{document_id}/export')
    def export(document_id: str):
        d = store_getter().get(document_id)
        number = re.sub(r'[^\w.-]', '_', d['number'])[:100]
        return xlsx_response(export_shipment(d), 'Отгрузка_' + number + '_КМ.xlsx')

    @admin.get('/documents/{document_id}/export-flarp')
    def flarp_export(document_id: str):
        store = store_getter()
        d = store.get(document_id)
        content = export_flarp(d)
        latest = store.get(document_id)
        if (latest['version'], latest['revision']) != (d['version'], d['revision']):
            raise WarehouseError('Накладная изменилась во время выгрузки; повторите скачивание', 409)
        number = re.sub(r'[^\w.-]', '_', d['number'])[:100]
        return xlsx_response(content, 'Flarp_' + number + '.xlsx')

    @admin.get('/documents/{document_id}/scan-history')
    def document_scan_history(document_id: str, query: str = Query('', max_length=4096),
                              errors_only: bool = False, offset: int = Query(0, ge=0),
                              limit: int = Query(100, ge=1, le=200)):
        _, entries = scan_history(store_getter(), document_id)
        query = query.strip().casefold()
        parsed = parse_km(query)
        needles = {query}
        if parsed.structure_valid:
            needles.update((parsed.normalized_cis.casefold(), parsed.api_cis.casefold()))
        entries = [entry for entry in entries if (not errors_only or entry['errors']) and
                   (not query or any(needle in ' '.join(str(entry[key]) for key in ('cis','gtin','pn')).casefold()
                                     for needle in needles))]
        page = entries[offset:offset + limit]
        return dict(scans=[public_entry(entry) for entry in page], total=len(entries),
                    next_offset=offset + len(page) if offset + len(page) < len(entries) else None)

    @admin.get('/documents/{document_id}/scan-labels/{scan_id}')
    def scan_label_info(document_id: str, scan_id: str):
        _, entry = find_scan_label(store_getter(), document_id, scan_id)
        return public_entry(entry)

    @admin.post('/documents/{document_id}/scan-labels/{scan_id}/pdf')
    def restore_scan_label(document_id: str, scan_id: str, body: ScanLabelBody):
        doc, entry = find_scan_label(store_getter(), document_id, scan_id)
        pdf = scan_label_pdf(entry, body.pn, body.quantity)
        number = re.sub(r'[^\w.-]', '_', doc['number'])[:100]
        filename = quote(f'Этикетка_{number}_{scan_id}.pdf')
        return Response(pdf, media_type='application/pdf', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + filename,
            'Cache-Control': 'no-store'})

    @admin.get('/documents/{document_id}/missing-labels')
    def missing_labels(document_id: str):
        store = store_getter()
        doc = store.get(document_id)
        pdf = missing_receipt_pdf(doc)
        latest = store.get(document_id)
        if latest['revision'] != doc['revision'] or latest['checking']:
            raise WarehouseError('Документ изменился. Обновите приёмку и повторите выгрузку PDF.', 409)
        number = re.sub(r'[^\w.-]', '_', doc['number'])[:100]
        filename = quote(f'Приёмка_{number}_Недостающие_КМ.pdf')
        return Response(pdf, media_type='application/pdf', headers={
            'Content-Disposition': "attachment; filename*=UTF-8''" + filename,
            'Cache-Control': 'no-store'})

    from receipt_bridge import install_receipt_bridge
    install_receipt_bridge(app, store_getter)
    app.include_router(router)
    from gtd_excel_routes import install_gtd_excel
    install_gtd_excel(app, admin, service_getter, store_getter)
    from upd_batch_routes import install_upd_batch
    install_upd_batch(admin,store_getter,service_getter)
    from paper_withdrawal_routes import install_paper_withdrawal
    install_paper_withdrawal(admin,lambda:service_getter().paper_withdrawals)
    from sample_shipments import install_samples
    install_samples(admin, store_getter, lambda: service_getter().paper_withdrawals)
    app.include_router(admin)


def xlsx_response(content, filename):
    return Response(content, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                    headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(filename),
                             'Cache-Control': 'no-store'})

