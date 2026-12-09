"""Authenticated XLSX upload/download; processing never changes warehouse data."""
from local_work import run_local
import asyncio
from pathlib import PurePath
from urllib.parse import quote

from fastapi import Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import RedirectResponse, Response

from admin_auth import authorized
from buildinfo import get_build_id
from config import settings
from invoice_excel import enrich_invoices
from warehouse_excel import MAX_FILE_SIZE
from warehouse_store import WarehouseError


def install_invoice_excel(app, store_getter, templates):
    def auth(request: Request):
        if not authorized(request, settings.admin_key):
            raise HTTPException(403, 'Доступ запрещён')

    @app.get('/admin/invoice-excel', include_in_schema=False)
    async def page(request: Request):
        if not authorized(request, settings.admin_key):
            return RedirectResponse('/admin', status_code=303)
        return templates.TemplateResponse(request=request, name='invoice_excel.html',
            context={'build_id': get_build_id()}, headers={'Cache-Control': 'no-store'})

    @app.post('/api/admin/invoice-excel', dependencies=[Depends(auth)])
    async def upload(file: UploadFile = File(...)):
        if not (file.filename or '').lower().endswith('.xlsx'):
            raise WarehouseError('Поддерживается файл .xlsx')
        content = await file.read(MAX_FILE_SIZE + 1)
        output = await run_local(enrich_invoices, store_getter(), content)
        stem = PurePath((file.filename or 'Накладные.xlsx').replace('\\', '/')).stem[:150]
        if stem.endswith('_КИ'):
            stem = stem[:-3]
        return Response(output, media_type='application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
            headers={'Content-Disposition': "attachment; filename*=UTF-8''" + quote(stem + '_КИ.xlsx'),
                     'Cache-Control': 'no-store'})
