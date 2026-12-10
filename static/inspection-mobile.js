/* Scanner transport for the existing app.js verification module in the APK. */
(() => {
  if (!window.WarehouseHost || window.top !== window) return;
  const host = window.WarehouseHost, pending = new Map();
  let submit = null, sequence = 0;
  const post = (type, data = {}) => host.postMessage(JSON.stringify({v:1,type,data}));
  window.NativeInspection = {
    bind(handler) { submit=handler; post('inspection-ready'); },
    request(raw) {
      const id=String(++sequence);
      return new Promise(resolve => {
        pending.set(id,resolve);post('inspection-request',{id,raw});
      });
    }
  };
  host.onmessage = event => {
    let m;try {m=JSON.parse(event.data);}catch(_){return;}
    if(m.v!==1)return;
    if(m.type==='inspect' && typeof m.raw==='string') submit?.(m.raw);
    if(m.type==='inspection-result') {
      const resolve=pending.get(m.id);if(!resolve)return;
      pending.delete(m.id);resolve(m.response);
    }
  };
})();
