(() => {
  'use strict';
  window.GisTheme?.bind(document.getElementById('theme-btn'));
  const table = document.getElementById('accounting-runs');
  const busy = new Set();
  const buttons = {
    inventory: [document.getElementById('accounting-generate-inventory'), document.getElementById('accounting-generate-inventory-full')],
    scans: [document.getElementById('accounting-generate-scans')]
  };
  function disable(kind, disabled) { buttons[kind].forEach(button => { button.disabled = disabled; }); }
  const date = value => new Date(value).toLocaleString('ru-RU', {timeZone: 'Europe/Moscow'}) + ' МСК';
  function error(kind, message) {
    const el = document.getElementById('accounting-' + kind + '-error');
    el.textContent = message || ''; el.hidden = !message;
  }
  function cell(row, value) { const td = row.insertCell(); td.textContent = value; return td; }
  async function refresh() {
    try {
      const response = await fetch('/api/admin/accounting-export', {cache: 'no-store'});
      if (!response.ok) throw new Error(response.status === 403 ? 'Сессия истекла. Откройте админку и войдите повторно.' : 'Не удалось получить состояние выгрузки');
      const data = await response.json();
      for (const [kind, stream] of Object.entries(data.streams)) {
        disable(kind, stream.running || busy.has(kind));
        document.getElementById('accounting-' + kind + '-schedule').textContent = stream.running ? 'Формируется XML. Ожидайте завершения.' :
          !stream.enabled ? 'Автоматическое формирование отключено. Доступен запуск вручную.' :
          stream.next_run_at ? 'Следующий запуск: ' + date(stream.next_run_at) : 'Ожидается первый автоматический запуск.';
        if (kind === 'inventory' && stream.enabled && stream.next_full_run_at) {
          document.getElementById('accounting-' + kind + '-schedule').textContent += ' Полный аудит: ' + date(stream.next_full_run_at) + '.';
        }
        document.getElementById('accounting-' + kind + '-folder').textContent = 'Папка на сервере: ' + stream.folder;
        error(kind, stream.error);
      }
      const body = table.tBodies[0]; body.replaceChildren();
      data.runs.forEach(run => {
        const row = body.insertRow(); cell(row, date(run.created_at));
        [['inventory.xml', (run.full ? 'Полный реестр' : 'Изменения') + ' · ' + run.inventory_count + ' КМ'],
          ['scans.xml', 'Сканы · ' + run.scan_count + ' КМ']].forEach(([name, text]) => {
          const td = cell(row, '—');
          if (!run.files.includes(name)) return;
          const link = document.createElement('a'); link.textContent = text;
          link.title = run.filenames[name];
          link.download = run.filenames[name];
          link.href = '/api/admin/accounting-export/' + encodeURIComponent(run.id) + '/' + name;
          td.replaceChildren(link);
        });
        cell(row, run.warnings.length ? run.warnings.join('\n') : '—');
      });
      table.hidden = !data.runs.length;
      document.getElementById('accounting-table-wrap').hidden = !data.runs.length;
      document.getElementById('accounting-empty').hidden = !!data.runs.length;
      document.getElementById('accounting-empty').textContent = 'Готовых выгрузок пока нет.';
    } catch (e) { ['inventory', 'scans'].forEach(kind => error(kind, e.message)); }
  }
  for (const kind of ['inventory', 'scans']) {
    for (const button of buttons[kind]) {
      button.addEventListener('click', async () => {
        if (busy.has(kind)) return;
        busy.add(kind); disable(kind, true); error(kind, '');
        const full = button.id === 'accounting-generate-inventory-full';
        try {
          const response = await fetch('/api/admin/accounting-export?kind=' + kind + (full ? '&full=true' : ''), {method: 'POST', headers: {'X-Admin-Request': '1'}});
          if (!response.ok) { const data = await response.json(); throw new Error(data.detail || 'Не удалось запустить выгрузку'); }
          busy.delete(kind);
          await refresh();
        } catch (e) {
          busy.delete(kind);
          await refresh();
          error(kind, e.message);
        }
      });
    }
  }
  refresh(); setInterval(refresh, 5000);
})();
