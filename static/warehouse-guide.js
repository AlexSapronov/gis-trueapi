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
  summary(doc) {
    const checked=new Map((doc.check_current ? doc.result?.codes || [] : []).map(code=>[code.scan_id,code]));
    let quantity=0,pending=0,errors=0;
    const details=doc.scans.map(scan=>{
      const detail=checked.get(scan.id) || scan.validation;
      if (!detail || detail.verification_pending) pending++;
      else if (detail.errors?.length) errors++;
      else if (Number.isInteger(detail.quantity) && detail.quantity>0) quantity+=detail.quantity;
      else pending++;
      return detail;
    });
    const last=doc.scans.at(-1),detail=details.at(-1);
    const line=last && doc.lines.find(line=>(line.pn_line_id || line.gtin)===(last.document_gtin || last.gtin));
    return {quantity,pending,errors,total:doc.lines.filter(line=>line.gtin || doc.receipt_mode==='pn').reduce((sum,line)=>sum+line.quantity,0),
      last:last ? {pn:last.confirmed_pn || line?.pn || 'PN не определён',quantity:detail?.quantity,
        verified:!!detail && !detail.verification_pending && !detail.errors?.length && Number.isInteger(detail.quantity),
        tail:last.cis.slice(-8)} : null};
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
