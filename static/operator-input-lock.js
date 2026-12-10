/* Native scanner is the sole code input; administrative settings are native. */
(() => {
  if(window.__scanInputLock)return;window.__scanInputLock=true;
  function lock() {
    document.querySelectorAll('input,textarea,[contenteditable]').forEach(el => {
      if(el.tagName==='INPUT' && ['checkbox','radio','button','submit','reset','hidden'].includes(el.type))return;
      if('readOnly' in el && !el.readOnly)el.readOnly=true;
      if(el.getAttribute('inputmode')!=='none')el.setAttribute('inputmode','none');
      if(el.hasAttribute('contenteditable') && el.getAttribute('contenteditable')!=='false')el.setAttribute('contenteditable','false');
    });
  }
  ['beforeinput','paste','drop'].forEach(name=>document.addEventListener(name,e=>e.preventDefault(),true));
  new MutationObserver(lock).observe(document,{subtree:true,childList:true,attributes:true,attributeFilter:['readonly','inputmode','contenteditable']});
  document.addEventListener('DOMContentLoaded',()=>{
    lock();
    const style=document.createElement('style');style.textContent='#wh-scan,.wh-filter-number,.wh-filter-query,#scan-input,#batch-input,#balance-input{display:none!important}';document.head.append(style);
  });
  lock();
})();
