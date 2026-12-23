/* Contract v1. Presence is explicit origin-scoped injection, never a User-Agent guess. */
(() => {
  'use strict';
  if (!window.WarehouseHost || window.top !== window) return;
  const host = window.WarehouseHost;
  document.body?.classList.add('wh-native');
  let listeners = {}, current = null, lastContext = null;
  // One bounded recovery per local record and page lifetime. A pending retry
  // keeps the original request UUID/body in the installed APK.
  const recoveredPending = new Set();
  // Only the operator-approved IDs already in this document may be rebased.
  // The native retry command assigns a new request UUID after a known 409.
  let recovery = null;
  const unresolved = r=>['pending','sending','action'].includes(r.state);
  const contextConflict = r=>r?.state==='action' && r.result?.code==='mobile_context_changed';
  const taskComposition = d=>JSON.stringify([d.id,d.kind,d.org_inn,d.counterparty_inn,d.receipt_mode,d.check_on_scan,d.marking_policy,
    (d.lines || []).map(l=>[l.gtin,l.pn,l.pn_line_id,l.quantity])]);
  const approvedConflict = r=>contextConflict(r) && recovery?.document===current?.id &&
    recovery.ids.has(r.id) && !recovery.attempted.has(r.id);
  const screen = window.ScanScreen;
  let supportsLive=false, modeKey='', selected=true, lastFailure='';
  function liveMode(doc) {
    const option=document.getElementById('live-option'), box=document.getElementById('check-on-scan');
    const required=doc.check_on_scan || doc.receipt_mode==='pn';
    const key='warehouse-live-v1-'+doc.id;
    if(modeKey!==key) {
      modeKey=key;
      selected=true;
      try { selected=localStorage.getItem(key)!=='off'; } catch (_) { /* session only */ }
    }
    if(option.hidden!==!supportsLive)option.hidden=!supportsLive;
    const disabled=!supportsLive || required || doc.status!=='active' || !!doc.split_locked || !!doc.checking;
    if(box.disabled!==disabled)box.disabled=disabled;
    box.checked=required || (supportsLive && selected);
    box.onchange=()=>{
      selected=box.checked;
      try { localStorage.setItem(key,selected ? 'on' : 'off'); } catch (_) { /* session only */ }
      listeners.sync?.();
    };
    document.getElementById('scan-mode').textContent=required ? 'Обязательная проверка для этого задания.'
      : box.checked ? 'Для этого задания на этом ТСД.' : 'После сканирования нажмите «Проверить».';
    if(supportsLive)doc.mobile_live_check=box.checked;
  }
  function itemLabel(receipt) {
    const scan=receipt.scan || {};
    const prior=current?.scans?.find(item=>item.id===scan.id);
    const key=scan.document_gtin || prior?.document_gtin || scan.gtin;
    const line=current?.lines?.find(item=>key && (item.pn_line_id || item.gtin)===key);
    const pn=scan.confirmed_pn || prior?.confirmed_pn || line?.pn || receipt.mobile?.pn;
    const qty=receipt.mobile?.quantity ?? prior?.validation?.quantity;
    return [pn ? 'PN · '+pn : 'PN не указан',Number.isInteger(qty) ? qty+' шт.' : 'Количество уточняется'].join('\n');
  }
  function failure(row) {
    if(!row || lastFailure===row.id || screen?.blocked())return;
    lastFailure=row.id;
    if(row.state==='pending') {
      screen?.error('Скан остался в очереди. Не сканируйте эту упаковку повторно.',
        row.attempts>=5 ? 'Сверьте задание и повторите отправку.' : 'Дождитесь отправки после восстановления связи.', 'Нет подтверждения');
    } else {
      const msg=row.result?.message || row.error;
      if(row.result?.code?.startsWith('kitu_')) {
        screen?.error(msg,'Сверьте состав в ЧЗ. До повторной отправки новые сканы не нужны.','КИТУ не принят');
        return;
      }
      const help=window.WarehouseGuide?.explain(screen?.reason(msg),row.result?.code);
      screen?.error(help?.title || 'Сверьте задание.',help?.action || 'Отложите упаковку. Проверьте очередь.', 'КМ не добавлен');
    }
  }
  const mobile = window.WarehouseMobile = {
    available: true, device: '', rows: [],
    post(type, data = {}) { host.postMessage(JSON.stringify({v:1,type,data})); },
    bind(handlers) { listeners = handlers; this.post('lookup-ready'); },
    capture(raw) { this.post('enqueue', {raw}); },
    captureSelected(raw, document) { this.post('enqueue', {raw,document}); },
    context(document, allowed, fresh = false) {
      if(document?.lines) liveMode(document);
      if(current?.id!==document?.id) { this.rows=[];recovery=null;lastFailure='';screen?.hide(); }
      current = document;
      if(recovery && (!document || recovery.composition!==taskComposition(document)))recovery=null;
      const serialized=JSON.stringify({document,allowed});
      // A native final reply (or lifecycle transition) may have reset allowed
      // without changing the last JS snapshot. Re-arm on successful server polls,
      // not on queue/DOM callbacks, to avoid a bridge feedback loop.
      if(serialized!==lastContext || (fresh && allowed)) {
        lastContext=serialized;
        this.post('context', {document,allowed});
      }
      if(!fresh || !allowed || !document || document.split_selection)return;
      const head=this.rows.find(unresolved);
      if(approvedConflict(head) && document.status==='active' && !document.split_locked && !document.scan_rejection && !document.checking) {
        recovery.attempted.add(head.id);
        this.post('retry',{id:head.id});
        return;
      }
      if(head?.state==='pending' && head.attempts>=5 && !recoveredPending.has(head.id)) {
        recoveredPending.add(head.id);
        this.post('retry',{id:head.id});
      }
    },
    pending() { return this.rows.filter(unresolved).length; },
    approveContextRecovery() {
      if(!current || current.status!=='active' || current.split_selection || current.split_locked ||
          current.scan_rejection || current.checking || !contextConflict(this.rows.find(unresolved)))return false;
      recovery={document:current.id,composition:taskComposition(current),ids:new Set(this.rows.filter(unresolved).map(r=>r.id)),attempted:new Set()};
      return true;
    },
    render() {
      const target = document.getElementById('pending');
      if (!target) return;
      target.replaceChildren();
      const states = {pending:'Ожидает подтверждения сервера',sending:'Отправляется',action:'Требуется действие'};
      for (const [state,label] of Object.entries(states)) {
        const count = this.rows.filter(r=>r.state===state).length;
        if (count) { const p=document.createElement('p'); p.textContent=label+': '+count; target.append(p); }
      }
      const first=this.rows.find(unresolved);
      if(recovery && this.rows.some(r=>unresolved(r) && recovery.ids.has(r.id))) {
        const p=document.createElement('p');p.textContent='Восстанавливаем сканы задания. Не сканируйте товар повторно.';target.append(p);
      }
      if (first) {
        if(first.state==='pending' && first.attempts>0) {
          const p=document.createElement('p');p.textContent='Не сканируйте эту упаковку повторно.';target.append(p);
        }
        if(contextConflict(first) && !current?.split_selection && !current?.split_locked && !approvedConflict(first)) {
          const recover=document.createElement('button');recover.className='btn primary';recover.textContent='Восстановить все сканы задания';
          recover.onclick=async()=>{
            const documentId=current?.id;
            if(!confirm('Сверьте актуальный состав задания с отсканированным товаром. Повторить '+mobile.pending()+' неподтверждённых сканов этого задания? Другие ошибки потребуют отдельной проверки.'))return;
            if(current?.id!==documentId || !mobile.approveContextRecovery())return;
            await listeners.refresh?.();
          };target.append(recover);
        }
        if ((first.state==='action' || first.state==='pending' && first.attempts>=5) && !approvedConflict(first) && !contextConflict(first)) {
          const button=document.createElement('button');button.className='btn';button.textContent='Сверить и повторить первый скан';
          button.onclick=async()=>{
            await listeners.refresh?.();
            if (confirm('Сверьте задание и его состав. Повторить скан в этом же задании?')) this.post('retry',{id:first.id});
          };target.append(button);
          const discard=document.createElement('button');discard.className='btn';discard.textContent='Снять запись с отправки после сверки';
          discard.onclick=()=>{if(confirm('Убедитесь на сервере, сохранён ли скан. Снять эту локальную запись с отправки? История сохранится.')) mobile.post('discard',{id:first.id});};target.append(discard);
        }
      }
    }
  };
  host.onmessage=async event=>{
    let m;try {m=JSON.parse(event.data);}catch(_){return;}
    if(m.v!==1)return;
    if(m.type==='hello') {
      mobile.device=m.device; supportsLive=m.liveCheck===true;
      if(window.WarehouseGuide) window.WarehouseGuide.device=m.device;
      if(current)listeners.sync?.();
    }
    if(m.type==='queue' && (!m.document || m.document===current?.id)) {
      mobile.rows=m.rows || [];
      const first=mobile.rows.find(unresolved);
      if(recovery && (!first || !recovery.ids.has(first.id) || (first.state==='action' && !contextConflict(first))))recovery=null;
      listeners.queueUpdated?.();
      if(first?.state==='pending' && first.attempts && first.error) failure(first);
      if(first?.state==='action' && !first.result?.code && !first.result?.message && first.error) failure(first);
      if(!first)lastFailure='';
    }
    if(m.type==='lookup' && !screen?.blocked())listeners.lookup?.(m.raw);
    if(m.type==='refresh') { lastContext=null;await listeners.refresh?.(); }
    if(!current || m.document!==current.id)return;
    if(m.type==='reading' || m.type==='local') {
      screen?.waiting(m.id,current.mobile_live_check || current.check_on_scan ? 'Проверяем…' : 'Сохраняем…');
      return;
    }
    if(m.type==='write-error') {
      screen?.error('Не удалось сохранить скан. Проверьте очередь.', 'Обратитесь к ответственному за «Честный знак».');
      return;
    }
    if(m.type!=='result')return;
    const b=m.body || {};
    // Android pauses delivery after each final reply. Even a duplicate or
    // reopening the queue needs a new context when the snapshot is identical.
    if(m.status===422 && ['gtin_not_in_document','pn_selection_required'].includes(b.code)) {
      recovery=null;
      screen?.hide();
      const mapping=await listeners.selectPn?.(b.message);
      if(mapping)mobile.post('retry',{id:m.id,mapping});
      else failure({id:m.id,state:'action',result:b});
    } else if(m.state==='pending' || m.state==='action') {
      const row={...m,result:b};
      if(approvedConflict(row))screen?.hide();
      else { if(m.state==='action')recovery=null; failure(row); }
    } else if(b.kitu && ['saved','verified'].includes(m.state)) {
      window.WarehouseGuide?.signal('accepted');
      screen?.show('good','КИТУ принят',`Добавлено КМ: ${b.added} из ${b.total}`,itemLabel(b),{ms:3000});
    } else if(m.state==='duplicate') {
      window.WarehouseGuide?.signal('duplicate');
      screen?.show('repeat','Повтор',itemLabel(b),
        'Второй раз не учтён. Если упаковка другая, отложите её и позовите ответственного.',{block:true,button:'ОК, продолжить'});
    } else if(m.state==='rejected') {
      recovery=null;
      window.WarehouseGuide?.signal('error');
      screen?.show('error','КМ не добавлен',screen.reason(b.rejection?.message),'Отложите упаковку',{ms:5000});
    } else if(m.state==='saved') {
      if(b.scan)screen?.show('saved','Сохранено',itemLabel(b),'КМ ждёт проверки. В конце нажмите «Проверить».',{ms:2400});
      else screen?.show('saved','Код получен','','Проверьте задание',{ms:1700});
    } else if(m.state==='verified') {
      window.WarehouseGuide?.signal('accepted');
      screen?.show('good','Проверено',itemLabel(b),'КМ добавлен',{ms:2000});
    }
    await listeners.refresh?.();
    lastContext=null;
    listeners.sync?.();
    if(m.document!==current?.id)return;
    if(m.state==='rejected')screen?.hide();
    if(m.state==='rejected' && !current.scan_rejection)
      screen?.error('Отложите упаковку. Обновите задание.', 'Подтвердите изъятие после восстановления связи.', 'КМ не добавлен');
  };
  document.addEventListener('click', e=>{
    const link=e.target.closest('a[href]');
    if(link && new URL(link.href,location.href).pathname.endsWith('.pdf')) {
      e.preventDefault();mobile.post('download',{url:link.href});
    }
  },true);
  new MutationObserver(()=>{
    screen?.sync();
    if(current) listeners.sync?.();
  }).observe(document.documentElement,{attributes:true,subtree:true,attributeFilter:['open','disabled','hidden']});
  mobile.post('hello');
})();
