import {$, esc, isStructuredDocument} from './ui.js';
import {api} from './http.js';

const pageSize = 10;

function bookName(book) {
  return [book.title, book.original_filename !== book.title && book.original_filename, book.document_version]
    .filter(Boolean).join(' · ');
}

export function initLibrary({context, select, isUnavailable, updateReader}) {
  const dialog = $('#libraryDialog'), results = $('#libraryResults'), status = $('#libraryStatus');
  let query = '', offset = 0, books = [], listRequest = null, detail = null;

  function renderScope() {
    const {documentIds, document:chosen, busy, awaitingRestore} = context();
    $('#openLibrary').disabled = busy;
    $('#retryVisitorConversation').hidden = !awaitingRestore || busy;
    if (awaitingRestore) {
      updateReader?.(null);
      $('#visitorScopeLabel').textContent = busy ? '正在恢复上次对话…' : '上次对话的资料范围未能恢复，请重试或重新选择资料。';
      return;
    }
    const id = documentIds?.length === 1 ? documentIds[0] : null;
    if (detail?.id !== id) detail = null;
    let label = '全部资料';
    if (id) {
      // 会话只存范围 ID。恢复时读取这一份摘要，避免为了显示书名下载整份正文。
      if (!chosen && !detail && !isUnavailable(id)) {
        const pending = detail = {id};
        api('/library/' + encodeURIComponent(id)).then(book => {
          if (detail === pending) { detail.book = book; renderScope(); }
        }).catch(error => {
          if (detail !== pending) return;
          detail.unavailable = error.code === 'LIBRARY_DOCUMENT_UNAVAILABLE';
          detail.message = detail.unavailable ? '原选资料暂不可检索，请重新选择资料' : '书名暂未读取，可在目录核对';
          renderScope();
        });
      }
      const book = chosen || detail?.book;
      label = isUnavailable(id) ? '原选资料已撤下' : book ? bookName(book) : detail?.message || '正在读取所选资料…';
    } else if (documentIds?.length) label = '当前对话选定的 ' + documentIds.length + ' 份资料';
    $('#visitorScopeLabel').textContent = label;
    updateReader?.(id && !isUnavailable(id) && !detail?.unavailable ? id : null, label, busy);
  }

  async function loadPage(newOffset) {
    listRequest?.abort();
    const request = listRequest = new AbortController();
    books = [];
    results.innerHTML = '';
    $('#libraryPager').hidden = true;
    status.textContent = '正在读取资料目录…';
    const params = new URLSearchParams({q:query, limit:String(pageSize), offset:String(newOffset)});
    try {
      const page = await api('/library?' + params, {signal:request.signal});
      if (request !== listRequest || !dialog.open) return;
      // 翻页之间资料可能撤下，回到仍存在的末页；空集合保留在第一页。
      const lastOffset = Math.max(0, Math.floor((page.total - 1) / pageSize) * pageSize);
      if (newOffset > lastOffset) { await loadPage(lastOffset); return; }
      offset = newOffset;
      books = page.items;
      const {documentIds} = context();
      const selectedId = documentIds?.length === 1 ? documentIds[0] : null;
      results.innerHTML = books.map(book => {
        const meta = [book.original_filename !== book.title && book.original_filename,
          book.document_version && '版本 ' + book.document_version, book.page_count + (isStructuredDocument(book) ? ' 个正文位置' : ' 页')].filter(Boolean).join(' · ');
        return `<li><button type="button" class="library-book" data-library-document="${esc(book.document_id)}">
          <span><strong>${esc(book.title)}</strong><small>${esc(meta)}</small></span>
          <span class="library-pick">${selectedId === book.document_id ? '已选' : '选择'}</span></button></li>`;
      }).join('');
      if (page.total) {
        const prefix = query ? '查找“' + query + '” · ' : '';
        status.textContent = prefix + `第 ${offset + 1}–${offset + books.length} 份，共 ${page.total} 份`;
      } else {
        status.textContent = query ? '没有找到“' + query + '”，可以换个标题或文件名查找。' : '目前没有可提问的资料。';
      }
      $('#libraryPager').hidden = page.total <= pageSize;
      $('#libraryPrevious').disabled = offset === 0;
      $('#libraryNext').disabled = offset + books.length >= page.total;
    } catch {
      if (request === listRequest && dialog.open) status.textContent = '资料目录暂时无法读取。点击「查找」可重试。';
    }
  }

  function choose(book) {
    if (!select(book)) { status.textContent = '当前无法切换到这份资料，请稍后重新查找。'; return; }
    detail = null;
    dialog.close();
    $('#questionInput').focus();
  }

  $('#openLibrary').addEventListener('click', () => {
    const {hasConversation, awaitingRestore, busy, documentIds} = context();
    if (busy) return;
    $('#libraryNotice').textContent = hasConversation || awaitingRestore ? '更换资料会另开对话，原来的问答仍在历史中。' : '选定后，提问和追问都会在这份资料中查找。';
    $('#libraryAll').textContent = (hasConversation && documentIds) || awaitingRestore ? '另开对话，使用全部资料' : '使用全部资料';
    $('#libraryQuery').value = query = '';
    dialog.showModal();
    loadPage(0);
  });
  dialog.addEventListener('close', () => {
    if (dialog.open) return;
    listRequest?.abort(); listRequest = null;
  });
  $('#librarySearch').addEventListener('submit', event => {
    event.preventDefault();
    query = $('#libraryQuery').value.trim();
    loadPage(0);
  });
  $('#libraryPrevious').addEventListener('click', () => loadPage(Math.max(0, offset - pageSize)));
  $('#libraryNext').addEventListener('click', () => loadPage(offset + pageSize));
  $('#libraryAll').addEventListener('click', () => choose(null));
  results.addEventListener('click', event => {
    const button = event.target.closest('[data-library-document]');
    const book = books.find(item => item.document_id === button?.dataset.libraryDocument);
    if (book) choose(book);
  });
  return {
    renderScope,
    isScopeUnavailable: id => detail?.id === id && detail.unavailable === true,
  };
}
