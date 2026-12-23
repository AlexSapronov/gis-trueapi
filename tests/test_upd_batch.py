"""Bulk XML identity/composition matching, whole-code coverage and explicit shipping."""
import io
import json
from uuid import uuid4
import zipfile

from fastapi.testclient import TestClient
from lxml import etree as E
import pytest

import main
from models import Organization
from organizations import registry
from warehouse_store import WarehouseStore
from upd_xml import parse_xml,inspect_xml
from test_upd import xml,ORG,BUYER,GTIN,DT1,DT2

HEADERS={'X-Admin-Key':'batch-test'}
BASE='/api/admin/warehouse/upd-batches'


def content(number='BUH1',pn='PN',quantity=3,unmarked=False,buyer=BUYER):
    root=parse_xml(xml(quantity))
    root.find('Документ/СвСчФакт').set('НомерДок',number)
    root.find('.//СвПокуп/ИдСв/СвЮЛУч').set('ИННЮЛ',buyer)
    row=root.find('.//СведТов');row.set('НаимТов',pn)
    if unmarked:
        from copy import deepcopy
        other=deepcopy(row);other.set('НомСтр','2');other.set('НаимТов','BOLT');other.set('КолТов','1')
        root.find('Документ/ТаблСчФакт').insert(1,other)
    parts=root.get('ИдФайл').split('_');parts[-7]=str(uuid4());root.set('ИдФайл','_'.join(parts))
    return E.tostring(root,encoding='UTF-8',xml_declaration=True)


def completed(store,number='WH1',quantities=(1,2),pn='PN',buyer=BUYER):
    doc=store.create(dict(kind='shipment',number=number,date='2026-12-03',org_inn=ORG,org_name='Продавец',
        recipient_inn=buyer,recipient_name='Покупатель'),[dict(gtin=GTIN,pn=pn,quantity=sum(quantities),pn_source='manual')],[])
    scans=[];details=[]
    with store.connection(True) as c:
        for i,qty in enumerate(quantities):
            sid=uuid4().hex;cis=GTIN+sid[:20]
            c.execute('INSERT INTO warehouse_scans VALUES (?,?,?,?,?,?,?,?)',(sid,doc['id'],cis,'raw','full',GTIN,1,f'2026-12-03T00:00:{i:02d}+00:00'))
            scans.append(sid);details.append(dict(scan_id=sid,cis=cis,gtin=GTIN,quantity=qty,errors=[]))
        result=dict(ok=True,codes=details,rows=[dict(gtin=GTIN,required=sum(quantities),actual=sum(quantities),remaining=0)],missing=[])
        c.execute("UPDATE warehouse_documents SET status='completed',result=?,result_version=0,result_at='2026-12-03' WHERE id=?",(json.dumps(result),doc['id']))
    return store.get(doc['id'])


def link(store,doc,parts):
    """parts: accounting Number, pack quantity, declaration (FIFO order)."""
    with store.connection(True) as c:
        for i,(_,qty,dt) in enumerate(parts):
            c.execute('INSERT INTO warehouse_gtd_rows VALUES (?,?,?,?,?,?,?,?)',(doc['id'],i+1,'10',GTIN,qty,dt,'ГТД',i+2))
        result=doc['result'];result['gtd']=dict(ok=True)
        c.execute("UPDATE warehouse_documents SET gtd_required=1,gtd_state='ready',result=? WHERE id=?",(json.dumps(result),doc['id']))
    store.save_bulk_report(dict(results=[dict(document_id=doc['id'],status='unchanged',org_inn=ORG,recipient_inn=doc['recipient_inn'],
        accounting_links=[dict(number=n,good_id='10',quantity=q,declaration=dt) for n,q,dt in parts])]))


@pytest.fixture
def setup(tmp_path,monkeypatch):
    store=WarehouseStore(tmp_path/'state.db')
    monkeypatch.setattr(main,'warehouse',store)
    monkeypatch.setattr(main.settings,'admin_key','batch-test')
    monkeypatch.setitem(registry._orgs,ORG,Organization(inn=ORG,name='Продавец'))
    with TestClient(main.app) as client:yield store,client


