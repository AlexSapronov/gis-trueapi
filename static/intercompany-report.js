(() => {
  'use strict';
  function bind(form, error, status) {
    const inputs = form.querySelectorAll('input[type="file"]');
    if (status) form.addEventListener('change', () => {
      status.textContent = '';
      error.hidden = true;
    });
    const button = form.querySelector('button[type="submit"]');
    form.addEventListener('submit', async event => {
      event.preventDefault();
      if (button.disabled) return;
      button.disabled = true;
      error.hidden = true;
      try {
        const body = new FormData(form);
        if (status) {
          status.textContent = 'Обрабатываем XML…';
          inputs.forEach(input => { input.disabled = true; });
        }
        const response = await fetch(form.action, {
          method: 'POST', headers: {'X-Admin-Request': '1'}, body
        });
        if (response.status === 403) throw new Error('Войдите в админку повторно и повторите загрузку.');
        if (!response.ok) {
          const data = await response.json().catch(() => ({}));
          throw new Error(typeof data.detail === 'string' ? data.detail : 'Не удалось сформировать файл.');
        }
        const disposition = response.headers.get('Content-Disposition') || '';
        const filename = disposition.match(/filename\*=UTF-8''([^;]+)/i);
        if (!filename) throw new Error('Сервер не вернул файл.');
        const link = document.createElement('a');
        link.download = decodeURIComponent(filename[1]);
        link.href = URL.createObjectURL(await response.blob());
        link.click();
        setTimeout(() => URL.revokeObjectURL(link.href), 60000);
        if (status) {
          const added = response.headers.get('X-KM-Added');
          const expected = response.headers.get('X-KM-Expected');
          status.textContent = 'Обработка успешно завершена. ' +
            (added && expected ? `Добавлено КМ: ${added} из ${expected}. ` : '') +
            'Скачивание ZIP началось.';
        }
      } catch (e) {
        if (status) status.textContent = '';
        error.textContent = e.message;
        error.hidden = false;
      } finally {
        if (status) inputs.forEach(input => { input.disabled = false; });
        button.disabled = false;
      }
    });
    button.disabled = false;
  }
  bind(document.getElementById('report-upload'), document.getElementById('report-error'));
  bind(document.getElementById('intercompany-xml'), document.getElementById('xml-error'),
       document.getElementById('xml-status'));
})();
