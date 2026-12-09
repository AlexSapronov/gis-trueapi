"""Sample shipments: checked warehouse scans, no accounting or EDI documents."""
from local_work import run_local
from datetime import date, datetime
from zoneinfo import ZoneInfo

from datamatrix import parse
from warehouse_status import stage
from warehouse_store import WarehouseError


def build_sample_plan(doc, *, action_date=None):
    if (doc['kind'] != 'shipment' or doc.get('deleted_at') or doc.get('archived_at')
            or doc.get('shipped_at') or stage(doc) != 'packing_ready'):
        raise WarehouseError('Образцы доступны для вывода после полной складской проверки КМ', 409)
    if doc.get('recipient_inn') or doc.get('gtd_required'):
        raise WarehouseError('Образцы не должны требовать ИНН получателя или бухгалтерскую накладную', 409)
    if not doc['number'] or len(doc['number']) > 255:
        raise WarehouseError('Для ЧЗ нужен номер накладной образцов длиной до 255 символов')
    if date.fromisoformat(doc['date']) > datetime.now(ZoneInfo('Europe/Moscow')).date():
        raise WarehouseError('Дата накладной образцов не может быть в будущем')
    details = {x['scan_id']: x for x in (doc.get('result') or {}).get('codes', [])}
    pns = {line['gtin']: line['pn'] for line in doc['lines'] if line['gtin']}
    manifest, products = [], []
    for scan in doc['scans']:
        parsed = parse(scan['full_code'])
        detail = details.get(scan['id']) or {}
        key = scan.get('document_gtin') or scan['gtin']
        quantity = detail.get('quantity')
        if (not parsed.structure_valid or parsed.normalized_cis != scan['cis']
                or detail.get('cis') != scan['cis'] or detail.get('errors') or key not in pns
                or type(quantity) is not int or quantity <= 0):
            raise WarehouseError('Нет достоверного количества и соответствия PN для каждого КМ', 409)
        manifest.append(dict(scan_id=scan['id'], cis=parsed.api_cis, quantity=quantity, pn=pns[key], price=0))
        products.append(dict(cis=parsed.api_cis, product_cost=0))
    if not products or len(products) > 30000 or len({x['cis'] for x in products}) != len(products):
        raise WarehouseError('Для вывода требуется от 1 до 30000 уникальных КМ')
    body = dict(inn=doc['org_inn'], action='DONATION',
                action_date=action_date or datetime.now(ZoneInfo('Europe/Moscow')).date().isoformat(),
                document_type='OTHER', document_number=doc['number'], document_date=doc['date'],
                primary_document_custom_name='Накладная передачи образцов', products=products)
    return doc, body, manifest


def sample_list(store, backend):
    with store.connection() as db:
        ids = [row[0] for row in db.execute("""SELECT id FROM warehouse_documents
            WHERE shipment_mode='samples' AND deleted_at IS NULL AND archived_at IS NULL
            ORDER BY created_at DESC,id""")]
    result = []
    for document_id in ids:
        doc = store.get(document_id)
        view = backend.view(document_id)
        result.append(dict(id=document_id, number=doc['number'], invoice_id=doc['invoice_id'],
                           org_inn=doc['org_inn'], org_name=doc['org_name'], date=doc['date'],
                           warehouse_status=doc['warehouse_status'], shipped_at=doc['shipped_at'], **view))
    return dict(documents=result)


def install_samples(admin, store_getter, backend_getter):
    from fastapi import File, UploadFile
    from pydantic import BaseModel, Field
    from warehouse_excel import MAX_FILE_SIZE
    from shipment_bulk import import_bulk
    import asyncio

    class Selection(BaseModel):
        document_id: str
        version: int = Field(ge=0)
        revision: int = Field(ge=0)
        preview_sha: str = Field(pattern=r'^[0-9a-f]{64}$')

    class Batch(BaseModel):
        documents: list[Selection] = Field(min_length=1, max_length=500)

    @admin.post('/samples/import')
    async def upload(file: UploadFile = File(...)):
        return await run_local(import_bulk, store_getter(), await file.read(MAX_FILE_SIZE + 1), samples=True)

    @admin.get('/samples')
    def listing():
        return sample_list(store_getter(), backend_getter())

    @admin.post('/samples/withdraw')
    async def withdraw(body: Batch):
        if len({item.document_id for item in body.documents}) != len(body.documents):
            raise WarehouseError('В списке повторяются задания')
        backend = backend_getter()
        results = []
        for item in body.documents:
            try:
                doc = (await run_local(store_getter().get, item.document_id))
                if doc.get('shipment_mode') != 'samples':
                    raise WarehouseError('В пакет образцов попала обычная отгрузка', 409)
                view = await backend.prepare(item.document_id, item.version, item.revision, 'DONATION', item.preview_sha)
                results.append(dict(document_id=item.document_id, job=view['job']))
            except WarehouseError as exc:
                results.append(dict(document_id=item.document_id, error=exc.message))
        return dict(results=results)
