"""Match accounting XMLs to checked warehouse codes and deliver exact manifests."""
from local_work import run_local
import asyncio
from collections import Counter, defaultdict
import io
import json
from pathlib import PurePosixPath
import uuid
import zipfile

from upd_xml import parse_xml, parties, inspect_xml, decimal, check_document
from upd_prepare import prepare_output
from warehouse_store import WarehouseError
from shipment_binding import closed_numbers, conflicts
from warehouse_status import attention_blocked


def check_source(doc):
    check_document(doc)
    if (doc.get('archived_at') or doc.get('shipped_at') or doc.get('checking') or doc.get('split_locked')
            or doc.get('scan_rejection') or attention_blocked(doc) or not doc['scans']
            or (doc.get('gtd_required') and (doc.get('gtd_state')!='ready' or not (doc['result'].get('gtd') or {}).get('ok')))):
        raise WarehouseError('Отгрузка № '+doc['number']+' пока не готова к XML либо уже отгружена/архивирована',409)


def validate_sources(store,c,selection):
    documents=[]
    from shipment_report import latest_accounting_items
    latest = latest_accounting_items(c)
    closed = closed_numbers(c)
    for item in selection:
        doc=store._snapshot(c,item['document_id'],include_deleted=True)
        if [doc['version'],doc['revision']]!=[item['version'],item['revision']]:
            raise WarehouseError('Отгрузка № '+doc['number']+' изменилась. Повторите загрузку пакета.',409)
        check_source(doc)
        binding = latest.get(doc['id'], {})
        if conflicts(binding, closed) or any((doc['org_inn'], doc['recipient_inn'], n) in closed
                                             for n in item.get('xml_numbers', [])):
            raise WarehouseError('УПД уже связан с отгруженным заданием',409)
        if binding.get('accounting_links') and not set(item.get('xml_numbers', [])) <= {
                x.get('number') for x in binding['accounting_links']}:
            raise WarehouseError('Изменилась связь с УПД. Загрузите пакет заново.',409)
        if item.get('policy_action') is not None and item['policy_action']!=(doc.get('marking_policy') or {}).get('action'):
            raise WarehouseError('Сценарий работы с КМ покупателя изменился. Повторите загрузку пакета.',409)
        if not set(item['scan_ids']) <= {s['id'] for s in doc['scans']}:
            raise WarehouseError('Сканы отгрузки изменились',409)
        documents.append(doc)
    return documents


def selection(doc,scan_ids=None):
    return dict(document_id=doc['id'],number=doc['number'],version=doc['version'],revision=doc['revision'],
                policy_action=(doc.get('marking_policy') or {}).get('action'),
                scan_ids=scan_ids if scan_ids is not None else [s['id'] for s in doc['scans']])


def virtual_document(documents,selected):
    sources={item['document_id']:set(item['scan_ids']) for item in selected}
    first=documents[0]
    lines={};scans=[];codes=[]
    for doc in documents:
        check_source(doc)
        if (doc['org_inn'],doc['recipient_inn'])!=(first['org_inn'],first['recipient_inn']):
            raise WarehouseError('У выбранных отгрузок разные ИНН сторон')
        pns={l['gtin']:l['pn'].strip() for l in doc['lines'] if l['gtin']}
        details={item['scan_id']:item for item in doc['result']['codes']}
        for scan in doc['scans']:
            if scan['id'] not in sources[doc['id']]:continue
            key=scan.get('document_gtin') or scan['gtin'];pn=pns.get(key,'');detail=details.get(scan['id'],{})
            qty=detail.get('quantity')
            if not pn or detail.get('errors') or type(qty) is not int or qty<=0:
                raise WarehouseError('Нет проверенного PN/количества для скана из отгрузки № '+doc['number'])
            if key in lines and lines[key]['pn']!=pn:
                raise WarehouseError('Один GTIN имеет разные PN в выбранных отгрузках')
            line=lines.setdefault(key,dict(gtin=key,pn=pn,quantity=0));line['quantity']+=qty
            scans.append({**scan,'source_document_id':doc['id']});codes.append(detail)
    if not scans:raise WarehouseError('Нет проверенных КМ для XML')
    return {**first,'id':'batch','lines':list(lines.values()),'scans':scans,'result':dict(ok=True,codes=codes)}