def upload(client,*sources):
    response=client.post(BASE,headers=HEADERS,files=[('files',(f'{i}.xml',source,'application/xml')) for i,source in enumerate(sources)])
    assert response.status_code==200,response.text
    return response.json()


def prepare(client,job,index=0,**body):
    response=client.post(f"{BASE}/{job['id']}/files/{job['files'][index]['id']}/prepare",headers=HEADERS,json=body)
    assert response.status_code==200,response.text
    return response.json()


def download(client,job):
    response=client.get(BASE+'/'+job['id']+'/download',headers=HEADERS)
    assert response.status_code==200,response.text
    return response,response.headers['X-Upd-Download-Id']


def test_batch_cannot_ship_without_buyer_action(setup):
    store,client=setup
    doc=completed(store)
    job=prepare(client,upload(client,content()))
    _,receipt=download(client,job)
    prefix=f"{BASE}/{job['id']}/downloads/{receipt}"
    assert client.post(prefix+'/ack',headers=HEADERS).status_code==200
    assert client.post(prefix+'/shipped',headers=HEADERS).status_code==409
    assert not store.get(doc['id'])['shipped_at']


def test_composition_fallback_download_then_confirm_shipping(setup):
    store,client=setup
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Передача КМ']]}),'buyers.xlsx')
    doc=completed(store)
    job=upload(client,content())
    assert job['files'][0]['meta']['method']=='Состав, количество и ИНН'
    job=prepare(client,job)
    assert job['files'][0]['status']=='ready',job
    response,receipt=download(client,job)
    book=zipfile.ZipFile(io.BytesIO(response.content));names=[n for n in book.namelist() if n.endswith('.xml')]
    assert len(names)==1
    out=parse_xml(book.read(names[0]));assert len(out.findall('.//КИЗ'))==2
    assert names[0]==out.get('ИдФайл')+'.xml'
    prefix=f"{BASE}/{job['id']}/downloads/{receipt}"
    assert not store.get(doc['id'])['shipped_at']
    assert client.post(prefix+'/shipped',headers=HEADERS).status_code==409
    manifest=client.post(prefix+'/ack',headers=HEADERS).json()
    assert [d['document_id'] for d in manifest['eligible']]==[doc['id']]
    assert not store.get(doc['id'])['shipped_at']
    assert client.post(prefix+'/shipped',headers=HEADERS).json()['marked']==1
    assert store.get(doc['id'])['shipped_at']
    assert client.post(prefix+'/shipped',headers=HEADERS).json()['marked']==1


def test_accounting_number_precedes_identical_composition_and_collects_multiple_documents(setup):
    store,client=setup;first=completed(store,'WH-A',(1,));second=completed(store,'WH-B',(2,));completed(store,'UNRELATED',(3,))
    link(store,first,[('BUH1',1,DT1)]);link(store,second,[('BUH1',2,DT1)])
    job=upload(client,content());meta=job['files'][0]['meta']
    assert meta['method']=='Номер бух. накладной и ИНН'
    assert {s['document_id'] for s in meta['selection']}=={first['id'],second['id']}
    job=prepare(client,job);assert job['files'][0]['status']=='ready',job
    _,receipt=download(client,job)
    data=client.post(f"{BASE}/{job['id']}/downloads/{receipt}/ack",headers=HEADERS).json()
    assert len(data['eligible'])==2


