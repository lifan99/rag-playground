import {$, esc, toast, docTitle, bookInfo, fileBadge, isStructuredDocument, removeFavorite} from './ui.js';
import {api, jsonPost} from './http.js';
import * as indexJobs from './indexing-jobs.js';
import {createPageMatchCursor, locateQuote} from './citation-location.js';

// 列表、原文与知识库写操作由本模块拥有；问答/模型状态通过窄回调读取。
let records = [], total = 0, offset = 0, statusFilter = '', search = '';
let health = null, listError = '', loading = false, uploading = false, listSequence = 0;
let articleSequence = 0, activeArticleId = null, confirmingDeletion = false;
let activeArticleRequest = null, pageMatchCursor = null;
let retrievalStatus = null, retrievalError = '', preparing = false, retrievalSequence = 0;
let replayUploadId = null, lastUploadId = null, uploadedBook = null;
const busyIndexes = new Set(), busyDeletes = new Set(), deletedDocuments = new Set(), deleteRetries = new Map();
let hooks;
export function state() {
  return {records, total, health, firstPage:offset === 0 && !statusFilter, loading, uploading, preparing, confirmingDeletion,
    indexing: busyIndexes.size > 0, deleting: busyDeletes.size > 0, busyDeletes, deleteRetries,
    retrieval: retrievalStatus, backgroundIndexing: indexJobs.state().active};
}
export const isUnavailable = ident => deletedDocuments.has(ident);
function changed() {
  if (uploadedBook && $('#importDialog').open) {
    const waiting = !hooks.can('queryInputs');
    $('#useUpload').hidden = waiting;
    $('#importFeedback').textContent = waiting ? '正在确认索引状态…' : '已可检索 · ' + uploadedBook.original_filename;
    $('#importFeedback').dataset.state = 'success';
  }
  hooks.changed();
}
function listChanged() {
  hooks.listChanged(records);
  if (lastUploadId) {
    const record = records.find(doc => doc.document_id === lastUploadId);
    if (record?.queryable) showReadyUpload(record);
  }
}
function showReadyUpload(record) {
  if (!record?.queryable || record.document_id !== lastUploadId || isUnavailable(lastUploadId)) return;
  uploadedBook = bookInfo(record);
}
function resetUpload() {
  lastUploadId = null;
  uploadedBook = null;
  $('#useUpload').hidden = true;
  $('#importFeedback').textContent = '';
}
function clearMetadata() {
  $('#sourceUrl').value = '';
  $('#documentVersion').value = '';
  $('#sourceFields').open = false;
}

