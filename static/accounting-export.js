(() => {
  'use strict';
  window.GisTheme?.bind(document.getElementById('theme-btn'));
  const button = document.getElementById('accounting-generate');
  const error = document.getElementById('accounting-error');
  const table = document.getElementById('accounting-runs');
  let busy = false;
  const date = value => new Date(value).toLocaleString('ru-RU');
  function showError(message) { error.textContent = message || ''; error.hidden = !message; }
  function cell(row, value) { const td = row.insertCell(); td.textContent = value; return td; }
  async function refresh() {
    try {
      const response = await fetch('/api/admin/accounting-export', {cache: 'no-store'});
      if (!response.ok) throw new Error(response.status === 403 ? 'Сессия истекла. Откройте админку и войдите повторно.' : 'Не удалось получить состояние выгрузки');
      const data = await response.json();
      button.disabled = data.running || busy;
      document.getElementById('accounting-schedule').textContent = data.running ? 'Формируется XML. Ожидайте завершения.' :
        !data.enabled ? 'Автоматическое формирование отключено. Доступен запуск вручную.' :
        data.next_run_at ? 'Следующий запуск: ' + date(data.next_run_at) : 'Первый автоматический запуск ожидается в ближайшее время.';
      document.getElementById('accounting-folder').textContent = 'Папка на сервере: ' + data.folder;
      showError(data.error);
      const body = table.tBodies[0];
      body.replaceChildren();
      data.runs.forEach(run => {
        const row = body.insertRow();
        cell(row, date(run.created_at));
        [['inventory.xml', (run.full ? 'Полный реестр' : 'Изменения') + ' · ' + run.inventory_count + ' КМ'],
          ['scans.xml', 'Сканы · ' + run.scan_count + ' КМ']].forEach(([name, text]) => {
          const link = document.createElement('a'); link.textContent = text;
          link.href = '/api/admin/accounting-export/' + encodeURIComponent(run.id) + '/' + name;
          cell(row, '').append(link);
        });
        cell(row, run.warnings.length ? run.warnings.join('\n') : '—');
      });
      table.hidden = !data.runs.length;
      document.getElementById('accounting-table-wrap').hidden = !data.runs.length;
      document.getElementById('accounting-empty').hidden = !!data.runs.length;
      document.getElementById('accounting-empty').textContent = 'Готовых выгрузок пока нет.';
    } catch (e) { showError(e.message); button.disabled = busy; }
  }
  button.addEventListener('click', async () => {
    busy = true; button.disabled = true; showError('');
    try {
      const response = await fetch('/api/admin/accounting-export', {method: 'POST', headers: {'X-Admin-Request': '1'}});
      if (!response.ok) { const data = await response.json(); throw new Error(data.detail || 'Не удалось запустить выгрузку'); }
    } catch (e) { showError(e.message); }
    finally { busy = false; }
    await refresh();
  });
  refresh();
  setInterval(refresh, 5000);
})();