def accounting_parts(doc,links):
    """Keep valid FIFO allocations, otherwise fit whole codes as in warehouse checks."""
    rows=doc['gtd_rows']
    if Counter((str(r['good_id']),r['declaration'],r['quantity']) for r in rows)!=Counter(
            (str(r['good_id']),r['declaration'],r['quantity']) for r in links):
        return None
    from warehouse_service import split_scan_identity
    pending=list(links);targets=defaultdict(list)
    for row in rows:
        match=next((i for i,l in enumerate(pending) if (str(l['good_id']),l['declaration'],l['quantity'])==
                    (str(row['good_id']),row['declaration'],row['quantity'])),None)
        if match is None:return None
        link=pending.pop(match)
        if not link.get('number'):return None
        targets[row['gtin']].append((link['number'],row['declaration'],row['quantity']))
    ordering={}
    for split in doc['splits']:
        for index,item in enumerate(split.get('expected_codes') or []):
            ordering[split_scan_identity(item['cis'])]=(split.get('source_scanned_at') or split['created_at'],split['created_at'],index)
    details={r['scan_id']:r for r in (doc['result'] or {}).get('codes',[])}
    scans=defaultdict(list)
    for scan in doc['scans']:scans[scan.get('document_gtin') or scan['gtin']].append(scan)
    if scans.keys()!=targets.keys():return None
    result=defaultdict(list)
    for gtin,items in scans.items():
        items.sort(key=lambda s:ordering.get(s['cis'],(s['scanned_at'],'',-1)))
        packs=[details.get(scan['id'],{}) for scan in items]
        if any(type(p.get('quantity')) is not int or p['quantity']<=0 or p.get('errors') for p in packs):
            return None
        numbers=_pack_invoice_numbers(packs,targets[gtin])
        if numbers is None:return None
        for scan,number in zip(items,numbers):
            result[number].append(scan['id'])
    return result


def _pack_invoice_numbers(packs,rows):
    # Preserve existing selections when the original row order already fits.
    if sum(p['quantity'] for p in packs)!=sum(qty for _,_,qty in rows):
        return None
    numbers=[]
    left=0
    pending=iter(rows)
    for pack in packs:
        if not left:
            number,_,left=next(pending)
        left-=pack['quantity']
        if left<0:break
        numbers.append(number)
    else:
        return numbers

    # Internal accounting row boundaries do not require a physical split.
    # A declaration shared by two invoices still needs two separate bins.
    from warehouse_service import _assign_whole_codes_to_gtd_bins
    bins=Counter()
    for number,declaration,quantity in rows:
        bins[number,declaration]+=quantity
    assignment,remaining=_assign_whole_codes_to_gtd_bins(packs,list(bins.values()))
    if len(assignment)!=len(packs) or any(remaining):return None
    keys=list(bins)
    return [keys[assignment[i]][0] for i in range(len(packs))]


def inspection(content,doc,aliases,documents):
    info=inspect_xml(content,doc,aliases)
    unmarked={l['pn'].strip() for d in documents for l in d['lines'] if not l['gtin']}
    for row in info['rows']:
        if not row['source'] and row['pn'] in unmarked:
            row.update(unmarked=True,source='composition-unmarked')
    return info


def default_mapping(info,overrides=None):
    mapping={}
    for row in info['rows']:
        if row['unmarked']:mapping[row['id']]=None
        elif row['target_pn']:mapping[row['id']]=row['target_pn']
    mapping.update(overrides or {})
    return mapping


def composition_matches(info):
    totals=Counter()
    mapping=default_mapping(info)
    if len(mapping)!=len(info['rows']):return False
    for row in info['rows']:
        if mapping[row['id']] is not None:
            value=decimal(row['quantity'],'Количество XML')
            if value<=0 or value!=int(value):return False
            totals[mapping[row['id']]]+=int(value)
    return totals==Counter({item['pn']:item['quantity'] for item in info['choices']})


def policy_reason(info,policy):
    """Resolve the buyer register before falling back to the source XML."""
    if policy.get('action')=='transfer':return ''
    if policy.get('action')=='withdraw':return '3'
    reason=info['withdrawal_reason']
    return 'keep' if reason is None else reason