function renderRetrieval() {
  const status = $('#retrievalStatus'), value = retrievalStatus?.vector.state;
  const messages = {model_not_configured:'本地向量模型未配置。请按启动说明配置本地模型目录；词法仍可用。',model_unavailable:'本地向量模型加载失败。请检查启动日志；词法仍可用。',index_missing:'当前索引尚无向量。可显式重建，词法仍可用。',unavailable:'当前向量索引不可用，请查看错误并重新构建。',ready:'向量索引已就绪，可选择向量或混合检索。'};
  let message = retrievalError || messages[value] || '正在读取检索状态…';
  if (retrievalStatus?.vector.error_code) message += ' [' + retrievalStatus.vector.error_code + ']';
  if (preparing) message = '正在重建索引，请等待完成后再查询或修改文档。';
  status.textContent = message;
  status.dataset.state = retrievalError ? 'unknown' : value || 'unknown';
}
export async function refreshRetrieval() {
  const previous = retrievalStatus?.vector.state;
  const sequence = ++retrievalSequence;
  try {
    const value = await api('/retrieval/status');
    if (sequence !== retrievalSequence) return;
    retrievalStatus = value; retrievalError = '';
  } catch(error) {
    if (sequence !== retrievalSequence) return;
    retrievalStatus = null; retrievalError = '检索状态未确认：' + error.message;
  }
  if (previous !== retrievalStatus?.vector.state && records.some(d => !d.queryable)) renderDocuments();
  renderRetrieval(); changed();
}
function invalidateReads() {
  // 已开始的列表/向量读取可能来自写操作之前，不能在写完后恢复旧摘要。
  listSequence++; retrievalSequence++;
  loading = false;
}
async function prepareRetrieval() {
  if (!hooks.can('prepare')) return;
  preparing = true; invalidateReads();
  $('#prepareDialog').close(); renderRetrieval(); changed();
  try {
    const result = await api('/retrieval/index', jsonPost({chunking:$('#prepareChunking').value}));
    toast('索引已更新：' + result.index_id.slice(0,8));
  } catch(error) { toast('重建结果请以服务端状态为准：' + (error.code ? '[' + error.code + '] ' : '') + error.message); }
  finally { preparing = false; invalidateReads(); await loadDocuments(); }
}
function statusLabel(d) {
  if (d.error?.code === 'DELETE_PENDING') return '删除待完成';
  if (d.status === 'needs_review') return '原件已保存 · 待复核';
  if (d.status === 'failed') return '处理失败';
  if (d.status === 'received') return '处理未完成';
  return ({not_indexed: '已解析 · 待索引', indexing: '索引建立中', ready: '可检索', failed: '已解析 · 索引失败'})[d.index_status] || '已解析';
}
export async function loadDocuments(adjustPage = true) {
  // 翻页、筛选和手动刷新共用读取序号，只有最新一次请求能替换列表或结束加载状态。
  const sequence = ++listSequence; loading = true; listError = ''; renderDocuments(); changed();
  try {
    const [documentsRead, healthRead] = await Promise.allSettled([api(`/documents?limit=20&offset=${offset}${statusFilter ? '&status=' + statusFilter : ''}`), api('/health')]);
    if (sequence !== listSequence) return;
    if (healthRead.status === 'fulfilled') {
      health = healthRead.value;
      $('#fileInput').accept = supportedFormats().join(',');
      indexJobs.configureJobs(health.jobs || {enabled:false});
    } else health = null;
    if (documentsRead.status === 'rejected') throw documentsRead.reason;
    const listing = documentsRead.value;
    if (adjustPage !== false && offset > 0 && offset >= listing.total) {
      offset = listing.total ? Math.floor((listing.total - 1) / 20) * 20 : 0;
      await loadDocuments(false); return;
    }
    records = listing.items; total = listing.total;
  } catch (error) { if (sequence !== listSequence) return; listError = error.message; }
  finally { if (sequence === listSequence) { loading = false; renderDocuments(); listChanged(); changed(); await refreshRetrieval(); } }
}
function documentDescription(d) {
  if (d.error?.message || d.index_error) return d.error?.message || d.index_error;
  if (d.summary.page_count == null) return '等待处理完成';
  const structured = isStructuredDocument(d);
  const parts = [d.summary.page_count + (structured ? ' 个正文位置' : ' 页')];
  if (d.summary.text_length != null) parts.push(d.summary.text_length + ' 字符');
  const counts = d.metadata?.quality_counts || {};
  if (counts.needs_ocr) parts.push(counts.needs_ocr + (structured ? ' 处待 OCR' : ' 页待 OCR'));
  if (counts.review) parts.push(counts.review + ' 处待复核');
  if (counts.no_text) parts.push(counts.no_text + ' 处无可提取文字');
  return parts.join(' · ');
}
function documentRow(doc) {
  const id = esc(doc.document_id), title = esc(docTitle(doc));
  const failed = doc.status === 'failed' || doc.index_status === 'failed';
  let action = '';
  if (doc.queryable) {
    action = `<button class="text-button" data-ask-book="${id}">提问</button>`;
  } else if (doc.status === 'parsed') {
    const busy = busyIndexes.has(doc.document_id) || doc.index_status === 'indexing';
    action = ['ready','unavailable'].includes(retrievalStatus?.vector.state)
      ? '<button class="text-button" data-open-retrieval>重建索引</button>'
      : `<button class="text-button" data-index="${id}" ${busy ? 'disabled' : ''}>${doc.index_status === 'failed' ? '重试索引' : '建立索引'}</button>`;
  } else if (doc.status === 'failed' && doc.error?.code !== 'DELETE_PENDING') {
    action = '<button class="text-button" data-upload>重新上传</button>';
  }
  return `<article class="document-row">${fileBadge(bookInfo(doc))}
    <div class="doc-summary">
      <button class="doc-title" data-doc="${id}">${title}</button>
      <p class="doc-description">${esc(documentDescription(doc))}</p>
      <div class="doc-meta">
        <span class="doc-category ${failed ? 'state-error' : ''}">${statusLabel(doc)}</span>
        <span>版本 ${esc(doc.provenance.document_version || '未提供')}</span>
      </div>
    </div>
    <div class="doc-row-actions">${action}
      <button class="text-button" data-delete="${id}" aria-label="删除 ${title}">删除</button>
    </div>
  </article>`;
}
function renderDocuments() {
  $('#categoryTabs').innerHTML = [['','全部'],['parsed','已解析'],['needs_review','待复核'],['received','处理中'],['failed','处理失败']].map(([value,label]) => `<button data-status-filter="${value}" class="${statusFilter === value ? 'active' : ''}" aria-pressed="${statusFilter === value}">${label}</button>`).join('');
  $('#documentTotal').textContent = total;
  $('#documentSubtitle').textContent = health?.deletion?.pending ? `删除待清理 ${health.deletion.pending} 条；请在全部或处理失败列表重试清理。`
    : indexJobs.state().durableImports ? '上传解析后保存索引意图，由本地服务投递；可在上传回执中核对。'
    : indexJobs.state().enabled ? '上传并解析后提交后台词法索引任务。' : '上传后自动解析并建立词法索引。';
  renderImportMode();
  const empty = (title, message) => `<div class="empty-state"><strong>${esc(title)}</strong>${esc(message)}</div>`;
  if (loading) $('#documentList').innerHTML = empty('正在加载文档…', '正在读取本地服务中的记录。');
  else if (listError) $('#documentList').innerHTML = empty('文档加载失败', listError) + '<div class="retry-row"><button class="secondary-button" data-refresh>重新加载</button></div>';
  else {
    const shown = records.filter(d => !search || [docTitle(d),d.summary.original_filename,d.provenance?.document_version]
      .some(field => field?.toLowerCase().includes(search.toLowerCase())));
    $('#documentList').innerHTML = shown.length ? shown.map(documentRow).join('') : empty('没有匹配的文档', '可切换状态、清除筛选或导入资料。');
  }
  $('#listCount').textContent = loading ? '加载中' : listError ? '状态未确认' : `第 ${total ? offset + 1 : 0}–${Math.min(offset + records.length,total)} 条 / ${total} 条`;
  $('#pager').innerHTML = `<button class="text-button" data-page="-1" ${offset === 0 || loading ? 'disabled' : ''}>上一页</button><button class="text-button" data-page="1" ${offset + 20 >= total || loading ? 'disabled' : ''}>下一页</button>`;
  for (const [ident, retry] of deleteRetries) {
    if (!$('#documentList').querySelector(`[data-delete="${ident}"]`)) {
      $('#documentList').insertAdjacentHTML('beforeend', `<div class="empty-state state-error" role="status"><strong>删除待重试：${esc(retry.doc.summary.original_filename)}</strong><p>${esc(retry.message)}</p><button class="secondary-button" data-delete="${ident}">重试删除</button></div>`);
    }
  }
  changed();
}
function renderMatchControls(cursor) {
  pageMatchCursor = cursor;
  $('#pageMatchTools').hidden = !cursor;
  if (!cursor) {
    $('#previousPageMatch').onclick = null;
    $('#nextPageMatch').onclick = null;
    return;
  }
  const {ordinal,total} = cursor.current;
  $('#pageMatchCount').textContent = '当前正文第 ' + ordinal + ' / ' + total + ' 处';
  $('#previousPageMatch').disabled = ordinal === 1;
  $('#nextPageMatch').disabled = ordinal === total;
}

