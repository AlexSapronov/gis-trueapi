/* Shared by the embedded code reader and the worker page. No scan transport here. */
(() => {
  if (!window.WarehouseHost || window.top !== window) return;
  const root = document.documentElement;
  let panel, dialog, timer, last, busyId;
  const icons = {
    good:'M5 12l5 5L20 7', error:'M6 6l12 12M18 6L6 18',
    repeat:'M4 11a8 8 0 1 1 2 7M4 5v6h6',
    wait:'M12 6v6l4 2', saved:'M12 6v6l4 2', warning:'M12 5v8M12 18v.3'
  };
  function sync() {
    const data = {dark:root.dataset.theme==='dark', full:!!(panel && !panel.hidden || dialog?.open ||
      document.getElementById('isolation-dialog')?.open)};
    const value=JSON.stringify(data);
    if(last===value)return;
    last=value;
    window.WarehouseHost.postMessage(JSON.stringify({v:1,type:'presentation',data}));
  }
  function create(tag) {
    const el=document.createElement(tag);
    el.className='scan-screen';
    el.innerHTML='<div class="scan-content"><svg aria-hidden="true" viewBox="0 0 24 24"><path/></svg>'+
      '<h2></h2><strong></strong><p></p><button type="button"></button></div>';
    el.querySelector('button').onclick=()=>{ if(el===dialog)dialog.close(); else hide(); };
    document.body.append(el);
    return el;
  }
  function hide() {
    clearTimeout(timer);
    busyId=null;
    if(panel)panel.hidden=true;
    sync();
  }
  function show(kind,title,detail,hint,options={}) {
    clearTimeout(timer);
    busyId=options.id;
    if(options.block) {
      if(panel)panel.hidden=true;
      if(!dialog) {
        dialog=create('dialog');
        dialog.setAttribute('role','alertdialog');
        dialog.oncancel=e=>e.preventDefault();
        dialog.onclose=sync;
      }
    } else if(!panel) {
      panel=create('div');
      panel.setAttribute('role','status');
      panel.setAttribute('aria-live','polite');
    }
    const el=options.block ? dialog : panel;
    el.dataset.kind=kind;
    el.setAttribute('aria-label',title);
    el.querySelector('path').setAttribute('d',icons[kind]);
    el.querySelector('h2').textContent=title;
    el.querySelector('strong').textContent=detail || '';
    el.querySelector('p').textContent=hint || '';
    el.querySelector('button').textContent=options.button || 'Понятно';
    el.querySelector('button').hidden=!(options.block || options.button);
    el.hidden=false;
    if(options.block && !el.open)el.showModal();
    el.scrollTop=0;
    sync();
    if(options.ms)timer=setTimeout(hide,options.ms);
  }
  window.ScanScreen={
    show, hide, sync,
    reason(message) {
      const text=String(message || '');
      if(/структур|serial|крипто|DataMatrix|Data Matrix|контрольн.*цифр/i.test(text))return 'Не удалось распознать код маркировки.';
      if(/превышает|больше плана/i.test(text))return 'Количество больше остатка по заданию.';
      if(/владел|принадлежит/i.test(text))return 'Не совпадает владелец товара.';
      if(/GTIN.*отсутствует/i.test(text))return 'Такого товара нет в задании.';
      if(/https?:|Traceback|Failed to fetch|NetworkError|Exception|Internal Server Error/i.test(text))return 'Не удалось получить ответ.';
      return text.length>135 ? 'Проверьте товар и документ.' : text;
    },
    blocked:()=>!!dialog?.open,
    waiting(id,title='Проверяем…') {
      show('wait',title,'','Дождитесь результата',{id,ms:5000,button:'К заданию'});
    },
    clearWaiting(id) { if(busyId===id)hide(); },
    error(detail,hint='Проверьте задание и повторите действие.',title='Нужна проверка') {
      show('error',title,this.reason(detail),hint,{block:true});
    }
  };
  new MutationObserver(sync).observe(root,{attributes:true,attributeFilter:['data-theme']});
  document.addEventListener('DOMContentLoaded',sync);
})();
