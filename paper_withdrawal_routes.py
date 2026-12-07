"""Admin-only paper-UPD withdrawal controls; no public signing endpoint."""
import asyncio
from datetime import date
from typing import Literal
from fastapi import File, Form, UploadFile
from warehouse_excel import MAX_FILE_SIZE
from uuid import UUID
from pydantic import BaseModel, Field


class PaperSettings(BaseModel):
    without_edo: bool
    version: int = Field(ge=0)
    revision: int = Field(ge=0)


class PaperPrepare(BaseModel):
    version: int = Field(ge=0)
    revision: int = Field(ge=0)
    reason: Literal['PRODUCTION_USE','OWN_USE'] = 'PRODUCTION_USE'
    preview_sha: str = Field(pattern=r'^[0-9a-f]{64}$')


class PaperAccountingEdit(BaseModel):
    version: int = Field(ge=0)
    revision: int = Field(ge=0)
    accounting_sha: str = Field(pattern=r'^[0-9a-f]{64}
    remote_id: UUID


def install_paper_withdrawal(admin, backend_getter):
    @admin.get('/documents/{document_id}/paper-withdrawal')
    def view(document_id: str):
        return backend_getter().view(document_id)

    @admin.put('/documents/{document_id}/paper-withdrawal')
    def configure(document_id: str, body: PaperSettings):
        return backend_getter().configure(document_id,body.without_edo,body.version,body.revision)

    @admin.post('/documents/{document_id}/paper-withdrawal')
    async def prepare(document_id: str, body: PaperPrepare):
        return await backend_getter().prepare(document_id,body.version,body.revision,body.reason,body.preview_sha)

    @admin.post('/documents/{document_id}/paper-withdrawal/accounting-file')
    async def accounting_file(document_id: str, file: UploadFile = File(...),
                              version: int = Form(...), revision: int = Form(...),
                              accounting_sha: str = Form(...)):
        content = await file.read(MAX_FILE_SIZE+1)
        return await asyncio.to_thread(backend_getter().import_accounting,document_id,content,version,revision,accounting_sha)

    @admin.put('/documents/{document_id}/paper-withdrawal/accounting')
    def accounting(document_id: str, body: PaperAccountingEdit):
        return backend_getter().edit_accounting(document_id,body.version,body.revision,body.accounting_sha,
                                                body.number,body.document_date,body.prices)

    @admin.post('/documents/{document_id}/paper-withdrawal/cancel')
    def cancel(document_id: str):
        return backend_getter().cancel(document_id)

    @admin.post('/documents/{document_id}/paper-withdrawal/refresh')
    async def refresh(document_id: str):
        return await backend_getter().refresh(document_id)

    @admin.post('/documents/{document_id}/paper-withdrawal/reconcile')
    async def reconcile(document_id: str, body: Reconcile):
        return await backend_getter().reconcile(document_id,str(body.remote_id))
)
    number: str = Field(min_length=1,max_length=255)
    document_date: date
    prices: dict[str,str]


class Reconcile(BaseModel):
    remote_id: UUID


def install_paper_withdrawal(admin, backend_getter):
    @admin.get('/documents/{document_id}/paper-withdrawal')
    def view(document_id: str):
        return backend_getter().view(document_id)

    @admin.put('/documents/{document_id}/paper-withdrawal')
    def configure(document_id: str, body: PaperSettings):
        return backend_getter().configure(document_id,body.without_edo,body.version,body.revision)

    @admin.post('/documents/{document_id}/paper-withdrawal')
    async def prepare(document_id: str, body: PaperPrepare):
        return await backend_getter().prepare(document_id,body.version,body.revision,body.reason,body.preview_sha)

    @admin.post('/documents/{document_id}/paper-withdrawal/cancel')
    def cancel(document_id: str):
        return backend_getter().cancel(document_id)

    @admin.post('/documents/{document_id}/paper-withdrawal/refresh')
    async def refresh(document_id: str):
        return await backend_getter().refresh(document_id)

    @admin.post('/documents/{document_id}/paper-withdrawal/reconcile')
    async def reconcile(document_id: str, body: Reconcile):
        return await backend_getter().reconcile(document_id,str(body.remote_id))
