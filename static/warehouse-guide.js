/* Warehouse quantities and optional application acknowledgement signals. */
window.WarehouseGuide = {
  identity() {
    if (this.device) return this.device;
    try {
      this.device=localStorage.getItem('warehouse-device') || WarehousePending.create('').id;
      localStorage.setItem('warehouse-device',this.device);
    } catch (_) { this.device=WarehousePending.create('').id; }
    return this.device;
  },
  scanRows(doc) {
    const checked=new Map((doc.result?.codes || []).map(code=>[code.scan_id,code]));
    return doc.scans.map(scan=>{
      const detail=doc.check_current ? checked.get(scan.id) : scan.validation;
      const line=doc.lines.find(line=>(line.pn_line_id || line.gtin)===(scan.document_gtin || scan.gtin));
      const mismatch=scan.confirmed_pn && line && scan.confirmed_pn!==line.pn;
      const state=detail?.errors?.length ? 'error' : !line || mismatch || !detail || detail.verification_pending
        || !Number.isInteger(detail.quantity) || detail.quantity<=0 ? 'pending' : 'verified';
      return {id:scan.id,key:scan.document_gtin || scan.gtin,pn:scan.confirmed_pn || line?.pn || 'PN не определён',
        quantity:detail?.quantity,state,verified:state==='verified',tail:scan.cis.slice(-8),
        detail:(detail?.errors || []).join('; '),serverAt:scan.scanned_at};
    });
  },
  summary(doc) {
    const rows=this.scanRows(doc),last=rows.at(-1);
    return {quantity:rows.filter(row=>row.verified).reduce((sum,row)=>sum+row.quantity,0),
      pending:rows.filter(row=>row.state==='pending').length,errors:rows.filter(row=>row.state==='error').length,
      total:doc.lines.filter(line=>line.gtin || doc.receipt_mode==='pn').reduce((sum,line)=>sum+line.quantity,0),last:last || null};
  },
  remaining(doc) {
    const rows=this.scanRows(doc);
    return doc.lines.filter(line=>line.gtin || doc.receipt_mode==='pn').map(line=>{
      const key=line.pn_line_id || line.gtin,scans=rows.filter(row=>row.key===key);
      const actual=scans.filter(row=>row.verified).reduce((sum,row)=>sum+row.quantity,0);
      return {key,pn:line.pn || 'PN не определён',gtin:line.gtin,required:line.quantity,actual,
        remaining:line.quantity-actual,pending:scans.filter(row=>row.state==='pending').length,
        errors:scans.filter(row=>row.state==='error').length};
    });
  },
  scanIdentity(doc,code) {
    const raw=String(code || '').replace(/^\]d2/,'');
    const gtin=/^01([0-9]{14})21/.exec(raw)?.[1];
    const line=doc.lines.find(line=>line.gtin===gtin);
    const binding=(doc.approved_pn_bindings || []).find(item=>item.gtin===gtin);
    const serial=raw.slice(18).split('\x1d')[0].slice(0,20);
    return {pn:line?.pn || binding?.pn || 'PN уточняется',tail:gtin ? serial.slice(-8) : 'не распознан'};
  },
  recent(doc,activity,queue) {
    const rows=this.scanRows(doc),byId=new Map(rows.map(row=>[row.id,row]));
    const local=[...activity,...queue.map(item=>({...this.scanIdentity(doc,item.code),id:item.id,state:'pending',createdAt:item.createdAt}))];
    const unique=new Map(local.map(item=>[item.id,item]));
    const events=[...unique.values()].sort((a,b)=>b.createdAt-a.createdAt).map(item=>{
      const saved=byId.get(item.scanId);
      if(item.state==='saved' && saved)return {...item,...saved,id:item.id};
      if(item.state==='duplicate' && saved)return {...item,pn:saved.pn,tail:saved.tail,quantity:saved.verified ? saved.quantity : undefined};
      if(item.state==='saved' && item.serverAt && doc.updated_at>=item.serverAt && !saved)return {...item,state:'removed'};
      return item;
    });
    const covered=new Set(events.map(item=>item.scanId).filter(Boolean));
    const other=rows.filter(row=>!covered.has(row.id)).map(row=>({...row,createdAt:Date.parse(row.serverAt) || 0}));
    return [...events,...other].sort((a,b)=>(b.createdAt || 0)-(a.createdAt || 0)).slice(0,5);
  },
  explain(message,code='') {
    const text=String(message || 'Не удалось выполнить действие');
    if(code==='scan_verification_unavailable' || /API.*временно недоступ|ЧЗ.*недоступ/i.test(text))
      return {title:'Проверка или связь временно недоступна.',action:'Код остался на ТСД. Повторите отправку после восстановления связи.',detail:text};
    if(code==='network' || /Failed to fetch|NetworkError/i.test(text))
      return {title:'Нет связи с сервером.',action:'Восстановите связь и повторите действие. Несохранённые сканы остаются на ТСД.',detail:text};
    if(code==='scan_reserved')return {title:text,action:'Не добавляйте эту упаковку в другую сборку. Проверьте номер накладной.',detail:''};
    if(/превышает|превышено.*колич|больше плана/i.test(text))return {title:text,action:'Проверьте последнюю упаковку: количество больше остатка по заданию. Лишнюю упаковку отложите.',detail:''};
    if(/крипто|структур|DataMatrix|Data Matrix/i.test(text))return {title:text,action:'Считайте DataMatrix на этикетке целиком. Если код снова не принимается, отложите упаковку и обратитесь к администратору.',detail:''};
    if(/владель|принадлежит|Недопустимый статус/i.test(text))return {title:text,action:'Эту упаковку пока не добавляйте в сборку. Отложите её и уточните у администратора.',detail:''};
    return {title:text,action:'',detail:''};
  },
  nextTask(documents,done) {
    if(!done)return null;
    return documents.find(doc=>doc.id!==done.id && doc.kind===done.kind && doc.status==='active'
      && !doc.deleted_at && !doc.archived_at && !doc.shipped_at && !doc.worker_hidden_at
      && (!doc.warehouse_state || ['collecting','rescan_codes','split_required'].includes(doc.warehouse_state))) || null;
  },
  signal(kind) {
    const patterns={accepted:[45],duplicate:[35,70,35],error:[160,80,160]};
    try { navigator.vibrate?.(patterns[kind] || []); } catch (_) { /* Unsupported TSD. */ }
    if (!this.sound || !this.audio) return;
    try {
      const oscillator=this.audio.createOscillator(),gain=this.audio.createGain();
      oscillator.type='sine';oscillator.frequency.value={accepted:1000,duplicate:600,error:250}[kind];
      gain.gain.value=.08;oscillator.connect(gain);gain.connect(this.audio.destination);
      oscillator.start();oscillator.stop(this.audio.currentTime+.12);
    } catch (_) { /* Visual acknowledgement remains available. */ }
  },
  enableSound(enabled) {
    this.sound=enabled;
    try {
      if (enabled) {
        const Audio=window.AudioContext || window.webkitAudioContext;
        if (Audio) {this.audio ||= new Audio();this.audio.resume().catch(()=>{});}
      }
      localStorage.setItem('warehouse-sound',String(enabled));
    } catch (_) { /* Device preferences are optional. */ }
  }
};
