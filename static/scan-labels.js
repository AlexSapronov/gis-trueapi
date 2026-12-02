/* Admin-only history browsing and reprinting; never changes warehouse scans. */
class ScanLabels {
  constructor({json, download, action, message, getDocument}) {
    Object.assign(this, {json, download, action, message, getDocument});
    this.$ = id => document.getElementById(id);
    this.esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    this.serial = 0;
    this.$('scans').addEventListener('click', e => {
      const button = e.target.closest('[data-label-scan]');
      if (button) this.action(() => this.open(button.dataset.labelScan));
    });
    this.$('scan-history-more').onclick = () => this.action(() => this.load(this.nextOffset));
    this.$('scan-label-cancel').onclick = () => this.$('scan-label-dialog').close();
    this.$('scan-label-dialog').addEventListener('cancel', e => {if (this.restoring) e.preventDefault();});
    this.$('scan-label-dialog').addEventListener('close', () => {this.target = null;});
    this.$('scan-label-form').onsubmit = e => { e.preventDefault(); this.restore(); };
  }
  hasDraft() { return !!this.target; }
  reset() {
    ++this.serial; clearTimeout(this.timer); this.nextOffset = null;
    this.$('scan-history-mode').checked = false;
    this.$('scan-history-more').hidden = true;
    this.$('scan-label-dialog').close();
  }
  renderHistory() {
    if (!this.$('scan-history-mode').checked) {this.$('scan-history-more').hidden = true; return false;}
    clearTimeout(this.timer);
    ++this.serial; // Discard replies for the previous query immediately.
    this.$('scan-history-more').hidden = true;
    this.timer = setTimeout(() => this.action(() => this.load(0)), 200);
    return true;
  }
  async load(offset = 0) {
    const doc = this.getDocument(), serial = ++this.serial;
    if (!doc || offset == null) return;
    this.$('scan-history-more').disabled = true;
    const query = new URLSearchParams({query:this.$('scan-query').value,
      errors_only:this.$('scan-errors-only').checked, offset, limit:100});
    try {
      const data = await this.json(`/api/admin/warehouse/documents/${doc.id}/scan-history?${query}`);
      if (serial !== this.serial || this.getDocument()?.id !== doc.id || !this.$('scan-history-mode').checked) return;
      const html = data.scans.map(s => `<div class="wh-code"><b>${this.esc(s.pn || s.gtin)}</b> · ${this.esc(s.scanned_at ? new Date(s.scanned_at).toLocaleString('ru-RU') : 'Дата не сохранена')}<br><code>${this.esc(s.cis)}</code>
        <p class="${s.removed ? 'wh-stale' : 'wh-muted'}">${s.removed ? this.esc(s.removal_reason) : 'В документе'}${s.quantity ? ' · '+s.quantity+' шт.' : ' · Количество не сохранено'}</p>
        ${s.errors.length ? `<p class="wh-bad">${this.esc(s.errors.join('; '))}</p>` : ''}
        ${s.available ? `<button type="button" class="btn wh-small" data-label-scan="${this.esc(s.id)}">Восстановить PDF</button>` : `<p class="wh-muted">PDF недоступен: ${this.esc(s.reason)}</p>`}</div>`).join('');
      if (offset) this.$('scans').insertAdjacentHTML('beforeend', html);
      else this.$('scans').innerHTML = html || '<p>Подходящих сканов в истории нет</p>';
      this.nextOffset = data.next_offset;
      this.$('scan-found').textContent = `История: показано ${offset + data.scans.length} из ${data.total}`;
      this.$('scan-history-more').hidden = data.next_offset == null;
    } finally {
      if (serial === this.serial) this.$('scan-history-more').disabled = false;
    }
  }
  async open(scanId) {
    const doc = this.getDocument();
    const entry = await this.json(`/api/admin/warehouse/documents/${doc.id}/scan-labels/${encodeURIComponent(scanId)}`);
    if (this.getDocument()?.id !== doc.id) return;
    if (!entry.available) throw new Error(entry.reason);
    this.target = {docId:doc.id, entry};
    this.$('scan-label-code').textContent = entry.cis;
    this.$('scan-label-note').textContent = entry.removed
      ? `${entry.removal_reason}. Будет восстановлена этикетка именно этого скана; учитывайте последующие операции с КМ.`
      : 'Этикетка 58 × 40 мм из сохранённого КМ. Новые коды не заказываются.';
    this.$('scan-label-pn').value = entry.pn;
    this.$('scan-label-quantity').value = entry.quantity ?? '';
    this.$('scan-label-quantity').readOnly = entry.quantity != null;
    this.$('scan-label-missing').hidden = !!entry.pn && entry.quantity != null;
    this.$('scan-label-error').textContent = '';
    this.$('scan-label-dialog').showModal();
  }
  async restore() {
    const target = this.target;
    if (!target || this.restoring) return;
    this.restoring = true; this.$('scan-label-fields').disabled = true;
    this.$('scan-label-error').textContent = '';
    try {
      await this.download(`/api/admin/warehouse/documents/${target.docId}/scan-labels/${encodeURIComponent(target.entry.id)}/pdf`, 'Этикетка.pdf',
        {method:'POST', body:{pn:this.$('scan-label-pn').value, quantity:Number(this.$('scan-label-quantity').value)}});
      this.$('scan-label-dialog').close();
      this.message('PDF этикетки восстановлен');
    } catch (e) {this.$('scan-label-error').textContent = e.message;}
    finally {this.restoring = false; this.$('scan-label-fields').disabled = false;}
  }
}