def test_one_shipment_in_multiple_xml_only_closes_when_all_codes_delivered(setup):
    store,client=setup;doc=completed(store,quantities=(1,2))
    link(store,doc,[('BUH1',1,DT1),('BUH2',2,DT1)])
    job=upload(client,content('BUH1',quantity=1),content('BUH2',quantity=2))
    job=prepare(client,job,0);assert job['files'][0]['status']=='ready',job
    _,receipt=download(client,job)
    first=client.post(f"{BASE}/{job['id']}/downloads/{receipt}/ack",headers=HEADERS).json()
    assert first['eligible']==[] and len(first['partial'])==1
    assert client.post(f"{BASE}/{job['id']}/downloads/{receipt}/shipped",headers=HEADERS).status_code==409
    job=prepare(client,job,1);assert job['files'][1]['status']=='ready',job
    response,receipt=download(client,job)
    archive=zipfile.ZipFile(io.BytesIO(response.content));codes=[]
    for name in archive.namelist():
        if name.endswith('.xml'):codes.extend(n.text for n in parse_xml(archive.read(name)).findall('.//КИЗ'))
    assert len(codes)==len(set(codes))==2
    data=client.post(f"{BASE}/{job['id']}/downloads/{receipt}/ack",headers=HEADERS).json()
    assert len(data['eligible'])==1 and not data['partial']


def test_ambiguous_composition_requires_manual_choice_and_wrong_buyer_never_matches(setup):
    store,client=setup;first=completed(store,'A');completed(store,'B')
    job=upload(client,content(),content(buyer='2222222222'))
    assert job['files'][0]['meta']['selection']==[]
    assert 'Несколько' in job['files'][0]['message']
    assert job['files'][1]['meta']['candidates']==[]
    path=f"{BASE}/{job['id']}/files/{job['files'][0]['id']}/select"
    assert client.post(path,headers=HEADERS,json={'document_ids':[first['id']]}).status_code==200
    job=prepare(client,job);assert job['files'][0]['status']=='ready',job


def test_unmarked_alias_saved_in_single_mapping_and_used_in_batch(setup):
    store,client=setup;doc=completed(store)
    # Saving unmarked uses the same durable organization-scoped alias table.
    with store.connection(True) as c:
        c.execute('INSERT INTO upd_pn_aliases VALUES (?,?,?)',(ORG,'BOLT',''))
    info=inspect_xml(content(unmarked=True),doc,store.upd_aliases(ORG))
    assert info['rows'][1]['unmarked'] and info['rows'][1]['source']=='saved-unmarked'
    job=prepare(client,upload(client,content(unmarked=True)))
    assert job['files'][0]['status']=='ready',job
    response,_=download(client,job)
    archive=zipfile.ZipFile(io.BytesIO(response.content));name=next(n for n in archive.namelist() if n.endswith('.xml'))
    rows=parse_xml(archive.read(name)).findall('.//СведТов')
    assert rows[-1].get('НаимТов')=='BOLT' and not rows[-1].findall('.//КИЗ')


def test_learning_unmarked_alias_reuses_it_for_next_xml(setup):
    store,client=setup;one=completed(store,'A');two=completed(store,'B')
    link(store,one,[('BUH1',3,DT1)]);link(store,two,[('BUH2',3,DT1)])
    job=upload(client,content('BUH1',unmarked=True),content('BUH2',unmarked=True))
    job=prepare(client,job,0,mapping={'1':None})
    assert job['files'][0]['status']=='ready',job
    assert store.upd_aliases(ORG)['BOLT']==''
    job=prepare(client,job,1)
    assert job['files'][1]['status']=='ready',job


def test_duplicates_errors_and_successful_subset_do_not_close_unrelated_shipments(setup):
    store,client=setup
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Передача КМ']]}),'buyers.xlsx')
    doc=completed(store);unrelated=completed(store,'OTHER',(7,))
    job=upload(client,content(),content(),b'<invalid>')
    job=prepare(client,job,0);job=prepare(client,job,1)
    assert job['files'][0]['status']=='ready' and job['files'][1]['status']=='error',job
    assert 'уже вошли' in job['files'][1]['message']
    response,receipt=download(client,job)
    archive=zipfile.ZipFile(io.BytesIO(response.content))
    assert len([n for n in archive.namelist() if n.endswith('.xml')])==1
    prefix=f"{BASE}/{job['id']}/downloads/{receipt}"
    assert client.post(prefix+'/ack',headers=HEADERS).status_code==200
    assert client.post(prefix+'/shipped',headers=HEADERS).status_code==200
    assert not store.get(unrelated['id'])['shipped_at']


