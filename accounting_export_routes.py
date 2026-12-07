"""Administrator-only publication status and immutable XML downloads."""
from typing import Literal
from fastapi import Depends, HTTPException, Request
from fastapi.responses import FileResponse, RedirectResponse

from accounting_trueapi import ExportError
from admin_auth import authorized
from buildinfo import get_build_id
from config import settings


def install_accounting_export(app, exporter_getter, templates):
    def auth(request: Request):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Доступ запрещён')

    @app.get('/admin/accounting-export', include_in_schema=False)
    async def page(request: Request):
        if not authorized(request, settings.admin_key):
            return RedirectResponse('/admin', status_code=303)
        return templates.TemplateResponse(request=request, name='accounting_export.html',
            context={'build_id': get_build_id(), 'mock': settings.is_mock}, headers={'Cache-Control': 'no-store'})

    @app.get('/api/admin/accounting-export', dependencies=[Depends(auth)])
    async def status():
        return exporter_getter().status()

    @app.post('/api/admin/accounting-export', dependencies=[Depends(auth)], status_code=202)
    async def generate(kind: Literal['inventory', 'scans'], full: bool = False):
        if full and kind != 'inventory':
            raise HTTPException(422, 'Полная актуализация доступна только для остатков')
        if not exporter_getter().trigger(kind, force_full=full):
            raise HTTPException(409, 'Выгрузка уже формируется')
        return {'started': True}

    @app.get('/api/admin/accounting-export/{run_id}/{filename}', dependencies=[Depends(auth)])
    async def download(run_id: str, filename: str):
        try:
            path = exporter_getter().file(run_id, filename)
        except ExportError as exc:
            raise HTTPException(404, str(exc)) from None
        return FileResponse(path, filename=path.name, media_type='application/xml',
            headers={'Cache-Control': 'no-store'})
