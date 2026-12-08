"""Employee choice, durable isolation gate and opt-in API checks."""
import pytest
from test_warehouse import store, svc, document, code, GTIN
from test_shipment_bulk import row, excel, gtd_book, gtd_row
from shipment_bulk import import_bulk
from warehouse_store import WarehouseStore, WarehouseError
from warehouse_excel import scan_data
from warehouse_service import add_warehouse_scan, check_document, select_split_source


@pytest.mark.asyncio
@pytest.mark.parametrize('kind',['shipment','receipt'])
async def test_immediate_validation_is_opt_in_and_isolation_survives_restart(store,svc,kind):
    doc=document(store,kind)
    assert doc['check_on_scan'] is False
    store.set_check_on_scan(doc['id'],True)
    rejected=await add_warehouse_scan(store,svc,doc['id'],code('EMITTEDQ100'))
    assert rejected['rejected']
    restarted=WarehouseStore(store.path)
    current=restarted.get(doc['id'])
    assert current['scan_rejection'] and not current['scans']
    with pytest.raises(WarehouseError):
        await add_warehouse_scan(restarted,svc,doc['id'],code())
    with pytest.raises(WarehouseError):
        restarted.set_check_on_scan(doc['id'],False)
    with pytest.raises(WarehouseError):
        restarted.acknowledge_isolation(doc['id'],current['scan_rejection']['id'],False)
    restarted.acknowledge_isolation(doc['id'],current['scan_rejection']['id'],True)
    accepted=await add_warehouse_scan(restarted,svc,doc['id'],code())
    assert accepted['validated']
    current=restarted.get(doc['id'])
    assert not current['scan_rejection'] and len(current['scans'])==1
    assert current['scans'][0]['validation']['status']=='INTRODUCED'


@pytest.mark.asyncio
async def test_immediate_check_rejects_overfill_and_bad_code(store,svc):
    doc=document(store,quantity=50)
    store.set_check_on_scan(doc['id'],True)
    result=await add_warehouse_scan(store,svc,doc['id'],code())
    assert result['rejected'] and 'превышает' in result['rejection']['message']
    assert not store.get(doc['id'])['scans']
    store.acknowledge_isolation(doc['id'],result['rejection']['id'],True)
    result=await add_warehouse_scan(store,svc,doc['id'],'garbage')
    assert result['rejected'] and not store.get(doc['id'])['scans']


@pytest.mark.asyncio
async def test_no_order_until_complete_and_employee_selects_equivalent_source(store,svc):
    values=row(quantity=800)
    report=import_bulk(store,excel(values),gtd_book(
        gtd_row(values,amount=300,declaration='D1'),gtd_row(values,amount=500,declaration='D2')))
    doc_id=report['results'][0]['document_id']
    raws=[code(('INTRODUCED'+str(i)+'Q400').ljust(20,'X')) for i in range(2)]
    calls=[]
    class Client:
        enabled=True
        async def create(self,raw,parts,request_id,report_before_print=False):
            calls.append((raw,parts,report_before_print))
            return dict(id='selected-batch',state='ordering',expected_codes=[])
    svc.division=Client()
    store.add_scan(doc_id,scan_data(raws[0]))
    partial=await check_document(store,svc,doc_id)
    assert not partial['split_selection'] and not calls
    store.add_scan(doc_id,scan_data(raws[1]))
    ready=await check_document(store,svc,doc_id)
    selection=ready['split_selection']
    assert selection['source_quantity']==400 and selection['parts']==[300]
    assert len(selection['candidate_scan_ids'])==2 and not calls
    with pytest.raises(WarehouseError):
        await select_split_source(store,svc,doc_id,code('INTRODUCEDQ100'),selection['id'],ready['version'])
    assert not calls
    selected=await select_split_source(store,svc,doc_id,raws[1],selection['id'],ready['version'])
    assert calls==[(raws[1],[300],True)]
    assert selected['splits'][0]['source_cis']==scan_data(raws[1])['cis']
    assert selected['splits'][0]['workflow']=='selected'
    assert selected['split_locked'] and not selected['split_rescan_allowed']
    assert selected['scans'][0]['cis']==scan_data(raws[0])['cis']
    with pytest.raises(WarehouseError):
        await select_split_source(store,svc,doc_id,raws[0],selection['id'],ready['version'])
    with pytest.raises(WarehouseError):
        store.add_scan(doc_id,scan_data(code('NEXTQ400')))
    with pytest.raises(WarehouseError):
        store.set_check_on_scan(doc_id,True)


