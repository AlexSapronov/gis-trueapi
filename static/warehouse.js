(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const admin = document.body.dataset.admin === 'true';
  const mobile = !admin && window.WarehouseMobile?.available ? window.WarehouseMobile : null;
  GisTheme.bind($('theme-btn'));
  let authenticated = false;
  let flow = null;
  let listedDocuments = [];
  let listPage = 1, listPages = 0, lastListFilters = null;
  const flarpSelected = new Set();
  const viewKey = 'warehouse-document-view-' + (admin ? 'admin' : 'worker');
  const sortKey = 'warehouse-document-sort-' + (admin ? 'admin' : 'worker');
  let documentView = 'list';
  try {
    if (localStorage.getItem(viewKey) === 'cards') documentView = 'cards';
    const savedSort = localStorage.getItem(sortKey);
    if ([...$('document-sort').options].some(o => o.value === savedSort)) $('document-sort').value = savedSort;
  } catch (_) { /* Preferences are optional on restricted TSD browsers. */ }
  const requestedSection = new URLSearchParams(location.search).get('section');
  let section = admin && ['token','settings','gtd','gtd-excel','import','policies','upd-batch','samples'].includes(requestedSection) ? requestedSection : 'documents';
  let returnRequestId = null;
  let listSerial = 0, loadingFilters = false, filterTimer, reportSnapshot = null, selectedIssue = null, eventsBefore = null;
  let tokenOrganizations = [], defaultReceiptOrg = '', deletion = null, archiveTarget = null;
  let signerConfigured = false;
  let gtdBusy = false, receiptScanningBusy = false;
  let kind = new URLSearchParams(location.search).get('kind') === 'receipt' ? 'receipt' : 'shipment';
  let current = null, busy = 0, flushing = false, queue = [], dirty = false, refreshPromise = null, queueError = false;
  let duplicateTarget = null, duplicateDeleting = false;
  let completionTarget = null, completionBusy = false;
  let workerResultSeen = null, selectingSplit = false, scanSettingsSaving = false, isolationTarget = null;
  let editVersion = null, editRevision = null, editLines = [];
  let pendingReload = false, buildId = document.body.dataset.build, noticeTimer;
  const input = $('wh-scan');
  const apiBase = admin ? '/api/admin/warehouse' : '/api/warehouse';
  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const stamp = s => s ? new Date(s).toLocaleString('ru-RU') : '—';
  const stageLabel = d => needsClarification(d)
    ? 'Уточните действие с КМ' : d.warehouse_status;
  const needsClarification = d => d.warehouse_state === 'packing_ready' && d.marking_policy?.warning;
  const badgeState = d => d.receipt_state || (needsClarification(d) && !d.shipped_at && !d.archived_at && !d.awaiting_invoice_inn && !d.receipt_status ? 'clarify' : d.warehouse_state);
  const status = d => d.shipped_at ? 'Отгружено' : d.archived_at ? 'В архиве' : d.awaiting_invoice_inn ? 'Ожидает повторной загрузки' : d.receipt_status || stageLabel(d) || ({draft:d.kind === 'shipment' ? 'Ожидает сборки' : 'Ожидает приёмки',active:d.kind === 'shipment' ? 'В сборке' : 'В приёмке',completed:d.kind === 'shipment' ? 'Собран' : 'Принят'}[d.status]);
  function message(s, error = false, code = '') {
    clearTimeout(noticeTimer);
    const target = !admin && current ? $('scan-feedback') : $('notice');
    $('notice').textContent = '';
    const help=!admin && current && error ? WarehouseGuide.explain(s,code) : null;
    target.textContent=help ? [help.title,help.action].filter(Boolean).join('\n') : s;
    if(mobile && error && s && !window.ScanScreen?.blocked()) {
      window.ScanScreen?.error(help?.title || s,help?.action || 'Проверьте задание.');
    }
    if(!admin) {$('scan-diagnostics').hidden=!help?.detail;$('scan-diagnostics-text').textContent=help?.detail || '';}
    flow?.render();
    target.className = error ? 'wh-bad' : 'wh-good';
  }
  function navigationDraft() {
    return dirty || caseDraft() || tokenDraft() || settingsEditor?.isDirty()
      || (admin && $('division-organizations').value !== $('division-organizations').defaultValue)
      || batchUpd?.hasDraft() || scanLabels?.hasDraft() || gtdBusy || kmReport?.uploading || gtdExcel?.uploading || gtdExcel?.catalogBusy || updEditor?.hasDraft()
      || (admin && $('approval-gtin')?.value)
      || (admin && ['import-file','import-number','import-date','bulk-shipment-file','bulk-gtd-file','marking-policy-file','append-codes-file','gtd-code','km-report-file','gtd-excel-file','gtd-catalog-file']
        .some(id => !!$(id)?.value));
  }
  function requireSavedNavigation() {
    if (queue.length || flushing || input?.value || navigationDraft() || busy > 1)
      throw new Error('Сохраните или очистите текущий ввод перед переходом.');
  }
  function updateAdvancedFilters(reveal = false) {
    if (!admin) {
      const ids=['filter-org','filter-scans','filter-from','filter-to',kind==='receipt' ? 'filter-receipt-state' : 'filter-warehouse-state'];
      const count=ids.filter(id=>!['','all'].includes($(id).value)).length;
      $('worker-filter-count').textContent=count ? `(${count})` : '';
      if(reveal && count)$('worker-extra-filters').open=true;
      return;
    }
    const count = ['filter-scans','filter-from','filter-to','filter-status','filter-issues']
      .filter(id => !['','all'].includes($(id).value)).length;
    $('advanced-filter-count').textContent = count ? `(${count})` : '';
    if (reveal && count) $('advanced-filters').open = true;
  }
  function maybeReload() {
    if (pendingReload && !flow?.busy() && !busy && !flushing && !queue.length && !input?.value && !navigationDraft() && !kmReport?.busy && !gtdExcel?.busy && !document.querySelector('dialog[open]')) location.reload();
  }
  async function request(path, options = {}) {
    const headers = {...options.headers};
    if (admin) headers['X-Admin-Request'] = '1';
    else {
      headers['X-Warehouse-Device']=mobile?.device || WarehouseGuide.identity();
    }
    if (options.body && !(options.body instanceof FormData)) {
      headers['Content-Type'] = 'application/json'; options.body = JSON.stringify(options.body);
    }
    let response;
    try {response=await fetch(path, {...options, headers, cache:'no-store'});}
    catch(error) {error.code='network';throw error;}
    if (!response.ok) {
      let d; try { d = await response.json(); } catch (_) { d = {}; }
      if (admin && response.status === 403 && path !== '/api/admin/session') requireLogin();
      const missingGtdRoute = admin && path === '/api/admin/warehouse/gtd'
        && response.status === 404 && d.detail === 'Not Found';
      const validationDetail = Array.isArray(d.detail) ? d.detail.map(item=>[item.loc?.join('.'),item.msg].filter(Boolean).join(': ')).join('; ') : d.detail;
      const error = new Error(missingGtdRoute
        ? 'На сервере отсутствует маршрут проверки ГТД. Обновите Python-код приложения и перезапустите службу gis-trueapi.service.'
        : (d.message || (typeof validationDetail === 'string' ? validationDetail : `Ошибка ${response.status}`)));
      error.status = response.status; error.code = d.code; throw error;
    }
    return response;
  }
  async function json(path, options) { return (await request(path, options)).json(); }
  async function action(fn) {
    const button=document.activeElement?.closest('button');
    if(button?.dataset.busy==='true')return;
    if(button){button.dataset.busy='true';button.setAttribute('aria-busy','true');}
    busy++; $('busy-state').hidden=false;
    try { return await fn(); } catch (e) { message(e.message || 'Ошибка соединения', true,e.code); }
    finally {
      if(button){delete button.dataset.busy;button.removeAttribute('aria-busy');}
      busy--; $('busy-state').hidden=!busy; if (mobile) syncMobileContext(); maybeReload();
    }
  }
  async function download(path, fallback, options) {
    if (mobile && fallback.endsWith('.pdf') && !options) {
      mobile.post('download',{url:new URL(path,location.origin).href}); return;
    }
    const r = await request(path, options), blob = await r.blob();
    let filename = fallback;
    const m = /filename\*=UTF-8''(.+)/.exec(r.headers.get('Content-Disposition') || '');
    if (m) filename = decodeURIComponent(m[1]);
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob); a.download = filename; a.click();
    setTimeout(() => URL.revokeObjectURL(a.href), 1000);
    return {downloadId:r.headers.get('X-Upd-Download-Id')};
  }
  const samples = admin ? new SampleShipments({json,message,openDocument:async id=>{requireSavedNavigation();kind='shipment';await loadFilters();await open(id);}}) : null;
  const paperWithdrawal = admin ? new PaperWithdrawal({json,refresh,message}) : null;
  const updEditor = admin ? new UpdEditor({request, json, download}) : null;
  const kmReport = admin ? new KmReport({json, download}) : null;
  const gtdExcel = admin ? new GtdExcel({json, download}) : null;
  const batchUpd = admin ? new BatchUpd({json,download}) : null;
  const scanLabels = admin ? new ScanLabels({json, download, action, message, getDocument:() => current}) : null;
  function pendingKey() { return current ? 'warehouse-unsent-' + current.id : ''; }
  function savePending() {
    if (mobile) return;
    if (!current || admin) return;
    // Only unacknowledged input is cached. The server is authoritative for saved scans.
    try { sessionStorage.setItem(pendingKey(), JSON.stringify({queue, partial:input.value})); }
    catch (_) { message('Не удалось сохранить неподтверждённый ввод в браузере. Не закрывайте страницу до отправки.', true); }
  }
  function acknowledgePending() {
    WarehousePending.remove(queue[0]);
    queue.shift(); savePending(); pendingState();
  }
  function pendingState() {
    if (admin) return;
    const pending=mobile ? mobile.pending() : queue.length;
    if (mobile) mobile.render();
    else if (queue.length && queueError && !flushing) {
      $('pending').innerHTML = `Ожидают сохранения: ${queue.length} <button class="btn" id="retry-pending">Повторить отправку</button> <button class="btn" id="discard-pending">Удалить первый неподтверждённый код</button>`;
      $('retry-pending').onclick = () => { queueError=false; flush(); };
      $('discard-pending').onclick = () => { if (confirm('Удалить первый код из очереди? На сервер он не подтверждён.')) { const item=queue[0];acknowledgePending();flow?.record(item,{discarded:true}); queueError = false; pendingState(); flush(); } };
    } else $('pending').textContent = queue.length ? `Ожидают сохранения на сервере: ${queue.length}` : '';
    $('check').disabled = !current || current.status !== 'active' || current.split_locked || current.scan_rejection || current.checking || pending > 0 || flushing;
    $('complete').disabled = !current?.can_complete || pending > 0 || flushing || !!input.value;
    if(mobile)$('hide-packed-document').disabled=!current?.packing_allowed || pending > 0;
    flow?.render();
  }
  const settingsEditor = admin ? AdminSettings.create({json, action, message, onSaved:config=>{defaultReceiptOrg=config.runtime.values.receipt_default_org;}}) : null;
  const focus = input ? ScannerFocus.create({input, active:() => !!current && current.status === 'active' && (!current.split_locked || current.split_rescan_allowed) && current.warehouse_state !== 'packing_ready' && !current.scan_rejection && !selectingSplit && !scanSettingsSaving && !$('duplicate').open,
    submit:code => enqueue(code), resume:() => refresh()}) : null;

  if (!admin) flow=WarehouseFlow.create({
    getState:()=>({current,queue,flushing,queueError,kind,listedDocuments}),json,refresh,
    openDocument:async (doc,code)=>{
      requireSavedNavigation();if(kind!==doc.kind){kind=doc.kind;loadFilters();}
      await open(doc.id);
      if(code && current?.id===doc.id) {
        if(current.status!=='active') {message('Задание уже завершено. КМ не добавлен. Выберите другое активное задание.',true);return;}
        syncMobileContext();
        if(mobile)mobile.captureSelected(code,doc.id);else enqueue(code);
      }
    },
    retryQueue:()=>{queueError=false;flush();},focusScan:()=>{input.focus({preventScroll:true});focus?.focus();}
  });

  function caseDraft() { return admin && !!$('issue-resolution').value; }
  function filterValues() {
    const values = {kind, scan_state:$('filter-scans').value};
    if ($('filter-org').value) values.org_inn = $('filter-org').value;
    if (kind==='shipment' && $('filter-warehouse-state').value) values.warehouse_state=$('filter-warehouse-state').value;
    if (kind==='receipt' && $('filter-receipt-state').value) values.receipt_state=$('filter-receipt-state').value;
    [['query','filter-query'],['date_from','filter-from'],['date_to','filter-to']].forEach(([field,id]) => { if ($(id).value) values[field] = $(id).value; });
    if (admin) {
      if ($('filter-status').value) values.status = $('filter-status').value;
      values.issue_state = $('filter-issues').value; values.trash = $('filter-trash').value === 'true'; values.archived = $('filter-trash').value === 'archive'; values.shipped = $('filter-trash').value === 'shipped';
    }
    return values;
  }
  function filterKey() { return 'warehouse-filters-' + (admin ? 'admin-' : 'worker-') + kind; }
  function saveFilters() { try { sessionStorage.setItem(filterKey(), JSON.stringify(filterValues())); } catch (_) { /* optional preferences */ } }
  function loadFilters() {
    loadingFilters=true; $('document-filters').reset();
    let saved; try { saved = JSON.parse(sessionStorage.getItem(filterKey()) || '{}'); } catch (_) { saved = {}; }
    const ids = {org_inn:'filter-org',scan_state:'filter-scans',query:'filter-query',status:'filter-status',warehouse_state:'filter-warehouse-state',receipt_state:'filter-receipt-state',date_from:'filter-from',date_to:'filter-to',issue_state:'filter-issues',trash:'filter-trash'};
    Object.entries(ids).forEach(([field,id]) => { if ($(id) && saved[field] != null) $(id).value = saved[field]; });
    if (admin) $('filter-trash').value = saved.shipped === true || saved.shipped === 'true' ? 'shipped' : saved.archived === true || saved.archived === 'true' ? 'archive' : saved.trash === true || saved.trash === 'true' ? 'true' : 'false';
    if (!$('filter-scans').value) $('filter-scans').value = 'all';
    loadingFilters=false; updateAdvancedFilters(true);
  }
  function setupFilterOrgs(orgs) {
    $('filter-org').innerHTML = '<option value="">Все организации</option>' + orgs.map(o => `<option value="${esc(o.inn)}">${esc(o.name)} · ${esc(o.inn)}</option>`).join('');
  }
  function renderMissingCodes(missing = []) {
    if (!missing.length) return '';
    const threshold = current?.runtime_settings?.values.receipt_missing_codes_threshold ?? 20;
    return `<h3 class="wh-stale">Ещё не отсканированы КМ: ${missing.length}</h3>` + (missing.length < threshold
      ? missing.map(m => `<p class="wh-code wh-stale"><code>${esc(m.cis)}</code></p>`).join('')
      : '<p class="wh-muted">Список скрыт: количество отсутствующих КМ достигло порога показа, заданного в настройках.</p>');
  }
  function renderScans() {
    if (!current) return;
    if (admin) $('delete-all-scans').disabled = !current.scans.length || current.status!=='active' || !!(current.split_locked || current.checking || current.deleted_at || current.archived_at || current.shipped_at);
    if (scanLabels?.renderHistory()) return;
    const details = new Map((current.result?.codes || []).map(c => [c.scan_id,c]));
    const query = $('scan-query').value.trim().toLowerCase(), errorsOnly = $('scan-errors-only').checked;
    const scans = current.scans.filter(s => (!query || (s.cis + ' ' + s.raw_code + ' ' + s.gtin).toLowerCase().includes(query)) && (!errorsOnly || details.get(s.id)?.errors.length));
    $('scan-total').textContent = '(' + current.scans.length + ')';
    $('scan-found').textContent = `Показано ${scans.length} из ${current.scans.length}`;
    $('scans').innerHTML = scans.map(s => { const r = details.get(s.id) || s.validation; return `<div class="wh-code"><b>${esc(s.gtin)}</b> · ${esc(stamp(s.scanned_at))}<br><code>${esc(s.cis)}</code>${s.validation?.kitu ? '<br>КИТУ ' + esc(s.validation.kitu) : ''}${s.confirmed_pn ? `<p class="wh-stale">Соответствие PN подтверждено складом: ${esc(s.confirmed_pn)}${current.receipt_mode==='pn' ? '' : ' · GTIN документа '+esc(s.document_gtin)}</p>` : ''}${r ? `<p>${esc(r.status || '')} ${esc(r.owner_name || r.owner_inn || '')} ${r.quantity == null ? '' : ' · ' + r.quantity + ' шт.'}</p><p class="wh-bad">${esc(r.errors.join('; '))}</p>${(r.owner_warning || r.legacy_owner_warning) ? `<p class="wh-stale">${esc(r.owner_warning || r.legacy_owner_warning)}</p>` : ''}` : '<p>КМ не проверен</p>'}${admin ? `<button class="btn wh-small" type="button" data-label-scan="${esc(s.id)}">Восстановить PDF</button>` : ''}${!admin && !current.split_locked && current.status === 'active' && current.runtime_settings?.values.worker_delete_scans !== false ? `<button class="btn" data-delete="${esc(s.id)}">Удалить КМ из документа</button>` : ''}</div>`; }).join('') || '<p>Подходящих КМ нет</p>';
  }
  async function loadIssues() {
    if (!current) return;
    const id = current.id, data = await json(apiBase + '/documents/' + id + '/issues');
    if (current?.id !== id) return;
    $('issues-panel').hidden = false;
    $('issues-list').innerHTML = data.issues.map(i => `<button class="btn wh-issue-choice" data-issue="${esc(i.id)}">${i.resolved_at ? 'Разобрано' : 'Проблема'} · ${esc(stamp(i.reported_at))} · ${esc(i.message || 'Без комментария')}</button>`).join('') || '<p>Обращений нет</p>';
  }
  async function loadIssueEvents(append=false) {
    if (!current || !selectedIssue) return;
    const id=current.id, issue=selectedIssue.id;
    const data=await json(apiBase + '/documents/' + id + '/issues/' + issue + '/events' + (append && eventsBefore ? '?before=' + eventsBefore : ''));
    if (current?.id !== id || selectedIssue?.id !== issue) return;
    const labels={help_requested:'Склад запросил помощь',hidden_from_warehouse:'Склад передал груз в упаковку',shipped:'Отмечена отгруженной',shipment_cancelled:'Признак отгрузки снят',policy_changed:'Правила отгрузки изменены',created:'Документ создан',started:'Операция запущена',reopened:'Возобновлена',codes_appended:'КМ дозагружены',scan_added:'КМ добавлен',scan_removed:'КМ удалён',edited:'Реквизиты изменены',check_started:'Проверка запущена',checked:'Проверка завершена',completed:'Документ завершён',deleted:'Документ удалён',restored:'Документ восстановлен',archived:'Документ отправлен в архив',unarchived:'Документ возвращён из архива',issue_reported:'Обращение отправлено',issue_resolved:'Обращение разобрано',invoice_synced:'Накладная обновлена из Excel',recipient_selected:'Выбран ИНН получателя',returned_to_warehouse:'Возвращён на склад',warehouse_return_acknowledged:'Склад прочитал ответ'};
    const html=data.events.map(e => `<details class="wh-code"><summary>${esc(stamp(e.created_at))} · ${e.actor === 'admin' ? 'Администратор' : e.actor === 'sales' ? 'Менеджер ОП' : e.actor === 'system' ? 'Система' : 'Склад'} · ${esc(labels[e.action] || e.action)}</summary><pre>${esc(JSON.stringify(e.details,null,2))}</pre></details>`).join('');
    if (append) $('issue-events').insertAdjacentHTML('beforeend',html); else $('issue-events').innerHTML=html;
    eventsBefore=data.next_before; $('events-more').hidden=!eventsBefore; $('events-title').hidden=false;
  }
  async function openIssue(issueId, passive=false) {
    if(caseDraft() && passive)return;
    if (caseDraft()) throw new Error('Сначала завершите разбор текущего обращения или очистите комментарий.');
    const id=current.id, issue=await json(apiBase + '/documents/' + id + '/issues/' + issueId);
    if (current?.id !== id || (passive && caseDraft())) return;
    selectedIssue=issue; returnRequestId=null; eventsBefore=null;
    const snap=issue.snapshot, result=snap.result || {rows:[],codes:[],missing:[]}, rawCodes=new Map(snap.scans.map(s=>[s.id,s.raw_code]));
    const rows=result.rows.filter(r => r.remaining !== 0).map(r => `<p>${esc(r.gtin)}: требуется ${r.required}, проверено ${r.actual}, осталось ${r.remaining}</p>`).join('');
    const codes=result.codes.map(c => `<details class="wh-code"><summary>${c.errors.length ? 'Ошибка · ' : ''}${esc(c.cis)}</summary><p>${esc(c.owner_name || c.owner_inn || '')} ${esc(c.status || '')} · ${c.quantity ?? 'Количество неизвестно'}</p><p class="wh-bad">${esc(c.errors.join('; '))}</p>${(c.owner_warning || c.legacy_owner_warning) ? `<p class="wh-stale">${esc(c.owner_warning || c.legacy_owner_warning)}</p>` : ''}<pre>${esc(rawCodes.get(c.scan_id) || '')}</pre></details>`).join('');
    const missing=renderMissingCodes(result.missing);
    $('issue-detail').innerHTML=`<h4>Проверка от ${esc(stamp(issue.result_at))} · версия ${issue.version}</h4><p>${esc(issue.message || 'Без комментария')}</p><p class="${issue.resolved_at ? 'wh-good' : 'wh-bad'}">${issue.resolved_at ? 'Разобрано: ' + esc(issue.resolution) : 'Требует внимания'}</p>${(issue.returns || []).map(r=>`<div class="wh-reply-history"><b>Передано на склад · ${esc(stamp(r.created_at))}</b><p>${esc(r.message)}</p><small>${r.acknowledged_at ? 'Склад ознакомился: '+esc(stamp(r.acknowledged_at)) : 'Ожидает ознакомления склада'}</small></div>`).join('')}${snap.help_context ? `<p>Неподтверждённых сканов на ТСД: ${snap.help_context.pending_count}</p><p class="wh-code">${esc(snap.help_context.pending_code)}</p>` : ''}${rows}${missing}<details open><summary>Коды в обращении: ${snap.scans.length}</summary>${codes}</details>`;
    $('resolve-form').hidden=false; $('resolve-issue').hidden=!!issue.resolved_at;
    $('return-warehouse').disabled=current.status!=='active'||!!current.deleted_at||current.runtime_settings?.values.return_to_warehouse===false;
    $('return-hint').textContent=$('return-warehouse').disabled ? 'Возврат недоступен. Проверьте, что документ в работе и функция включена в настройках.' : 'Комментарий будет виден складу. Сканирование доступно до и после возврата.';
    await loadIssueEvents();
  }
  function tokenDraft() { return admin && (!!$('token-uuid').value || !!$('token-signature').value); }
  function requireLogin() {
    authenticated = false;
    $('workspace').hidden = true; $('login').hidden = false;
    document.querySelectorAll('dialog[open]').forEach(d => d.close());
    $('connection').textContent = 'Войдите в админку'; $('connection').dataset.state='pending';
  }
  function listPrefix() {
    if (!admin) return '';
    return $('filter-trash').value === 'shipped' ? 'Отгруженные · ' : $('filter-trash').value === 'archive' ? 'Архив · ' : $('filter-trash').value === 'true' ? 'Корзина · ' : '';
  }
  function updateReceiptImport() {
    const pn = kind==='receipt' && $('receipt-mode').value==='pn';
    $('receipt-mode-label').hidden=kind!=='receipt';
    $('import-number').required=$('import-date').required=pn;
    if(pn) {
      $('import-format-hint').textContent='Приёмка от РФ-поставщика: один лист PN / Кол-во. Номер, дату и нашу организацию укажите в форме. КМ и GTIN заранее не нужны.';
      $('import-unmarked-hint').textContent='Каждый новый КМ проверяется по API. Для первого GTIN склад выбирает PN, следующие КМ этого GTIN привязываются автоматически в этом задании.';
    }
  }

  function showSection() {
    updEditor?.setDocument(current);
    document.body.classList.toggle('wh-worker-document', !admin && !!current);
    $('document-filters').hidden = !!current || (admin && section !== 'documents');
    $('list-heading').hidden=$('document-filters').hidden;
    $('list-tools').hidden=$('document-filters').hidden;
    $('list-pagination').hidden=$('document-filters').hidden || listPages<=1;
    $('list-title').textContent=listPrefix() + (kind==='shipment' ? 'Отгрузки' : 'Приёмки');
    document.querySelectorAll('[data-mode]').forEach(a=>{a.classList.toggle('current',a.dataset.mode===(admin?'admin':kind));if(a.classList.contains('current'))a.setAttribute('aria-current','page');else a.removeAttribute('aria-current');});
    if (!admin) return;
    $('import-format-hint').textContent = kind === 'receipt'
      ? 'Приёмка: лист «Товары» содержит КМ / PN / Количество. GTIN автоматически извлекается из КМ. КМ, PN и ИНН на листе «Документ» храните как текст.'
      : 'Отгрузка: лист «Товары» содержит PN / GTIN / Количество. GTIN можно указать текстом или числом Excel. Если в нём 12 или 13 цифр, слева добавятся нули до 14 цифр. ИНН храните как текст.';
    $('bulk-shipment-box').hidden = kind !== 'shipment';
    $('import-datamatrix-meta').hidden = kind !== 'receipt';
    $('import-unmarked-hint').textContent = kind === 'receipt'
      ? 'Для товара без маркировки оставьте КМ пустым и заполните PN и количество. Такие позиции показываются справочно и не проверяются по КМ.'
      : 'Для товара без маркировки оставьте GTIN пустым и заполните PN и количество. Такие позиции показываются справочно и не проверяются по КМ.';
    updateReceiptImport();
    const panels = {token:'token-panel',settings:'application-settings',gtd:'gtd-panel',
      'gtd-excel':'gtd-excel-panel',import:'import-box',policies:'policies-panel','upd-batch':'upd-batch-panel',samples:'samples-panel'};
    Object.entries(panels).forEach(([name,id]) => { $(id).hidden = section !== name; });
    const documents = section === 'documents';
    $('document-list').hidden = !documents || !!current;
    $('flarp-selection').hidden = !documents || !!current;
    $('document').hidden = !documents || !current;
    document.querySelectorAll('[data-section]').forEach(button => {
      const active = button.dataset.section === section;
      button.classList.toggle('primary', active);
      if (active) button.setAttribute('aria-current','page'); else button.removeAttribute('aria-current');
    });
    document.querySelectorAll('[data-kind]').forEach(button => {
      const active = documents && button.dataset.kind === kind;
      button.classList.toggle('primary', active);
      if (active) button.setAttribute('aria-current','page'); else button.removeAttribute('aria-current');
    });
    document.querySelectorAll('[data-import-kind]').forEach(button => {
      const active = button.dataset.importKind === kind;
      button.classList.toggle('primary', active); button.setAttribute('aria-pressed',String(active));
    });
    $('import-box').dataset.documentKind = kind;
    if (window.matchMedia('(max-width: 900px)').matches) {
      const toggle = $('admin-menu-toggle'), sidebar = toggle.closest('.admin-sidebar');
      const navigationFocused = sidebar.contains(document.activeElement);
      sidebar.classList.remove('nav-open'); toggle.setAttribute('aria-expanded','false');
      if (navigationFocused) document.querySelector('.admin-content').focus({preventScroll:true});
    }
  }
  async function policyStatus() {
    const summary = await json(apiBase + '/marking-policies');
    $('marking-policy-result').textContent = summary.last_import
      ? `${summary.count} ИНН · ${summary.last_import.filename} · ${stamp(summary.last_import.imported_at)}`
      : 'Справочник ещё не загружен';
  }
  async function navigateSection(next) {
    requireSavedNavigation();
    ++listSerial;
    section = next; current = null;
    history.replaceState(null, '', '/admin?section=' + next + '&kind=' + kind);
    showSection(); message('');
    if (next === 'token') await tokenStatus();
    if (next === 'settings') await settingsEditor.load();
    if (next === 'policies') await policyStatus();
    if (next === 'gtd') $('gtd-code').focus();
    if (next === 'samples') await samples.load();
    if (next === 'upd-batch') await batchUpd.resume(true);
  }

  async function loadDivisionReports() {
    const data=await json(apiBase+'/division/reports');
    const list=$('division-reports-list'); list.replaceChildren();
    for(const job of data.jobs) {
      const card=document.createElement('article'); card.className='wh-card';
      const label=document.createElement('strong');
      label.textContent=(job.kind==='report'?'Отчёт о разделении':'Заказ нового КМ')+' · '+job.inn;
      const info=document.createElement('p');
      const states={prepared:'Ожидает подписи',sending:'Отправляется',unknown:'Требуется разбор',accepted:'В обработке',rejected:'Отклонено',done:'Завершено',cancelled:'Отменено'};
      info.textContent=[states[job.state]||job.state,job.remote_id||job.id,
        job.remote_status?'СУЗ: '+job.remote_status:'',
        job.last_checked?'Последняя проверка: '+stamp(job.last_checked):'Ещё не проверялся',
        job.error||'',job.check_error?'Ошибка проверки: '+job.check_error:''].filter(Boolean).join(' · ');
      card.append(label,info);
      if(job.receipt_available) {
        const link=document.createElement('a'); link.className='btn'; link.textContent='Скачать квитанцию';
        link.href=apiBase+'/division/reports/'+job.id+'/receipt.json';card.append(link);
      }
      if(job.can_retry) {
        const button=document.createElement('button'); button.className='btn';button.type='button';button.textContent='Повторить с теми же КМ';
        button.onclick=()=>action(async()=>{
          if(!confirm('Подтверждаю нанесение этикеток. Подготовить отчёт с теми же КМ для Windows-подписанта?'))return;
          await json(apiBase+'/division/reports/'+job.id+'/retry',{method:'POST'});
          await loadDivisionReports();message('Отчёт подготовлен. Ожидается подпись; новая эмиссия не выполняется.');
        });card.append(button);
      }
      if(job.can_cancel) {
        const button=document.createElement('button');button.className='btn';button.type='button';button.textContent='Отменить заказ и освободить резерв';
        button.onclick=()=>action(async()=>{
          await json(apiBase+'/division/orders/'+job.id+'/cancel',{method:'POST'});
          await loadDivisionReports();message('Заказ отменён. Если отменены все заказы разделения, отсканируйте исходную упаковку заново.');
        });card.append(button);
      }
      list.append(card);
    }
    if(!data.jobs.length)list.textContent='Заказов и отчётов пока нет.';
  }

  async function tokenStatus() {
    const data = await json('/api/status');
    tokenOrganizations = data.organizations;
    const org = tokenOrganizations.find(o => o.inn === $('token-org').value);
    $('token-meta').textContent = org ? (org.token_configured ? 'Токен настроен · Обновлён: ' + stamp(org.token_updated_at) : 'Токен не настроен') : '';
    const division = await json(apiBase+'/division/settings');
    const configured=division.organizations.some(o=>o.inn===$('token-org').value);
    const access=division.access.find(o=>o.inn===$('token-org').value && o.kind==='oms');
    $('division-auth').disabled=!signerConfigured || !configured;
    $('division-access-state').textContent=!configured ? 'Организация СУЗ ещё не настроена. Перенесите настройки KM Split или заполните их ниже.'
      : access ? 'Доступ СУЗ обновлён: '+stamp(access.updated) : 'Доступ СУЗ ещё не получен.';
  }
  async function authenticatedWorkspace() {
    const config = await json(apiBase + '/settings');
    authenticated = true; $('admin-key').value = '';
    $('login').hidden = true; $('workspace').hidden = false;
    defaultReceiptOrg = config.receipt_default_org;
    signerConfigured = !!config.signer_configured;
    $('token-signer-start').disabled = !signerConfigured;
    $('token-signer-state').textContent = signerConfigured
      ? 'Подключение подписанта настроено. Запрос будет ждать подписи от запущенного Windows-агента.'
      : 'Общий подписант не настроен на сервере. Нужны GIS_SIGNER_TOKEN и GIS_SIGNER_THUMBPRINT.';
    const options = config.organizations.map(o => `<option value="${esc(o.inn)}">${esc(o.name)} · ${esc(o.inn)}</option>`).join('');
    setupFilterOrgs(config.organizations); loadFilters();
    $('import-org').innerHTML = '<option value="">Из файла</option>' + options;
    $('token-org').innerHTML = options;
    const divisionConfig=await json(apiBase+'/division/settings');
    $('division-organizations').value=$('division-organizations').defaultValue=JSON.stringify(divisionConfig.organizations,null,2);
    $('gtd-org').innerHTML = options;
    if (kind === 'receipt') $('import-org').value = defaultReceiptOrg;
    if (section === 'documents') {
      const id = new URLSearchParams(location.search).get('doc');
      if (id && !current) await open(id); else if (current) render(); else await list();
    } else if (section === 'settings') await settingsEditor.load();
    else if (section === 'token') await tokenStatus();
    else if (section === 'policies') await policyStatus();
    $('connection').textContent = 'Подключено'; $('connection').dataset.state='online';flow?.render();
    if (section === 'samples') await samples.load();
    if (section === 'upd-batch') await batchUpd.resume(true);
    gtdExcel.resume();
    kmReport.resume();
    showSection();
    if (section === 'gtd') $('gtd-code').focus();
  }
  async function list() {
    const serial=++listSerial, requestedKind=kind;
    $('warehouse-status-filter').hidden=kind!=='shipment';
    $('receipt-status-filter').hidden=kind!=='receipt';
    const filters = {...filterValues(), sort:$('document-sort').value};
    const signature = JSON.stringify(filters);
    if (signature !== lastListFilters) { listPage = 1; lastListFilters = signature; }
    const data = await json(apiBase + '/documents?' + new URLSearchParams({...filters, page:listPage, page_size:50, summary:true}));
    if (serial !== listSerial || requestedKind !== kind || current || (admin && section !== 'documents')) return;
    listPages = data.pages;
    if (listPage > Math.max(1, listPages)) { listPage = Math.max(1, listPages); return list(); }
    $('filter-count').textContent = 'Документов: ' + data.total;
    $('list-page').textContent = listPages ? 'Страница ' + listPage + ' из ' + listPages : '';
    $('list-prev').disabled = listPage <= 1;
    $('list-next').disabled = listPage >= listPages;
    $('list-pagination').hidden = listPages <= 1;
    $('list-title').textContent=listPrefix()+(kind==='shipment'?'Отгрузки':'Приёмки');
    document.querySelectorAll('[data-kind]').forEach(b => b.classList.toggle('primary', b.dataset.kind === kind));
    listedDocuments = data.documents;
    if (admin) for (const d of listedDocuments) if (d.deleted_at || (d.kind !== 'shipment' && !d.scan_count)) flarpSelected.delete(d.id);
    renderDocumentList();flow?.render();
  }
  function renderDocumentList() {
    const container = $('document-list');
    container.dataset.view = documentView;
    document.querySelectorAll('[data-document-view]').forEach(button => {
      const selected = button.dataset.documentView === documentView;
      button.setAttribute('aria-pressed', String(selected));
      button.classList.toggle('primary', selected);
    });
    const documents = listedDocuments;
    const header = '<div class="wh-list-columns" aria-hidden="true"><span>Накладная / дата</span><span>Организация / получатель</span><span>Статус</span><span>Считано</span><span></span></div>';
    if (admin) updateFlarpSelection();
    const html = documents.length ? header + documents.map(original => {
      const d=admin ? original : {...original,open_issues:original.workflow_features?.reports===false ? 0 : original.open_issues,pending_returns:original.workflow_features?.returns===false ? 0 : original.pending_returns};
      const badge = d.deleted_at ? 'В корзине' : status(d);
      const date = /^\d{4}-\d{2}-\d{2}$/.test(d.date) ? d.date.split('-').reverse().join('.') : d.date;
      const select = admin ? `<label class="wh-export-select"><input type="checkbox" data-export-select="${esc(d.id)}" aria-label="Выбрать накладную ${esc(d.number)}" ${flarpSelected.has(d.id) ? 'checked' : ''} ${d.deleted_at || (d.kind !== 'shipment' && !d.scan_count) ? 'disabled' : ''}></label>` : '';
      return `${admin ? '<div class="wh-doc-row">'+select : ''}<button type="button" class="wh-doc ${d.open_issues ? 'wh-problem' : ''} ${d.pending_returns ? 'wh-returned' : ''}" data-doc="${esc(d.id)}">
        <span class="wh-doc-identity"><b>№ ${esc(d.number)}</b><span class="wh-muted">${esc(date)}</span></span>
        <span class="wh-doc-parties"><span>${esc(d.org_name)}</span>${d.recipient_name || d.recipient_inn ? `<span class="wh-muted">→ ${esc(d.recipient_name || 'ИНН ' + d.recipient_inn)}</span>` : ''}</span>
        <span class="wh-doc-state"><span class="wh-badge" data-status="${d.deleted_at ? 'deleted' : d.archived_at ? 'completed' : esc(badgeState(d) || d.status)}">${esc(badge)}</span>${d.pending_returns ? `<span class="wh-good">${admin ? 'Ответ передан · ждёт ознакомления' : 'Ответственный ответил — можно продолжать'}</span>` : ''}${d.open_issues ? `<span class="wh-bad">Обращений: ${d.open_issues}</span>` : ''}${admin && d.worker_hidden_at ? '<span class="wh-handoff">Передано в упаковку</span>' : ''}</span>
        <span class="wh-doc-scans"><strong>${esc(d.scan_count)} КМ</strong><span class="wh-muted">${d.scan_count ? 'Есть сканы' : 'Ещё не начато'}</span></span>
        <span class="wh-doc-arrow" aria-hidden="true">→</span>
        <span class="wh-doc-extra wh-muted">${d.kind === 'shipment' ? (d.strict_owner ? 'Строгое соответствие организации · ' : 'КМ наших организаций · ') : ''}Изменён: ${esc(stamp(d.updated_at))}${d.marking_policy ? `<br><span class="${d.marking_policy.warning ? 'wh-stale' : ''}">${esc(d.marking_policy.warning || 'Действие по умолчанию: ' + d.marking_policy.label)}</span>` : ''}</span>
      </button>${admin ? '</div>' : ''}`;
    }).join('') : '<div class="wh-card wh-list-empty"><h3>Документы не найдены</h3><p class="wh-muted">Проверьте выбранный раздел и условия поиска.</p><button class="btn" type="button" data-reset-filters>Сбросить фильтры</button></div>';
    // Polling must not replace unchanged buttons and interrupt keyboard navigation.
    if (container._renderedHTML !== html) {
      const focusedSelect = document.activeElement?.dataset?.exportSelect;
      const focusedId = document.activeElement?.closest('[data-doc]')?.dataset.doc;
      container.innerHTML = html;
      container._renderedHTML = html;
      if (focusedSelect) [...container.querySelectorAll('[data-export-select]')].find(b => b.dataset.exportSelect === focusedSelect)?.focus({preventScroll:true});
      if (focusedId) [...container.querySelectorAll('[data-doc]')].find(b => b.dataset.doc === focusedId)?.focus({preventScroll:true});
    }
  }

  function updateFlarpSelection() {
    const eligible = listedDocuments.filter(d => !d.deleted_at && (d.kind === 'shipment' || d.scan_count));
    const selected = eligible.filter(d => flarpSelected.has(d.id)).length;
    $('flarp-select-all').checked = !!eligible.length && selected === eligible.length;
    $('flarp-select-all').indeterminate = selected > 0 && selected < eligible.length;
    $('flarp-select-all').disabled = !eligible.length;
    $('flarp-selected-count').textContent = 'Выбрано накладных: ' + flarpSelected.size;
    $('selection-actions').hidden = !flarpSelected.size;
    $('flarp-selection-scope').textContent = flarpSelected.size > selected ? 'Вне текущего списка: ' + (flarpSelected.size - selected) : '';
    $('flarp-export-selected').disabled = $('flarp-export-zip').disabled = !flarpSelected.size;
    $('mark-selected-shipped').hidden = kind !== 'shipment' || $('filter-trash').value === 'shipped';
    $('mark-selected-shipped').disabled = !flarpSelected.size;
  }

  async function returnToDocuments(text,done=null) {
    flow?.afterDone(queue.length || input?.value ? null : done);
    if (!admin && current && (queue.length || input.value)) {
      savePending(); queue = []; input.value = '';
      text += ' Неподтверждённые сканы сохранены в браузере для этого документа.';
    }
    current = null; mobile?.context(null,false); dirty = false; section = 'documents';
    document.querySelectorAll('dialog[open]').forEach(dialog => dialog.close());
    $('document').hidden = true; $('document-list').hidden = false;
    history.replaceState(null, '', location.pathname + '?kind=' + kind);
    showSection(); await list(); message(text);flow?.focusList();
  }
  async function open(id) {
    if (queue.length || flushing || input?.value) { message('Сначала сохраните ожидающие КМ и завершите ввод.', true); return; }
    const openingFrom=current?.id,openingKind=kind;
    const d = await json(apiBase + '/documents/' + id);
    // A late response cannot replace a task already opened or swallow new input.
    if(current?.id!==openingFrom || kind!==openingKind)return;
    if(queue.length || flushing || input?.value) {message('Сначала сохраните ожидающие КМ и завершите ввод.',true);return;}
    if (!admin && d.status === 'completed' && (d.kind==='receipt' || d.warehouse_visible===false)) { await returnToDocuments('Документ уже завершён. Выберите следующий документ.'); return; }
    current = d;flow?.opened(d); dirty = false; queue = []; queueError=false; section = 'documents'; selectedIssue=null; eventsBefore=null;
    if (!admin) { workerResultSeen = null; $('composition-details').open = false; $('document-meta').open = false; $('scan-details').open = false; }
    scanLabels?.reset();
    $('scan-query').value=''; $('scan-errors-only').checked=false;
    $('hide-completed').checked = false; $('show-unmarked').checked = false;
    if (admin) { $('doc-lifecycle').open=false; $('doc-downloads').open=true; $('issues-panel').hidden=true; $('events-title').hidden=true; $('events-more').hidden=true; $('issue-detail').innerHTML=''; $('issue-events').innerHTML=''; $('issue-resolution').value=''; $('resolve-form').hidden=true; }
    $('document').hidden = false; $('document-list').hidden = true;
    if ($('import-box')) $('import-box').hidden = true;
    history.replaceState(null, '', location.pathname + '?kind=' + kind + '&doc=' + encodeURIComponent(id));
    if (!admin && !mobile) {
      try {
        const cached = JSON.parse(sessionStorage.getItem(pendingKey()) || '{}');
        for (const value of cached.queue || []) {
          const item=typeof value==='string' ? WarehousePending.create(value) : value;
          WarehousePending.save(id,item);
        }
        queue=WarehousePending.read(id); input.value=cached.partial || ''; savePending();
      } catch (e) {
        queueError=true; input.disabled=true;
        throw new Error('Не удалось восстановить очередь сканов. Не очищайте данные браузера. '+e.message);
      }
    }
    if(mobile) {
      $('connection').textContent='Подключено'; $('connection').dataset.state='online';
      $('worker-device-settings').open=false;
      $('worker-remaining').querySelector('details').open=false;
      $('last-scan').querySelector('details').open=false;
    }
    render(); showSection(); window.scrollTo(0,0); focus?.focus();
    if (queue.length) flush();
  }
  function renderLines() {
    if (!current) return;
    const d = current, result = d.result;
    if(d.receipt_mode==='pn') {
      const checked=new Map((d.check_current ? result?.rows || [] : []).map(row=>[row.pn_line_id,row]));
      $('unmarked-filter').hidden=$('unmarked-hint').hidden=true;
      if ($('product-count')) $('product-count').textContent=' ('+d.lines.length+')';
      const errors = new Set((result?.codes || []).filter(code => code.errors.length).map(code => code.pn_line_id));
      const visible = d.lines.filter(line => !$('hide-completed').checked || !d.check_current || d.checking
        || checked.get(line.pn_line_id)?.remaining !== 0 || errors.has(line.pn_line_id));
      $('line-count').textContent = `Показано PN: ${visible.length} из ${d.lines.length}`;
      $('lines').innerHTML=visible.map(line=>{
        const actual=checked.get(line.pn_line_id)?.actual ?? d.scans.filter(scan=>scan.document_gtin===line.pn_line_id).reduce((sum,scan)=>sum+(scan.validation?.quantity || 0),0);
        return `<tr><td>${esc(line.pn)}</td><td>Определяется сканированием</td><td>${line.quantity}</td><td>${actual}</td><td>${line.quantity-actual}</td></tr>`;
      }).join('');
      return;
    }
    const actual = new Map((result?.rows || []).map(r => [r.gtin, r]));
    const errors = new Set((result?.codes || []).filter(c => c.errors.length).map(c => c.gtin));
    const missing = new Set((result?.missing || []).map(c => c.gtin));
    const unmarked = d.lines.filter(l => !l.gtin).length;
    $('unmarked-filter').hidden = !unmarked;
    $('unmarked-hint').hidden = !unmarked || !$('show-unmarked').checked;
    const visible = d.lines.filter(l => {
      if (!l.gtin) return $('show-unmarked').checked;
      const r = actual.get(l.gtin);
      const completed = d.check_current && !d.checking && r && r.remaining === 0 && !errors.has(l.gtin) && !missing.has(l.gtin);
      return !$('hide-completed').checked || !completed;
    });
    $('line-count').textContent = `Показано: ${visible.length} из ${d.lines.length}` + (unmarked ? ` · Без маркировки: ${unmarked}` : '');
    $('lines').innerHTML = visible.map(l => {
      const r = l.gtin ? actual.get(l.gtin) : null;
      const identity = l.gtin ? `<button class="wh-link" data-product="${esc(l.gtin)}">${esc(l.gtin)}</button>` : '<span class="wh-muted">Без маркировки</span>';
      return `<tr><td>${esc(l.pn || 'Не определён')}</td><td>${identity}</td><td>${l.quantity}</td><td>${!l.gtin ? '—' : r ? r.actual : 'Не проверено'}</td><td class="${r?.remaining ? (d.kind === 'receipt' && r.remaining > 0 ? 'wh-stale' : 'wh-bad') : ''}">${!l.gtin ? '—' : r ? r.remaining : 'Не проверено'}</td></tr>`;
    }).join('') || '<tr><td colspan="5">Нет строк по выбранным фильтрам. Измените отбор над таблицей.</td></tr>';
  }
  function render() {
    if (mobile) setTimeout(syncMobileContext, 0);
    paperWithdrawal?.update(current);
    if (!current) return;
    const d = current, result = d.result;
    const workflow=admin ? {reports:true,returns:true} : d.workflow_features || {reports:true,returns:true};
    const incompleteReceipt = d.kind === 'receipt' && (result?.missing.length > 0 || (d.receipt_mode==='pn' && result?.rows.some(row=>row.remaining>0))) && !result.codes.some(c => c.errors.length && !c.verification_pending);
    $('doc-badge').textContent=d.deleted_at?'В корзине':status(d); $('doc-badge').dataset.status=d.deleted_at?'deleted':(badgeState(d) || d.status);
    $('receipt-scanning-panel').hidden=d.kind!=='receipt'||d.status!=='active'||!!d.deleted_at||!!d.archived_at||!!d.shipped_at;
    $('receipt-requires-scanning').checked=!!d.receipt_requires_scanning;
    $('receipt-requires-scanning').disabled=receiptScanningBusy||!!d.checking||!!d.scan_rejection;
    const awaitingPolicy = !d.shipped_at && d.warehouse_state==='packing_ready' && !d.packing_allowed && d.marking_policy?.warning;
    if(!admin) $('hide-packed-document').hidden=d.warehouse_state!=='packing_ready' || !!d.worker_hidden_at || !!d.checking;
    if(!admin) {
      $('hide-packed-document').disabled=!d.packing_allowed;
      $('hide-packed-document').title=$('hide-packed-document').disabled ? (awaitingPolicy || 'Дождитесь успешной проверки КМ') : '';
    }
    if(!admin) { $('warehouse-stage').textContent=d.receipt_status || stageLabel(d) || ''; $('warehouse-stage').dataset.status=badgeState(d) || ''; $('warehouse-stage').hidden=!(d.receipt_status || d.warehouse_status); }
    if(!admin && d.status==='completed' && $('complete-dialog').open) $('complete-dialog').close();
    $('doc-title').textContent = (d.kind === 'shipment' ? 'Отгрузка' : 'Приёмка') + ' № ' + d.number + (admin ? ' от ' + d.date : '');
    $('doc-parties').textContent = `${d.org_name} · ИНН ${d.org_inn}` + (d.recipient_name || d.recipient_inn ? ` → ${d.recipient_name || 'Получатель'}` : '') + (d.recipient_inn ? ` · ИНН ${d.recipient_inn}` : '');
    const policy = d.marking_policy;
    $('doc-marking-policy').hidden = !policy;
    $('doc-marking-policy').textContent = policy ? (policy.warning || 'Действие по умолчанию: ' + policy.label) : '';
    $('doc-marking-policy').className = policy?.warning ? 'wh-stale' : 'wh-good';
    if(d.receipt_mode==='pn') $('doc-parties').textContent+=' · Приёмка от РФ-поставщика по PN';
    if (d.receipt_source) $('doc-parties').textContent += ` · Поставщик: ${d.receipt_source.supplier} · АТК: ${d.receipt_source.atks.join(', ')} · marking-bm, версия ${d.receipt_source.revision}`;
    $('doc-status').textContent = `${d.deleted_at ? 'В корзине · ' : ''}${status(d)}${d.archived_at ? ' · Архивирован ' + stamp(d.archived_at) : ''} · Изменён ${stamp(d.updated_at)}` + (d.kind === 'shipment' ? ` · ${d.strict_owner ? 'Строгое соответствие юридическому лицу' : 'Допустимы КМ наших организаций'}` : '');
    if (d.sales_username) $('doc-status').textContent += ' · Задание ОП: ' + d.sales_username;
    $('doc-count').textContent = d.receipt_mode==='pn' ? `Считано: ${d.scans.length} КМ · План: ${d.lines.reduce((sum,line)=>sum+line.quantity,0)} шт.` : admin ? `Накоплено: ${d.scans.length} уникальных КМ` + (d.kind === 'receipt' ? ` · Ожидается: ${d.expected.length} · Проверено: ${result?.checked_count ?? 0} · Подтверждено: ${result?.accepted_count ?? 0}/${d.expected.length}` : '') : `Считано: ${d.scans.length} КМ`;
    const codeErrorState = d.check_current && !d.checking ? [...new Set((result?.codes || []).filter(code=>!code.verification_pending).flatMap(code=>code.errors || []))].join('; ') : '';
    let state = d.checking ? 'Проверка выполняется…' : !result ? 'КМ накапливаются. Проверка не выполнялась.' : !d.check_current ? 'Данные предыдущей проверки. Состав или правила изменены, требуется повторная проверка.' : result.ok ? 'Проверено. Документ полностью совпадает.' : incompleteReceipt ? 'Приёмка ещё не заполнена. Продолжайте сканирование.' : 'Проверено. Есть расхождения.';
    if (!admin) {
      state = d.checking ? 'Проверяем КМ…' : !result ? '' : !d.check_current ? 'Есть изменения. Проверьте ещё раз.' : result.ok ? 'Всё совпадает.' : incompleteReceipt ? 'Продолжайте сканирование.' : 'Есть ошибки в КМ. Проверьте результат ниже.';
      $('worker-org').textContent = d.org_name + (d.recipient_name || d.recipient_inn ? ' → '+(d.recipient_name || d.recipient_inn) : '');
      const progress=WarehouseGuide.summary(d);
      if(mobile) {
        $('worker-meter').hidden=!progress.total;
        $('worker-meter').max=progress.total || 1;
        $('worker-meter').value=progress.quantity;
      }
      $('worker-quantity').textContent=`${progress.quantity} / ${progress.total} шт.`;
      $('worker-verification').textContent=progress.pending ? `Ожидают проверки количества: ${progress.pending} упаковок` : progress.errors ? `Ошибочных упаковок: ${progress.errors}` : '';
      $('worker-plan').textContent = d.receipt_mode==='pn' ? `Позиций PN: ${d.lines.length}` : d.kind === 'receipt' ? `По документу: ${d.expected.length} КМ` : `Товаров: ${d.lines.length}`;
      $('product-count').textContent = `(${d.lines.length})`;
      $('doc-status').textContent = `Дата: ${d.date} · ${$('doc-status').textContent}`;
      $('complete').hidden = !d.can_complete;
      $('check-state').hidden = !state;
      const gtd = result?.gtd;
      const activeSplits = (d.splits || []).filter(item => item.state !== 'done');
      if (d.kind === 'shipment' && d.gtd_required) {
        if (codeErrorState) state = codeErrorState;
        else if (d.gtd_state !== 'ready') state = d.gtd_message || 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.';
        else if (gtd?.message) state = gtd.message;
        if (activeSplits.length) {
          state = activeSplits.some(split => split.state === 'ready_to_rescan')
            ? 'Напечатайте и отсканируйте новые КМ' : 'Ожидайте КМ';
        }
        $('check-state').hidden = !state;
      }
      const splitPanel = $('split-panel');
      if (splitPanel) {
        const splitCards = activeSplits.filter(split => split.state === 'ready_to_rescan').map(split => {
          return '<p>Отложите выбранную упаковку отдельно. Распределите товар по количеству на новых этикетках, наклейте их и отсканируйте каждую часть и остаток.</p><ul>'+split.expected_codes.map(item=>'<li>'+esc(item.role==='source' ? 'Остаток исходной упаковки' : 'Новая упаковка')+': '+esc(item.quantity)+' шт.</li>').join('')+'</ul><p><a class="btn primary" href="/api/warehouse/documents/' + esc(d.id) + '/splits/' + esc(split.id) + '/labels.pdf">Напечатать КМ</a></p>';
        }).join('');
        const gtdMessage = d.kind === 'shipment' && d.gtd_required
          ? '<p class="wh-split-gtd">' + esc(awaitingPolicy || codeErrorState || (activeSplits.length ? state : (gtd?.message || d.gtd_message || 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.'))) + '</p>' : '';
        splitPanel.innerHTML = gtdMessage + splitCards;
        splitPanel.hidden = !gtdMessage && !splitCards;
      }
    }
    if (admin && d.kind === 'shipment' && d.gtd_required) {
      const gtd = result?.gtd;
      const activeSplit = (d.splits || []).find(item => item.state !== 'done');
      $('doc-status').textContent += ' · ГТД: ' + (d.gtd_state === 'ready' ? 'данные загружены' : d.gtd_state === 'pending' ? 'бухгалтерская накладная не готова' : 'требуют исправления');
      if (codeErrorState) state = codeErrorState;
      else if (d.gtd_state !== 'ready') state = d.gtd_message || 'Ожидается бухгалтерская накладная с разбивкой по ГТД. Груз пока не упаковывать.';
      else if (gtd?.message) state = gtd.message;
      if (activeSplit) {
        state = activeSplit.state === 'ordering' ? 'Автоматическое разделение КМ …' + activeSplit.source_cis.slice(-8) + ': заказ новых кодов'
          : activeSplit.state === 'ready_to_rescan' ? 'Разделение готово: ожидается повторное сканирование всех этикеток.'
          : activeSplit.state === 'reporting' ? 'Ожидается подтверждение DIVISIONMARK в Честном ЗНАКе. Нажмите «Проверить» повторно через несколько секунд.'
          : activeSplit.state === 'failed' ? 'Разделение остановлено: ' + (activeSplit.error || 'требуется разбор')
          : 'Состояние разделения уточняется.';
      }
      $('check-state').textContent = state;
    }
    const verificationPending=result?.codes.filter(code=>code.verification_pending).length || 0;
    const ownerWarnings = result?.owner_mismatch_warnings || 0;
    if (d.check_current && !d.checking && result?.ok && ownerWarnings) {
      state = `Количество совпадает. Расхождения по владельцу КМ: ${ownerWarnings}.`;
    }
    if(!admin && d.warehouse_state==='checking') state='Проверяем КМ…';
    if(!admin && d.warehouse_state==='collecting' && d.check_current) state='Продолжайте сканирование КМ.';
    if(!admin && d.warehouse_state==='needs_check' && !(result?.codes.some(code=>code.errors.length))) state='Отгрузка требует проверки. Обратитесь к ответственному.';
    if(!admin && verificationPending && !d.checking) state='Проверка ЧЗ временно недоступна. КМ сохранены. Повторите проверку после восстановления доступа.';
    if(awaitingPolicy) state = awaitingPolicy;
    $('check-state').textContent = state;
    $('check-state').className = 'wh-check-state ' + (!d.check_current || d.checking || incompleteReceipt || (result?.ok && ownerWarnings) ? 'wh-stale' : result?.ok ? 'wh-good' : 'wh-bad');
    if(!admin && (awaitingPolicy || verificationPending || ['collecting','checking','waiting_invoice','split_required','waiting_codes','rescan_codes'].includes(d.warehouse_state))) $('check-state').className='wh-check-state wh-stale';
    $('warehouse-replies').innerHTML=(workflow.returns ? d.warehouse_replies || [] : []).map(r=>`<section class="wh-reply"><span class="wh-eyebrow">Ответственный ответил · ${esc(stamp(r.created_at))}</span><h3>${admin?'Ответ передан на склад':'Можно продолжать работу'}</h3><p>${esc(r.message)}</p>${admin?'<small>Ожидает ознакомления склада</small>':`<button class="btn primary" data-ack-return="${esc(r.id)}">${d.status==='active'?'Продолжить работу':'Ответ прочитан'}</button>`}</section>`).join('');
    $('issue-state').textContent = !workflow.reports ? '' : d.open_issues ? '⚠ Сообщено ответственному · открытых обращений: ' + d.open_issues : (d.issue_count ? 'Обращения разобраны' : '');
    $('actual-label').textContent = d.kind === 'shipment' ? 'Собрано' : 'Принято';
    renderLines();
    renderScans();
    $('check-errors').innerHTML = result ? (result.codes.some(c => c.errors.length && !c.verification_pending) ? `<p class="wh-bad">Ошибочных КМ: ${result.codes.filter(c => c.errors.length && !c.verification_pending).length}. Причины и владелец указаны в общем списке КМ ниже.</p>` : '') + (ownerWarnings ? `<p class="wh-stale">Расхождения по владельцу: ${ownerWarnings} КМ. Владельцы указаны в общем списке КМ.</p>` : '') + (result.warnings || []).map(w => `<p class="wh-stale">${esc(w)}</p>`).join('') + renderMissingCodes(result.missing) : '';
    if (!admin) {
      const errors = result?.codes.filter(c => c.errors.length && !c.verification_pending).length || 0;
      const missing = result?.missing.length || 0;
      $('worker-result').hidden = !result;
      $('worker-result-label').textContent = !d.check_current ? 'Предыдущая проверка' : verificationPending ? `Ожидают проверки ЧЗ: ${verificationPending} КМ` : errors ? `Ошибочные КМ: ${errors}` : missing ? `Ещё не считано: ${missing} КМ` : 'Результат проверки';
      const resultKey = d.id + ':' + d.result_at;
      if(mobile && d.check_current && errors && !d.scan_rejection && workerResultSeen!==resultKey)
        window.ScanScreen?.error('Ошибочных КМ: '+errors,'Откройте «Список КМ» и включите «Только ошибки».','Есть ошибки');
      if (workerResultSeen !== resultKey) { $('worker-result').open = !!(errors || ownerWarnings); workerResultSeen = resultKey; }
      if (errors) $('check-errors').insertAdjacentHTML('afterbegin', `<button class="btn wh-danger" data-show-errors>Показать ошибочные КМ (${errors})</button>`);
    }
    if (admin) {
      updEditor.setDocument(d);
      $('doc-handoff').hidden = !d.worker_hidden_at;
      $('doc-handoff').textContent = d.worker_hidden_at ? 'Передано в упаковку · ' + stamp(d.worker_hidden_at) : '';
      $('append-codes-panel').hidden = !!(d.shipped_at || d.deleted_at || d.archived_at || d.receipt_source);
      $('append-codes-form').querySelector('button').disabled = !!d.checking || dirty;
      $('mark-shipped').hidden = d.kind !== 'shipment' || !!d.deleted_at;
      $('mark-shipped').textContent = d.shipped_at ? 'Снять признак отгрузки' : 'Отметить отгруженной';
      $('mark-shipped').disabled = !!d.checking || !!d.split_locked || (!d.shipped_at && !d.shipping_allowed);
      $('shipment-pn-approval').hidden=d.kind!=='shipment' || d.status!=='active' || !!d.split_locked || !!d.deleted_at || !!d.archived_at;
      $('approved-pn-bindings').innerHTML=(d.approved_pn_bindings || []).map(item=>'<p>'+esc(item.gtin)+' → '+esc(item.pn)+'</p>').join('');
      const targets=d.lines.filter(line=>line.gtin && line.pn).map(line=>'<option value="'+esc(line.gtin)+'">'+esc(line.pn)+' · '+esc(line.gtin)+'</option>').join('');
      if($('approval-target').dataset.options!==targets) {$('approval-target').innerHTML='<option value="">Выберите PN…</option>'+targets;$('approval-target').dataset.options=targets;}
      $('check-on-scan').checked=!!d.check_on_scan;
      $('check-on-scan').disabled=d.receipt_mode==='pn' || d.status!=='active' || !!d.split_locked || !!d.checking;
      $('start').hidden = !!d.shipped_at || d.status !== 'draft' || d.awaiting_invoice_inn; $('reopen').hidden = !!d.shipped_at || d.status !== 'completed' || !!d.archived_at;
      $('legacy-recipient-hint').hidden = !d.awaiting_invoice_inn || !!d.deleted_at || !!d.archived_at;
      $('export').hidden = d.status !== 'completed' || d.kind !== 'shipment';
      $('export-flarp').hidden = !d.scans.length || !!d.deleted_at;
      const scanned = new Set(d.scans.map(scan => scan.cis));
      $('missing-labels').hidden = !(d.kind === 'receipt' && d.status === 'active' && !d.deleted_at
        && !d.archived_at && d.check_current && !d.checking && result?.missing.some(code => !scanned.has(code.cis)));
      $('archive-document').hidden = !!d.shipped_at || !!d.deleted_at || !!d.archived_at || d.status !== 'completed' || !d.check_current || !result?.ok || !!d.open_issues || !!d.pending_returns;
      $('unarchive-document').hidden = !d.archived_at || !!d.deleted_at;
      $('restore-document').hidden=!d.deleted_at; $('delete-document').hidden=!!d.shipped_at || !!d.deleted_at || !!d.archived_at;
      $('show-issues').hidden=!d.issue_count;
      if (d.deleted_at) { $('start').hidden=true; $('reopen').hidden=true; $('export').hidden=true; }
      for (const id of ['doc-primary-actions','doc-downloads','doc-lifecycle'])
        $(id).hidden = ![...$(id).querySelectorAll('button')].some(button => !button.hidden);
      $('save').disabled=!!d.shipped_at || !!d.deleted_at || !!d.archived_at || !!d.split_locked; $('strict-label').hidden = d.kind !== 'shipment'; $('strict').disabled = !!d.shipped_at || !!d.deleted_at || !!d.archived_at || !!d.split_locked || d.status === 'completed';
      for (const id of ['start','reopen','archive-document','unarchive-document','delete-document','restore-document']) $(id).disabled = !!d.split_locked;
      $('append-codes-form').querySelector('button').disabled = !!d.split_locked || !!d.checking || dirty;
      if (!dirty) {
        editVersion = d.version; editRevision = d.revision; editLines = d.lines.map(l => ({...l}));
        $('strict').checked = !!d.strict_owner;
        const sourceName={excel:'Из Excel',manual:'Введён вручную',trueapi:'Карточка товара'};
        $('pn-fields').innerHTML = d.lines.filter(l => l.gtin).map(l => `<section class="wh-edit-line"><strong>${esc(l.gtin)}</strong><label>PN / артикул<input data-pn="${esc(l.gtin)}" value="${esc(l.pn)}" maxlength="1000" ${d.deleted_at || d.archived_at || d.split_locked ? 'disabled' : ''} placeholder="Модель / артикул"></label><label>Плановое количество, шт.<input type="number" min="1" max="2147483647" step="1" data-quantity="${esc(l.gtin)}" value="${l.quantity}" ${d.deleted_at || d.archived_at || d.split_locked || d.kind !== 'shipment' || d.status === 'completed' ? 'disabled' : ''}></label><small>${esc(sourceName[l.pn_source] || 'PN не определён')}</small></section>`).join('');

      }
    } else {
      $('scan-form').hidden=(d.status!=='active' || d.warehouse_state==='packing_ready') && !queue.length && !input.value;
      if(d.check_current && d.result?.ok && $('scan-feedback').textContent==='КМ сохранён на сервере. Проверка ещё требуется.') $('scan-feedback').textContent='Маркировка проверена.';
      input.disabled = d.status !== 'active' || d.warehouse_state==='packing_ready' || (d.split_locked && !d.split_rescan_allowed);
      input.disabled = input.disabled || !!d.scan_rejection || selectingSplit || scanSettingsSaving;
      if (!mobile) {
        $('check-on-scan').checked = !!d.check_on_scan;
        $('check-on-scan').disabled=true;
        $('scan-mode').textContent=d.check_on_scan ? 'Каждый КМ проверяется сразу. Режим задаёт администратор.' : 'КМ сохраняются для пакетной проверки. Режим задаёт администратор.';
      }
      const scanLabel=$('scan-form').querySelector('label');
      if (scanLabel) scanLabel.textContent=d.split_selection ? 'Считайте выбранный исходный КМ' : 'Сканируйте КМ';
      if (d.scan_rejection) {
        const target=d.id+':'+d.scan_rejection.id;
        if (isolationTarget!==target) { $('isolation-confirm').checked=false; $('isolation-acknowledge').disabled=true; }
        isolationTarget=target;
        $('isolation-message').textContent=mobile ? window.ScanScreen.reason(d.scan_rejection.message) : d.scan_rejection.message;
        $('isolation-help').hidden=d.runtime_settings?.values.report_issues===false;
        if (!$('isolation-dialog').open && !$('report-dialog').open) $('isolation-dialog').showModal();
      } else {
        isolationTarget=null;
        if ($('isolation-dialog').open) $('isolation-dialog').close();
      }

      $('complete').textContent = d.kind === 'shipment' ? 'Завершить сборку' : 'Завершить приёмку';
      const features = d.runtime_settings?.values || {};
      $('report-message').required=!!features.report_comment_required;
      $('report-message').placeholder=features.report_comment_required ? 'Опишите расхождение' : 'Что нужно уточнить? Необязательно';
      $('report-issue').hidden=features.report_issues===false || !['active','completed'].includes(d.status) || !!d.shipped_at || !!d.archived_at;
      $('report-issue').disabled=false; $('report-issue').textContent='Нужна помощь';
      updateDuplicateActions();
      updateCompletionPrompt();
      pendingState();
    }
  }
  function refresh(force = false) {
    if (refreshPromise) return force ? refreshPromise.then(() => refresh()) : refreshPromise;
    if (admin && !authenticated) return Promise.resolve();
    refreshPromise = refreshDocument().finally(() => { refreshPromise = null; });
    return refreshPromise;
  }
  async function refreshDocument() {
    try {
      if (admin && !['documents','token'].includes(section)) return;
      if (admin && section === 'token') await tokenStatus();
      else if (current) {
        const id = current.id, next = await json(apiBase + '/documents/' + id);
        if (current?.id === id) {
          const signature = d => JSON.stringify([d.version,d.revision,d.status,d.checking,d.result_at,d.scans.length,d.deleted_at,d.archived_at,d.shipped_at,d.open_issues,d.issue_count,d.pending_returns,d.runtime_settings?.revision,d.splits,d.warehouse_state,d.warehouse_status,d.receipt_state,d.receipt_requires_scanning,d.warehouse_visible,d.marking_policy,d.paper_withdrawal]);
          const changed = signature(current) !== signature(next);
          current = next;
          if (!admin && next.status === 'completed' && (next.kind === 'receipt' || next.warehouse_visible === false)) {
            await returnToDocuments('Документ завершён. Выберите следующий документ.',current);
          } else if (changed) {render(); if(admin&&selectedIssue&&!$('issues-panel').hidden)await openIssue(selectedIssue.id,true);}
        }
      } else await list();
      $('connection').textContent = 'Подключено'; $('connection').dataset.state='online';flow?.render();
      if (mobile) syncMobileContext(true);
    } catch (e) {
      if (e.status === 404 && current) {
        if (!admin) { input.disabled = true; $('check').disabled = true; $('complete').disabled = true; current.status = 'deleted'; $('report-issue').hidden=true; }
        else { current = null; dirty = false; history.replaceState(null, '', '/admin?kind=' + kind); showSection(); await list(); }
        if (!admin && $('doc-status')) $('doc-status').textContent = e.message;
        message(e.message, true);
        $('connection').textContent = 'Документ недоступен'; $('connection').dataset.state='pending'; if (mobile) syncMobileContext(); return;
      }
      if(e.status===403 && admin){$('connection').textContent='Сессия завершена — войдите снова';$('connection').dataset.state='pending';}
      else {
        if(mobile && $('connection').dataset.state!=='offline' && !document.querySelector('dialog[open]'))
          window.ScanScreen?.error('Не удалось обновить задание.', 'Проверьте Wi-Fi и очередь.', 'Нет связи');
        $('connection').textContent=mobile ? 'Нет связи' : 'Синхронизация недоступна: '+e.message;
        $('connection').dataset.state='offline';flow?.render();
        if (mobile) syncMobileContext();
      }
    }
  }
  function enqueue(code) {
    if (!code) return;
    if (mobile) { mobile.capture(code); return; }
    if(scanSettingsSaving) {message('Дождитесь сохранения режима проверки сканов.',true); return;}
    if (current?.scan_rejection || selectingSplit) { message('Подтвердите изъятие ошибочной позиции или дождитесь операции.',true); return; }
    if (current?.split_selection) {
      const documentId=current.id, selection=current.split_selection;
      return action(async()=>{
        selectingSplit=true; input.disabled=true;
        try {
          const next=await json('/api/warehouse/documents/'+documentId+'/split-selection',{
            method:'POST',body:{code,selection_id:selection.id,version:current.version}});
          if(current?.id===documentId) {current=next; render();}
        } finally {selectingSplit=false; await refresh();}
      });
    }
    if (!current || current.status !== 'active') {
      input.value = code; savePending(); message('Документ недоступен для сканирования. Код не сохранён.', true); return;
    }
    if (current.split_locked && !current.split_rescan_allowed) { message('Ожидайте КМ. Накладная временно заблокирована.', true); return; }
    try {
      const item=WarehousePending.create(code);
      WarehousePending.save(current.id,item);
      queue.push(item); savePending(); pendingState();
      if (!queueError) flush();
    } catch (_) {
      input.value=code; savePending();
      message('Не удалось сохранить скан в браузере. Освободите место или сообщите ответственному. Код оставлен в поле ввода.',true);
    }
  }
  function syncMobileContext(fresh = false) {
    if (!mobile) return;
    mobile.context(current ? {...current,mobile_instruction:$('scanner-state')?.textContent || '',mobile_progress:WarehouseGuide.summary(current)} : null, !!current && current.status==='active' && !input.disabled
      && $('connection').dataset.state==='online' && !busy && !selectingSplit && !document.querySelector('dialog[open]') && !current.scan_rejection, fresh === true);
  }
  if (mobile) mobile.bind({
    refresh: async()=>{await refresh(true);syncMobileContext();},
    sync:syncMobileContext,
    queueUpdated:pendingState,

    lookup:code=>{if(!current)flow?.resolve(code);},
    selectPn:async text=>{
      const lines=current.receipt_mode==='pn' ? current.lines : current.kind==='shipment' ? current.lines.filter(l=>l.gtin && l.pn) : [];
      const target=lines.length ? await confirmScanPn(text,lines) : null;
      return target ? current.receipt_mode==='pn' ? {pn_line_id:target} : {document_gtin:target,pn_confirmed:true} : null;
    }
  });
  function confirmScanPn(text, lines) {
    const dialog = $('pn-confirm-dialog');
    const pnReceipt=current.receipt_mode==='pn';
    $('pn-confirm-title').textContent=pnReceipt ? 'Выберите PN принимаемого товара' : 'GTIN отсутствует в документе';
    $('pn-confirm-accept').textContent=pnReceipt ? 'Подтверждаю PN — проверить и добавить КМ' : 'Всё равно добавить скан — соответствие PN подтверждаю';
    $('pn-confirm-message').textContent = text;
    $('pn-confirm-line').innerHTML = '<option value="">Выберите PN…</option>' + lines.map(l =>
      `<option value="${esc(l.pn_line_id || l.gtin)}">${esc(l.pn)}${pnReceipt ? ' · '+l.quantity+' шт.' : ' · GTIN '+esc(l.gtin)}</option>`).join('');
    $('pn-confirm-accept').disabled = true;
    return new Promise(resolve => {
      let selected = null;
      $('pn-confirm-line').onchange = () => { $('pn-confirm-accept').disabled = !$('pn-confirm-line').value; };
      $('pn-confirm-accept').onclick = () => { selected = $('pn-confirm-line').value; if (selected) dialog.close(); };
      $('pn-confirm-cancel').onclick = () => dialog.close();
      dialog.addEventListener('close', () => resolve(selected), {once:true});
      dialog.showModal();
    });
  }
  async function flush() {
    if (mobile) return;
    if (flushing || queueError || !queue.length || !current || current.scan_rejection || $('duplicate').open) return;
    const documentId = current.id, pendingQueue = queue;
    flushing = true; queueError = false; pendingState();
    try {
      while (queue.length && current?.id === documentId && queue === pendingQueue) {
        let data;const pendingItem=queue[0];
        try {
          data = await json('/api/warehouse/documents/' + documentId + '/scans', {method:'POST', body:{code:queue[0].code,...(queue[0].mapping || {})}});
        } catch (e) {
          if (e.code === 'split_document_locked') {
            queueError=true; message(e.message + ' Очередь сохранена. Повторите отправку после завершения операции.', true);
            await refresh(); break;
          }
          if (e.status !== 422 || !['gtin_not_in_document','pn_selection_required'].includes(e.code)) throw e;
          if (current?.id !== documentId || queue !== pendingQueue) break;
          const lines = current.receipt_mode==='pn' ? current.lines : current.kind === 'shipment' ? current.lines.filter(l => l.gtin && l.pn) : [];
          const target = lines.length ? await confirmScanPn(e.message, lines) : null;
          if (current?.id !== documentId || queue !== pendingQueue) break;
          if (target) {
            queue[0].mapping=current.receipt_mode==='pn' ? {pn_line_id:target} : {document_gtin:target,pn_confirmed:true};
            WarehousePending.save(documentId,queue[0]);
            data = await json('/api/warehouse/documents/' + documentId + '/scans', {
              method:'POST', body:{code:queue[0].code,...queue[0].mapping}});
          } else {
            acknowledgePending();flow?.record(pendingItem,{discarded:true}); message(e.message, true); continue;
          }
        }
        if (current?.id !== documentId || queue !== pendingQueue) break;
        acknowledgePending();flow?.record(pendingItem,data);
        if (data.rejected) {
          WarehouseGuide.signal('error');
          queueError = true; savePending();
          await refresh();
          break;
        }
        if (data.kitu) {
          WarehouseGuide.signal(data.duplicate ? 'duplicate' : 'accepted');
          message(data.duplicate ? 'КИТУ уже в задании. Повторно не учтён.' :
            `КИТУ принят. Добавлено КМ: ${data.added} из ${data.total} · ${data.quantity} шт.`);
        } else if (data.duplicate) {
          WarehouseGuide.signal('duplicate');
          message('Этот КМ уже в документе. Повторно не учтён. Продолжайте сканирование.');
          $('scan-feedback').className='wh-stale';
        } else {
          WarehouseGuide.signal('accepted');
          message(data.validated ? 'КМ проверен по API и документу, сохранён' : 'КМ сохранён на сервере. Проверка ещё требуется.');
        }
      }
      await refresh();
    } catch (e) {
      if (current?.id === documentId && queue === pendingQueue) {
        WarehouseGuide.signal('error');
        message(e.message + '\nКод остался в очереди. Нажмите «Повторить отправку» или удалите неподтверждённый код.', true,e.code);
        queueError = true;
      }
    } finally {
      flushing = false;
      pendingState();
      focus?.focus(); maybeReload();
      if (queue.length && !queueError && !$('duplicate').open) flush();
    }
  }
  function updateDuplicateActions() {
    $('duplicate-keep').disabled = duplicateDeleting;
    $('duplicate-remove').hidden = !!current?.split_locked || current?.runtime_settings?.values.worker_delete_scans === false;
    $('duplicate-remove').disabled = !!current?.split_locked || duplicateDeleting || !duplicateTarget || current?.id !== duplicateTarget.documentId || current?.status !== 'active' || !!current?.deleted_at;
  }
  $('duplicate-keep').onclick = () => {
    if (duplicateDeleting) return;
    message('КМ оставлен в документе. Продолжайте сканирование.');
    $('duplicate').close();
  };
  $('duplicate-remove').onclick = () => action(async () => {
    const target = duplicateTarget;
    if (!target || duplicateDeleting) return;
    duplicateDeleting = true; updateDuplicateActions();
    try {
      const updated = await json('/api/warehouse/documents/' + target.documentId + '/scans/' + target.scanId, {method:'DELETE'});
      if (current?.id === target.documentId) { current = updated; render(); }
      message('КМ удалён из документа. Продолжайте сканирование.');
      $('duplicate').close();
    } catch (e) { $('duplicate-error').textContent = e.message || 'Не удалось удалить КМ. Повторите попытку.'; }
    finally { duplicateDeleting = false; updateDuplicateActions(); focus?.focus(); }
  });
  $('duplicate').addEventListener('cancel', e => { if (duplicateDeleting) e.preventDefault(); });
  $('duplicate').addEventListener('close', () => {
    duplicateTarget = null; updateDuplicateActions(); pendingState(); flush(); focus?.focus(); maybeReload();
  });
  function completionCurrent() {
    return completionTarget && current?.id === completionTarget.id && current.can_complete &&
      current.version === completionTarget.version && current.result_at === completionTarget.resultAt &&
      !mobile?.pending() && !queue.length && !input.value && !flushing;
  }
  function updateCompletionPrompt() {
    if (admin) return;
    if (completionTarget && !completionBusy && !completionCurrent()) {
      $('complete-dialog').close(); completionTarget = null;
      message('Документ изменился. Перед завершением выполните актуальную проверку.', true);
    }
    $('complete-confirm').disabled = completionBusy || !completionCurrent();
    $('complete-later').disabled = completionBusy;
  }
  function promptCompletion() {
    if (!current?.can_complete || mobile?.pending() || queue.length || input.value || flushing) return;
    completionTarget = {id:current.id, version:current.version, resultAt:current.result_at};
    const operation = current.kind === 'receipt' ? 'приёмку' : 'сборку';
    $('complete-dialog').querySelector('h2').textContent = current.lines.some(l => l.gtin) ? 'Всё совпадает' : 'Проверка КМ не требуется';
    $('complete-description').textContent = current.lines.some(l => l.gtin) ? `Все КМ проверены, ошибок нет, количество совпадает. Завершить ${operation}?` : `В документе нет позиций с маркировкой. Количество немаркируемых товаров приложением не проверяется. Завершить ${operation}?`;
    const ownerWarnings = current.result?.owner_mismatch_warnings;
    if (ownerWarnings) {
      $('complete-dialog').querySelector('h2').textContent = 'Количество совпадает';
      $('complete-description').textContent = `Расхождения по владельцу КМ: ${ownerWarnings}. Завершить ${operation}?`;
    }
    $('complete-confirm').textContent = `Завершить ${operation}`;
    $('complete-error').textContent = '';
    updateCompletionPrompt(); $('complete-dialog').showModal();
  }
  document.querySelectorAll('[data-document-view]').forEach(button => button.onclick = () => {
    documentView = button.dataset.documentView;
    try { localStorage.setItem(viewKey, documentView); } catch (_) { /* optional preference */ }
    renderDocumentList();
  });
  $('document-sort').onchange = () => {
    try { localStorage.setItem(sortKey, $('document-sort').value); } catch (_) { /* optional preference */ }
    listPage = 1; action(list);
  };
  $('list-prev').onclick = () => action(() => { if (listPage > 1) listPage--; return list(); });
  $('list-next').onclick = () => action(() => { if (listPage < listPages) listPage++; return list(); });
  $('document-list').onclick = e => {
    if (e.target.closest('[data-reset-filters]')) { $('document-filters').reset(); return; }
    if (e.target.closest('[data-export-select],.wh-export-select')) return;
    const button = e.target.closest('[data-doc]');
    if (button) action(() => { requireSavedNavigation(); return open(button.dataset.doc); });
  };
  document.querySelectorAll('[data-kind]').forEach(b => b.onclick = () => action(async () => {
    requireSavedNavigation();
    if (kind !== b.dataset.kind) { flarpSelected.clear(); listedDocuments = []; }
    kind = b.dataset.kind; loadFilters(); section = 'documents'; current = null;
    if (admin) $('import-org').value = kind === 'receipt' ? defaultReceiptOrg : '';
    showSection();
    history.replaceState(null, '', location.pathname + '?kind=' + kind); await list();
  }));
  $('document-filters').onsubmit=e=>e.preventDefault();
  const applyListFilters = () => { updateAdvancedFilters(); saveFilters(); $('notice').textContent = ''; action(list); };
  $('document-filters').addEventListener('change',applyListFilters);
  $('document-filters').addEventListener('input',e=>{ if(e.target.type!=='search')return; clearTimeout(filterTimer); filterTimer=setTimeout(applyListFilters,300); });
  $('document-filters').addEventListener('reset',()=>{ if(loadingFilters)return; clearTimeout(filterTimer); setTimeout(applyListFilters,0); });
  $('hide-completed').onchange = renderLines; $('show-unmarked').onchange = renderLines;
  if (admin) {
    $('scan-history-mode').onchange=renderScans;
    $('delete-all-scans').onclick=()=>action(async()=>{
      const target=current;
      if(!target || $('delete-all-scans').disabled)return;
      if(!confirm('Удалить все '+target.scans.length+' КМ из задания № '+target.number+'? История сохранится, потребуется повторная проверка. Локальная очередь ТСД не очищается.'))return;
      const updated=await json(apiBase+'/documents/'+target.id+'/scans',{method:'DELETE',body:{version:target.version,revision:target.revision}});
      if(current?.id===target.id){current=updated;scanLabels?.reset();render();message('Все сканы удалены: '+target.scans.length);}
      await refresh();
    });
  }
  $('scan-query').oninput=renderScans; $('scan-errors-only').onchange=renderScans;
  $('check-errors').onclick = e => { if (e.target.closest('[data-show-errors]')) { $('scan-query').value = ''; $('scan-errors-only').checked = true; $('scan-details').open = true; renderScans(); $('scan-details').scrollIntoView({block:'nearest'}); } };
  $('lines').onclick=e=>{const b=e.target.closest('[data-product]');if(b){$('scan-query').value=b.dataset.product;$('scan-details').open=true;renderScans();}};
  $('back').onclick = () => {
    if (admin) document.querySelector(`[data-kind="${kind}"]`).click();
    else action(() => returnToDocuments(''));
  };
  $('receipt-requires-scanning').onchange = () => {
    const d=current, field=$('receipt-requires-scanning'), enabled=field.checked;
    if(!d)return;
    if(receiptScanningBusy || queue.length || flushing || input?.value){
      field.checked=!!d.receipt_requires_scanning;
      message('Сначала сохраните ожидающие КМ и завершите ввод.',true);
      return;
    }
    receiptScanningBusy=true;field.disabled=true;
    action(async()=>{
      try{
        await json(apiBase+'/documents/'+d.id+'/receipt-scanning',{method:'POST',body:{enabled,version:d.version,revision:d.revision}});
        await refresh(true);
      }finally{
        receiptScanningBusy=false;
        if(current?.id===d.id){field.checked=!!current.receipt_requires_scanning;field.disabled=!!current.checking||!!current.scan_rejection;}
        field.blur();focus?.focus();
      }
    });
  };
  $('list-refresh').onclick = () => action(refresh);
  if (!admin) {
    $('worker-task-qr').onclick=()=>action(()=>download('/api/warehouse/documents/'+current.id+'/task-label.pdf','QR-задания.pdf'));
    if(mobile) {
      for (const id of ['worker-remaining','last-scan']) {
        const section=$(id), details=document.createElement('details'), title=document.createElement('summary');
        title.textContent=id==='last-scan' ? 'Последние сканы' : 'Осталось по товарам';
        details.className='wh-disclosure';
        section.querySelector('h3').remove();
        details.append(title,...section.childNodes);
        section.append(details);
      }
      $('document-meta').after($('worker-device-settings'));
    }
    $('warehouse-device').textContent='ТСД: '+WarehouseGuide.identity();
    try { $('warehouse-sound').checked=localStorage.getItem('warehouse-sound')==='true'; } catch (_) {}
    document.addEventListener('pointerdown',()=>WarehouseGuide.enableSound($('warehouse-sound').checked),{once:true});
    $('warehouse-sound').onchange=()=>WarehouseGuide.enableSound($('warehouse-sound').checked);
    $('hide-packed-document').onclick=()=>action(async()=>{
      if(mobile?.pending() || queue.length || flushing || input?.value) throw new Error('Сначала сохраните все ожидающие сканы.');
      const target=current;
      await json('/api/warehouse/documents/'+target.id+'/hide-packed',{method:'POST',body:{version:target.version,revision:target.revision}});
      await returnToDocuments('Передано в упаковку. Накладная убрана из списка склада.',target);
    });
    $('isolation-dialog').addEventListener('cancel',event=>event.preventDefault());
    $('isolation-confirm').onchange=()=>{ $('isolation-acknowledge').disabled=!$('isolation-confirm').checked; };
    $('isolation-acknowledge').onclick=()=>action(async()=>{
      if(!current?.scan_rejection || !$('isolation-confirm').checked)return;
      current=await json('/api/warehouse/documents/'+current.id+'/rejections/'+current.scan_rejection.id+'/acknowledge',{
        method:'POST',body:{confirmed:true}});
      queueError=false; render(); pendingState(); flush(); focus?.focus();
    });
    $('warehouse-replies').onclick=e=>{const b=e.target.closest('[data-ack-return]');if(b)action(async()=>{
      await json('/api/warehouse/documents/'+current.id+'/returns/'+b.dataset.ackReturn+'/acknowledge',{method:'POST'});
      await refresh(); message('Ответ прочитан. Можно продолжать работу.');focus?.focus();
    });};
    $('report-issue').onclick=()=>{reportSnapshot={id:current.id,version:current.version,revision:current.revision,request_id:WarehousePending.create('').id,pending_count:queue.length,pending_code:queue[0]?.code || input.value};$('report-message').value='';$('report-error').textContent='';$('isolation-dialog').close();$('report-dialog').showModal();};
    $('isolation-help').onclick=()=>$('report-issue').click();
    $('report-dialog').addEventListener('close',()=>{reportSnapshot=null;if(current?.scan_rejection)render();focus?.focus();});
    $('report-cancel').onclick=()=>{$('report-dialog').close();reportSnapshot=null;render();focus?.focus();};
    $('report-form').onsubmit=e=>{e.preventDefault();action(async()=>{
      const report=reportSnapshot;if(!report)return;
      try {
      const result=await json('/api/warehouse/documents/'+report.id+'/help',{method:'POST',body:{version:report.version,revision:report.revision,request_id:report.request_id,pending_count:report.pending_count,pending_code:report.pending_code,reason:$('report-reason').value,message:$('report-message').value}});
      $('report-dialog').close();reportSnapshot=null;await refresh();message(result.duplicate?'Обращение уже отправлено':'Сообщено ответственному');focus?.focus();
      } catch(e) {
        $('report-error').textContent=e.message;
        if(e.status===409) {await refresh(); if(current?.id===report.id) {report.version=current.version;report.revision=current.revision;}}
      }
    });};
    input.addEventListener('input', () => { savePending(); pendingState(); maybeReload(); });
    const submitScan = () => { const code = input.value; input.value = ''; enqueue(code); };
    $('scan-form').onsubmit = e => { e.preventDefault(); submitScan(); };
    input.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); submitScan(); } });
    $('check').onclick = () => action(async () => {
      if (mobile?.pending() || queue.length || input.value) throw new Error('Сначала сохраните все КМ и завершите ввод.');
      $('check').disabled = true; $('check-state').textContent = 'Проверка выполняется…';
      await json('/api/warehouse/documents/' + current.id + '/check', {method:'POST'}); await refresh(true);
      if(current?.kind==='receipt') promptCompletion();
    });
    $('complete').onclick = promptCompletion;
    $('complete-later').onclick = () => { if (!completionBusy) $('complete-dialog').close(); };
    $('complete-dialog').addEventListener('cancel', e => { if (completionBusy) e.preventDefault(); });
    $('complete-dialog').addEventListener('close', () => { completionTarget = null; focus?.focus(); maybeReload(); });
    $('complete-confirm').onclick = () => action(async () => {
      await refresh(true);
      if (!completionCurrent()) return;
      const id = completionTarget.id;
      completionBusy = true; updateCompletionPrompt();
      try {
        await json('/api/warehouse/documents/' + id + '/complete', {method:'POST'});
        await returnToDocuments('Документ завершён. Выберите следующий документ.',current);
      } catch (e) { $('complete-error').textContent = e.message; await refresh(); }
      finally { completionBusy = false; updateCompletionPrompt(); }
    });
    $('scans').onclick = e => { const b = e.target.closest('[data-delete]'); if (b && confirm('Изымите упаковку из сборки. Подтверждаете, что она физически изъята и её КМ нужно удалить из документа?')) action(async () => { await json('/api/warehouse/documents/' + current.id + '/scans/' + b.dataset.delete, {method:'DELETE'}); await refresh(); }); };
    window.addEventListener('beforeunload', e => { savePending(); if (queue.length || input.value) { e.preventDefault(); e.returnValue=''; } });
  } else {
    $('admin-task-qr').onclick=()=>action(()=>download(apiBase+'/documents/'+current.id+'/task-label.pdf','QR-задания.pdf'));
    $('check-on-scan').onchange=()=>action(async()=>{
      const target=current,enabled=$('check-on-scan').checked;
      try {current=await json(apiBase+'/documents/'+target.id+'/scan-settings',{method:'POST',body:{enabled,version:target.version,revision:target.revision}});render();}
      finally {await refresh();render();}
    });
    $('pn-approval-form').onsubmit=e=>{e.preventDefault();action(async()=>{
      const target=current;
      current=await json(apiBase+'/documents/'+target.id+'/pn-approval',{method:'POST',body:{version:target.version,revision:target.revision,gtin:$('approval-gtin').value,document_gtin:$('approval-target').value}});
      $('approval-gtin').value='';render();message('Соответствие PN утверждено для этого задания.');
    });};
    $('login').onsubmit = e => { e.preventDefault(); action(async () => {
      await json('/api/admin/session', {method:'POST', body:{key:$('admin-key').value}});
      await authenticatedWorkspace();
    }); };
    $('logout').onclick = () => action(async () => {
      if (navigationDraft() && !confirm('Выйти и отменить несохранённый ввод?')) return;
      await json('/api/admin/session', {method:'DELETE'}); dirty = false; $('token-form').reset(); location.replace('/admin');
    });
    document.querySelectorAll('[data-section]').forEach(button => {
      button.onclick = () => action(() => navigateSection(button.dataset.section));
    });
    $('new-document').onclick = () => action(() => navigateSection('import'));
    $('import-back').onclick = () => document.querySelector(`[data-kind="${kind}"]`).click();
    document.querySelectorAll('[data-import-kind]').forEach(button => {
      button.onclick = () => action(() => {
        requireSavedNavigation();
        const next = button.dataset.importKind;
        if (kind !== next) { flarpSelected.clear(); listedDocuments = []; }
        kind = next; loadFilters();
        $('import-org').value = kind === 'receipt' ? defaultReceiptOrg : '';
        history.replaceState(null, '', '/admin?section=import&kind=' + kind); showSection();
      });
    });
    document.querySelectorAll('.admin-nav a').forEach(link => link.addEventListener('click', event => {
      if (navigationDraft() || busy) { event.preventDefault(); message('Сохраните или очистите текущий ввод перед переходом.',true); }
    }));
    $('gtd-form').onsubmit = e => {
      e.preventDefault();
      if (gtdBusy) return;
      action(async () => {
        gtdBusy = true;
        $('gtd-submit').disabled = true;
        $('gtd-result').hidden = true;
        $('gtd-result').className = '';
        try {
          const data = await json(apiBase + '/gtd', {method:'POST',
            body:{code:$('gtd-code').value, org_inn:$('gtd-org').value}});
          const field = (name, value) => value
            ? '<div class="wh-gtd-field"><dt>' + esc(name) + '</dt><dd>' + esc(value) + '</dd></div>'
            : '';
          const titleClass = data.declaration_number ? 'wh-good' : 'wh-stale';
          const statusNames = {INTRODUCED:'В обороте', APPLIED:'Нанесён', EMITTED:'Эмитирован'};
          $('gtd-result').innerHTML =
            '<h3 class="' + titleClass + '">' + esc(data.message || 'Результат проверки') + '</h3>' +
            '<dl class="wh-gtd-fields">' +
              field('Номер ДТ (ГТД)', data.declaration_number) +
              field('Дата ДТ', data.declaration_date) +
              field('Идентификатор ДТ', data.declaration_id) +
              field('GTIN', data.gtin) +
              field('Товар', data.product_name) +
              field('Статус КМ', statusNames[data.status] || data.status) +
              field('Тип эмиссии', data.emission_type) +
              field('Дата ввода в оборот', data.introduced_date) +
              field('КИ (для запроса)', data.cis) + '</dl>';
          $('gtd-result').hidden = false;
          $('gtd-code').value = '';
          $('gtd-code').focus();
        } catch (err) {
          $('gtd-result').textContent = err.message || 'Ошибка проверки';
          $('gtd-result').className = 'wh-bad';
          $('gtd-result').hidden = false;
          throw err;
        } finally {
          gtdBusy = false;
          $('gtd-submit').disabled = false;
        }
      });
    };
    $('gtd-form').onreset = () => {
      $('gtd-result').hidden = true;
      setTimeout(() => $('gtd-code').focus(), 0);
    };
    $('token-org').onchange = () => action(tokenStatus);
    $('division-reports-panel').addEventListener('toggle',()=>{if($('division-reports-panel').open)action(loadDivisionReports);});
    $('division-reports-reload').onclick=()=>action(loadDivisionReports);
    $('division-settings-form').onsubmit=e=>{e.preventDefault();action(async()=>{
      const organizations=JSON.parse($('division-organizations').value);
      await json(apiBase+'/division/settings',{method:'PUT',body:{organizations}});
      $('division-organizations').defaultValue=$('division-organizations').value;
      await tokenStatus(); message('Настройки СУЗ сохранены в GIS.');
    });};
    $('division-auth').onclick=()=>action(async()=>{
      const button=$('division-auth');button.disabled=true;
      try {
        const job=await json(apiBase+'/division/auth/'+$('token-org').value,{method:'POST'});
        $('division-auth-state').textContent='Ожидаем подпись Windows-подписанта GIS…';
        for(let attempt=0;attempt<90;attempt++) {
          await new Promise(resolve=>setTimeout(resolve,2000));
          const state=await json(apiBase+'/division/jobs/'+encodeURIComponent(job.id));
          if(state.state==='done') { $('division-auth-state').textContent='Доступ СУЗ обновлён.';await tokenStatus();return; }
          if(['unknown','rejected','cancelled'].includes(state.state)) throw new Error(state.error || 'Доступ СУЗ не подтверждён.');
        }
        $('division-auth-state').textContent='Задание осталось в очереди. Проверьте работу подписанта GIS.';
      } finally {await tokenStatus();}
    });

    $('token-signer-start').onclick = () => action(async () => {
      if (!signerConfigured) throw new Error('Общий Windows-подписант не настроен на сервере.');
      const inn = $('token-org').value;
      if (!inn) throw new Error('Выберите организацию.');
      $('token-signer-start').disabled = true;
      $('token-signer-state').textContent = 'Запрашиваем challenge у True API…';
      try {
        const job = await json(apiBase + '/signer/auth', {method:'POST', body:{inn}});
        $('token-signer-state').textContent = 'Challenge получен. Ожидаем подпись на компьютере с УКЭП…';
        let finished = false;
        for (let attempt = 0; attempt < 90; attempt++) {
          await new Promise(resolve => setTimeout(resolve, 2000));
          const currentJob = await json(apiBase + '/signer/jobs/' + job.id);
          if (currentJob.state === 'done') {
            $('token-signer-state').textContent = currentJob.message || 'Токен True API обновлён.';
            $('token-signer-state').className = 'wh-good';
            await tokenStatus();
            finished = true;
            break;
          }
          if (currentJob.state === 'failed') {
            $('token-signer-state').textContent = currentJob.error || 'Не удалось обновить токен. Запросите новый challenge.';
            $('token-signer-state').className = 'wh-bad';
            finished = true;
            break;
          }
          $('token-signer-state').textContent = currentJob.state === 'signing'
            ? 'Подпись получена. Выполняем авторизацию в True API…'
            : 'Ожидаем подпись Windows-подписанта…';
        }
        if (!finished) $('token-signer-state').textContent = 'Задание осталось в очереди. Проверьте работу подписанта и обновите страницу позже.';
      } finally {
        $('token-signer-start').disabled = !signerConfigured;
      }
    });
    $('token-form').onsubmit = e => { e.preventDefault(); action(async () => {
      $('token-submit').disabled = true; $('token-result').textContent = 'Обновление…';
      try {
        const form = new FormData(); form.set('inn', $('token-org').value); form.set('uuid', $('token-uuid').value.trim()); form.set('signature', $('token-signature').value.trim());
        const result = await json('/admin/token', {method:'POST',body:form});
        if (!result.ok) throw new Error(result.message);
        $('token-result').textContent = result.message; $('token-result').className = 'wh-good';
        $('token-uuid').value = ''; $('token-signature').value = ''; await tokenStatus();
      } catch (e) { $('token-result').textContent = e.message; $('token-result').className = 'wh-bad'; }
      finally { $('token-submit').disabled = false; }
    }); };
    $('restore-document').onclick=()=>action(async()=>{
      const d=current;await json(apiBase+'/documents/'+d.id+'/restore',{method:'POST',body:{version:d.version,revision:d.revision}});
      $('filter-trash').value='false';saveFilters();await refresh();message('Документ восстановлен из корзины');
    });
    $('show-issues').onclick=()=>action(loadIssues); $('issues-refresh').onclick=()=>action(async()=>{await loadIssues();if(selectedIssue&&!caseDraft())await openIssue(selectedIssue.id);});
    $('issues-list').onclick=e=>{const b=e.target.closest('[data-issue]');if(b)action(()=>openIssue(b.dataset.issue));};
    $('events-more').onclick=()=>action(()=>loadIssueEvents(true));
    $('resolve-form').onsubmit=e=>{e.preventDefault();action(async()=>{
      if(!selectedIssue)return;
      await json(apiBase+'/documents/'+current.id+'/issues/'+selectedIssue.id+'/resolve',{method:'POST',body:{resolution:$('issue-resolution').value}});
      $('issue-resolution').value='';await refresh();await loadIssues();await openIssue(selectedIssue.id);message('Обращение закрыто');
    });};
    $('issue-resolution').addEventListener('input',()=>{returnRequestId=null;});
    $('resolve-form').addEventListener('reset',()=>{returnRequestId=null;});
    $('return-warehouse').onclick=()=>action(async()=>{
      if(!selectedIssue||!$('resolve-form').reportValidity())return;
      returnRequestId ||= window.crypto?.randomUUID?.() || 'reply_'+Date.now().toString(36)+'_'+Math.random().toString(36).slice(2);
      const issueId=selectedIssue.id;
      await json(apiBase+'/documents/'+current.id+'/issues/'+issueId+'/return',{method:'POST',body:{resolution:$('issue-resolution').value,request_id:returnRequestId}});
      $('issue-resolution').value='';returnRequestId=null;await refresh();await loadIssues();await openIssue(issueId);message('Документ возвращён на склад с комментарием');
    });
    function prepareArchive(mode) {
      if (!current || dirty) { message('Сначала сохраните или отмените изменения.', true); return; }
      archiveTarget = {mode,id:current.id,number:current.number,version:current.version,revision:current.revision};
      $('archive-title').textContent = mode === 'archive' ? 'Отправить накладную в архив?' : 'Вернуть накладную из архива?';
      $('archive-description').textContent = (current.kind === 'shipment' ? 'Отгрузка' : 'Приёмка') + ' № ' + current.number + ' · ' + status(current);
      $('archive-confirm').textContent = mode === 'archive' ? 'В архив' : 'Вернуть из архива';
      $('archive-number').value = ''; $('archive-confirm').disabled = true;
      $('archive-dialog').showModal();
    }
    $('mark-shipped').onclick = () => action(async () => {
      const target=current, shipped=!target.shipped_at;
      if (!confirm((shipped ? 'Отметить отгруженной и скрыть накладную № ' : 'Снять признак отгрузки с накладной № ')+target.number+'?')) return;
      await json(apiBase+'/documents/'+target.id+'/shipped', {method:'POST',
        body:{version:target.version,revision:target.revision,shipped}});
      if (!shipped) { $('filter-trash').value='false'; saveFilters(); }
      await returnToDocuments(shipped ? 'Накладная отмечена отгруженной и скрыта. Она доступна в разделе «Отгруженные».' : 'Признак отгрузки снят.');
    });
    $('archive-document').onclick = () => prepareArchive('archive');
    $('unarchive-document').onclick = () => prepareArchive('unarchive');
    $('archive-number').oninput = () => { $('archive-confirm').disabled = $('archive-number').value !== archiveTarget?.number; };
    $('archive-cancel').onclick = () => { $('archive-dialog').close(); archiveTarget = null; };
    $('archive-form').onsubmit = e => { e.preventDefault(); action(async () => {
      const target = archiveTarget;
      if (!target || $('archive-number').value !== target.number) return;
      $('archive-confirm').disabled = true;
      try {
        await json(apiBase + '/documents/' + target.id + '/' + target.mode, {method:'POST',
          body:{version:target.version,revision:target.revision,confirmation:target.number}});
        $('archive-dialog').close(); archiveTarget = null;
        if (target.mode === 'unarchive') $('filter-trash').value = 'false';
        saveFilters();
        await returnToDocuments(target.mode === 'archive' ? 'Документ отправлен в архив' : 'Документ возвращён в завершённые');
      } catch (e) { $('archive-dialog').close(); archiveTarget = null; await refresh(); throw e; }
    }); };
    $('delete-document').onclick = () => {
      if (dirty) { message('Сохраните или отмените изменения перед удалением.', true); return; }
      deletion = {id:current.id,number:current.number,version:current.version,revision:current.revision};
      $('delete-description').textContent = (current.kind === 'shipment' ? 'Отгрузка' : 'Приёмка') + ' № ' + current.number + ' · ' + status(current);
      $('delete-number').value = ''; $('delete-confirm').disabled = true; $('delete-dialog').showModal();
    };
    $('delete-number').oninput = () => { $('delete-confirm').disabled = $('delete-number').value !== deletion?.number; };
    $('delete-cancel').onclick = () => { $('delete-dialog').close(); deletion = null; };
    $('delete-form').onsubmit = e => { e.preventDefault(); action(async () => {
      if (!deletion || $('delete-number').value !== deletion.number) return;
      $('delete-confirm').disabled = true;
      try {
        await json(apiBase + '/documents/' + deletion.id, {method:'DELETE',body:{version:deletion.version,revision:deletion.revision}});
        $('delete-dialog').close(); deletion = null; current = null; dirty = false;
        history.replaceState(null, '', '/admin?kind=' + kind); showSection(); await list(); message('Документ удалён');
      } catch (e) { $('delete-dialog').close(); deletion = null; await refresh(); throw e; }
    }); };
    $('receipt-mode').onchange=showSection;
    $('template').onclick = () => action(() => download(apiBase + '/templates/' + (kind==='receipt' && $('receipt-mode').value==='pn' ? 'receipt-pn' : kind), 'template.xlsx'));
    $('marking-policy-form').closest('details').addEventListener('toggle', e => {
      if (e.target.open && authenticated) action(policyStatus);
    });
    $('marking-policy-form').onsubmit = e => { e.preventDefault(); action(async () => {
      const file = $('marking-policy-file').files[0];
      if (!file) return;
      const form = new FormData(); form.set('file', file);
      const report = await json(apiBase + '/marking-policies', {method:'POST', body:form});
      $('marking-policy-file').value = '';
      $('marking-policy-result').textContent = `Справочник обновлён: ${report.count} ИНН. Требуют уточнения: ${report.clarify}. Повторов: ${report.duplicates}.`;
      if (current) await refresh();
      await list();
    }); };
    $('bulk-shipment-form').onsubmit = e => { e.preventDefault(); action(async () => {
      const file = $('bulk-shipment-file').files[0];
      const gtdFile = $('bulk-gtd-file').files[0];
      if (!file && !gtdFile) throw new Error('Выберите складскую или бухгалтерскую выгрузку');
      const button = $('bulk-shipment-form').querySelector('button');
      if (button.disabled) return;
      button.disabled = true;
      try {
        const form = new FormData();
        if (file) form.set('file', file);
        if (gtdFile) form.set('gtd_file', gtdFile);
        const report = await json(apiBase + '/shipment-invoices', {method:'POST', body:form});
        const labels = {created:'Создано', updated:'Обновлено', unchanged:'Без изменений', skipped:'Пропущено', error:'Ошибка'};
        const gtdLabels = {ready:'Готово',pending:'Бухгалтерская накладная не готова',invalid:'Ошибка данных',none:'Не требуется'};
        const accounting = {corrected:'Уточнены ГТД', linked_existing:'Привязано вне списка Фларпа', ambiguous:'Неоднозначно', waiting:'Ожидают', conflict:'Конфликты', invalid:'Ошибки разбивки', linked:'Привязано'};
        $('bulk-shipment-report').innerHTML = '<p>Склад · ' + Object.entries(report.warehouse_counts || report.counts).map(([key, count]) => `${labels[key]}: ${count}`).join(' · ') + '</p>'
          + '<p>Бухгалтерия · ' + Object.entries(report.accounting_counts || {}).map(([k,n]) => `${accounting[k]}: ${n}`).join(' · ') + '</p>'
          + '<div class="wh-table"><table><thead><tr><th>InvoiceId</th><th>Накладная</th><th>Результат</th><th>ГТД</th><th>Пояснение</th></tr></thead><tbody>'
          + report.results.map(r => `<tr><td>${esc(r.invoice_id)}</td><td>${esc(r.number)}</td><td>${esc(labels[r.warehouse_status] || (r.warehouse_status === null ? 'Вне списка' : labels[r.status]))}</td><td>${esc(accounting[r.accounting_status] || gtdLabels[r.gtd_state] || r.gtd_state || '—')}</td><td>${esc(r.gtd_message || r.message)}${r.marking_policy ? `<br><span class="${r.marking_policy.warning ? 'wh-stale' : ''}">${esc(r.marking_policy.warning || r.marking_policy.label)}</span>` : ''}</td></tr>`).join('') + '</tbody></table></div>';
        if (report.report_url) {
          const downloadButton = document.createElement('button');
          downloadButton.className = 'btn primary'; downloadButton.type = 'button';
          downloadButton.textContent = 'Скачать отчёт Excel';
          downloadButton.onclick = () => action(() => download(report.report_url, 'shipment-import-report.xlsx'));
          $('bulk-shipment-report').prepend(downloadButton);
        }
        $('bulk-shipment-file').value = ''; $('bulk-gtd-file').value = '';
        await list();
      } finally { button.disabled = false; }
    }); };
    $('import-form').onsubmit = e => { e.preventDefault(); action(async () => {
      if (!$('import-file').files[0]) return;
      const form = new FormData(); form.set('kind', kind); form.set('org_inn', $('import-org').value);
      if (kind === 'receipt') {
        form.set('document_number', $('import-number').value.trim());
        form.set('document_date', $('import-date').value);
      }
      form.set('file', $('import-file').files[0]);
      const d = await json(apiBase + (kind==='receipt' && $('receipt-mode').value==='pn' ? '/pn-receipts' : '/documents'), {method:'POST',body:form});
      $('import-file').value=''; $('import-number').value=''; $('import-date').value='';
      await open(d.id); message((d.import_warnings || []).join('\n') || 'Документ загружен');
    }); };
    $('append-codes-form').onsubmit = e => { e.preventDefault(); action(async () => {
      const file = $('append-codes-file').files[0];
      if (!file || dirty || !current) return;
      const form = new FormData(); form.set('file', file);
      const d = await json(apiBase + '/documents/' + current.id + '/append-codes', {method:'POST',body:form});
      $('append-codes-file').value = '';
      $('append-codes-panel').open = false;
      await refresh();
      message('Добавлено КМ: ' + d.append_summary.added + ' · Уже в задании: ' + d.append_summary.duplicates + ' · Доп. количество: ' + d.append_summary.quantity);
    }); };
    $('start').onclick = () => action(async () => { await json(apiBase + '/documents/' + current.id + '/start', {method:'POST'}); await refresh(); });
    $('reopen').onclick = () => { if (confirm('Возобновить документ? Итоговый состав станет доступен для изменений и потребуется повторная проверка.')) action(async () => { await json(apiBase + '/documents/' + current.id + '/reopen', {method:'POST'}); await refresh(); }); };
    $('export').onclick = () => action(() => download(apiBase + '/documents/' + current.id + '/export', 'shipment.xlsx'));
    $('document-list').addEventListener('change', e => {
      const id = e.target.dataset.exportSelect;
      if (!id) return;
      if (e.target.checked) flarpSelected.add(id); else flarpSelected.delete(id);
      updateFlarpSelection();
    });
    $('flarp-select-all').onchange = e => {
      for (const d of listedDocuments) if (!d.deleted_at && (d.kind === 'shipment' || d.scan_count)) {
        if (e.target.checked) flarpSelected.add(d.id); else flarpSelected.delete(d.id);
      }
      renderDocumentList();
    };
    $('mark-selected-shipped').onclick = () => action(async () => {
      const ids=[...flarpSelected];
      if (!ids.length || !confirm('Отметить отгруженными и скрыть выбранные накладные: '+ids.length+'?')) return;
      if (ids.length>200) throw new Error('Выберите не более 200 накладных за один раз.');
      const documents=await Promise.all(ids.map(id=>json(apiBase+'/documents/'+id)));
      const result=await json(apiBase+'/documents/shipped',{method:'POST',body:{documents:documents.map(d=>({document_id:d.id,version:d.version,revision:d.revision}))}});
      ids.forEach(id=>flarpSelected.delete(id));
      await list(); message('Отмечено отгруженными: '+result.marked+'. Накладные доступны в разделе «Отгруженные».');
    });
    $('flarp-clear-selection').onclick = () => { flarpSelected.clear(); renderDocumentList(); };
    for (const [id, file_format] of [['flarp-export-selected','xlsx'],['flarp-export-zip','zip']]) {
      $(id).onclick = () => action(() => download(apiBase+'/flarp-export', 'Flarp.'+file_format,
        {method:'POST',body:{document_ids:[...flarpSelected],file_format}}));
    }
    $('export-flarp').onclick = () => action(() => download(apiBase + '/documents/' + current.id + '/export-flarp', 'Flarp.xlsx'));
    $('missing-labels').onclick = () => action(() => download(apiBase + '/documents/' + current.id + '/missing-labels', 'missing-labels.pdf'));
    $('cancel-edit').onclick = () => { dirty = false; render(); message('Несохранённые изменения отменены'); maybeReload(); };
    $('edit-form').addEventListener('input', () => { dirty = true; });
    $('edit-form').onsubmit = e => { e.preventDefault(); action(async () => {
      const pns = {}, quantities = {};
      document.querySelectorAll('[data-pn]').forEach(el => { if (editLines.find(l => l.gtin === el.dataset.pn)?.pn !== el.value) pns[el.dataset.pn] = el.value; });
      document.querySelectorAll('[data-quantity]').forEach(el => { if (!el.disabled && editLines.find(l => l.gtin === el.dataset.quantity)?.quantity !== Number(el.value)) quantities[el.dataset.quantity] = Number(el.value); });
      const body = {version:editVersion,revision:editRevision,pns,quantities};
      if (current.kind === 'shipment' && current.status !== 'completed' && $('strict').checked !== !!current.strict_owner) body.strict_owner = $('strict').checked;
      await json(apiBase + '/documents/' + current.id, {method:'PATCH',body}); dirty = false; await refresh(); render(); message('Изменения сохранены');
    }); };
    window.addEventListener('beforeunload', e => { if (navigationDraft()) { e.preventDefault(); e.returnValue=''; } });
  }
  setInterval(refresh, 2000);
  setInterval(async () => {
    try { const s = await (await fetch('/api/status', {cache:'no-store'})).json(); if (s.build_id !== buildId) { pendingReload = true; maybeReload(); } } catch (_) { /* refresh shows connection state */ }
  }, 10000);
  window.addEventListener('online', () => { refresh(); if (queue.length) flush(); });
  if (admin) action(async () => {
    try { await json('/api/admin/session'); await authenticatedWorkspace(); }
    catch (e) { if (e.status !== 403) throw e; requireLogin(); }
  });
  if (!admin) action(async () => { setupFilterOrgs((await json('/api/status')).organizations); loadFilters(); await list(); const id = new URLSearchParams(location.search).get('doc'); if (id) await open(id); });
})();