def analyse(store,content,manual_ids=None):
    root=parse_xml(content);seller,buyer=parties(root);number=root.find('Документ/СвСчФакт').get('НомерДок')
    aliases=store.upd_aliases(seller)
    with store.connection() as c:
        documents=[store._snapshot(c,row['id'],include_deleted=True) for row in c.execute(
            "SELECT id FROM warehouse_documents WHERE kind='shipment' AND org_inn=? AND recipient_inn=? ORDER BY created_at,id",(seller,buyer))]
        from shipment_report import latest_accounting_items
        latest=latest_accounting_items(c)
        closed=closed_numbers(c)
    linked=defaultdict(list)
    for doc_id,item in latest.items():
        if (item.get('accounting_links')
                and (item.get('org_inn'),item.get('recipient_inn'))==(seller,buyer)):
            linked[doc_id].append(item)
    ready=[]
    for doc in documents:
        try:check_source(doc);ready.append(doc)
        except WarehouseError:pass
    candidates=[dict(id=d['id'],number=d['number'],date=d['date'],codes=len(d['scans'])) for d in ready]
    base=dict(number=number,seller_inn=seller,buyer_inn=buyer,candidates=candidates,selection=[],info=None)
    number = number.strip()
    if (seller,buyer,number) in closed:
        if manual_ids is not None:
            raise WarehouseError('УПД уже связан с отгруженным заданием',409)
        return {**base,'message':'УПД уже связан с отгруженным заданием. Проверьте историю привязок.'}
    selected=[];method=''
    if manual_ids is not None:
        if not manual_ids or len(set(manual_ids))!=len(manual_ids):raise WarehouseError('Выберите отгрузки без повторов')
        by_id={d['id']:d for d in ready}
        if any(i not in by_id for i in manual_ids):raise WarehouseError('Выбранная отгрузка недоступна или ИНН сторон не совпадают',409)
        owners = {key for key,items in linked.items() if any(
            x.get('number') == number for v in items for x in v['accounting_links'])}
        if owners and owners != set(manual_ids):
            raise WarehouseError('Выбранные задания не соответствуют связям этого УПД',409)
        for i in manual_ids:
            links = latest.get(i,{}).get('accounting_links',[])
            mapped = accounting_parts(by_id[i],links) if links else None
            if links and (not mapped or number not in mapped):
                raise WarehouseError('Номер УПД не соответствует выбранной отгрузке',409)
            selected.append(selection(by_id[i],mapped[number] if links else None))
        method='Выбрано вручную'
    else:
        parts={};blocked=set();mismatched=set()
        for doc in documents:
            for item in linked.get(doc['id'],[]):
                links=item['accounting_links']
                if not any(link.get('number')==number for link in links):continue
                if doc not in ready:
                    blocked.add(doc['number'])
                    continue
                mapped=accounting_parts(doc,links)
                if not mapped or number not in mapped:
                    mismatched.add(doc['number'])
                else:
                    parts[doc['id']]=mapped[number]
        if blocked:
            return {**base,'message':'Связанные отгрузки ещё не готовы: '+', '.join(sorted(blocked))}
        if mismatched:
            return {**base,'message':'Не удалось распределить целые КМ по бух. накладным и ГТД. Проверьте разбивку отгрузок: '+', '.join(sorted(mismatched))}
        if parts:
            selected=[selection(d,parts[d['id']]) for d in ready if d['id'] in parts];method='Номер бух. накладной и ИНН'
        else:
            matches=[]
            for doc in ready:
                # A known accounting association (including an explicit
                # removal) must not be bypassed by composition auto-matching.
                item=latest.get(doc['id'],{})
                if item.get('accounting_links') or item.get('accounting_file_uploaded'):
                    continue
                try:
                    chosen=[selection(doc)];virtual=virtual_document([doc],chosen)
                    info=inspection(content,virtual,aliases,[doc])
                    if composition_matches(info):matches.append(chosen)
                except WarehouseError:continue
            if len(matches)==1:selected=matches[0];method='Состав, количество и ИНН'
            elif len(matches)>1:return {**base,'message':'Несколько отгрузок с одинаковым составом. Выберите нужную.'}
            else:return {**base,'message':'Автоматическое совпадение не найдено. Выберите отгрузки и сопоставьте строки.'}
    for source in selected:
        source['xml_numbers'] = [number]
    docs=[d for d in ready if d['id'] in {item['document_id'] for item in selected}]
    virtual=virtual_document(docs,selected);info=inspection(content,virtual,aliases,docs)
    policy=virtual.get('marking_policy') or {}
    reason=policy_reason(info,policy)
    return {**base,'selection':selected,'info':info,'method':method,'reason':reason,'policy':policy,'message':''}


def source_documents(store, selection):
    with store.connection() as connection:
        return validate_sources(store, connection, selection)