function markedPageText(text, location) {
  return esc(text.slice(0,location.start))
    + `<mark id="citationHighlight" class="citation-highlight" tabindex="-1">${esc(text.slice(location.start,location.end))}</mark>`
    + esc(text.slice(location.end));
}

export function currentPageSelection() {
  if (!pageMatchCursor || !activeArticleRequest) return null;
  const hit = pageMatchCursor.current;
  return {anchor:{document_id:activeArticleRequest.ident, page_number:activeArticleRequest.pageNumber,
    start_offset:hit.start_offset, match:hit.quote}, preview:pageMatchCursor.preview, ...(activeArticleRequest.sourceLabel && {sourceLabel:activeArticleRequest.sourceLabel})};
}

function originalCells(unit) {
  if (!unit?.cells?.length) return '';
  const rows = unit.cells.map(cell => {
    const columns = cell.column_span > 1 ? cell.column + '–' + (cell.column + cell.column_span - 1) : cell.column;
    return `<tr><th scope="row">${esc(columns)}</th><td>${esc(cell.header)}</td><td>${esc(cell.value)}</td></tr>`;
  }).join('');
  return `<details><summary>核对单元格</summary><div class="comparison-table-wrap"><table class="comparison-table"><caption>${esc(unit.label)}</caption><thead><tr><th scope="col">原表列号</th><th scope="col">对应表头</th><th scope="col">原值</th></tr></thead><tbody>${rows}</tbody></table></div></details>`;
}

function pageQualityMessage(page) {
  const unit = page.source_unit;
  if (!isStructuredDocument(page.document) && unit?.quality === 'review' && !page.text && unit.preview_text) {
    if (unit.reason === 'unbound_table_columns') return '本页未纳入索引。请打开原 PDF，核对每个数值对应的列头。';
    if (unit.reason === 'replacement_character') return '提取文字含替换字符，本页未纳入索引。请打开原 PDF 核对。';
  }
  return {
    needs_ocr:'此处包含待识别的图像。请打开原件核对。',
    review:'此处的提取结果需要复核。请对照原件确认。',
    no_text:'此处未提取到文字。',
  }[unit?.quality];
}

