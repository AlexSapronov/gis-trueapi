"""Admin-only intercompany sales summary and XLSX download."""
from datetime import date, datetime
from urllib.parse import quote

from fastapi import HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from admin_auth import authorized
from buildinfo import get_build_id
from config import settings
from intercompany_report import build_report, export_report, export_uploaded_report
from intercompany_xml import build_archive_with_counts
from warehouse_excel import MAX_FILE_SIZE
from organizations import registry
from warehouse_status import MOSCOW
from warehouse_store import WarehouseError


def install_intercompany_report(app, store_getter, templates):
    def validate(org_inn, start, end):
        if not registry.has(org_inn):
            raise WarehouseError('Выберите юридическое лицо из списка')
        if start is None or end is None:
            raise WarehouseError('Укажите обе даты периода')
        return build_report(store_getter(), org_inn, start, end)

    @app.get('/admin/intercompany-report', include_in_schema=False)
    def page(request: Request, org_inn: str = '', start: date | None = None, end: date | None = None):
        if not authorized(request, settings.admin_key):
            return RedirectResponse('/admin', status_code=303)
        return render(request, org_inn, start, end)

    def render(request, org_inn='', start=None, end=None):
        today = datetime.now(MOSCOW).date()
        report, error = None, ''
        if org_inn or start or end:
            try:
                report = validate(org_inn, start, end)
            except WarehouseError as exc:
                error = exc.message
        return templates.TemplateResponse(request=request, name='intercompany_report.html',
            context={'build_id': get_build_id(), 'organizations': registry.all(), 'org_inn': org_inn,
                     'start': start or today.replace(day=1), 'end': end or today,
                     'report': report, 'error': error}, headers={'Cache-Control': 'no-store'})

    @app.get('/api/admin/intercompany-report.xlsx')
    def download(request: Request, org_inn: str, start: date, end: date):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Доступ запрещён')
        try:
            report = validate(org_inn, start, end)
        except WarehouseError as exc:
            raise HTTPException(exc.status, exc.message) from exc
        name = f'Межфирменные продажи_{org_inn}_{start}_{end}.xlsx'
        return attachment(export_report(report, org_inn, start, end), name)

    @app.post('/api/admin/intercompany-report.xlsx')
    def upload(request: Request, file: UploadFile, gtd_file: UploadFile):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Доступ запрещён')
        try:
            data, incomplete = export_uploaded_report(
                file.file.read(MAX_FILE_SIZE + 1), gtd_file.file.read(MAX_FILE_SIZE + 1))
        except WarehouseError as exc:
            raise HTTPException(exc.status, exc.message) from exc
        suffix = '_НЕПОЛНЫЙ' if incomplete else ''
        return attachment(data, f'Межфирменные продажи{suffix}.xlsx')

    @app.post('/api/admin/intercompany-xml.zip')
    def xml_batch(request: Request, file: UploadFile, xml_files: list[UploadFile]):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Доступ запрещён')
        try:
            data, added, expected = build_archive_with_counts(file.file.read(MAX_FILE_SIZE + 1), xml_files)
        except WarehouseError as exc:
            raise HTTPException(exc.status, exc.message) from exc
        response = attachment(data, 'Межфирменные_УПД.zip', 'application/zip')
        response.headers['X-KM-Added'] = str(added)
        response.headers['X-KM-Expected'] = str(expected)
        return response

    def attachment(data, name, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'):
        return Response(data,
            media_type=media_type,
            headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(name),
                     'Cache-Control': 'no-store'})