async def prepare_file(store,service,batch_id,file_id,mapping,fill_gtd,save_links,reason):
    lease=(await run_local(store.upd_batch_begin, batch_id,file_id))
    if lease is None:return
    try:
        item=(await run_local(store.upd_batch_file, batch_id,file_id))
        meta=item['meta']
        if not meta.get('selection'):
            meta=await run_local(analyse,store,item['source'])
            (await run_local(store.upd_batch_draft, file_id,lease,meta))
            if not meta.get('selection'):raise WarehouseError(meta.get('message') or 'Выберите отгрузки для XML')
        docs = await run_local(source_documents, store, meta['selection'])
        virtual=virtual_document(docs,meta['selection'])
        aliases = await run_local(store.upd_aliases, virtual['org_inn'])
        info = await run_local(inspection, item['source'], virtual, aliases, docs)
        meta['info']=info
        selected=default_mapping(info,mapping)
        meta['mapping']=selected
        (await run_local(store.upd_batch_draft, file_id,lease,meta))
        if set(selected)!={r['id'] for r in info['rows']}:
            (await run_local(store.upd_batch_finish, batch_id,file_id,lease,meta,None,None,[],{},'Сопоставьте все строки XML, включая немаркируемые'))
            return
        if reason=='auto':reason=policy_reason(info,virtual.get('marking_policy') or {})
        if reason=='choose':raise WarehouseError('Выберите причину вывода из оборота')
        result,output,filename,aliases,used=await prepare_output(service,item['source'],virtual,selected,fill_gtd,save_links,None if reason=='keep' else reason)
        meta['result']=result
        claims=[dict(document_id=s['source_document_id'],scan_id=s['id'],cis=s['cis']) for s in used]
        (await run_local(store.upd_batch_finish, batch_id,file_id,lease,meta,output,filename,claims,aliases,
                              '' if output is not None else result.get('message','Требуется проверка границ КМ/ГТД')))
    except WarehouseError as exc:
        (await run_local(store.upd_batch_fail, file_id,lease,exc.message))
    except BaseException:
        (await run_local(store.upd_batch_fail, file_id,lease,'Подготовка XML прервана. Повторите попытку.'))
        raise


def download_batch(store,batch_id):
    job=store.upd_batch_get(batch_id,files=True)
    ready=[f for f in job['files'] if f['status']=='ready']
    if not ready:raise WarehouseError('В пакете нет заполненных XML',409)
    documents={};used=defaultdict(set)
    for item in ready:
        for source in item['meta']['selection']:
            if source['document_id'] in documents and [documents[source['document_id']][key] for key in ('version','revision')]!=[source[key] for key in ('version','revision')]:
                raise WarehouseError('Версии исходной отгрузки различаются',409)
            entry = documents.setdefault(source['document_id'],dict(source,xml_numbers=[]))
            entry['xml_numbers'].append(item['meta']['number'].strip())
        for claim in item['claims']:used[claim['document_id']].add(claim['scan_id'])
    for key,item in documents.items():item['scan_ids']=sorted(used[key])
    with store.connection(True) as c:
        proofs=defaultdict(list)
        for row in c.execute('SELECT manifest FROM upd_batch_downloads WHERE batch_id=? AND shipped_at IS NOT NULL',(batch_id,)):
            old=json.loads(row['manifest']);file_ids={f['id'] for f in old['files']}
            for item in old['eligible']:proofs[item['document_id']].append((item,file_ids))
        active=[];already=[]
        for item in documents.values():
            doc=store._snapshot(c,item['document_id'],include_deleted=True)
            referring={f['id'] for f in ready if any(claim['document_id']==doc['id'] for claim in f['claims'])}
            delivered=any((prior['version'],prior['revision'])==(item['version'],item['revision'])
                          and referring<=file_ids for prior,file_ids in proofs[doc['id']])
            if (delivered and doc.get('shipped_at') and doc['version']==item['version']
                    and doc['revision']==item['revision']+1 and not doc.get('deleted_at') and not doc.get('archived_at')):
                already.append(item)
            else:active.append(item)
        docs=validate_sources(store,c,active)
        eligible=[];partial=[]
        for doc in docs:
            item=documents[doc['id']]
            (eligible if used[doc['id']]=={s['id'] for s in doc['scans']} else partial).append(item)
        manifest=dict(documents=active,eligible=eligible,partial=partial,already_shipped=already,
                      files=[dict(id=f['id'],name=f['filename']) for f in ready])
        download_id=uuid.uuid4().hex
        c.execute('INSERT INTO upd_batch_downloads(id,batch_id,manifest) VALUES (?,?,?)',
                  (download_id,batch_id,json.dumps(manifest,ensure_ascii=False)))
    buf=io.BytesIO()
    with zipfile.ZipFile(buf,'w',zipfile.ZIP_DEFLATED) as archive:
        for item in ready:
            archive.writestr(PurePosixPath(item['filename'].replace('\\','/')).name,item['output'])
        report='\n'.join(f"{f['name']}: {'Готово' if f['status']=='ready' else f['message'] or f['status']}" for f in job['files'])
        archive.writestr('Отчёт.txt',report.encode('utf-8'))
    return buf.getvalue(),download_id