export async function openArticle(ident, pageNumber = 1, citation = null) {
  renderMatchControls(null);
  activeArticleId = ident;
  // Keep retry context in memory; ordinary page navigation starts without a quote.
  citation = citation ? {citation_id:citation.citation_id, quote:citation.quote,
    start_offset:citation.start_offset, end_offset:citation.end_offset} : null;
  activeArticleRequest = {ident, pageNumber, citation};
  // 换页或关闭弹窗都会使旧读取失效，防止迟到页文本覆盖当前页面及引用定位。
  const sequence = ++articleSequence, dialog = $('#articleDialog');
  if (!dialog.open) {
    $('#articleReturnLabel').textContent = citation ? $('#articleReturnLabel').textContent : '关闭原文';
    dialog.showModal();
  }
  $('#articleContent').innerHTML = '<div class="article-body" role="status">正在读取原文…</div>';
  if (deletedDocuments.has(ident)) { invalidateDocument(ident); return; }
  try {
    // 页响应包含文档摘要。正常读页只取这一页，避免每翻一页都传输整本手册的正文。
    const path = '/documents/' + encodeURIComponent(ident);
    const page = await api(path + '/pages/' + pageNumber).catch(async error => {
      if (sequence !== articleSequence || error.code !== 'DOCUMENT_NOT_PARSED') throw error;
      const document = await api(path);
      if (document.status === 'parsed') throw error;
      return {document};
    });
    if (sequence !== articleSequence) return;
    const d = page.document;
    if (!['parsed','needs_review'].includes(d.status)) { $('#articleContent').innerHTML = `<div class="article-body"><h1>${esc(docTitle(d))}</h1><p>${esc(d.error?.message || '文档处理尚未完成，请刷新状态。')}</p><button class="secondary-button" data-upload>重新上传资料</button></div>`; return; }
    const structured = isStructuredDocument(d);
    const copies = d.provenance.same_bytes_other_documents;
    const unit = page.source_unit;
    const position = structured ? (unit?.label || '正文位置 ' + pageNumber) : '物理第 ' + pageNumber + ' / ' + d.summary.page_count + ' 页';
    activeArticleRequest.sourceLabel = structured ? position : '';
    const qualityMessage = pageQualityMessage(page);
    const wordMatch = Number.isInteger(citation?.start_offset) && citation.end_offset === undefined;
    const cursor = wordMatch ? createPageMatchCursor(page.text, citation.start_offset, citation.quote) : null;
    const location = wordMatch ? cursor?.current || {status:'missing',start:null,end:null}
      : citation ? locateQuote(page.text, citation.quote, citation.start_offset, citation.end_offset) : null;
    let pageText = esc(page.text || unit?.preview_text || '此处没有可显示的提取文字。');
    let locationNote = '';
    if (location) {
      const messages = {
        position:'已标出当前选中的原词。可用上一处或下一处核对同一段提取正文中的其他位置。',
        span:'引用 [' + citation.citation_id + '] 已按原文位置核对并标出。',
        unique:`引用 [${citation.citation_id}] 已在提取正文中唯一匹配并标出。`,
        multiple:'正文中存在多处相同的引用片段，无法唯一定位。请对照全文或原件核对。',
        missing:wordMatch ? '原词位置无法核对，请重新查词。' : '正文中未找到完全相同的引用片段，无法唯一定位。请对照全文或原件核对。',
        empty:'引用片段为空，无法唯一定位。请对照全文或原件核对。',
      };
      locationNote = `<p class="citation-location-note" role="status" data-citation-location="${location.status}">${esc(messages[location.status])}</p>`;
      if (location.start !== null) {
        pageText = markedPageText(page.text, location);
      }
    }
    $('#articleContent').innerHTML = `<article class="article-body"><h1>${esc(docTitle(d))}</h1><p class="article-details">${esc(position)} · 版本 ${esc(d.provenance.document_version || '未提供')}${copies > 0 ? `<br>另有 ${copies} 条文档记录的原件字节完全相同。` : ''}</p><div class="page-controls"><button class="secondary-button" data-doc="${ident}" data-source-page="${pageNumber - 1}" ${pageNumber <= 1 ? 'disabled' : ''}>${structured ? '上一处' : '上一页'}</button><button class="secondary-button" data-doc="${ident}" data-source-page="${pageNumber + 1}" ${pageNumber >= d.summary.page_count ? 'disabled' : ''}>${structured ? '下一处' : '下一页'}</button><a class="secondary-button" href="/documents/${encodeURIComponent(ident)}/file${structured ? '' : '#page=' + pageNumber}" ${structured ? 'download' : 'target="_blank" rel="noopener noreferrer"'}>${structured ? '下载原件' : '打开原 PDF ↗'}</a></div>${qualityMessage ? '<p role="status">' + esc(qualityMessage) + '</p>' : ''}${locationNote}<pre class="page-text">${pageText}</pre>${originalCells(unit)}</article>`;
    renderMatchControls(cursor);
    if (cursor) {
      // 这两个处理器只持有当前请求的页文本；切页、关闭或撤下资料时撤销。
      const move = direction => {
        if (pageMatchCursor !== cursor || !cursor.move(direction)) return;
        const previousFocus = document.activeElement;
        renderMatchControls(cursor);
        if (previousFocus === $('#nextPageMatch') && previousFocus.disabled) $('#previousPageMatch').focus({preventScroll:true});
        if (previousFocus === $('#previousPageMatch') && previousFocus.disabled) $('#nextPageMatch').focus({preventScroll:true});
        $('#articleContent .page-text').innerHTML = markedPageText(page.text, cursor.current);
        $('#citationHighlight').scrollIntoView({block:'center'});
      };
      $('#previousPageMatch').onclick = () => move(-1);
      $('#nextPageMatch').onclick = () => move(1);
    }
    dialog.scrollTop = 0; changed();
    if (location && location.start !== null && sequence === articleSequence && dialog.open) {
      const highlight = $('#citationHighlight');
      highlight.scrollIntoView({block:'center'});
      highlight.focus({preventScroll:true});
    }
  } catch(error) {
    if(sequence !== articleSequence) return;
    if (error.code === 'PAGE_NOT_FOUND') {
      $('#articleContent').innerHTML = `<div class="article-body state-error" data-page-error="PAGE_NOT_FOUND"><h2>来源位置不可用</h2><p>未找到来源位置 ${esc(pageNumber)}。可重试或打开文档开头。</p><p>${esc(error.message)}</p><div class="page-controls"><button class="secondary-button" data-retry-article>重新加载此页</button><button class="secondary-button" data-doc="${esc(ident)}" data-source-page="1">查看开头</button></div></div>`;
      return;
    }
    if (error.status === 410 || error.code === 'DOCUMENT_NOT_FOUND') { invalidateDocument(ident); return; }
    $('#articleContent').innerHTML = `<div class="article-body state-error"><h2>原文加载失败</h2><p>${esc(error.message)}</p><button class="secondary-button" data-retry-article>重新加载</button></div>`;
  }
}

