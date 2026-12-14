(() => {
  'use strict';
  const form = document.getElementById('report-upload');
  const button = form.querySelector('button[type="submit"]');
  const error = document.getElementById('report-error');
  form.addEventListener('submit', async event => {
    event.preventDefault();
    if (button.disabled) return;
    button.disabled = true;
    error.hidden = true;
    try {
      const response = await fetch(form.action, {
        method: 'POST', headers: {'X-Admin-Request': '1'}, body: new FormData(form)
      });
      if (response.status === 403) throw new Error('Войдите в админку повторно и скачайте отчёт ещё раз.');
      if (!response.ok) {
        const data = await response.json().catch(() => ({}));
        throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось сформировать отчёт.');
      }
      const disposition = response.headers.get('Content-Disposition') || '';
      const filename = disposition.match(/filename\*=UTF-8''([^;]+)/i);
      if (!filename) throw new Error('Сервер не вернул файл отчёта.');
      const link = document.createElement('a');
      link.download = decodeURIComponent(filename[1]);
      link.href = URL.createObjectURL(await response.blob());
      link.click();
      setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    } catch (e) {
      error.textContent = e.message;
      error.hidden = false;
    } finally {
      button.disabled = false;
    }
  });
  button.disabled = false;
})();
