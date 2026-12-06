(() => {
  'use strict';
  window.GisTheme?.bind(document.getElementById('theme-btn'));
  const form = document.getElementById('invoice-excel-form');
  const button = document.getElementById('invoice-excel-submit');
  const status = document.getElementById('invoice-excel-status');
  const error = document.getElementById('invoice-excel-error');
  const download = document.getElementById('invoice-excel-download');
  let url;
  form.addEventListener('submit', async event => {
    event.preventDefault();
    const file = document.getElementById('invoice-excel-file').files[0];
    if (!file) return;
    error.hidden = true;
    if (file.size > 10 * 1024 * 1024) {
      error.textContent = 'Размер файла превышает 10 МБ'; error.hidden = false; return;
    }
    button.disabled = true;
    status.textContent = 'Проверяем накладные и заполняем КИ…';
    try {
      const response = await fetch('/api/admin/invoice-excel', {
        method: 'POST', headers: {'X-Admin-Request': '1'}, body: new FormData(form)
      });
      if (!response.ok) {
        if (response.status === 403) throw new Error('Сессия истекла. Войдите в админку повторно.');
        const data = await response.json();
        throw new Error(data.message || data.error?.message || data.detail || 'Не удалось обработать файл');
      }
      const blob = await response.blob();
      if (url) URL.revokeObjectURL(url);
      url = URL.createObjectURL(blob);
      download.href = url;
      download.download = file.name.replace(/(?:_КИ)?\.xlsx$/i, '') + '_КИ.xlsx';
      download.hidden = false;
      download.click();
      status.textContent = 'Файл готов. Проверьте второй лист «Проблемы» перед дальнейшей загрузкой накладных.';
    } catch (e) {
      status.textContent = ''; error.textContent = e.message; error.hidden = false;
    } finally { button.disabled = false; }
  });
  window.addEventListener('beforeunload', () => { if (url) URL.revokeObjectURL(url); });
})();