def test_stale_versions_reject_download_and_shipping_atomically(setup):
    store,client=setup;first=completed(store,'A',(1,));second=completed(store,'B',(2,))
    link(store,first,[('BUH1',1,DT1)]);link(store,second,[('BUH1',2,DT1)])
    job=prepare(client,upload(client,content()))
    _,receipt=download(client,job);prefix=f"{BASE}/{job['id']}/downloads/{receipt}"
    assert client.post(prefix+'/ack',headers=HEADERS).status_code==200
    current=store.get(second['id']);store.edit(second['id'],current['version'],pns={GTIN:'CHANGED'},revision=current['revision'])
    assert client.post(prefix+'/shipped',headers=HEADERS).status_code==409
    assert not store.get(first['id'])['shipped_at']
    assert client.get(BASE+'/'+job['id']+'/download',headers=HEADERS).status_code==409


def test_restart_preserves_outputs_aliases_and_receipts(setup):
    store,client=setup;completed(store)
    job=prepare(client,upload(client,content()));_,receipt=download(client,job)
    restarted=WarehouseStore(store.path)
    assert restarted.upd_batch_get(job['id'])['files'][0]['status']=='ready'
    assert restarted.upd_aliases(ORG)['PN']=='PN'
    assert len(restarted.upd_batch_ack(job['id'],receipt)['eligible'])==1


def test_batch_endpoints_require_admin_and_scope_file_and_receipt_ids(setup):
    store,client=setup;completed(store)
    assert client.post(BASE,files={'files':('x.xml',content())}).status_code==403
    job=upload(client,content());other=upload(client,content())
    assert client.get(BASE+'/'+job['id']).status_code==403
    path=f"{BASE}/{other['id']}/files/{job['files'][0]['id']}/prepare"
    assert client.post(path,headers=HEADERS,json={}).status_code==404


def test_single_document_remembers_unmarked_mapping_after_restart(setup):
    store,client=setup;doc=completed(store)
    base=f"/api/admin/warehouse/documents/{doc['id']}/upd"
    first=client.post(base,headers=HEADERS,files={'file':('one.xml',content(unmarked=True))}).json()
    result=client.post(base+'/'+first['upload_id']+'/prepare',headers=HEADERS,
        json={'mapping':{'0':'PN','1':None},'save_links':True})
    assert result.status_code==200 and result.json()['ready'],result.text
    assert WarehouseStore(store.path).upd_aliases(ORG)['BOLT']==''
    second=client.post(base,headers=HEADERS,files={'file':('two.xml',content(unmarked=True))}).json()
    assert second['rows'][1]['unmarked'] and second['rows'][1]['source']=='saved-unmarked'


def test_known_incomplete_accounting_group_does_not_fall_back_to_another_doc(setup):
    store,client=setup;doc=completed(store);link(store,doc,[('BUH1',3,DT1)])
    with store.connection(True) as c:c.execute("UPDATE warehouse_documents SET status='active' WHERE id=?",(doc['id'],))
    completed(store,'SAME-COMPOSITION')
    job=upload(client,content())
    assert not job['files'][0]['meta']['selection']
    assert 'не готовы' in job['files'][0]['message']


def test_policy_change_invalidates_prepared_batch(setup):
    from warehouse_excel import make_xlsx
    store,client=setup;completed(store)
    job=prepare(client,upload(client,content()))
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Вывод из оборота']]}),'policy.xlsx')
    assert client.get(BASE+'/'+job['id']+'/download',headers=HEADERS).status_code==409


def test_failed_fill_saves_no_aliases_and_physical_pack_is_never_split(setup):
    store,client=setup;doc=completed(store,quantities=(3,))
    link(store,doc,[('BUH1',3,DT1)])
    source=parse_xml(content());row=source.find('.//СведТов')
    from copy import deepcopy
    other=deepcopy(row);row.set('КолТов','1');other.set('КолТов','2');other.set('НомСтр','2')
    source.find('Документ/ТаблСчФакт').insert(1,other)
    job=prepare(client,upload(client,E.tostring(source,encoding='UTF-8')))
    assert job['files'][0]['status']=='needs_mapping', job
    assert not store.upd_aliases(ORG)
    assert client.get(BASE+'/'+job['id']+'/download',headers=HEADERS).status_code==409


