/* One durable record per scan: independent tabs cannot overwrite another queue. */
window.WarehousePending = {
  prefix: 'warehouse-pending-v1-',
  create(code) {
    const id=Array.from(crypto.getRandomValues(new Uint8Array(16)),n=>n.toString(16).padStart(2,'0')).join('');
    return {id, code, createdAt:Date.now()};
  },
  save(documentId, item) {
    localStorage.setItem(this.prefix + item.id, JSON.stringify({...item,documentId}));
  },
  remove(item) { localStorage.removeItem(this.prefix + item.id); },
  read(documentId) {
    const records = [];
    for (let i=0; i<localStorage.length; i++) {
      const key=localStorage.key(i);
      if (!key?.startsWith(this.prefix)) continue;
      const record=JSON.parse(localStorage.getItem(key));
      if (record.documentId===documentId) {
        if (!record.id || typeof record.code!=='string') throw new Error('Повреждена очередь сканов');
        records.push(record);
      }
    }
    return records.sort((a,b)=>a.createdAt-b.createdAt || a.id.localeCompare(b.id));
  }
};
