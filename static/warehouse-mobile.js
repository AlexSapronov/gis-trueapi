/* Contract v1. Presence is explicit origin-scoped injection, never a User-Agent guess. */
(() => {
  'use strict';
  if (!window.WarehouseHost || window.top !== window) return;
  const host = window.WarehouseHost;
  document.body?.classList.add('wh-native');
  let listeners = {}, current = null, lastContext = null;
  const mobile = window.WarehouseMobile = {
    available: true, device: '', rows: [],
    post(type, data = {}) { host.postMessage(JSON.stringify({v:1,type,data})); },
    bind(handlers) { listeners = handlers; this.post('lookup-ready'); },
    capture(raw) { this.post('enqueue', {raw}); },
    captureSelected(raw, document) { this.post('enqueue', {raw,document}); },
    context(document, allowed) {
      current = document;
      const serialized=JSON.stringify({document,allowed});
      if(serialized===lastContext)return;
      lastContext=serialized;
      // Send the existing server snapshot; native never makes business decisions.
      this.post('context', {document,allowed});
    },
    pending() { return this.rows.filter(r => ['pending','sending','action'].includes(r.state)).length; },
    render() {
      const target = document.getElementById('pending');
      if (!target) return;
      target.replaceChildren();
      const states = {pending:'Ожидает отправки',sending:'Отправляется',saved:'Сохранено сервером; ожидает проверки',verified:'Проверено',duplicate:'Повтор',rejected:'Отклонено',action:'Требуется действие',discarded:'Снято с отправки'};
      for (const [state,label] of Object.entries(states)) {
        const count = this.rows.filter(r=>r.state===state).length;
        if (count) { const p=document.createElement('p'); p.textContent=label+': '+count; target.append(p); }
      }
      const first=this.rows.find(r=>['pending','action'].includes(r.state));
      if (first) {
        const p=document.createElement('p');p.textContent=first.error || 'Очередь надёжно хранится на устройстве';target.append(p);
        if (first.state==='action' || first.attempts>=5) {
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
    if(m.type==='hello') {mobile.device=m.device; if(window.WarehouseGuide) WarehouseGuide.device=m.device;}
    if(m.type==='queue') {mobile.rows=m.rows || [];mobile.render();listeners.queueUpdated?.();}
    if(m.type==='lookup') listeners.lookup?.(m.raw);
    if(m.type==='local') listeners.notice?.('Считано устройством. Сохранено локально; подтверждение сервера ещё не получено.');
    if(m.type==='refresh') await listeners.refresh?.();
    if(m.type==='result' && m.document===current?.id) {
      const b=m.body || {};
      if(m.status===422 && ['gtin_not_in_document','pn_selection_required'].includes(b.code)) {
        const mapping=await listeners.selectPn?.(b.message);
        if(mapping) mobile.post('retry',{id:m.id,mapping});
      } else {
        listeners.notice?.(b.message || ({verified:'КМ проверен и сохранён',saved:'Сохранено сервером. Проверка ещё требуется.',duplicate:'Повтор. Второй раз не учтён.',rejected:'КМ отклонён. Изымите позицию и подтвердите на экране.',action:'Требуется действие. Сверьте задание и очередь.'}[m.state] || 'Ожидает подтверждения сервера'), ['action','rejected'].includes(m.state));
        if(m.state==='verified') window.WarehouseGuide?.signal('accepted');
        else if(['rejected','action'].includes(m.state)) window.WarehouseGuide?.signal('error');
        else if(m.state==='duplicate') window.WarehouseGuide?.signal('duplicate');
      }
      await listeners.refresh?.();
    }
  };
  document.addEventListener('click', e=>{
    const link=e.target.closest('a[href]');
    if(link && new URL(link.href,location.href).pathname.endsWith('.pdf')) {
      e.preventDefault();mobile.post('download',{url:link.href});
    }
  },true);
  new MutationObserver(()=>{
    if(current) listeners.sync?.();
  }).observe(document.documentElement,{attributes:true,subtree:true,attributeFilter:['open','disabled','hidden']});
  mobile.post('hello');
})();