def test_foreign_receipt_and_empty_download_cannot_mark_shipped(setup):
    store,client=setup;doc=completed(store)
    job=prepare(client,upload(client,content()));_,receipt=download(client,job)
    other=upload(client,content())
    assert client.post(f"{BASE}/{other['id']}/downloads/{receipt}/ack",headers=HEADERS).status_code==404
    assert client.post(f"{BASE}/{other['id']}/downloads/{receipt}/shipped",headers=HEADERS).status_code==409
    assert client.get(BASE+'/'+other['id']+'/download',headers=HEADERS).status_code==409
    assert not store.get(doc['id'])['shipped_at']


def test_repreparing_ready_file_is_idempotent(setup):
    store,client=setup;completed(store)
    job=prepare(client,upload(client,content()))
    file=store.upd_batch_file(job['id'],job['files'][0]['id'])
    prepare(client,job)
    assert store.upd_batch_file(job['id'],job['files'][0]['id'])['output']==file['output']


def test_failed_remainder_can_be_fixed_after_successful_files_are_already_shipped(setup):
    store,client=setup
    from warehouse_excel import make_xlsx
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Передача КМ']]}),'buyers.xlsx')
    first=completed(store,'A');second=completed(store,'B')
    link(store,first,[('BUH1',3,DT1)]);link(store,second,[('BUH2',3,DT1)])
    job=upload(client,content('BUH1'),content('BUH2',pn='UNKNOWN-PN'))
    job=prepare(client,job,0);job=prepare(client,job,1)
    assert job['files'][0]['status']=='ready' and job['files'][1]['status']=='needs_mapping'
    _,receipt=download(client,job);prefix=f"{BASE}/{job['id']}/downloads/{receipt}"
    client.post(prefix+'/ack',headers=HEADERS)
    assert client.post(prefix+'/shipped',headers=HEADERS).status_code==200
    before=store.get(first['id'])
    job=prepare(client,job,1,mapping={'0':'PN'})
    assert job['files'][1]['status']=='ready',job
    _,receipt=download(client,job);prefix=f"{BASE}/{job['id']}/downloads/{receipt}"
    manifest=client.post(prefix+'/ack',headers=HEADERS).json()
    assert [d['document_id'] for d in manifest['eligible']]==[second['id']]
    assert [d['document_id'] for d in manifest['already_shipped']]==[first['id']]
    assert client.post(prefix+'/shipped',headers=HEADERS).json()['marked']==1
    assert store.get(first['id'])==before
    # Later re-download is read-only and does not offer another shipment mark.
    _,receipt=download(client,job)
    manifest=client.post(f"{BASE}/{job['id']}/downloads/{receipt}/ack",headers=HEADERS).json()
    assert not manifest['eligible'] and len(manifest['already_shipped'])==2


def test_withdrawal_policy_defaults_to_production_and_writes_it_into_xml(setup):
    from warehouse_excel import make_xlsx
    store,client=setup;completed(store)
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Вывод из оборота']]}),'policy.xlsx')
    job=upload(client,content())
    assert job['files'][0]['meta']['reason']=='3'
    job=prepare(client,job)
    assert job['files'][0]['status']=='ready'
    response,_=download(client,job);archive=zipfile.ZipFile(io.BytesIO(response.content))
    root=parse_xml(archive.read(next(n for n in archive.namelist() if n.endswith('.xml'))))
    assert root.find('.//ТекстИнф[@Идентиф="СвВыбытияМАРК"]').get('Значен')=='3'


