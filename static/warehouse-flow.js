/* Worker guidance only: it never changes the shipment's readiness rules. */
window.WarehouseFlow = {
  create({getState,json,openDocument,retryQueue,refresh,focusScan}) {
    const $=id=>document.getElementById(id);
    const esc=s=>String(s??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    let activity=[],activityDoc=null,expanded=false,done=null,resolving=false,lookupSerial=0,next=null,listKind=getState().kind;
    const labels={pending:'На ТСД · ожидает сохранения',saved:'Сохранён · ожидает проверки',verified:'Проверен',
      duplicate:'Повтор · повторно не учтён',rejected:'Не принят',error:'Есть ошибка',removed:'Изъят из задания',discarded:'Отменён до подтверждения'};
    function loadActivity(doc) {
      if(activityDoc===doc.id)return;
      activityDoc=doc.id;expanded=false;
      try {activity=JSON.parse(sessionStorage.getItem('warehouse-recent-'+doc.id) || '[]').filter(item=>item && typeof item.id==='string').slice(-5);}
      catch (_) {activity=[];}
    }
    function renderDocument() {
      const {current:doc,queue}=getState();if(!doc)return;
      loadActivity(doc);
      const lines=WarehouseGuide.remaining(doc);
      const unfinished=lines.filter(line=>line.remaining!==0 || line.pending || line.errors);
      const shown=expanded ? lines : unfinished.slice(0,5);
      $('remaining-note').textContent=queue.length ? `Не учтены ${queue.length} сканов на ТСД: дождитесь сохранения и проверки.`
        : unfinished.some(line=>line.pending) ? 'Количество в непроверенных упаковках ещё уточняется.'
        : !lines.length ? 'Маркируемых позиций нет.' : !unfinished.length ? 'Все маркируемые позиции совпали с планом.' : 'Остаток указан в штуках товара.';
      $('remaining-lines').innerHTML=shown.map(line=>`<div class="wh-remaining-line ${line.remaining<0 || line.errors ? 'wh-bad' : ''}"><b>${esc(line.pn)}</b><span>${line.pending ? `Подтверждено ${line.actual} / ${line.required} шт. · ${line.pending} КМ ожидают проверки` : line.remaining<0 ? `Лишних: ${-line.remaining} шт. — проверьте упаковки этой позиции` : `Осталось: ${line.remaining} шт.`}${line.errors ? ` · ошибок: ${line.errors}` : ''}</span><small>GTIN ${esc(line.gtin || 'определяется по скану')}</small></div>`).join('');
      $('remaining-more').hidden=lines.length<=5 && !expanded;
      $('remaining-more').textContent=expanded ? 'Свернуть список' : `Все позиции (${lines.length})`;
      const history=WarehouseGuide.recent(doc,activity,queue);
      $('last-scan').hidden=!history.length;
      $('recent-scans').innerHTML=history.map(item=>`<li class="wh-recent-${esc(item.state)}"><div><b>${esc(item.pn)}</b><span>${['rejected','discarded','removed'].includes(item.state) ? 'Не учтён' : Number.isInteger(item.quantity) ? item.quantity+' шт.' : item.state==='duplicate' ? 'Повторно не учтён' : 'Количество уточняется'}</span></div><small>КМ …${esc(item.tail)} · ${esc(labels[item.state] || 'Ожидает проверки')}</small></li>`).join('');
      if(doc.scan_rejection)$('isolation-action').textContent=WarehouseGuide.explain(doc.scan_rejection.message).action;
    }
    function renderNext() {
      const state=getState();next=WarehouseGuide.nextTask(state.listedDocuments,done);
      $('next-task').hidden=!!state.current || !done || state.kind!==done.kind;
      $('next-task-info').textContent=next ? `№ ${next.number} · ${next.org_name}${next.recipient_name || next.recipient_inn ? ' → '+(next.recipient_name || next.recipient_inn) : ''}`
        : 'В текущем списке нет следующего задания для сканирования. Можно считать другую накладную или изменить фильтры.';
      $('open-next-task').hidden=!next;
      $('open-next-task').textContent=next ? `Открыть № ${next.number}` : '';
    }
    function renderStatus() {
      const s=getState(),doc=s.current,input=doc ? $('wh-scan') : $('document-scan');
      const native=window.WarehouseMobile?.available;
      const queueCount=native ? window.WarehouseMobile.pending() : s.queue.length;
      const dialog=!!document.querySelector('dialog[open]');
      const offline=$('connection').dataset.state==='offline';
      const blocked=doc && (input.disabled || $('scan-form').hidden);
      const unavailable=doc && (doc.deleted_at || doc.archived_at || doc.shipped_at || doc.worker_hidden_at || doc.status==='deleted');
      const choosingTask=!doc && !!$('document-scan-choices').querySelector('[data-found-index]');
      let text=resolving ? 'Ищем задания…' : choosingTask ? 'Выберите задание для считанного кода' : dialog ? 'Завершите действие в окне' : unavailable ? 'Задание недоступно — вернитесь к списку' : doc?.scan_rejection ? 'Скан остановлен: изымите ошибочную упаковку'
        : doc?.packing_allowed ? 'КМ проверены — можно передать в упаковку' : blocked ? doc?.warehouse_status || 'Сканирование пока недоступно'
        : s.queueError ? 'Отправка остановлена — код сохранён на ТСД' : offline ? 'Нет связи — сканы остаются на ТСД'
        : native || document.activeElement===input ? doc ? 'Готов к сканированию КМ' : 'Сканируйте КМ, накладную или QR' : 'Поле сканирования не в фокусе';
      $('scanner-state').textContent=text;
      const pendingCheck=doc ? WarehouseGuide.summary(doc).pending : 0;
      const checking=doc?.checking || (s.flushing && doc?.check_on_scan);
      $('scanner-sync').textContent=`Не сохранено: ${queueCount}${checking ? ' · ЧЗ: проверяем' : pendingCheck ? ' · Ожидают проверки: '+pendingCheck : ''}`;
      const button=$('scanner-resume');
      const retry=s.queueError && s.queue.length && !doc?.scan_rejection && !doc?.split_locked && !dialog;
      button.hidden=native || choosingTask || resolving || dialog || (!retry && (blocked || document.activeElement===input));
      button.textContent=retry ? 'Повторить отправку' : 'Продолжить сканирование';
      button.dataset.action=retry ? 'retry' : 'focus';
      if(native) {
        if(!queueCount && !checking && !pendingCheck)$('scanner-sync').textContent='';
        if(!dialog && !offline && !blocked && !queueCount && doc)$('scanner-state').textContent='Сканируйте КМ';
        if(queueCount && !dialog)$('scanner-state').textContent='В очереди: '+queueCount+' · дождитесь отправки';
      }
      if(native)$('warehouse-live-status').classList.toggle('wh-quiet',
        !!doc && !dialog && !offline && !blocked && !queueCount && !checking && !pendingCheck);
      $('warehouse-live-status').dataset.state=s.queueError || doc?.scan_rejection ? 'error' : offline || pendingCheck || s.queue.length ? 'pending' : 'ready';
    }
    function render() {
      if(listKind!==getState().kind) {
        listKind=getState().kind;$('document-scan').value='';
        $('document-scan-feedback').textContent='';$('document-scan-choices').innerHTML='';
        document.body.classList.remove('wh-discovery-results');
      }
      $('document-finder').hidden=!!getState().current;
      renderDocument();renderNext();renderStatus();
    }
    // The scanner WebView suppresses the system keyboard.
    const keys=$('invoice-keys'), numberInput=$('document-scan');
    numberInput.addEventListener('click',()=>{
      if(!keys.childElementCount) {
        for(const key of [...'1234567890QWERTYUIOPASDFGHJKL-ZXCVBNM_/', '⌫', 'Скрыть']) {
          const button=document.createElement('button');
          button.type='button';button.className='btn';button.textContent=key;
          button.onclick=()=>{
            if(key==='Скрыть')keys.hidden=true;
            else if(key==='⌫')numberInput.value=numberInput.value.slice(0,-1);
            else numberInput.value+=key;
            numberInput.focus();
          };
          keys.append(button);
        }
      }
      keys.hidden=false;
    });
    async function resolve(code,page=1) {
      if(!code || resolving || getState().current)return;
      keys.hidden=true;
      const serial=++lookupSerial,kind=getState().kind;
      window.ScanScreen?.waiting('lookup','Ищем задания…');
      resolving=true;$('document-scan').value='';$('document-scan').disabled=true;$('document-scan-form').querySelector('button').disabled=true;
      $('document-scan-choices').innerHTML='';$('document-scan-feedback').textContent='Ищем задания…';renderStatus();
      try {
        const data=await json('/api/warehouse/resolve-scan',{method:'POST',body:{code,page,include_receipt_drafts:true,
          kind:new URLSearchParams(location.search).get('lookup')==='all' ? null : kind,org_inn:$('filter-org').value || null}});
        if(serial!==lookupSerial || getState().current || getState().kind!==kind)return;
        $('connection').textContent='Подключено';$('connection').dataset.state='online';
        if(data.type!=='product' && data.documents.length===1 && !data.documents[0].can_start) {
          $('document-scan').value='';await openDocument(data.documents[0]);
        } else {
          const product=data.type==='product';
          if(window.ScanScreen && !data.total && product)
            window.ScanScreen.error('Товар не ожидается в активных заданиях.', 'Проверьте упаковку и выбранную операцию.', 'Заданий нет');
          document.body.classList.toggle('wh-discovery-results',product);
          $('document-scan-feedback').textContent=product
            ? `GTIN ${data.gtin} · активных заданий: ${data.total}. `+(data.total ? data.can_add ? 'Выберите документ.' : 'Для добавления нужен полный КМ.' : 'КМ не добавлен: этот GTIN не ожидается.')
            : data.truncated ? 'Найдено больше 20 заданий. Уточните организацию или считайте QR задания.' : data.documents.length===1 ? 'Проверьте поставщика и начните приёмку.' : 'Номер повторяется. Выберите нужное задание.';
          const pager=product && data.pages>1 ? `<nav class="wh-lookup-pages" aria-label="Страницы подходящих заданий"><button type="button" class="btn" data-lookup-page="${data.page-1}" ${data.page<=1 ? 'disabled' : ''}>Назад</button><span>${data.page} / ${data.pages}</span><button type="button" class="btn" data-lookup-page="${data.page+1}" ${data.page>=data.pages ? 'disabled' : ''}>Далее</button></nav>` : '';
          $('document-scan-choices').innerHTML=(product ? '<button type="button" class="btn" data-clear-discovery>← Все документы</button>' : '')+pager+
            data.documents.map((doc,index)=>`<button type="button" class="btn wh-found-document" data-found-index="${index}" data-found-document="${esc(doc.id)}"><small>${doc.kind==='receipt' ? 'Приёмка' : 'Сборка отгрузки'} · ${esc(doc.date)}</small><b>№ ${esc(doc.number)}</b><span>${esc(doc.org_name)} ${doc.can_start ? `· Поставщик: ${esc(doc.supplier)}</span><strong>Начать приёмку</strong>` : `→ ${esc(doc.recipient_name || doc.recipient_inn || 'Получатель не указан')}</span>`}${product ? `<span>PN ${esc(doc.pn)} · по документу ${esc(doc.required_quantity)} шт.</span><strong>${data.can_add ? 'Открыть и добавить КМ' : 'Открыть задание'} →</strong>` : ''}</button>`).join('');
          let choosing=false;
          $('document-scan-choices').onclick=async event=>{
            if(event.target.closest('[data-clear-discovery]') && !choosing) {
              document.body.classList.remove('wh-discovery-results');
              $('document-scan-feedback').textContent='';$('document-scan-choices').innerHTML='';listFocus.focus();return;
            }
            const pager=event.target.closest('[data-lookup-page]');
            if(pager && !choosing){resolve(code,Number(pager.dataset.lookupPage));return;}
            const choice=event.target.closest('[data-found-index]');if(!choice || getState().current)return;
            if(choosing)return;choosing=true;choice.disabled=true;
            const doc=data.documents[Number(choice.dataset.foundIndex)];
            try {
              $('document-scan').value='';
              if(doc.can_start) {
                resolving=true;
                const {number,version,revision}=doc;
                await json(`/api/warehouse/documents/${doc.id}/start-receipt`,{method:'POST',body:{number,version,revision}});
                if(getState().current || getState().kind!==kind)return;
              }
              await openDocument(doc,product && data.can_add ? code : null);
            }
            catch(error){$('document-scan-feedback').textContent=error.message;window.ScanScreen?.error(error.message);}
            finally {if(doc.can_start)resolving=false;choosing=false;choice.disabled=false;listFocus.focus();}
          };
        }
      } catch(error) {window.ScanScreen?.error(error.code==='network' ? 'Нет связи' : error.message,'Повторите поиск.');document.body.classList.remove('wh-discovery-results');$('document-scan-feedback').textContent=error.code==='network' ? 'Нет связи с сервером. Накладная не открыта. Повторите поиск после восстановления связи.' : error.message;}
      finally {window.ScanScreen?.clearWaiting('lookup');resolving=false;$('document-scan').disabled=false;$('document-scan-form').querySelector('button').disabled=false;renderStatus();listFocus.focus();}
    }
    const listFocus=ScannerFocus.create({input:$('document-scan'),active:()=>!getState().current && !resolving,submit:resolve,resume:refresh});
    $('document-scan-form').onsubmit=event=>{event.preventDefault();resolve($('document-scan').value);};
    $('scanner-resume').onclick=()=>{
      if($('scanner-resume').dataset.action==='retry')retryQueue();
      else if(getState().current)focusScan();
      else {$('document-scan').focus({preventScroll:true});listFocus.focus();}
      renderStatus();
    };
    $('remaining-more').onclick=()=>{expanded=!expanded;renderDocument();};
    $('open-next-task').onclick=async()=>{
      if(!next)return;
      try {await openDocument(next);}catch(error){$('notice').textContent=error.message;await refresh();}
    };
    document.addEventListener('focusin',renderStatus);
    document.addEventListener('focusout',()=>setTimeout(renderStatus,100));
    document.addEventListener('visibilitychange',renderStatus);
    return {render,resolve,
      opened(doc) {done=null;loadActivity(doc);document.body.classList.remove('wh-discovery-results');$('document-scan-feedback').textContent='';$('document-scan-choices').innerHTML='';},
      afterDone(doc) {done=doc ? {id:doc.id,kind:doc.kind} : null;},
      focusList() {listFocus.focus();},
      busy() {return resolving || !!$('document-scan').value;},
      record(item,data) {
        const doc=getState().current;if(!doc)return;loadActivity(doc);
        const scan=data.scan || {},identity=WarehouseGuide.scanIdentity(doc,item.code);
        const event={...identity,id:item.id,createdAt:Date.now(),scanId:scan.id,serverAt:scan.scanned_at,
          pn:scan.confirmed_pn || identity.pn,tail:scan.cis?.slice(-8) || identity.tail,
          state:data.discarded ? 'discarded' : data.rejected ? 'rejected' : data.duplicate ? 'duplicate' : 'saved'};
        activity=[...activity.filter(value=>value.id!==event.id),event].slice(-5);
        try {sessionStorage.setItem('warehouse-recent-'+doc.id,JSON.stringify(activity));}catch (_) {/* Scanning remains authoritative on the server. */}
        renderDocument();
      }
    };
  }
};