export function invalidateDocument(ident) {
  deletedDocuments.add(ident);
  if (lastUploadId === ident) resetUpload();
  if (activeArticleId === ident) {
    renderMatchControls(null);
    articleSequence++;
    activeArticleRequest = null;
    $('#articleContent').innerHTML = '<div class="article-body state-error"><h2>原文不可用</h2><p>文档已删除或删除待完成，不能继续查看原文。</p></div>';
  }
  hooks.unavailable(ident);
}
function confirmDeletion(doc) {
  const dialog = $('#deleteDialog'), previous = document.activeElement;
  $('#deleteFilename').textContent = doc.summary.original_filename;
  $('#deleteUuid').textContent = doc.document_id;
  $('#deleteConfirm').disabled = false; dialog.returnValue = 'cancel';
  return new Promise(resolve => {
    dialog.addEventListener('close', () => { if (previous?.isConnected) previous.focus(); resolve(dialog.returnValue === 'delete'); }, {once:true});
    dialog.showModal(); $('#deleteCancel').focus();
  });
}
function applyDeletionState(ident, doc, complete) {
  invalidateDocument(ident);
  removeFavorite(ident);
  if (complete) {
    deleteRetries.delete(ident); records = records.filter(d => d.document_id !== ident);
  } else {
    const message = '已从知识库移除，文件或轨迹清理尚未完成。请重试清理。';
    const summary = {...doc, status:'failed', index_status:'failed', queryable:false, metadata:null,
      provenance:{source_url:null,document_version:null}, error:{code:'DELETE_PENDING',message}};
    deleteRetries.set(ident, {doc:summary, message});
    records = records.map(d => d.document_id === ident ? summary : d);
  }
  listChanged();
  const message = complete ? '文档及关联服务器轨迹已删除。' : '已从知识库移除，文件或轨迹清理尚未完成。';
  toast(message);
}
async function deleteDocument(ident) {
  if (busyDeletes.size || confirmingDeletion) return;
  if (!health?.deletion?.supported) { toast('后端尚未加载删除功能，需先重启服务。'); return; }
  if (!hooks.can('delete')) { toast('正在处理文档或查询，请完成后再删除。'); return; }
  const doc = records.find(d => d.document_id === ident) || deleteRetries.get(ident)?.doc;
  if (!doc) { toast('当前列表没有该文档，请刷新后重试。'); return; }
  confirmingDeletion = true; changed();
  let confirmed;
  try { confirmed = await confirmDeletion(doc); }
  finally { confirmingDeletion = false; changed(); }
  if (!confirmed) return;
  busyDeletes.add(ident); invalidateReads(); renderDocuments();
  try {
    await api(`/documents/${encodeURIComponent(ident)}`, {method:'DELETE', headers:{'Content-Type':'application/json'}, body:'{}'});
    applyDeletionState(ident, doc, true);
  } catch(error) {
    if (error.code === 'DELETE_PENDING') applyDeletionState(ident, doc, false);
    else if (error.code === 'DOCUMENT_BUSY' || error.status === 422 || error.status === 415 || error.status === 403) {
      deleteRetries.set(ident, {doc, message:error.message}); toast(error.message);
    } else {
      try {
        const status = await api(`/document-deletions/${encodeURIComponent(ident)}`);
        applyDeletionState(ident, doc, status.state === 'complete');
      } catch(checkError) {
        const message = checkError.status === 404 ? '删除结果尚未确认，目前没有已接受的删除记录；请稍后核对或手动重试。' : '删除结果未确认，状态核对暂时失败；保留此 UUID 后重试核对或清理。';
        deleteRetries.set(ident, {doc, message}); toast(message);
      }
    }
  } finally { busyDeletes.delete(ident); invalidateReads(); await loadDocuments(); }
}
function renderImportMode() {
  const current = indexJobs.state(), replay = !!replayUploadId;
  $('#importTitle').textContent = replay ? '核对原上传请求' : '添加资料';
  const vector = ['ready','unavailable'].includes(retrievalStatus?.vector.state);
  $('#importIntro').textContent = replay
    ? '重新选择同一原件，填写与首次请求一致的来源和版本。已有回执不会重复解析。'
    : vector ? '会保留已有向量索引。新资料解析后，请在检索设置中重建索引。'
    : '选好文件即上传到本机，自动解析并建立索引。';
  $('#importModeNote').hidden = !current.enabled && !replay;
  $('#importModeNote').textContent = replay ? '使用原请求 ID 核对上传，避免重复保存。'
    : current.durableImports ? '请等待上传回执。服务端会继续投递索引任务，可从资料库查看进度。'
    : '请等到后台任务被接受再关闭页面，可从资料库查看进度。';
  if ($('#importRequestId')) { $('#importRequestId').hidden = !replay; $('#importRequestId').textContent = replay ? '原上传请求 ID：' + replayUploadId : ''; }
  if ($('#importNewUpload')) { $('#importNewUpload').hidden = !replay; $('#importNewUpload').disabled = uploading; }
}
export function openImport(options = {}) {
  if ($('#articleDialog').open) $('#articleDialog').close();
  if (!uploading) {
    if (Object.hasOwn(options, 'requestId')) replayUploadId = options.requestId;
    else if (!replayUploadId) {
      const current = indexJobs.state(), known = new Set(current.uploads.map(receipt => receipt.request_id));
      replayUploadId = [...current.uploadRequests].filter(id => !known.has(id)).at(-1) || null;
    }
    resetUpload();
    if (!replayUploadId) clearMetadata();
    else $('#sourceFields').open = true;
  }
  renderImportMode();
  if (!$('#importDialog').open) $('#importDialog').showModal();
}
function confirmLexicalIndex(action) {
  return window.confirm(action + '并尝试建立索引？已有向量索引时会保留原索引，新资料可在检索设置中重建后加入。');
}
async function indexDocument(ident, {feedback = null, confirmed = false} = {}) {
  if (indexJobs.state().active) { toast('已有索引任务正在等待或执行，请在任务面板查看进度。'); return; }
  if (preparing) { toast('正在重建索引，请完成后再操作。'); return; }
  if (busyDeletes.size || confirmingDeletion) { toast('正在确认或执行删除，请稍后重试索引。'); return; }
  if (busyIndexes.size) return;
  if (!confirmed && !confirmLexicalIndex('为此文档重新切块')) return;
  busyIndexes.add(ident); invalidateReads(); renderDocuments(); renderRetrieval(); changed();
  try {
    if (indexJobs.state().enabled) {
      // 后台接口只确认任务接受；索引是否完成，要由任务回执和后续文档、检索状态分别确认。
      const job = await indexJobs.enqueueIndex(ident, {confirmed:true});
      const message = job ? '文档已保存，索引任务已接受。可关闭页面；进度和结果请在资料库的索引任务中核对。'
        : '文档已保存，但索引任务提交结果未确认。请在索引任务中刷新核对或用原任务 ID 重新提交。';
      if (feedback) { feedback.textContent = message; feedback.dataset.state = job ? 'success' : 'error'; }
      else toast(message);
      return;
    }
    const indexed = await api(`/documents/${ident}/index`, jsonPost({}));
    await refreshRetrieval();
    renderRetrieval(); changed();
    if (feedback) {
      feedback.textContent = '已保存，请在资料库核对索引状态。';
      feedback.dataset.state = 'success';
      showReadyUpload(indexed);
    }
    else toast('文档的词法索引已就绪。');
  } catch(error) {
    if (!feedback) toast(error.message);
    else {
      const action = error.code === 'VECTOR_INDEX_PRESERVED'
        ? '<button class="secondary-button" data-open-retrieval>检索设置</button>'
        : `<button class="secondary-button" data-index="${esc(ident)}">重试索引</button>`;
      feedback.innerHTML = `资料已保存，索引尚未就绪。${esc(error.message)} ${action}`;
      feedback.dataset.state = 'error';
    }
  }
  finally { busyIndexes.delete(ident); invalidateReads(); await loadDocuments(); }
}
function supportedFormats() {
  return health?.formats || ['.pdf', '.docx'];
}
async function importFiles(files, dropped = false) {
  if (indexJobs.state().active) { toast('请先等待当前索引任务完成，或取消尚未执行的任务。'); return; }
  if (preparing) { toast('正在重建索引，请完成后再上传。'); return; }
  if (uploading || !files.length) return;
  resetUpload();
  const feedback = $('#importFeedback'); feedback.dataset.state = 'error';
  if (files.length !== 1) { feedback.textContent = '每次只上传一个文件。'; return; }
  const file = files[0];
  if (!supportedFormats().some(suffix => file.name.toLowerCase().endsWith(suffix))) {
    feedback.textContent = '请选择以下格式：' + supportedFormats().join('、'); return;
  }
  if (file.size > (health?.max_file_bytes || 10 * 1024 * 1024)) {feedback.textContent = '文件超过 10 MiB。'; return;}
  const confirmUpload = dropped || replayUploadId || indexJobs.state().durableImports || ['ready','unavailable'].includes(retrievalStatus?.vector.state);
  if (confirmUpload && !confirmLexicalIndex(replayUploadId ? '使用原上传请求 ID 重放此文件 ' : '上传此文件 ')) { $('#fileInput').value = ''; feedback.textContent = '已取消，未上传或修改索引。'; feedback.dataset.state = 'cancelled'; return; }
  $('#sourceUrl').disabled = $('#documentVersion').disabled = true;
  uploading = true; invalidateReads(); renderRetrieval(); changed(); $('#fileInput').disabled = true; $('#importDialog').querySelectorAll('[data-close]').forEach(e=>e.disabled=true);
  // 这是上传及服务端解析的阶段提示，不是字节进度；收到响应前不能宣告解析成功。
  feedback.textContent = '正在上传并解析文件…'; feedback.dataset.state = 'loading';
  const body = new FormData(); body.append('file',file); body.append('source_url',$('#sourceUrl').value.trim()); body.append('document_version',$('#documentVersion').value.trim());
  try {
    if (indexJobs.state().durableImports || replayUploadId) {
      const receipt = await indexJobs.uploadImport(body, {requestId:replayUploadId, confirmed:true});
      const current = indexJobs.state(), id = receipt?.request_id || current.lastUploadRequestId || replayUploadId;
      // 回执分别描述解析和投递状态；收到回执并不意味着文档已完成索引、可以检索。
      if (receipt) {
        lastUploadId = receipt.document_id;
        clearMetadata();
        feedback.textContent = current.uploadIssues.get(id) || indexJobs.uploadMessage(receipt);
        feedback.dataset.state = ['failed','interrupted','deleted'].includes(receipt.upload_state)
          || ['uncertain','blocked'].includes(receipt.dispatch_state) ? 'error' : 'success';
        replayUploadId = null;
        showReadyUpload(records.find(d => d.document_id === lastUploadId));
      } else {
        replayUploadId = id;
        feedback.textContent = (current.uploadIssues.get(id) || '上传结果未确认。请在上传回执中刷新核对；明确重放时需重新选择原件，并沿用原请求 ID。')
          + (id ? ' 上传请求 ID：' + id : '');
        feedback.dataset.state = 'error';
        await loadDocuments();
      }
      renderImportMode(); return;
    }
    // 普通上传先确认解析保存，再另发索引请求；第二步失败时不能把已保存的文档 当作上传失败。
    const doc = await api('/documents',{method:'POST',body});
    lastUploadId = doc.document_id;
    clearMetadata();
    if (doc.status === 'needs_review') {
      feedback.textContent = '原件已保存，暂无可索引正文。请在资料库打开文档核对来源。';
      feedback.dataset.state = 'success';
      await loadDocuments();
      return;
    }
    feedback.textContent = `已解析并保存 ${doc.summary.page_count}${isStructuredDocument(doc) ? ' 个正文位置' : ' 页'}。${indexJobs.state().enabled ? '正在提交索引任务…' : '正在建立检索索引…'}`;
    await indexDocument(doc.document_id, {feedback, confirmed: true});
  } catch(error) {feedback.textContent = error.message + (error.documentId ? ` 文档 ID：${error.documentId}。可在列表查询状态或重新上传。` : ''); feedback.dataset.state = 'error'; await loadDocuments();}
  finally {uploading = false; $('#sourceUrl').disabled = $('#documentVersion').disabled = false; $('#fileInput').disabled = false; $('#fileInput').value = ''; $('#importDialog').querySelectorAll('[data-close]').forEach(e=>e.disabled=false); renderImportMode(); renderRetrieval(); changed();}
}

