import {$, esc} from './ui.js';
import {api} from './http.js';

export function initManualFind(openPage, canAsk, selectMatch) {
  const dialog = $('#manualFindDialog'), trigger = $('#openManualFind'), input = $('#manualFindQuery');
  const results = $('#manualFindResults'), status = $('#manualFindStatus'), more = $('#manualFindMore');
  let documentId = null, query = '', hits = [], nextPage = null, request = null;

  function resetResults() {
    request?.abort(); request = null;
    hits = []; nextPage = null;
    results.innerHTML = ''; status.textContent = ''; more.hidden = true;
  }

  function setScope(id, label = '', busy = false) {
    trigger.hidden = !id; trigger.disabled = busy;
    dialog.classList.toggle('can-ask-match', !!id && !!canAsk?.(id));
    if (documentId !== id) {
      resetResults(); input.value = '';
      if (dialog.open) dialog.close();
      documentId = id;
    }
    $('#manualFindBook').textContent = label;
  }

  async function load(afterPage) {
    request?.abort();
    const pending = request = new AbortController();
    more.hidden = true;
    status.textContent = '正在查找「' + query + '」…';
    const params = new URLSearchParams({q:query, after_page:String(afterPage)});
    try {
      const page = await api('/library/' + encodeURIComponent(documentId) + '/find?' + params, {signal:pending.signal});
      if (request !== pending || !dialog.open) return;
      const start = hits.length;
      hits.push(...page.items);
      results.insertAdjacentHTML('beforeend', page.items.map((hit, i) =>
        `<li><button type="button" class="library-book" data-find-hit="${start + i}"><strong>${esc(hit.source_label || '物理第 ' + hit.page_number + ' 页')} ↗</strong><small>${esc(hit.before)}<mark>${esc(hit.match)}</mark>${esc(hit.after)}</small></button><button type="button" class="text-button ask-found-passage" data-ask-hit="${start + i}" aria-label="就此处提问">就这处提问</button></li>`).join(''));
      nextPage = page.next_after_page;
      status.textContent = hits.length ? '「' + query + '」出现在下列 ' + hits.length + ' 个位置' + (nextPage === null ? '。' : '，还有更多。')
        : '这本手册的提取正文里没有找到「' + query + '」。可以试试面板上的拼写。';
      more.hidden = nextPage === null;
    } catch (error) {
      if (request !== pending || !dialog.open) return;
      const unavailable = error.code === 'LIBRARY_DOCUMENT_UNAVAILABLE';
      if (unavailable) resetResults();
      status.textContent = unavailable ? '这份资料暂不可用，请关闭查词并重新选择资料。' : '查找暂时失败，可以重试。';
      more.hidden = unavailable || nextPage === null;
    }
  }

  function open(id, term = '') {
    if (!id || id !== documentId || trigger.disabled) return;
    dialog.showModal();
    if (term) {
      resetResults(); input.value = query = term; load(0);
    }
    input.focus();
  }
  trigger.addEventListener('click', () => open(documentId));
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    request?.abort(); request = null;
    status.textContent = ''; more.hidden = nextPage === null;
  });
  $('#manualFindForm').addEventListener('submit', event => {
    event.preventDefault();
    query = input.value.trim();
    resetResults();
    if (query && documentId) load(0);
  });
  more.addEventListener('click', () => { if (nextPage !== null) load(nextPage); });
  results.addEventListener('click', event => {
    const button = event.target.closest('[data-find-hit],[data-ask-hit]');
    if (!button || !documentId) return;
    const hit = hits[Number(button.dataset.findHit ?? button.dataset.askHit)];
    if (!hit) return;
    if (button.dataset.askHit !== undefined) {
      const anchor = {document_id:documentId, page_number:hit.page_number, start_offset:hit.start_offset, match:hit.match};
      if (selectMatch?.(anchor, hit.before + hit.match + hit.after, hit.source_label)) { dialog.close(); $('#questionInput').focus(); }
    } else openPage({document_id:documentId, page_number:hit.page_number, start_offset:hit.start_offset, quote:hit.match}, button);
  });
  return {setScope, open};
}