@pytest.mark.asyncio
async def test_multiple_required_sources_are_selected_sequentially_and_close_after_final_rescan(store,svc):
    # Two 150-unit KMs cannot fit into any 100-unit declaration bucket.
    # Both must be split, while the 100-unit KM can remain whole.
    values=row(quantity=400)
    report=import_bulk(store,excel(values),gtd_book(
        gtd_row(values,amount=100,declaration='D1'),
        gtd_row(values,amount=100,declaration='D2'),
        gtd_row(values,amount=100,declaration='D3'),
        gtd_row(values,amount=100,declaration='D4')))
    doc_id=report['results'][0]['document_id']
    originals=[
        code(('INTRODUCED0Q150').ljust(20,'X')),
        code(('INTRODUCED1Q150').ljust(20,'X')),
        code(('INTRODUCED2Q100').ljust(20,'X')),
    ]
    batches={}
    class Client:
        enabled=True
        async def create(self,raw,parts,request_id,report_before_print=False):
            assert report_before_print and len(parts)==1
            batch_id=str(len(batches))
            new_quantity=parts[0]
            source_quantity=150-new_quantity
            new=code(('INTRODUCEDNEW'+batch_id+'Q'+str(new_quantity)).ljust(20,'X'))+'\x1d30'+str(new_quantity)
            source=raw+'\x1d30'+str(source_quantity)
            batches[batch_id]=dict(id=batch_id,state='ordering',expected_codes=[
                dict(code=new,cis=new[:38],quantity=new_quantity,role='new'),
                dict(code=source,cis=source[:38],quantity=source_quantity,role='source')])
            return dict(id=batch_id,state='ordering',expected_codes=[])
        async def status(self,batch_id):
            batch=batches[batch_id]
            if batch['state']=='ordering':batch['state']='ready_to_rescan'
            return batch
        async def confirm(self,batch_id,scanned_cis):
            batch=batches[batch_id]
            assert set(scanned_cis)=={x['cis'] for x in batch['expected_codes']}
            batch['state']='done'
            return batch
    svc.division=Client()
    info=svc.client.info
    async def updated_info(cises,token):
        result=await info(cises,token)
        for raw,item in zip(cises,result):
            cis=scan_data(raw)['cis']
            expected=next((entry for batch in batches.values() if batch['state']!='ordering'
                           for entry in batch['expected_codes'] if scan_data(entry['code'])['cis']==cis),None)
            if expected:item['cisInfo']['quantityInPack']=expected['quantity']
        return result
    svc.client.info=updated_info
    for raw in originals:store.add_scan(doc_id,scan_data(raw))
    current=await check_document(store,svc,doc_id)
    for index in range(2):
        selection=current['split_selection']
        assert selection and len(batches)==index
        # Choose a physical source still present in the document.
        raw=next(raw for raw in originals if any(s['cis']==scan_data(raw)['cis'] for s in current['scans'])
                 and scan_data(raw)['cis'] not in [s['source_cis'] for s in current['splits']])
        await select_split_source(store,svc,doc_id,raw,selection['id'],current['version'])
        current=await check_document(store,svc,doc_id)
        assert current['split_rescan_allowed']
        for entry in batches[str(index)]['expected_codes']:
            store.add_scan(doc_id,scan_data(entry['code']))
        current=await check_document(store,svc,doc_id)
        assert current['splits'][index]['state']=='done'
        if index==0:
            assert current['status']=='active' and current['split_selection']
    assert current['status']=='completed' and current['result']['gtd']['ok']
