/* Explicit selection and preview tokens: uploading never sends a withdrawal. */
class SampleShipments {
  constructor({json,message,openDocument}) {
    Object.assign(this,{json,message,openDocument});this.$=id=>document.getElementById(id);
    this.$('samples-import-form').onsubmit=e=>{e.preventDefault();this.run(async()=>{
      const file=this.$('samples-file').files[0];if(!file)throw new Error('Выберите XLSX образцов.');
      const body=new FormData();body.append('file',file);
      const result=await this.json('/api/admin/warehouse/samples/import',{method:'POST',body});
      this.$('samples-import-result').textContent=result.results.map(r=>`${r.number||r.invoice_id}: ${r.message}`).join('\n');
      await this.load();
    });};
    this.$('samples-reload').onclick=()=>this.run(()=>this.load());
    this.$('samples-submit').onclick=()=>this.run(async()=>{
      const selected=[...this.$('samples-rows').querySelectorAll('input:checked')].map(el=>this.documents.find(d=>d.id===el.value));
      if(!selected.length)return;
      if(selected.length>500)throw new Error('Выберите не более 500 заданий.');
      const summary=selected.map(d=>`${d.org_name}: № ${d.number} от ${d.date}, ${d.preview.codes} КМ`).join('\n');
      if(!confirm(`Вывести образцы из оборота?\nПричина: Безвозмездная передача\nСтоимость: 0 ₽\n${summary}\nДокументы подпишет Windows-подписант и отправит в ЧЗ.`))return;
      const result=await this.json('/api/admin/warehouse/samples/withdraw',{method:'POST',body:{documents:selected.map(d=>({document_id:d.id,version:d.version,revision:d.revision,preview_sha:d.preview.sha256}))}});
      this.$('samples-status').textContent=result.results.map(r=>`${selected.find(d=>d.id===r.document_id).number}: ${r.error||this.state(r.job?.state)}`).join('\n');
      await this.load();
    });
  }
  state(value){return ({queued:'Ожидает подписи',leased:'Подписывается',sending:'Отправляется',accepted:'Принят ЧЗ, ожидается обработка',done:'Вывод подтверждён ЧЗ',rejected:'Отклонено ЧЗ',failed:'Ошибка проверки',unknown:'Проверьте результат в ЛК ЧЗ',review:'Требуется разбор ошибок ЧЗ',cancelled:'Отменён'})[value]||value||'';}
  async run(fn){if(this.busy)return;this.busy=true;this.$('samples-submit').disabled=true;
    try{await fn();}catch(e){this.message(e.message,true);}finally{this.busy=false;this.selection();}}
  selection(){this.$('samples-submit').disabled=!!this.busy||!this.$('samples-rows').querySelector('input:checked');}
  async load(){
    const result=await this.json('/api/admin/warehouse/samples');this.documents=result.documents;
    const rows=this.$('samples-rows');rows.replaceChildren();
    for(const d of this.documents){
      const tr=document.createElement('tr');const cell=()=>{const td=document.createElement('td');tr.append(td);return td;};
      const active=['queued','leased','sending','accepted','done','unknown','review'].includes(d.job?.state);
      const input=document.createElement('input');input.type='checkbox';input.value=d.id;input.setAttribute('aria-label','Выбрать '+d.number);
      input.disabled=!d.enabled||!d.preview||active||!!d.shipped_at;input.onchange=()=>this.selection();cell().append(input);
      const a=document.createElement('a');a.textContent=d.number;a.href='/admin?kind=shipment';a.onclick=e=>{e.preventDefault();this.run(()=>this.openDocument(d.id));};cell().append(a);
      cell().textContent=d.org_name;
      const status=cell();status.textContent=[d.shipped_at?'Отгружено':d.warehouse_status,this.state(d.job?.state),d.job?.error,d.message,!d.enabled?'Настройте Windows-подписант':''].filter(Boolean).join(' · ');
      if(d.job?.remote_id){const id=document.createElement('div');id.textContent='Документ ЧЗ: '+d.job.remote_id;status.append(id);}
      if(d.job){
        const action=(label,path,body)=>{const button=document.createElement('button');button.type='button';button.className='btn';button.textContent=label;button.onclick=()=>this.run(async()=>{await this.json('/api/admin/warehouse/documents/'+d.id+'/paper-withdrawal/'+path,{method:'POST',...(body?{body}: {})});await this.load();});status.append(button);};
        if(['queued','leased'].includes(d.job.state))action('Отменить до отправки','cancel');
        if(['accepted','review'].includes(d.job.state))action('Проверить в ЧЗ','refresh');
        if(d.job.state==='review'){
          const button=document.createElement('button');button.type='button';button.className='btn';
          button.textContent='Разблокировать после отказа ЧЗ';
          button.onclick=()=>this.run(async()=>{
            if(!confirm('GIS повторно запросит статус документа в ЧЗ. Если ЧЗ подтвердит окончательный отказ, резерв КМ будет освобождён и накладную можно будет исправить. Если документ обработан или статус неоднозначен, блокировка останется. Продолжить?'))return;
            await this.json('/api/admin/warehouse/documents/'+d.id+'/paper-withdrawal/release-rejected',{method:'POST'});
            await this.load();
          });
          status.append(button);
        }
        if(d.job.state==='unknown'){
          const button=document.createElement('button');button.type='button';button.className='btn';button.textContent='Сверить с документом ЧЗ';
          button.onclick=()=>this.run(async()=>{const remote_id=prompt('ID документа из ЛК ЧЗ (UUID)');if(!remote_id)return;await this.json('/api/admin/warehouse/documents/'+d.id+'/paper-withdrawal/reconcile',{method:'POST',body:{remote_id:remote_id.trim()}});await this.load();});status.append(button);
        }
      }
      cell().textContent=d.preview?.codes??'—';rows.append(tr);
    }
    if(!this.documents.length){const tr=document.createElement('tr'),td=document.createElement('td');td.colSpan=5;td.textContent='Образцы ещё не загружены';tr.append(td);rows.append(tr);}
    this.selection();
  }
}