export function initDocuments(callbacks) {
  hooks = callbacks;
  indexJobs.initIndexJobs({changed, confirm:confirmLexicalIndex,
    canSubmit:() => !preparing && !busyDeletes.size && !confirmingDeletion,
    replayUpload:id => openImport({requestId:id}),
    refreshCurrent:async () => { invalidateReads(); await loadDocuments(); }});
  $('#refreshRetrieval').addEventListener('click', refreshRetrieval);
  $('#prepareRetrieval').addEventListener('click', () => { $('#prepareChunking').value='fixed900'; $('#prepareDialog').showModal(); });
  $('#confirmPreparation').addEventListener('click', prepareRetrieval);
  $('#importBtn').addEventListener('click', openImport);
  $('#importNewUpload')?.addEventListener('click', () => {
    if (uploading || !window.confirm('原上传不会被取消，可能已经保存。使用新请求 ID 可能创建重复文档。确认要明确开始一次新上传吗？')) return;
    replayUploadId = null; clearMetadata(); resetUpload(); $('#fileInput').value = ''; $('#importFeedback').textContent = '已切换为新上传；选择文件后仍需确认。'; renderImportMode();
  });
  $('#useUpload').addEventListener('click', () => {
    if (!uploading && uploadedBook && !isUnavailable(uploadedBook.document_id)) {
      $('#importDialog').close();
      hooks.useBook(uploadedBook);
    }
  });
  const chat = $('#askView');
  chat.addEventListener('dragover', event => {
    if (!event.dataTransfer.types.includes('Files')) return;
    event.preventDefault();
    $('#fileOverlay').hidden = !hooks.can('import');
  });
  chat.addEventListener('dragleave', event => {
    if (!chat.contains(event.relatedTarget)) $('#fileOverlay').hidden = true;
  });
  chat.addEventListener('drop', event => {
    event.preventDefault();
    $('#fileOverlay').hidden = true;
    if (!hooks.can('import') || !event.dataTransfer.files.length) return;
    openImport();
    if (!replayUploadId) importFiles([...event.dataTransfer.files],true);
  });
  $('#fileInput').addEventListener('change', event => importFiles([...event.target.files]));
  $('#dropzone').addEventListener('dragover', event => { event.preventDefault(); $('#dropzone').classList.add('dragover'); });
  $('#dropzone').addEventListener('dragleave', () => $('#dropzone').classList.remove('dragover'));
  $('#dropzone').addEventListener('drop', event => { event.preventDefault(); $('#dropzone').classList.remove('dragover'); importFiles([...event.dataTransfer.files]); });
  $('#importDialog').addEventListener('cancel', event => { if (uploading) event.preventDefault(); });
  $('#articleDialog').addEventListener('close', () => {
    if ($('#articleDialog').open) return;
    const match = currentPageSelection()?.anchor || null;
    articleSequence++; activeArticleId = null; activeArticleRequest = null; renderMatchControls(null);
    hooks.articleClosed?.(match);
  });
  $('#deleteCancel').addEventListener('click', () => $('#deleteDialog').close('cancel'));
  $('#deleteClose').addEventListener('click', () => $('#deleteDialog').close('cancel'));
  $('#deleteConfirm').addEventListener('click', () => { $('#deleteConfirm').disabled=true; $('#deleteDialog').close('delete'); });
  $('#deleteDialog').addEventListener('cancel', () => $('#deleteDialog').returnValue='cancel');
  $('#sortBtn').addEventListener('click', () => loadDocuments());
  $('#docSearch').addEventListener('input', event => { search=event.target.value; renderDocuments(); });
  $('#docSearch').addEventListener('keydown', event => { if(event.key==='Escape') { search=''; event.target.value=''; renderDocuments(); } });
  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.dataset.doc) openArticle(button.dataset.doc, Number(button.dataset.sourcePage || 1));
    if (button.hasAttribute('data-retry-article') && activeArticleRequest) {
      const {ident, pageNumber, citation} = activeArticleRequest;
      openArticle(ident, pageNumber, citation);
    }
    if (button.hasAttribute('data-refresh')) loadDocuments();
    if (button.hasAttribute('data-upload') && hooks.can('import')) openImport();
    if (button.dataset.askBook) {
      const book = records.find(record => record.document_id === button.dataset.askBook);
      if (book?.queryable) hooks.useBook(bookInfo(book));
    }
    if (button.dataset.index) indexDocument(button.dataset.index, {feedback: $('#importDialog').open ? $('#importFeedback') : null});
    if (button.dataset.delete) deleteDocument(button.dataset.delete);
    if (button.hasAttribute('data-status-filter')) { statusFilter=button.dataset.statusFilter; offset=0; loadDocuments(); }
    if (button.dataset.page) { offset=Math.max(0, offset+Number(button.dataset.page)*20); loadDocuments(); }
  });
}
export function showConnectionError() {
  listError = '请启动本地服务，再从服务地址打开页面。';
  renderDocuments();
}
