/* Durable batch XML workflow; shipping is an explicit action after download. */
class BatchUpd {
  constructor({json,download}) {
    Object.assign(this,{json,download});this.$=id=>document.getElementById(id);
    this.drafts={};this.showAllMappings={};this.esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    this.$('upd-batch-drop').ondragover=e=>e.preventDefault();
    this.$('upd-batch-drop').ondrop=e=>{e.preventDefault();if(!this.busy&&e.dataTransfer?.files.length)this.$('upd-batch-files').files=e.dataTransfer.files;};
    this.$('upd-batch-upload').onsubmit=e=>{e.preventDefault();this.run(()=>this.upload());};
    this.$('upd-batch-prepare').onclick=()=>this.run(()=>this.prepare());
    this.$('upd-batch-download').onclick=()=>this.run(()=>this.downloadZip());
    this.$('upd-batch-reload').onclick=()=>this.run(async()=>{await this.resume(false,true);});
    this.$('upd-batch-results').addEventListener('change',event=>{
      const box=event.target.closest('[data-batch-file]');if(!box)return;
      const id=box.dataset.batchFile,f=this.job.files.find(item=>item.id===id),draft=this.drafts[id]||={};
      if(event.target.matches('[data-batch-docs]'))draft.document_ids=[...event.target.selectedOptions].map(o=>o.value);
      else {
        draft.mapping={};box.querySelectorAll('[data-batch-row]').forEach(el=>{if(el.value)draft.mapping[el.dataset.batchRow]=el.value==='unmarked'?null:f.meta.info.choices[Number(el.value.slice(3))].pn;});
        draft.reason=box.querySelector('[data-batch-reason]')?.value??'auto';
        this.updateMappingView(box);
      }
      this.dirty=true;
    });
    this.$('upd-batch-results').onclick=e=>{
      const toggle=e.target.closest('[data-batch-show-all]');
      if(toggle){
        const box=toggle.closest('[data-batch-file]');
        if(!box)return;
        const id=box.dataset.batchFile;
        this.showAllMappings[id]=!this.showAllMappings[id];
        this.updateMappingView(box);
        return;
      }
      const button=e.target.closest('[data-batch-select]');
      if(button)this.run(()=>this.select(button.dataset.batchSelect));
    };
    this.$('upd-batch-ship-later').onclick=()=>this.$('upd-batch-shipped-dialog').close();
    this.$('upd-batch-ship').onclick=()=>this.ship();
    this.$('upd-batch-shipped-dialog').addEventListener('cancel',e=>{if(this.shipping)e.preventDefault();});
  }
  hasDraft(){return !!(this.busy||this.dirty||this.shipping||this.$('upd-batch-files').value);}
  status(text,error=false){this.$('upd-batch-status').textContent=text;this.$('upd-batch-status').className=error?'wh-bad':'wh-muted';}
  async run(fn){if(this.busy)return;this.busy=true;this.$('upd-batch-fields').disabled=true;
    try{await fn();}catch(e){this.status(e.message,true);}finally{this.busy=false;this.$('upd-batch-fields').disabled=false;}}
  remember(key,value){try{sessionStorage.setItem(key,value);}catch(_){}}
  async resume(prompt=false,discard=false){
    if(!this.id){try{this.id=sessionStorage.getItem('upd-batch-id');}catch(_){}}
    if(!this.id)return;
    this.job=await this.json('/api/admin/warehouse/upd-batches/'+this.id);if(discard){this.drafts={};this.dirty=false;}this.render();
    if(prompt){let saved;try{saved=JSON.parse(sessionStorage.getItem('upd-batch-download')||'null');}catch(_){}
      if(saved?.batch===this.id){this.receipt=saved.id;await this.acknowledge();}}
  }
  async upload(){
    const files=[...this.$('upd-batch-files').files];
    if(!files.length)return;
    const body=new FormData();for(const file of files)body.append('files',file);
    this.status('Читаем XML и подбираем отгрузки…');
    this.job=await this.json('/api/admin/warehouse/upd-batches',{method:'POST',body});
    this.drafts={};this.showAllMappings={};this.id=this.job.id;this.remember('upd-batch-id',this.id);this.$('upd-batch-upload').reset();this.dirty=false;
    this.render();this.status('Пакет загружен. Можно заполнять автоматически подобранные XML; остальные уточните ниже.');
  }
  render(){
    const expanded={};
    this.$('upd-batch-results').querySelectorAll('[data-batch-file]').forEach(box=>{
      const state={};
      box.querySelectorAll('details[data-batch-details]').forEach(details=>{
        state[details.dataset.batchDetails]=details.open;
      });
      expanded[box.dataset.batchFile]=state;
    });
    const files=this.job?.files||[];
    this.$('upd-batch-prepare').disabled=!files.some(f=>f.status!=='ready');
    this.$('upd-batch-download').disabled=!files.some(f=>f.status==='ready');
    this.$('upd-batch-results').innerHTML=files.map(f=>{
      const meta=f.meta,info=meta.info,selected=new Set(this.drafts[f.id]?.document_ids??(meta.selection||[]).map(s=>s.document_id));
      const state={ready:'Готово',matched:'Подобраны отгрузки',needs_mapping:'Требуется сопоставление',error:'Ошибка',processing:'Обрабатывается',pending:'Ожидает'}[f.status]||f.status;
      const saved=this.drafts[f.id]?.mapping??meta.mapping??{};
      const rows=(info?.rows||[]).map(r=>{
        const has=Object.prototype.hasOwnProperty.call(saved,r.id),target=has?saved[r.id]:r.unmarked?null:r.target_pn;
        const unmarked=has?target===null:r.unmarked;
        return `<tr><td>${this.esc(r.pn)}<br><small>${this.esc(r.name)}</small></td><td>${this.esc(r.quantity)}</td><td><select data-batch-row="${this.esc(r.id)}" ${f.status==='ready'?'disabled':''}>
          <option value="">Выберите</option><option value="unmarked" ${unmarked?'selected':''}>Без маркировки</option>
          ${info.choices.map((c,i)=>`<option value="pn:${i}" ${!unmarked&&target===c.pn?'selected':''}>${this.esc(c.pn)} · ${c.quantity} шт.</option>`).join('')}</select></td></tr>`;}).join('');
      return `<article class="wh-batch-item" data-batch-file="${this.esc(f.id)}"><h3>${this.esc(f.name)} <span class="wh-badge">${state}</span></h3>
      <p>${this.esc(meta.number?'УПД № '+meta.number+' · '+meta.seller_inn+' → '+meta.buyer_inn:'')}</p>
      <p>${this.esc(meta.method||'')} ${(meta.selection||[]).map(s=>'№ '+this.esc(s.number)).join(', ')}</p>
      <p class="wh-stale">${this.esc(f.message||meta.message||'')}</p>
      ${meta.policy?.warning?`<p class="wh-stale">${this.esc(meta.policy.warning)}</p>`:''}
      ${meta.result?.needs_review?`<details data-batch-details="review" open><summary>Результат проверки границ КМ / ГТД</summary><div class="wh-table"><table><thead><tr><th>PN</th><th>Количество, шт.</th><th>КМ</th><th>ГТД из ЧЗ</th></tr></thead><tbody>${meta.result.rows.map(r=>`<tr><td>${this.esc(r.pn)}</td><td>${r.quantity}</td><td>${r.codes}</td><td>${this.esc(r.declaration_number||'Не подтверждена')}</td></tr>`).join('')}</tbody></table></div>${(meta.result.boundaries||[]).map(r=>`<p>Строка ${r.original_row}: ${r.quantity} шт., ${r.codes} КМ.</p>`).join('')}</details>`:''}
      ${f.status!=='ready'&&meta.candidates?.length?`<details data-batch-details="documents"><summary>Уточнить складские отгрузки</summary><label>Выберите одну или несколько отгрузок <select data-batch-docs multiple size="${Math.min(5,meta.candidates.length)}">${meta.candidates.map(c=>`<option value="${this.esc(c.id)}" ${selected.has(c.id)?'selected':''}>№ ${this.esc(c.number)} · ${this.esc(c.date)} · ${c.codes} КМ</option>`).join('')}</select></label><button class="btn" type="button" data-batch-select="${this.esc(f.id)}">Применить выбор отгрузок</button></details>`:''}
      ${info?`<details data-batch-details="mapping" ${f.status==='needs_mapping'||f.status==='error'?'open':''}><summary>Сопоставление строк · ${info.rows.length}</summary><div class="wh-table"><table><thead><tr><th>PN в XML</th><th>Количество</th><th>PN в сканах / действие</th></tr></thead><tbody>${rows}</tbody></table></div>
      <p class="wh-muted" data-batch-mapping-complete hidden>Все позиции уже сопоставлены.</p>
      <div class="wh-toolbar"><button class="btn" type="button" data-batch-show-all hidden aria-expanded="false">Показать всё</button></div>
      <label>Вывод из оборота <select data-batch-reason ${f.status==='ready'?'disabled':''}>${[['auto','По сценарию покупателя'],['keep','Сохранить исходный признак'],['','Передать КМ'],['1','1 — Собственные нужды'],['2','2 — Безвозмездная передача'],['3','3 — Производственные цели'],['4','4 — Госконтракт']].map(([v,t])=>`<option value="${v}" ${((this.drafts[f.id]?.reason??meta.reason)===v&&v!=='choose')?'selected':''}>${t}</option>`).join('')}</select></label></details>`:''}</article>`;}).join('');
    for(const [id,state] of Object.entries(expanded)){
      const box=[...this.$('upd-batch-results').querySelectorAll('[data-batch-file]')]
        .find(item=>item.dataset.batchFile===id);
      if(!box)continue;
      box.querySelectorAll('details[data-batch-details]').forEach(details=>{
        const key=details.dataset.batchDetails;
        if(Object.prototype.hasOwnProperty.call(state,key))details.open=state[key];
      });
    }
    this.$('upd-batch-results').querySelectorAll('[data-batch-file]').forEach(box=>this.updateMappingView(box));
  }
  updateMappingView(box){
    const id=box.dataset.batchFile,showAll=!!this.showAllMappings[id];
    const selects=[...box.querySelectorAll('[data-batch-row]')];
    const choices=this.job?.files.find(file=>file.id===id)?.meta?.info?.choices||[];
    let mapped=0;
    for(const select of selects){
      const matched=Boolean(select.value);
      if(matched)mapped++;
      const row=select.closest('tr');
      if(row)row.hidden=!showAll&&matched;
    }
    for(const select of selects){
      const current=select.value.startsWith('pn:')?choices[Number(select.value.slice(3))]?.pn:null;
      select.querySelectorAll('option[value^="pn:"]').forEach(option=>{
        const pn=choices[Number(option.value.slice(3))]?.pn;
        const usedElsewhere=selects.some(other=>other!==select&&other.value.startsWith('pn:')&&choices[Number(other.value.slice(3))]?.pn===pn);
        option.hidden=!showAll&&usedElsewhere&&pn!==current;
      });
    }
    const button=box.querySelector('[data-batch-show-all]');
    if(button){
      button.hidden=mapped===0;
      button.textContent=showAll?'Скрыть сопоставленные':`Показать всё (${mapped} сопоставлено)`;
      button.setAttribute('aria-expanded',String(showAll));
    }
    const empty=box.querySelector('[data-batch-mapping-complete]');
    if(empty)empty.hidden=showAll||selects.length===0||mapped<selects.length;
  }
  async select(id){
    const box=[...this.$('upd-batch-results').querySelectorAll('[data-batch-file]')].find(el=>el.dataset.batchFile===id);
    const document_ids=[...box.querySelector('[data-batch-docs]').selectedOptions].map(o=>o.value);
    this.job=await this.json(`/api/admin/warehouse/upd-batches/${this.id}/files/${id}/select`,{method:'POST',body:{document_ids}});
    const draft=this.drafts[id];
    if(draft){
      delete draft.document_ids;
      if(!Object.keys(draft).length)delete this.drafts[id];
    }
    this.dirty=Object.keys(this.drafts).length>0;
    this.render();
  }
  async prepare(){
    if(Object.values(this.drafts).some(d=>d.document_ids))throw new Error('Сначала примените выбор складских отгрузок.');
    const requests=this.job.files.filter(f=>f.status!=='ready').map(f=>{
      const box=[...this.$('upd-batch-results').querySelectorAll('[data-batch-file]')].find(el=>el.dataset.batchFile===f.id),mapping={};
      box.querySelectorAll('[data-batch-row]').forEach(el=>{if(el.value)mapping[el.dataset.batchRow]=el.value==='unmarked'?null:f.meta.info.choices[Number(el.value.slice(3))].pn;});
      return {id:f.id,body:{mapping,fill_gtd:this.$('upd-batch-gtd').checked,save_links:this.$('upd-batch-save-links').checked,withdrawal_reason:box.querySelector('[data-batch-reason]')?.value??'auto'}};});
    for(let i=0;i<requests.length;i++){
      this.status(`Заполняем XML: ${i+1} из ${requests.length}…`);
      this.job=await this.json(`/api/admin/warehouse/upd-batches/${this.id}/files/${requests[i].id}/prepare`,{method:'POST',body:requests[i].body});
    }
    this.drafts={};this.dirty=false;this.render();const count=this.job.files.filter(f=>f.status==='ready').length;
    this.status(`Готово XML: ${count} из ${this.job.files.length}. Можно скачать готовые файлы; ошибки показаны у остальных.`);
  }
  async downloadZip(){
    const result=await this.download(`/api/admin/warehouse/upd-batches/${this.id}/download`,'УПД.zip');
    if(!result?.downloadId)throw new Error('Не получено подтверждение архива. Повторите скачивание.');
    this.receipt=result.downloadId;this.remember('upd-batch-download',JSON.stringify({batch:this.id,id:this.receipt}));
    await this.acknowledge();
  }
  async acknowledge(){
    const data=await this.json(`/api/admin/warehouse/upd-batches/${this.id}/downloads/${this.receipt}/ack`,{method:'POST'});
    if(data.shipped){this.status('Накладные из скачанного пакета уже отмечены отгруженными.');return;}
    this.$('upd-batch-partial').textContent=data.partial.length?'Частично использованы и не будут закрыты: '+data.partial.map(d=>'№ '+d.number).join(', '):'';
    if(!data.eligible.length){this.status(data.already_shipped?.length&&!data.partial.length?'XML повторно скачаны. Отгрузки уже отмечены.':'Архив скачан. Нет полностью покрытых отгрузок для отметки: добавьте остальные XML.');return;}
    this.$('upd-batch-shipped-list').textContent=data.eligible.map(d=>'№ '+d.number).join(', ');
    this.$('upd-batch-ship-error').textContent='';this.$('upd-batch-shipped-dialog').showModal();
  }
  async ship(){if(this.shipping)return;this.shipping=true;this.$('upd-batch-ship').disabled=true;
    try{const result=await this.json(`/api/admin/warehouse/upd-batches/${this.id}/downloads/${this.receipt}/shipped`,{method:'POST'});
      this.$('upd-batch-shipped-dialog').close();this.status('Отмечено отгруженными: '+result.marked);}
    catch(e){this.$('upd-batch-ship-error').textContent=e.message;}
    finally{this.shipping=false;this.$('upd-batch-ship').disabled=false;}}
}
