"""Admin HTTP endpoints for bulk XML preparation and download acknowledgement."""
from local_work import run_local
import asyncio
from typing import Literal

from fastapi import File, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field

from upd_xml import MAX_XML_SIZE
from upd_batch import analyse, prepare_file, download_batch
from warehouse_store import WarehouseError


class BatchSelection(BaseModel):
    document_ids:list[str]=Field(min_length=1,max_length=200)


class BatchPrepare(BaseModel):
    mapping:dict[str,str|None]=Field(default_factory=dict,max_length=5000)
    fill_gtd:bool=False
    save_links:bool=True
    withdrawal_reason:Literal['auto','keep','','1','2','3','4']='auto'


def install_upd_batch(admin,store_getter,service_getter):
    @admin.post('/upd-batches')
    async def upload(files:list[UploadFile]=File(...)):
        if not 1<=len(files)<=100:raise WarehouseError('Загрузите от 1 до 100 XML-файлов')
        sources=[];total=0
        for file in files:
            content=await file.read(MAX_XML_SIZE+1);total+=len(content)
            if not content or len(content)>MAX_XML_SIZE:raise WarehouseError('Каждый XML должен быть от 1 байта до 10 МБ')
            if total>50*1024*1024:raise WarehouseError('Общий размер XML не должен превышать 50 МБ')
            sources.append((file.filename or 'УПД.xml',content))
        store=store_getter();batch_id=await run_local(store.upd_batch_create,sources)
        for item in (await run_local(store.upd_batch_get, batch_id,files=True))['files']:
            try:
                meta=await run_local(analyse,store,item['source'])
                (await run_local(store.upd_batch_info, batch_id,item['id'],meta,meta.get('message',''),
                                     'matched' if meta.get('selection') else 'needs_mapping'))
            except WarehouseError as exc:
                (await run_local(store.upd_batch_info, batch_id,item['id'],{},exc.message,'error'))
        return (await run_local(store.upd_batch_get, batch_id))

    @admin.get('/upd-batches/{batch_id}')
    def view(batch_id:str):return store_getter().upd_batch_get(batch_id)

    @admin.post('/upd-batches/{batch_id}/files/{file_id}/select')
    async def select(batch_id:str,file_id:str,body:BatchSelection):
        store=store_getter();item=(await run_local(store.upd_batch_file, batch_id,file_id))
        meta=await run_local(analyse,store,item['source'],body.document_ids)
        (await run_local(store.upd_batch_info, batch_id,file_id,meta))
        return (await run_local(store.upd_batch_get, batch_id))

    @admin.post('/upd-batches/{batch_id}/files/{file_id}/prepare')
    async def prepare(batch_id:str,file_id:str,body:BatchPrepare):
        store=store_getter()
        await prepare_file(store,service_getter(),batch_id,file_id,body.mapping,body.fill_gtd,body.save_links,body.withdrawal_reason)
        return (await run_local(store.upd_batch_get, batch_id))

    @admin.get('/upd-batches/{batch_id}/download')
    def download(batch_id:str):
        content,download_id=download_batch(store_getter(),batch_id)
        return Response(content,media_type='application/zip',headers={
            'Content-Disposition':'attachment; filename="UPD_'+batch_id+'.zip"',
            'X-Upd-Download-Id':download_id,'Cache-Control':'no-store'})

    @admin.post('/upd-batches/{batch_id}/downloads/{download_id}/ack')
    def acknowledge(batch_id:str,download_id:str):return store_getter().upd_batch_ack(batch_id,download_id)

    @admin.post('/upd-batches/{batch_id}/downloads/{download_id}/shipped')
    def shipped(batch_id:str,download_id:str):return store_getter().upd_batch_ship(batch_id,download_id)
