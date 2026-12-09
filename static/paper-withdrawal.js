/* Administrator-only paper-UPD withdrawal through the shared Windows signer. */
class PaperWithdrawal {
  constructor({json,refresh,message}) {
    Object.assign(this,{json,refresh,message});this.$=id=>document.getElementById(id);
    this.$('paper-withdrawal').addEventListener('toggle',()=>{if(this.$('paper-withdrawal').open)this.load();});
    this.$('paper-no-edo').onchange=()=>this.run(async()=>{
      this.model=await this.json(this.url(),{method:'PUT',body:{without_edo:this.$('paper-no-edo').checked,version:this.doc.version,revision:this.doc.revision}});
      this.draw();
    });
    this.$('paper-reload').onclick=()=>this.run(()=>this.load(true));
    this.$('paper-accounting-upload').onclick=()=>this.run(async()=>{
      const f=this.$('paper-accounting-file').files[0],m=this.model;
      if(!f||!m?.accounting)throw new Error('Выберите бухгалтерский XLSX.');
      const data=new FormData();
      data.append('file',f);data.append('version',m.version);data.append('revision',m.revision);data.append('accounting_sha',m.accounting.sha);
      this.model=await this.json(this.url()+'/accounting-file',{method:'POST',body:data});
      this.$('paper-accounting-file').value='';this.draw();
    });
    this.$('paper-accounting-save').onclick=()=>this.run(async()=>{
      const m=this.model,number=this.$('paper-accounting-number').value.trim(),document_date=this.$('paper-accounting-date').value;
      const prices=Object.fromEntries([...this.$('paper-accounting-rows').querySelectorAll('input')].map(el=>[el.dataset.good,el.value.trim()]));
      if(!number||!document_date||Object.values(prices).some(v=>!v))throw new Error('Заполните номер, дату и все рублёвые цены с НДС.');
      if(!confirm('Сохранить указанные реквизиты и фактические цены в рублях с НДС? Отправка в ЧЗ не выполняется.'))return;
      this.model=await this.json(this.url()+'/accounting',{method:'PUT',body:{version:m.version,revision:m.revision,accounting_sha:m.accounting.sha,number,document_date,prices}});
      this.draw();
    });
    this.$('paper-cancel').onclick=()=>this.run(async()=>{
      this.model=await this.json(this.url()+'/cancel',{method:'POST'});this.draw();await this.refresh();
    });
    this.$('paper-link').onclick=()=>this.run(async()=>{
      const remoteId=this.$('paper-remote-id').value.trim();
      if(!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i.test(remoteId))
        throw new Error('Введите ID документа из ЛК ЧЗ с дефисами, например 20731774-2f45-4981-b934-3a87714cbef2. Нужен ID документа ЧЗ, а не задания после withdrawal:.');
      this.model=await this.json(this.url()+'/reconcile',{method:'POST',body:{remote_id:remoteId}});this.draw();await this.refresh();
    });
    this.$('paper-reason').onchange=()=>this.draw();
    this.$('paper-submit').onclick=()=>this.run(async()=>{
      const p=this.selection()?.preview;
      if(!p)throw new Error('Сначала получите корректный предпросмотр.');
      const reason=this.$('paper-reason').value,label=this.$('paper-reason').selectedOptions[0].textContent;
      if(!confirm(`Оформить вывод из оборота ${p.codes} КМ?\nПродавец: ${p.inn}\nПокупатель: ${p.buyer_inn}\n${p.country?'Страна назначения: '+p.country+' (без взаимного признания КИ)':'УПД № '+p.number+' от '+p.date}\nПричина: ${label}\nДата вывода: ${p.action_date}\nДокумент будет подписан Windows-подписантом и отправлен в ЧЗ.`))return;
      this.model=await this.json(this.url(),{method:'POST',body:{version:this.model.version,revision:this.model.revision,reason,preview_sha:p.sha256}});
      this.draw();await this.refresh();
    });
  }
  url(){return '/api/admin/warehouse/documents/'+this.doc.id+'/paper-withdrawal';}
  update(doc){
    const changed=this.doc?.id!==doc?.id;this.doc=doc;
    this.$('paper-withdrawal').hidden=!doc||doc.kind!=='shipment'||doc.shipment_mode==='samples';
    if(changed){this.model=null;this.accountingKey=null;this.$('paper-accounting-file').value='';this.$('paper-accounting-editor').open=false;this.$('paper-withdrawal').open=false;this.$('paper-reason').value='PRODUCTION_USE';}
    const key=JSON.stringify([doc?.id,doc?.version,doc?.revision,doc?.marking_policy?.action,doc?.paper_withdrawal?.updated_at]);
    if(key!==this.key){this.key=key;if(this.$('paper-withdrawal').open)this.load();}
  }
  async run(fn){if(this.busy)return;this.busy=true;this.$('paper-fields').disabled=true;
    try{await fn();}catch(e){this.message(e.message,true);this.$('paper-status').textContent=e.message;}
    finally{this.busy=false;this.$('paper-fields').disabled=false;}}
  async load(poll=false){
    if(!this.doc||this.loading)return;
    const id=this.doc.id;this.loading=true;
    try{const model=await this.json(this.url()+(poll?'/refresh':''),poll?{method:'POST'}:undefined);
      if(this.doc?.id===id){this.model=model;this.draw();}
    }catch(e){if(this.doc?.id===id)this.$('paper-status').textContent=e.message;}
    finally{this.loading=false;}
  }
  selection(){
    const reason=this.$('paper-reason').value;
    return reason.startsWith('EAS_TRADE_')?this.model?.export_previews?.[reason]:this.model;
  }
  draw(){
    const m=this.model;if(!m)return;
    const selected=this.selection(),job=m.job,p=selected?.preview,isExport=this.$('paper-reason').value.startsWith('EAS_TRADE_');
    const states={queued:'Ожидает подписи',leased:'Подписывается',sending:'Отправляется в ЧЗ',accepted:'Принят ЧЗ, ожидается обработка',done:'Вывод из оборота подтверждён ЧЗ',rejected:'ЧЗ отклонил отправку',failed:'Проверка не пройдена; не отправлен',unknown:'Результат отправки неизвестен — требуется проверка в ЛК ЧЗ',review:'ЧЗ обработал документ с ошибками — требуется разбор',cancelled:'Отменён до отправки'};
    const active=job&&['queued','leased','sending','accepted','unknown','review','done'].includes(job.state);
    this.$('paper-no-edo').checked=m.without_edo;this.$('paper-no-edo').disabled=!!active;
    this.$('paper-status').textContent=[job?states[job.state]||job.state:'',job?.remote_id?'Документ ЧЗ: '+job.remote_id:'',job?.error||'',selected?.message||'',!m.enabled?'Прямой вывод требует настроенного Windows-подписанта в live-режиме.':''].filter(Boolean).join('\n');
    this.$('paper-preview').textContent=p?`Продавец (FromINN): ${p.inn} → Покупатель: ${p.buyer_inn}\n${p.country?'Страна назначения: '+p.country:'Бумажный УПД № '+p.number+' от '+p.date}\nДата вывода: ${p.action_date}\nКМ: ${p.codes}`:'';
    const rows=this.$('paper-prices');rows.replaceChildren();
    for(const row of p?.rows||[]){const item=document.createElement('li');item.textContent=`${row.pn}: ${row.quantity} шт., ${row.codes} КМ${row.price==null?'':'; цена за единицу с НДС '+(row.price/100).toFixed(2)+' ₽'}`;rows.append(item);}
    const a=m.accounting;
    this.$('paper-accounting-editor').hidden=isExport||!a||!m.accounting_editable||!m.without_edo||!!active;
    this.$('paper-accounting-manual').hidden=!a?.verified;
    const key=JSON.stringify([this.doc?.id,a?.sha]);
    if(a&&key!==this.accountingKey){
      this.accountingKey=key;
      this.$('paper-accounting-number').value=a.number||'';
      this.$('paper-accounting-date').value=a.date||'';
      const fields=this.$('paper-accounting-rows');fields.replaceChildren();
      for(const row of a.rows){
        const label=document.createElement('label');
        label.textContent=row.pn+' · '+row.quantity+' шт. · Цена за шт. с НДС, ₽ ';
        const input=document.createElement('input');input.type='text';input.inputMode='decimal';input.dataset.good=row.good_id;input.value=row.price??'';
        label.append(input);fields.append(label);
      }
    }
    this.$('paper-submit').disabled=!p||!m.enabled||!!active;
    this.$('paper-reconcile').hidden=job?.state!=='unknown';
    this.$('paper-cancel').hidden=!job||!['queued','leased'].includes(job.state);
    this.$('paper-reason').disabled=!!active;
  }
}
