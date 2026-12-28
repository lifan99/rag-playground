import {$, esc, icon, bookLabel, fileBadge, isStructuredDocument} from './ui.js';
import {api} from './http.js';

const pageSize = 10;

export function initLibrary({context, select, isUnavailable, updateReader, changed}) {
  const dialog = $('#libraryDialog'), results = $('#libraryResults'), status = $('#libraryStatus');
  let query = '', offset = 0, books = [], listRequest = null, comparing = false;
  const details = new Map(), pending = new Map();
  const label = id => {
    const detail = details.get(id);
    if (!id || isUnavailable(id) || detail?.unavailable) return '资料已不可用';
    if (detail?.book) return bookLabel(detail.book);
    return detail?.message || '正在读取资料…';
  };

  // Reloading a chat stores no copies of titles, source text or versions in the browser.
  async function loadDetail(id) {
    const token = {};
    details.set(id,token);
    try {
      const book = await api('/library/'+encodeURIComponent(id));
      if (details.get(id) !== token) return;
      if (book.document_id !== id) {
        token.unavailable = true;
        token.message = '资料标识不一致';
      } else {
        token.book = book;
        if (pending.has(id)) pending.set(id, book);
      }
    } catch(error) {
      if (details.get(id) !== token) return;
      token.unavailable = error.code === 'LIBRARY_DOCUMENT_UNAVAILABLE';
      token.message = '资料 ' + id.slice(0,8) + ' · 版本未确认';
    }
    renderScope();
    if (dialog.open) renderSelection();
    changed?.();
  }
  function renderScope() {
    const {documentIds:ids, books:chosen, busy, awaitingRestore, comparing:compare} = context();
    const trigger = $('#openLibrary');
    trigger.disabled = busy;
    $('#retryVisitorConversation').hidden = !awaitingRestore || busy;
    for (const id of details.keys()) if (!ids?.includes(id)) details.delete(id);
    for (const book of chosen) details.set(book.document_id,{book});
    for (const id of ids || []) {
      if (id && !details.has(id) && !isUnavailable(id)) loadDetail(id);
    }
    const names = ids?.map(label) || [];
    const single = ids?.length === 1 ? ids[0] : null;
    const unavailable = ids?.some(id => !id || isUnavailable(id) || details.get(id)?.unavailable);
    const text = awaitingRestore ? (busy ? '正在恢复…' : '请重选资料') : unavailable ? '资料已不可用'
      : compare ? (ids.length === 2 ? '对比 2 份 PDF' : '选择两份 PDF')
      : single ? names[0] : ids?.length ? `已选 ${ids.length} 份资料` : '全部资料';
    const book = single && !awaitingRestore && !unavailable && details.get(single)?.book;
    const version = book?.document_version;
    $('#visitorScopeLabel').textContent = version ? book.title || book.original_filename : text;
    $('#scopeVersion').textContent = version ? '· ' + version : '';
    $('#scopeVersion').hidden = !version;
    trigger.title = names.join('\n') || text;
    trigger.dataset.selected = String(!!ids?.length);
    $('#selectedPair').hidden = !compare || !ids?.length;
    $('#selectedPair').textContent = compare ? names.map((name,i) => (i === 0 ? 'A　' : 'B　') + name).join('\n') : '';
    updateReader?.(single && !unavailable && !awaitingRestore ? single : null,text,busy);
  }

  function renderSelection() {
    const limit = comparing ? 2 : 20;
    $('#librarySelected').innerHTML = [...pending].map(([id,book],i) => {
      const name = book ? bookLabel(book) : label(id);
      return `<button type="button" data-unselect="${esc(id)}" aria-label="移除 ${esc(name)}">${comparing ? ['A','B'][i] + '　' : ''}${esc(name)}${icon('x')}</button>`;
    }).join('');
    $('#librarySelected').hidden = !pending.size;
    $('#libraryApply').disabled = !pending.size || (comparing && pending.size !== 2)
      || [...pending].some(([id,book]) => !id || !book || isUnavailable(id) || details.get(id)?.unavailable);
    $('#libraryApply').textContent = pending.size ? `使用选中的 ${pending.size} 份${comparing ? ' PDF' : '资料'}` : '使用所选资料';
    for (const button of results.querySelectorAll('[data-library-document]')) {
      const id = button.dataset.libraryDocument, selected = pending.has(id);
      button.setAttribute('aria-pressed',String(selected));
      button.disabled = isUnavailable(id) || (!selected && pending.size >= limit);
    }
  }

  async function loadPage(newOffset) {
    listRequest?.abort();
    const request = listRequest = new AbortController();
    books = [];
    results.innerHTML = '';
    $('#libraryPager').hidden = true;
    status.textContent = '正在读取资料…';
    const params = new URLSearchParams({q:query,limit:String(pageSize),offset:String(newOffset)});
    try {
      const page = await api('/library?' + params, {signal:request.signal});
      if (request !== listRequest || !dialog.open) return;
      const lastOffset = Math.max(0, Math.floor((page.total - 1) / pageSize) * pageSize);
      if (newOffset > lastOffset) { await loadPage(lastOffset); return; }
      offset = newOffset;
      books = page.items.filter(book => !comparing || !isStructuredDocument(book));
      let resolved = false;
      for (const book of books) {
        if (details.has(book.document_id) && !details.get(book.document_id)?.book) {
          details.set(book.document_id,{book});
          resolved = true;
        }
        if (pending.has(book.document_id)) pending.set(book.document_id,book);
      }
      if (resolved) { renderScope(); changed?.(); }
      results.innerHTML = books.map(book => {
        const meta = [book.original_filename !== book.title && book.original_filename,
          book.document_version && '版本 ' + book.document_version,
          book.page_count + (isStructuredDocument(book) ? ' 处' : ' 页'), book.document_id.slice(0,8)].filter(Boolean).join(' · ');
        return `<li><button type="button" class="library-book" data-library-document="${esc(book.document_id)}">
          ${fileBadge(book)}<span><strong>${esc(book.title)}</strong><small>${esc(meta)}</small></span>
          <span class="library-check">${icon('check')}</span></button></li>`;
      }).join('');
      const prefix = query ? '“' + query + '” · ' : '';
      status.textContent = page.total ? prefix + `资料 ${offset+1}–${offset+page.items.length} / ${page.total}${books.length ? '' : '　此页没有可对比的 PDF'}`
        : query ? '没有匹配的资料，试试其他名称。' : '请先添加一份可检索的资料。';
      $('#libraryPager').hidden = page.total <= pageSize;
      $('#libraryPrevious').disabled = offset === 0;
      $('#libraryNext').disabled = offset + page.items.length >= page.total;
      renderSelection();
    } catch {
      if (request === listRequest && dialog.open) status.textContent = '暂时无法读取资料，点击查找重试。';
    }
  }
  function choose(selected) {
    if (!select(selected)) { status.textContent = '当前无法切换，请重新选择资料。'; return; }
    dialog.close(); $('#questionInput').focus();
  }
  function open() {
    const current = context();
    if (current.busy || dialog.open) return;
    for (const id of current.documentIds || []) {
      if (details.get(id)?.message && !details.get(id)?.unavailable) loadDetail(id);
    }
    comparing = current.comparing;
    pending.clear();
    for (const id of current.documentIds || []) {
      if (id && !isUnavailable(id) && !details.get(id)?.unavailable) pending.set(id,details.get(id)?.book);
    }
    $('#libraryTitle').textContent = comparing ? '选择两份 PDF' : '选择资料';
    $('#libraryNotice').textContent = comparing ? '按选择顺序分为 A、B 两侧。只对比与问题相关的原文。'
      : current.hasConversation || current.awaitingRestore ? '更换范围会另开对话，已有问答留在历史中。' : '可跨页选择，最多选 20 份。';
    $('#libraryAll').hidden = comparing;
    $('#libraryAll').textContent = current.hasConversation && current.documentIds ? '另开对话，使用全部资料' : '使用全部资料';
    $('#libraryQuery').value = query = '';
    renderSelection(); dialog.showModal(); loadPage(0);
    $('#libraryQuery').focus();
  }
  $('#openLibrary').addEventListener('click',open);
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    listRequest?.abort(); listRequest = null; pending.clear();
  });
  $('#librarySearch').addEventListener('submit',event => {
    event.preventDefault(); query = $('#libraryQuery').value.trim(); loadPage(0);
  });
  $('#libraryPrevious').addEventListener('click', () => loadPage(Math.max(0, offset - pageSize)));
  $('#libraryNext').addEventListener('click', () => loadPage(offset + pageSize));
  $('#libraryAll').addEventListener('click', () => { if (!comparing) choose(null); });
  $('#libraryApply').addEventListener('click', () => {
    if ($('#libraryApply').disabled) return;
    choose([...pending.values()]);
  });
  $('#librarySelected').addEventListener('click',event => {
    const button = event.target.closest('[data-unselect]');
    if (button) { pending.delete(button.dataset.unselect); renderSelection(); }
  });
  results.addEventListener('click',event => {
    const button = event.target.closest('[data-library-document]');
    const book = books.find(item => item.document_id === button?.dataset.libraryDocument);
    if (!book || button.disabled) return;
    const id = book.document_id;
    if (!pending.delete(id) && pending.size < (comparing ? 2 : 20)) pending.set(id,book);
    renderSelection();
  });
  return {renderScope,open,label,
    isScopeUnavailable:id => details.get(id)?.unavailable === true,
    isLoading:id => !details.get(id)?.book && !details.get(id)?.message};

}