@pytest.mark.parametrize('action,source_reason,override,expected',[
    ('Передача КМ','3',None,''),
    ('Вывод из оборота','1',None,'3'),
    ('Вывод из оборота',None,'1','1'),
    ('Уточнить у менеджера','2',None,'2'),
])
def test_batch_buyer_policy_overrides_source_but_allows_manual_choice(setup,action,source_reason,override,expected):
    from warehouse_excel import make_xlsx
    from upd_xml import set_withdrawal_reason,withdrawal_reason
    store,client=setup;completed(store)
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,action]]}),'policy.xlsx')
    root=parse_xml(content());set_withdrawal_reason(root,source_reason)
    job=upload(client,E.tostring(root,encoding='UTF-8',xml_declaration=True))
    job=prepare(client,job,**({} if override is None else {'withdrawal_reason':override}))
    assert job['files'][0]['status']=='ready',job
    response,_=download(client,job);archive=zipfile.ZipFile(io.BytesIO(response.content))
    output=parse_xml(archive.read(next(n for n in archive.namelist() if n.endswith('.xml'))))
    assert withdrawal_reason(output)==expected


def test_auto_reason_is_resolved_for_resumed_batch_with_old_choose_default(setup):
    from warehouse_excel import make_xlsx
    store,client=setup;completed(store)
    store.import_marking_policies(make_xlsx({'ALL':[['ИНН','Действие'],[BUYER,'Вывод из оборота']]}),'policy.xlsx')
    job=upload(client,content());item=job['files'][0];meta=item['meta'];meta['reason']='choose'
    store.upd_batch_info(job['id'],item['id'],meta)
    job=prepare(client,job)
    assert job['files'][0]['status']=='ready',job


def test_replaced_accounting_number_never_auto_matches_obsolete_xml(setup):
    store,client=setup
    doc=completed(store)
    link(store,doc,[('BUH-OLD',3,DT1)])
    with store.connection() as c:
        previous=json.loads(c.execute('SELECT report FROM warehouse_bulk_reports ORDER BY rowid DESC LIMIT 1').fetchone()[0])['results'][0]
    replacement={**previous,'accounting_file_uploaded':True,
        'accounting_links':[{**previous['accounting_links'][0],'number':'BUH-NEW'}]}
    store.save_bulk_report({'results':[replacement]})
    stale=upload(client,content('BUH-OLD'))
    assert not stale['files'][0]['meta']['selection']
    current=upload(client,content('BUH-NEW'))
    assert current['files'][0]['meta']['method']=='Номер бух. накладной и ИНН'
    assert current['files'][0]['meta']['selection'][0]['document_id']==doc['id']
    store.save_bulk_report({'results':[{**replacement,'accounting_links':[]}]})
    removed=upload(client,content('BUH-NEW'))
    assert not removed['files'][0]['meta']['selection']


def test_batch_groups_same_declaration_without_splitting_packs(setup):
    store,client=setup
    doc=completed(store,quantities=(14,500,1500))
    link(store,doc,[('BUH1',1000,DT1),('BUH1',1000,DT1),('BUH1',14,DT1)])
    job=prepare(client,upload(client,content(quantity=2014)))
    assert job['files'][0]['status']=='ready',job
    assert job['files'][0]['meta']['policy']['warning']
    assert len(job['files'][0]['meta']['selection'][0]['scan_ids'])==3


def test_batch_reorders_whole_packs_and_keeps_invoice_boundaries(setup):
    store,client=setup
    doc=completed(store,quantities=(130,210,210))
    link(store,doc,[('BUH1',210,DT1),('BUH2',340,DT1)])
    job=upload(client,content('BUH1',quantity=210),content('BUH2',quantity=340))
    first,second=[f['meta']['selection'][0]['scan_ids'] for f in job['files']]
    assert first==[doc['scans'][1]['id']]
    assert second==[doc['scans'][0]['id'],doc['scans'][2]['id']]
    job=prepare(client,prepare(client,job),1)
    assert all(f['status']=='ready' for f in job['files'])


@pytest.mark.parametrize('other,dt',[('BUH2',DT1),('BUH1',DT2)])
def test_batch_never_combines_distinct_invoices_or_declarations(setup,other,dt):
    store,client=setup
    doc=completed(store,quantities=(3,))
    link(store,doc,[('BUH1',1,DT1),(other,2,dt)])
    job=upload(client,content())
    assert not job['files'][0]['meta']['selection']
