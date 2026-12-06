import {$, esc, safeUrl, docTitle, isStructuredDocument, toast, rememberQuestion, history, clearHistory} from './ui.js';
import {api, jsonPost} from './http.js';
import {strategyNames, toolActions, retryActions} from './tool-actions.js';

let asking = false, questionSequence = 0, questionController = null, lastResultIds = new Set();
let currentCitations = new Map();
let activeSubmission = null;
let hooks, scopeRecords = [];
let conversation = null, conversationList = [];
let visitorDocument = null, draftDocumentId = null;
const draftScopeKey = 'ragVisitorDraftDocument';
function rememberDraftDocument(id) {
  draftDocumentId = id;
  try {
    if (id) sessionStorage.setItem(draftScopeKey, id);
    else sessionStorage.removeItem(draftScopeKey);
  } catch {}
}
let openingConversation = false, questionAnchor = null, resumeId = null;
// Confirmed chat answers belong to conversation.turns. Other panel states retain
// their data and owner, never a second HTML/citation snapshot of the same result.
let comparisonVisible = false, questionPanel = null;
const chatEnabled = () => $('#chatTranscript')?.dataset?.chat === 'enabled';
const storedConversation = () => { try { return localStorage.getItem('ragActiveConversation'); } catch { return null; } };
function rememberConversation(id) { try { if (id) localStorage.setItem('ragActiveConversation', id); else localStorage.removeItem('ragActiveConversation'); } catch {} }
const isVisitor = () => hooks?.isVisitor?.() === true;
export function visitorLibraryContext() {
  // 对话开始后由已保存的范围决定下一轮；旧工作台会话也可能选过多份资料。
  const documentIds = conversation ? conversation.settings.document_ids : draftDocumentId ? [draftDocumentId] : null;
  const document = documentIds?.length === 1 && documentIds[0] === visitorDocument?.document_id ? visitorDocument : null;
  return {documentIds, document, hasConversation:!!conversation, awaitingRestore:!!resumeId, busy:asking || openingConversation};
}
export function selectVisitorSource(record) {
  if (!isVisitor() || asking || openingConversation || (record && hooks.isUnavailable(record.document_id))) return false;
  const {documentIds} = visitorLibraryContext();
  const same = record ? documentIds?.length === 1 && documentIds[0] === record.document_id : !documentIds;
  if (!same || resumeId) {
    const draft = $('#questionInput').value;
    newQuestion();
    $('#questionInput').value = draft;
  }
  visitorDocument = record;
  if (!conversation) rememberDraftDocument(record?.document_id || null);
  renderQuestionComposer();
  return true;
}
export const visitorRetrievalMode = () => conversation?.settings.retrieval_mode || 'lexical';
const retrievalNames = {lexical:'词法 TF / BM25',dense:'本地 BGE 向量',hybrid:'词法 + 向量混合'};
export const state = () => ({asking, openingConversation, awaitingRestore:!!resumeId});
export function setComparisonMode(next) {
  if (next === comparisonVisible) return;
  comparisonVisible = next;
  if (next) {
    currentCitations.clear(); lastResultIds.clear();
    $('#answerPanel').innerHTML = ''; $('#answerPanel').hidden = true;
  } else renderQuestionView();
}
export function updateScope(records = scopeRecords) {
  scopeRecords = records;
  const previous = $('#askScope').value;
  const previousLabel = $('#askScope').selectedOptions[0]?.textContent;
  const current = records.find(doc => doc.document_id === previous);
  const unavailable = hooks.isUnavailable(previous) || (current ? !current.queryable : $('#askScope').selectedOptions[0]?.disabled);
  const ready = records.filter(doc => doc.queryable && !hooks.isUnavailable(doc.document_id));
  $('#askScope').innerHTML = '<option value="all">全部可检索文档</option>' + ready.map(doc => `<option value="${esc(doc.document_id)}">${esc(docTitle(doc))}</option>`).join('');
  // A missing page entry is not deletion. Even an unavailable selection stays explicit.
  if (previous && previous !== 'all' && ![...$('#askScope').options].some(option => option.value === previous)) {
    const option = new Option(previousLabel || '已选文档', previous);
    option.disabled = !!unavailable;
    if (unavailable && !option.textContent.endsWith('（不可用，请重新选择）')) option.textContent += '（不可用，请重新选择）';
    $('#askScope').add(option);
  }
  if ([...$('#askScope').options].some(option => option.value === previous)) $('#askScope').value = previous;
  const pdfs = ready.filter(doc => !isStructuredDocument(doc));
  for (const side of ['A', 'B']) {
    const select = $('#compare' + side);
    if (!select) continue;
    const saved = select.value, label = select.selectedOptions[0]?.textContent;
    const current = records.find(doc => doc.document_id === saved);
    const unavailable = hooks.isUnavailable(saved) || (current && !current.queryable);
    select.innerHTML = '<option value="">选择已就绪的 PDF</option>' + pdfs.map(doc => `<option value="${esc(doc.document_id)}">${esc(doc.summary.original_filename)} · ${esc(docTitle(doc))}</option>`).join('');
    if (saved && !current && !unavailable && label) select.add(new Option(label, saved));
    if (!unavailable && [...select.options].some(option => option.value === saved)) select.value = saved;
  }
  if ($('#compareAvailability')) $('#compareAvailability').textContent = pdfs.length < 2 ? '本页不足两篇已就绪的 PDF。可在管理页翻页选择，或上传 PDF 并完成索引。跨页选择会保留。' : '可选择本页 PDF，跨页选择会保留。';
}
export function invalidateDocument(ident) {
  let changed = false;
  if (conversation) {
    const scope = conversation.settings.document_ids;
    for (const turn of conversation.turns) {
      if (turnUsesDocument(turn, id => id === ident)) {
        invalidateTurn(turn);
        changed = true;
      } else if (turn.sources === null && turn.status === 'completed' && (!scope || scope.includes(ident))) {
        // 详情尚未返回，无法凭引用判断是否用过这份文档。保留待核对状态，直到重新读取会话。
        turn.status = 'sources_unconfirmed';
        changed = true;
      }
    }
  }
  if (questionPanel?.result?.citations?.some(c => c.document_id === ident)) {
    questionPanel = {...questionPanel, kind:'invalid', result:null}; changed = true;
  }
  if (comparisonVisible && lastResultIds.has(ident)) {
    lastResultIds.clear();
    currentCitations.clear();
    $('#answerPanel').innerHTML = '<div class="qa-empty-state"><h3>引用文档已删除或撤下</h3><p>先前结果已清除，请重新查询。</p></div>';
    $('#answerPanel').hidden = false;
  } else if (!comparisonVisible && changed) renderQuestionView();
  updateScope();
}
function markdown(text, citations = []) {
  const inline = value => esc(value).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\[(\d+)\]/g, (whole, id) => {
    const citation = citations.find(c => c.citation_id === Number(id));
    return citation ? `<button class="inline-citation" data-citation-id="${citation.citation_id}" aria-label="查看引用 ${id}">${whole}</button>` : whole;
  });
  return text.split('\n').filter(line => line.trim()).map(line => /^#{1,3}\s/.test(line) ? `<h3>${inline(line.replace(/^#+\s*/,''))}</h3>` : `<p>${inline(line)}</p>`).join('');
}
function submissionContext(submission) {
  if (!submission) return '';
  if (isVisitor() && submission.mode !== 'compare') {
    const cited = submission.sourceAnchor && anchorCitation(submission.sourceAnchor);
    let context = '';
    if (cited) {
      const key = cited.start_offset === undefined ? submission.sourceAnchor.turn_id + ':' + cited.citation_id
        : 'match:' + cited.document_id + ':' + cited.page_number + ':' + cited.start_offset + ':' + cited.quote.length;
      const label = cited.start_offset === undefined ? '关于' + anchorPage(cited) + ' · 引用 [' + cited.citation_id + ']'
        : '关于' + citationPosition(cited) + '的「' + cited.quote + '」';
      currentCitations.set(key, cited);
      context = `<button type="button" class="text-button source-anchor-link" data-citation-id="${esc(key)}">${esc(label)}</button>`;
    }
    return `<div class="chat-user visitor-question"><small>你</small>${context}<p>${esc(submission.question)}</p></div>`;
  }
  if (submission.mode === 'compare') return `<section class="qa-submission-context" data-submission-context aria-label="本次对比"><p><strong>对比问题：</strong>${esc(submission.question)}</p><p><strong>资料 A：</strong>${esc(submission.labels[0])}</p><p><strong>资料 B：</strong>${esc(submission.labels[1])}</p><p>按问题检索的证据对比 · ${esc(retrievalNames[submission.retrievalMode])}</p></section>`;
  return `<section class="qa-submission-context" data-submission-context aria-label="本次提交"><p><strong>本次问题：</strong><span data-submitted-question>${esc(submission.question)}</span></p>
    <p><strong>文档范围：</strong><span data-submitted-scope>${esc(submission.scopeLabel)}</span>${submission.scope === 'all' ? '' : `<small>文档 ID：${esc(submission.scope)}</small>`}</p>
    <p><strong>提交模式：</strong><span data-submitted-mode>${submission.mode === 'ask' ? '生成回答' : '原文证据'} · ${esc(retrievalNames[submission.retrievalMode])}</span>${submission.mode === 'ask' && submission.strategy !== 'fixed' ? `<small>${esc(strategyNames[submission.strategy])}</small>` : ''}</p></section>`;
}
function renderComparison(result, submission) {
  currentCitations.clear(); lastResultIds.clear();
  submission.documentIds.forEach(id => lastResultIds.add(id));
  if (submission.documentIds.some(id => hooks.isUnavailable(id))) {
    $('#answerPanel').innerHTML = submissionContext(submission) + '<p>所选文档已删除或不可用，请重新选择。</p>';
    return;
  }
  const sources = result.citations || [];
  if (JSON.stringify(result.document_ids) !== JSON.stringify(submission.documentIds)
      || sources.some(c => !['a','b'].includes(c.side) || c.document_id !== submission.documentIds[c.side === 'a' ? 0 : 1])) throw new Error('对比来源与所选文档不一致，请重新提交。');
  sources.forEach(c => currentCitations.set('compare:' + c.citation_id, c));
  const cell = value => `<p>${esc(value.text)}</p>${value.citation_ids.map(id => {
    const c = sources.find(source => source.citation_id === id);
    return c ? `<button class="inline-citation" data-citation-id="compare:${id}">${c.side.toUpperCase()} · ${esc(citationPosition(c))} [${id}]</button>` : '';
  }).join(' ')}`;
  const table = result.rows.length ? `<div class="comparison-table-wrap"><table class="comparison-table"><caption>资料证据对比表</caption><thead><tr><th scope="col">对比点</th><th scope="col">资料 A 内容</th><th scope="col">资料 B 内容</th><th scope="col">差异结论</th></tr></thead><tbody>${result.rows.map(row => `<tr><th scope="row">${esc(row.topic)}</th><td data-label="资料 A 内容">${cell(row.a)}</td><td data-label="资料 B 内容">${cell(row.b)}</td><td data-label="差异结论">${cell(row.difference)}</td></tr>`).join('')}</tbody></table></div>` : '<div class="qa-empty-state"><h3>两侧均未找到依据</h3><p>请具体描述要比较的主题，或更换文档后重新提交；不能据此判断两篇文档相同。</p></div>';
  const evidence = sources.map(c => `<article class="response-source evidence-item"><h3><button class="evidence-open" data-citation-id="compare:${c.citation_id}">${c.side.toUpperCase()} [${c.citation_id}] ${esc(c.document_title)} · ${esc(citationPosition(c))} ↗</button></h3><details><summary>查看原文证据</summary><blockquote class="quote-text">${esc(c.quote)}</blockquote></details></article>`).join('');
  $('#answerPanel').innerHTML = submissionContext(submission) + '<div class="qa-result-header"><h2>资料对比</h2><span class="result-label">请核对两侧引用</span></div>' + `<p class="qa-answer-note">${esc(result.notice)}</p>` + table + (sources.length ? `<section class="qa-evidence" aria-label="对比来源">${evidence}</section>` : '');
  document.body.classList.add('has-results'); $('#answerPanel').hidden = false;
}
export function canAskAboutMatch(id) {
  const ids = visitorLibraryContext().documentIds;
  return isVisitor() && !asking && !openingConversation && !resumeId && hooks.visitorMode() === 'ask'
    && (!conversation || conversation.settings.generation_strategy === 'fixed')
    && ids?.length === 1 && ids[0] === id && !hooks.isUnavailable(id) && !hooks.visitorScopeUnavailable?.(id);
}
export function selectManualMatch(anchor, preview = '', sourceLabel = '') {
  if (!canAskAboutMatch(anchor.document_id)) return false;
  questionAnchor = {...anchor, preview, sourceLabel};
  const last = conversation?.turns.at(-1);
  if (!$('#questionInput').value.trim() && last?.result?.outcome === 'insufficient_evidence') {
    $('#questionInput').value = last.question;
  }
  renderQuestionComposer();
  return true;
}
function anchorCitation(anchor) {
  if (anchor.match) {
    const ids = visitorLibraryContext().documentIds;
    if (anchor.unavailableForFollowup || ids?.length !== 1 || ids[0] !== anchor.document_id || hooks.isUnavailable(anchor.document_id)) return null;
    return {document_id:anchor.document_id, page_number:anchor.page_number, start_offset:anchor.start_offset, quote:anchor.match, section:anchor.sourceLabel};
  }
  const turn = conversation?.turns.find(item => item.id === anchor.turn_id);
  if (turn?.status !== 'completed' || turn.result?.outcome !== 'answered') return null;
  return turn.result.citations.find(item => item.citation_id === anchor.citation_id && !item.unavailableForFollowup && !hooks.isUnavailable(item.document_id));
}
function citationPosition(citation) {
  if (citation.section) return citation.section;
  const record = scopeRecords.find(doc => doc.document_id === citation.document_id)
    || (visitorDocument?.document_id === citation.document_id ? visitorDocument : null);
  if (citation.start_offset !== undefined && !record) return '原文位置 ' + citation.page_number;
  return isStructuredDocument(record) ? '正文位置 ' + citation.page_number : '第 ' + citation.page_number + ' 页';
}
function anchorPage(citation) {
  return `《${citation.document_title}》${citationPosition(citation)}`;
}
function draftCitation() {
  if (!questionAnchor || !isVisitor() || openingConversation || resumeId) return null;
  const citation = anchorCitation(questionAnchor);
  return citation && !hooks.visitorScopeUnavailable?.(citation.document_id) ? citation : null;
}
export function renderQuestionComposer() {
  const box = $('#questionAnchor');
  box.hidden = !questionAnchor;
  let label = '';
  const citation = draftCitation();
  $('#openQuestionAnchor').hidden = !citation;
  if (questionAnchor) {
    if (!citation) label = '所选原文已不可用，请重新选取或取消。';
    else label = questionAnchor.match ? '关于' + citationPosition(citation) + '的「' + citation.quote + '」'
      : '追问原文：' + anchorPage(citation);
  }
  $('#questionAnchorLabel').textContent = label;
  const preview = citation && questionAnchor?.match ? questionAnchor.preview : '';
  $('#questionAnchorPreview').hidden = !preview;
  $('#questionAnchorPreview').textContent = preview || '';
  const visitor = isVisitor();
  const mode = visitor ? hooks.visitorMode() : $('#answerMode').value;
  if (visitor) hooks.renderLibraryScope?.();
  const followup = visitor && mode === 'ask' && !!conversation?.turns.length;
  $('#questionLabel').textContent = followup ? '继续追问' : '你的问题';
  $('#questionInput').placeholder = mode === 'compare' ? '例如：比较两份资料 中的索引方式、适用场景和限制…'
    : visitor && questionAnchor ? '关于这段原文，你想问什么？'
    : followup ? '接着上一个回答，写下你的问题…' : visitor ? '输入术语、报错，或你想核对的操作步骤…' : '描述问题，或继续追问…';
}
function visitorAnswer(result, citations, found, turnId, submission) {
  const title = {evidence_found:'找到的原文', needs_clarification:'需要补充信息', insufficient_evidence:'资料依据不足'}[result.outcome];
  const evidence = citations.map(c => {
    const follow = turnId && !c.unavailableForFollowup ? ` <button type="button" class="text-button source-followup" data-anchor-citation="${esc(turnId)}:${c.citation_id}" aria-label="就${esc(anchorPage(c))}的引用 [${c.citation_id}] 追问">就这段追问</button>` : '';
    return `<li><button type="button" class="evidence-open" data-citation-id="${c.citation_id}">[${c.citation_id}] ${esc(c.document_title)} · ${esc(citationPosition(c))} ↗</button>${follow}${found ? `<blockquote class="quote-text">${esc(c.quote)}</blockquote>` : ''}</li>`;
  }).join('');
  let find = '';
  const ids = visitorLibraryContext().documentIds;
  if (result.outcome === 'insufficient_evidence' && ids?.length === 1 && ids[0] === submission.scope) {
    const labels = [...new Set(submission.question.match(/\b[A-Z][A-Z0-9_-]{1,63}\b/g) || [])];
    const term = labels.length === 1 ? labels[0] : '';
    const text = term ? '查本书中的「' + term + '」' : '在本书中查找原词';
    find = `<button type="button" class="text-button" data-find-in-manual="${esc(ids[0])}" data-find-term="${esc(term)}">${esc(text)}</button>`;
  }
  const followUps = (result.follow_up_questions || []).map(question => `<li>${esc(question)}</li>`).join('');
  return `<div class="visitor-turn-answer"><div class="chat-assistant-label">rag-demo</div>${title ? `<h3>${title}</h3>` : ''}
    <div class="answer-prose">${markdown(result.answer, citations)}</div>${followUps ? `<ul class="follow-up">${followUps}</ul>` : ''}
    ${evidence ? `<div class="visitor-sources"><p>查看原页</p><ul>${evidence}</ul></div>` : ''}${find}</div>`;
}
function renderResult(result, submission, turnId = null) {
  if (submission.mode === 'compare') return renderComparison(result, submission);
  const {retrievalMode} = submission;
  const found = result.outcome === 'evidence_found';
  const title = ({evidence_found:'原文证据',answered:'排障回答',needs_clarification:'需要补充信息',insufficient_evidence:'证据不足'})[result.outcome] || '结果';
  const sources = result.citations || [];
  if (!conversation) { currentCitations.clear(); lastResultIds.clear(); }
  sources.forEach(c => lastResultIds.add(c.document_id));
  if (sources.some(c => hooks.isUnavailable(c.document_id))) {
    $('#answerPanel').innerHTML = submissionContext(submission) + '<div class="qa-empty-state"><h3>引用文档已删除</h3><p>先前结果不可继续核对，请重新查询。</p></div>';
    $('#answerPanel').hidden = false; return;
  }
  sources.forEach(citation => currentCitations.set(String(citation.citation_id), citation));
  if (isVisitor()) {
    $('#answerPanel').innerHTML = submissionContext(submission) + visitorAnswer(result, sources, found, turnId, submission);
    document.body.classList.add('has-results'); $('#answerPanel').hidden = false;
    return;
  }
  const sourceCards = sources.map(citation => {
    const sourceUrl = safeUrl(citation.source_url);
    const quote = `<blockquote class="quote-text">${esc(citation.quote)}</blockquote>`;
    return `<article class="response-source evidence-item"><h3><button class="evidence-open" data-citation-id="${citation.citation_id}">[${citation.citation_id}] ${esc(citation.document_title)} · ${esc(citationPosition(citation))} ↗</button></h3>
      ${found ? quote : ''}<details class="source-details"><summary>${found ? '来源信息' : '证据片段与来源信息'}</summary>${found ? '' : quote}
      <dl class="source-metadata"><dt>版本</dt><dd>${esc(citation.document_version || '未提供')}</dd><dt>章节</dt><dd>${esc(citation.section || '未提供')}</dd></dl>
      ${sourceUrl ? `<a href="${esc(sourceUrl)}" target="_blank" rel="noopener noreferrer">查看登记的来源 ↗</a>` : '<p>来源地址未提供</p>'}</details></article>`;
  }).join('');
  $('#answerPanel').innerHTML = `${submissionContext(submission)}<div class="qa-result-header"><h2>${title}</h2><span class="result-label">${found ? '未作模型生成' : result.outcome === 'answered' ? '请核对引用' : '不生成无依据结论'}</span></div>
    ${toolActions(result.generation?.agent)}${retryActions(result.generation?.retry)}<div class="qa-body"><div class="answer-prose">${markdown(result.answer,sources)}</div>
    ${result.follow_up_questions?.length ? `<ul class="follow-up">${result.follow_up_questions.map(question => `<li>${esc(question)}</li>`).join('')}</ul><p class="qa-answer-note">请把必要信息补充到问题框，再重新提交。</p>` : ''}</div>
    ${sources.length ? `<section class="qa-evidence" aria-label="证据与来源"><h3>来源引用</h3>${sourceCards}</section>` : ''}
    <details class="result-details"><summary>检索信息</summary><span data-result-mode="${esc(retrievalMode)}">${esc(retrievalNames[retrievalMode])}</span></details>`;
  document.body.classList.add('has-results'); $('#answerPanel').hidden = false;
}

function submissionSettings() {
  if (isVisitor()) return conversation?.settings || {
    document_ids:visitorLibraryContext().documentIds, retrieval_mode:'lexical', generation_strategy:'fixed'
  };
  const scope = $('#askScope').value;
  return {document_ids:scope === 'all' ? null : [scope], retrieval_mode:$('#retrievalMode').value,
    generation_strategy:$('#generationStrategy')?.value || 'fixed'};
}
function turnUsesDocument(turn, matchesId) {
  const refs = [...(turn.sources ?? []), ...(turn.result?.citations ?? [])];
  return refs.some(ref => matchesId(ref.document_id));
}
function invalidateTurn(turn) {
  turn.status = 'source_invalid'; turn.question = '关联来源已删除，历史内容已清理'; turn.result = null; turn.sources = [];
}
function renderPanel(view) {
  const {kind, submission, error} = view;
  if (kind === 'result') { renderResult(view.result, submission); return; }
  let message;
  if (kind === 'error') {
    message = `${isVisitor() ? '' : toolActions(error.agent)}<div class="qa-empty-state state-error"><h3>本次请求失败</h3><p>${esc(error.message)}${!isVisitor() && error.traceId ? ' · 诊断编号 ' + esc(error.traceId) : ''}</p><button class="secondary-button" id="retryQuestion">按当前输入重新提交</button>${!isVisitor() && error.code === 'GENERATION_NOT_CONFIGURED' ? '<button class="secondary-button" id="switchEvidence">按当前输入检索原文</button>' : ''}</div>`;
  } else if (kind === 'stopped') {
    message = '<div class="qa-empty-state"><h3>已停止等待</h3><p>' + (isVisitor() ? '可以修改问题后再发送。' : '上游请求可能仍在处理或计费；不会自动重发，也不会显示迟到结果。') + '</p></div>';
  } else if (kind === 'invalid') {
    message = '<div class="qa-empty-state"><h3>引用文档已删除或撤下</h3><p>先前结果已清除，请重新查询。</p></div>';
  } else {
    message = `<div class="qa-empty-state" role="status"><h3>${submission.mode === 'compare' ? '正在分别检索两份资料 并生成对比…' : submission.mode === 'ask' ? '正在检索并生成回答…' : '正在检索 资料原文…'}</h3><p>请稍候，本次请求不会重复提交。</p></div>`;
  }
  $('#answerPanel').innerHTML = submissionContext(submission) + message;
  $('#answerPanel').hidden = false;
}
function showPanel(view) {
  if (view.submission.mode !== 'compare') questionPanel = {...view, conversationId:conversation?.id || null};
  if (view.submission.mode === 'compare' ? !isVisitor() : !comparisonVisible) renderPanel(view);
}
export function renderQuestionView() {
  if (comparisonVisible) return;
  if (chatEnabled()) renderConversation();
  else {
    currentCitations.clear(); lastResultIds.clear();
    $('#answerPanel').innerHTML = ''; $('#answerPanel').hidden = true;
  }
  if (questionPanel && questionPanel.conversationId === (conversation?.id || null)) renderPanel(questionPanel);
  renderQuestionComposer();
}
function renderConversation() {
  if (!chatEnabled()) return;
  currentCitations.clear(); lastResultIds.clear();
  const turns = conversation?.turns || [];
  const cards = [];
  for (const turn of turns) {
    // A late history read cannot bring a locally deleted source back into view.
    if (turnUsesDocument(turn, hooks.isUnavailable)) invalidateTurn(turn);
    let html;
    if (turn.result && turn.status === 'completed') {
      const settings = conversation.settings;
      const scope = settings.document_ids?.[0] || 'all';
      // /ask 刚回包的临时轮次还没有服务端 ID，只有会话详情里的引用才能用于追问。
      const canAnchor = settings.generation_strategy === 'fixed' && turn.result.outcome === 'answered' && !turn.id.startsWith('local-');
      renderResult(turn.result, {question: turn.question, scope, scopeLabel: scope === 'all' ? '全部可检索文档' : scope,
        mode: 'ask', strategy: settings.generation_strategy, retrievalMode: settings.retrieval_mode,
        sourceAnchor: turn.source_anchor}, canAnchor ? turn.id : null);
      // 每轮都可能出现引用 [1]，点击映射必须带上轮次 ID，避免历史引用跳到另一轮的原文。
      html = $('#answerPanel').innerHTML.replace(/data-citation-id="(\d+)"/g, (_, id) => `data-citation-id="${turn.id}:${id}"`);
      html = html.replace(/<section\b[^>]*data-submission-context[^>]*>[\s\S]*?<\/section>/,
        `<div class="chat-user"><small>你</small><p>${esc(turn.question)}</p></div>`);
      html = html.replace('<div class="qa-result-header">', '<div class="chat-assistant-label">rag-demo</div><div class="qa-result-header">');
      for (const citation of turn.result.citations || []) {
        currentCitations.delete(String(citation.citation_id));
        currentCitations.set(`${turn.id}:${citation.citation_id}`, citation);
      }
    } else if (turn.status === 'sources_unconfirmed') {
      html = '<p class="chat-terminal">此轮内容暂时隐藏。请重新打开当前会话，核对文档删除后的历史。</p>';
    } else {
      let notice = '来源已删除或变更，此轮内容已清理，不会再作为对话背景发送。';
      if (turn.status !== 'source_invalid') notice = isVisitor() ? '这次回答没有完成，可以重新提问。'
        : `本轮未完成（${esc(turn.error_code || '已停止')}）。可继续提出新问题；不会自动重发。`;
      html = `<div class="chat-user">${esc(turn.question)}</div>${isVisitor() ? '' : toolActions(turn.agent)}<p class="chat-terminal">${notice}</p>`;
    }
    cards.push(`<article class="chat-turn" data-turn-id="${esc(turn.id)}">${html}</article>`);
  }
  $('#chatTranscript').innerHTML = cards.join('');
  $('#answerPanel').innerHTML = ''; $('#answerPanel').hidden = true;
  $('#chatStatus').textContent = conversation ? `${turns.length} / 40 轮 · 本机保存 · 最近最多 4 轮作为背景` : '新对话 · 不会自动调用模型';
  $('#deleteConversation').hidden = !conversation;
}
async function ensureConversation(settings, sequence) {
  if (conversation && JSON.stringify(conversation.settings) !== JSON.stringify(settings)) {
    conversation = null; questionPanel = null; questionAnchor = null; rememberConversation(null); renderQuestionView();
    toast('范围或回答方式已变化，已开始新对话。旧对话仍保存在左侧。');
  }
  if (!conversation) {
    await api('/conversations');
    if (sequence !== questionSequence) return null;
    const created = await api('/conversations', jsonPost(settings));
    if (sequence !== questionSequence) return null;
    conversation = created; resumeId = null; rememberConversation(created.id); rememberDraftDocument(null);
  }
  return conversation.id;
}
// 切换历史也使用问答请求序号，旧会话的答案或历史回读都不能替换新选中的会话。
async function openConversation(id, restore = false) {
  stopQuestion();
  const sequence = ++questionSequence;
  openingConversation = true; hooks.changed();
  try {
    const record = await api('/conversations/' + encodeURIComponent(id));
    if (sequence !== questionSequence) return;
    if (record.id !== id) { toast('历史归属不匹配，当前对话未替换。'); return; }
    questionAnchor = null; visitorDocument = null; rememberDraftDocument(null);
    conversation = record; resumeId = null; questionPanel = null; rememberConversation(id);
    $('#generationStrategy').value = record.settings.generation_strategy;
    $('#retrievalMode').value = record.settings.retrieval_mode;
    const scope = record.settings.document_ids?.[0] || 'all';
    if (![...$('#askScope').options].some(option => option.value === scope)) $('#askScope').add(new Option('已保存的文档范围', scope));
    $('#askScope').value = scope;
    // Restoring history does not restore a credential or start a request.
    if (!restore || $('#answerMode').value !== 'compare') $('#answerMode').value = !$('#answerMode option[value="ask"]')?.disabled ? 'ask' : 'search';
    if (!restore) { $('#questionInput').value = ''; hooks.navigate('ask'); }
    renderQuestionView(); hooks.changed();
    if (isVisitor() && !$('#questionInput').value && !$('#askView').hidden) $('#chatTranscript').lastElementChild?.scrollIntoView({block:'start'});
  } catch (error) { if (sequence === questionSequence) toast(error.message); }
  finally {
    if (sequence === questionSequence) { openingConversation = false; hooks.changed(); }
  }
}
async function refreshConversations() {
  try {
    const result = await api('/conversations');
    conversationList = result.conversations;
    $('#historyPanel').innerHTML = '<div class="history-heading"><h2>本地对话</h2></div>' + (conversationList.length
      ? conversationList.map(item => `<div class="history-row"><button data-conversation="${esc(item.id)}" title="${esc(item.title)}">${esc(item.title)}</button><small>${item.turn_count} 轮</small></div>`).join('')
      : '<p class="history-empty">生成回答后会保存在本机。</p>');
  } catch (error) { $('#historyPanel').innerHTML = '<p class="history-empty">本地对话暂时不可用；不会自动重试。</p>'; }
}
export async function runQuestion() {
  if (openingConversation || !hooks.can('queryInputs')) return;
  if (isVisitor() && resumeId) { toast('上次对话尚未恢复，请重试恢复，或重新选择资料。'); return; }
  const question = $('#questionInput').value.trim();
  if (!question) { toast('请先描述问题。'); $('#questionInput').focus(); return; }
  const visitor = isVisitor();
  const mode = visitor ? hooks.visitorMode() : $('#answerMode').value;
  const settings = submissionSettings();
  const {document_ids:documentIds, retrieval_mode:retrievalMode, generation_strategy:strategy} = settings;
  const scope = documentIds?.[0] ?? 'all';
  const anchor = questionAnchor;
  if (anchor && (!visitor || mode !== 'ask' || strategy !== 'fixed' || !anchorCitation(anchor))) {
    toast('当前无法就所选原文追问。请重新选取，或取消选取后再发送。'); return;
  }
  if (mode !== 'compare' && documentIds?.some(id => !id || hooks.isUnavailable(id) || (visitor && hooks.visitorScopeUnavailable?.(id)) ||
      scopeRecords.some(doc => doc.document_id === id && !doc.queryable) || (!visitor && $('#askScope').selectedOptions[0]?.disabled))) {
    toast(visitor ? '这次对话使用的资料已不可用，请点「选择资料」重新选取。' : '所选文档不可检索，请显式选择其他已就绪文档或全部范围。'); return;
  }
  if (retrievalMode !== 'lexical' && hooks.retrieval()?.vector.state !== 'ready') {
    toast(visitor ? '这次对话使用的资料暂时无法检索，请稍后再试或新建对话。' : '所选检索方式尚未就绪，请刷新状态或准备索引。'); return;
  }
  // 固定提交时的问题、范围和模式；等待期间输入可变，回包不能用当下表单重新解释这次请求。
  const scopeLabel = visitor ? documentIds?.join('、') : $('#askScope').selectedOptions[0]?.textContent;
  const submission = {question, scope, mode, retrievalMode, strategy, scopeLabel:scopeLabel || (scope === 'all' ? '全部可检索文档' : scope)};
  if (anchor) {
    // 预览只用于选取确认，服务端按实际页重新取原文。
    submission.sourceAnchor = anchor.match
      ? {document_id:anchor.document_id, page_number:anchor.page_number, start_offset:anchor.start_offset, match:anchor.match}
      : {turn_id:anchor.turn_id, citation_id:anchor.citation_id};
  }
  if (mode === 'compare') {
    submission.documentIds = [$('#compareA').value, $('#compareB').value];
    submission.labels = [$('#compareA').selectedOptions[0]?.textContent || '资料 A', $('#compareB').selectedOptions[0]?.textContent || '资料 B'];
    if (submission.documentIds.some(id => !id || hooks.isUnavailable(id)) || submission.documentIds[0] === submission.documentIds[1]) {
      toast('请选择两篇不同的已就绪资料。'); return;
    }
  }
  // 检索、问答和 资料对比共用序号；回包与收尾都须核对，旧请求不能覆盖结果或解除新请求的忙碌状态。
  const sequence = ++questionSequence;
  activeSubmission = submission;
  if (!conversation || mode === 'compare') currentCitations.clear();
  questionController = new AbortController();
  const signal = questionController.signal, revision = hooks.modelRevision();
  $('#stopQuestion').hidden = false;
  asking = true; hooks.changed(); $('#askForm').setAttribute('aria-busy','true');
  showPanel({kind:'waiting', submission});
  try {
    const payload = {question, document_ids:documentIds, retrieval_mode:retrievalMode};
    if (mode === 'compare') payload.document_ids = submission.documentIds;
    if (mode === 'ask' && strategy !== 'fixed') payload.generation_strategy = strategy;
    if (mode === 'ask' && chatEnabled()) {
      payload.conversation_id = await ensureConversation(settings, sequence);
      if (!payload.conversation_id || sequence !== questionSequence) return;
      if (anchor) {
        if (!anchorCitation(anchor)) throw new Error('所选原文已不可用，请重新选取或取消。');
        payload.source_anchor = submission.sourceAnchor;
      }
      showPanel({kind:'waiting', submission});
    }
    const options = jsonPost(payload);
    if (mode === 'ask' || mode === 'compare') options.headers['X-Model-Revision'] = revision;
    const result = await api(mode === 'compare' ? '/compare' : mode === 'ask' ? '/ask' : '/search', {...options, signal});
    if (sequence !== questionSequence) return;
    if (mode === 'ask' && payload.conversation_id) {
      if (conversation?.id !== payload.conversation_id) return;
      // /ask 已保存本轮，但完整来源要从会话详情读取。未调用模型时才可确定没有模型证据。
      const sources = result.generation?.status === 'not_called' ? [] : null;
      conversation.turns.push({id:`local-${sequence}`, question, status:'completed', result, sources, source_anchor:submission.sourceAnchor});
      // 要求补充信息时沿用这段原文，下一条仍须由访客自己发送。
      if (questionAnchor === anchor && result.outcome !== 'needs_clarification') questionAnchor = null;
      questionPanel = null;
      renderQuestionView();
      if (isVisitor() && !$('#askView').hidden && !document.querySelector('dialog[open]') && $('#questionInput').value.trim() === submission.question)
        $('#chatTranscript').lastElementChild?.scrollIntoView({block:'start'});
      activeSubmission = null; // Only history refresh remains; stopping must keep the answer.
      // 只清空仍与本次提交一致的输入，保留用户在等待期间写好的下一条问题。
      if ($('#questionInput').value.trim() === submission.question) $('#questionInput').value = '';
      let saved;
      try {
        saved = await api('/conversations/' + encodeURIComponent(payload.conversation_id));
      } catch (error) {
        if (sequence !== questionSequence) return;
        toast('回答已完成，但历史未能刷新；当前答案和引用已保留，请勿重复生成。');
      }
      if (sequence !== questionSequence) return;
      // 历史刷新只替换同一请求、同一会话的已确认结果；刷新失败或归属不符时保留当前答案。
      if (saved && saved.id === payload.conversation_id) {
        const localTurn = conversation.turns.at(-1);
        const savedTurn = saved.turns.at(-1);
        const live = result.generation?.agent;
        const summary = savedTurn?.result?.generation?.agent;
        // 后端已校验本轮完整来源。只给同一轮次的内存展示补回查询，重开历史仍用服务端摘要。
        if (Array.isArray(live?.queries) && summary?.mode === 'agent' && saved.turns.length === conversation.turns.length
            && localTurn.status === 'completed' && localTurn.result === result
            && savedTurn.status === 'completed' && savedTurn.question === question && savedTurn.result.answer === result.answer
            && Array.isArray(savedTurn.sources) && !turnUsesDocument(savedTurn, hooks.isUnavailable)) {
          summary.queries = live.queries;
          summary.max_queries = live.max_queries;
        }
        conversation = saved; renderQuestionView();
      }
      else if (saved) toast('回答已完成，但历史归属不匹配；当前答案和引用已保留。');
    } else showPanel({kind:'result', result, submission});
    if (!payload.conversation_id && mode !== 'compare') rememberQuestion(question);
    renderHistory();
  } catch(error) {
    if (sequence !== questionSequence) return;
    if (['MODEL_CONFIG_CHANGED','MODEL_SESSION_EXPIRED','MODEL_SESSION_MISSING'].includes(error.code)) await hooks.refreshModel();
    if (sequence !== questionSequence) return;
    if (mode !== 'compare' && documentIds?.length === 1 && (error.status === 410 || error.code === 'DOCUMENT_NOT_FOUND')) {
      hooks.invalidateDocument(scope); updateScope(); toast('范围文档已删除或不存在，请显式选择新范围；不会自动重问。');
    }
    if (anchor && error.code === 'SOURCE_ANCHOR_UNAVAILABLE') {
      // 当前详情已过期。撤下这枚引文的追问入口，重新读取历史后再按服务端记录判断。
      const cited = anchorCitation(anchor);
      if (anchor.match) anchor.unavailableForFollowup = true;
      else if (cited) cited.unavailableForFollowup = true;
      renderQuestionView();
    }
    showPanel({kind:'error', error, submission});
    await hooks.refreshRetrieval();
  } finally { if (sequence === questionSequence) finishQuestion(); }
}
export function renderHistory() {
  if (chatEnabled()) { refreshConversations(); return; }
  const items = history();
  $('#historyPanel').innerHTML = '<div class="history-heading"><h2>最近问题</h2>'
    + (items.length ? '<button type="button" id="clearHistory" class="text-button">清除</button>' : '') + '</div>'
    + (items.length ? items.map((item, index) => `<div class="history-row"><button data-history="${index}" title="${esc(item.question)}">${esc(item.question)}</button><small>${esc(new Date(item.time).toLocaleString())}</small></div>`).join('')
      : '<p class="history-empty">提问后会显示在这里。</p>');
}

export function newQuestion() {
  // 先撤销旧请求的展示权；清空当前展示不触碰历史、收藏或检索设置。
  const wasGenerating = asking && activeSubmission !== null;
  stopQuestion();
  questionSequence++;
  openingConversation = false; resumeId = null; questionAnchor = null; visitorDocument = null; rememberDraftDocument(null);
  conversation = null; rememberConversation(null); renderQuestionComposer();
  questionPanel = null;
  if (chatEnabled()) renderConversation();
  lastResultIds.clear();
  currentCitations.clear();
  $('#questionInput').value = '';
  $('#answerPanel').innerHTML = ''; $('#answerPanel').hidden = true;
  document.body.classList.remove('has-results');
  $('#questionInput').focus();
  if (wasGenerating) toast('已停止等待；上游可能仍在处理或计费。旧结果不会显示。');
}

function finishQuestion() {
  asking = false; questionController = null; activeSubmission = null;
  $('#stopQuestion').hidden = true;
  $('#askForm').removeAttribute('aria-busy');
  hooks.changed();
}
export function stopQuestion() {
  if (!asking) return;
  // 先撤销本次响应的所有权，再发取消；停止后旧错误/答案都不能重绘。
  questionSequence++;
  if (!conversation || activeSubmission?.mode === 'compare') currentCitations.clear();
  questionController?.abort();
  if (activeSubmission) showPanel({kind:'stopped', submission:activeSubmission});
  else { renderQuestionView(); toast('回答已完成，已停止等待历史刷新；不会重复生成。'); }
  finishQuestion();
}
export function initQuestions(callbacks) {
  hooks = callbacks;
  // 查原文不会创建会话。标签页仅保留所选资料的 ID，恢复后仍由访客主动发送。
  try { draftDocumentId = sessionStorage.getItem(draftScopeKey) || null; } catch {}
  $('#askForm').addEventListener('submit', event => { event.preventDefault(); runQuestion(); });
  $('#questionInput').addEventListener('keydown', event => { if (event.key==='Enter' && (event.ctrlKey || event.metaKey)) { event.preventDefault(); runQuestion(); } });
  $('#stopQuestion').addEventListener('click', stopQuestion);
  if (chatEnabled()) {
    $('#deleteConversation').addEventListener('click', async () => {
      if (!conversation || asking || !confirm('删除当前本地对话？不会删除知识库文档。')) return;
      const id = conversation.id, sequence = questionSequence;
      try {
        await api('/conversations/' + encodeURIComponent(id), {method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: '{}'});
        if (sequence === questionSequence && conversation?.id === id) newQuestion();
        await refreshConversations();
      } catch (error) { toast(error.message); }
    });
    refreshConversations();
    // 侧栏和会话详情分别读取。旧会话范围未知时，不能把下一次发送解释为新建的全库提问。
    resumeId = draftDocumentId ? null : storedConversation();
    if (resumeId) openConversation(resumeId, true);
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.hasAttribute('data-find-in-manual') && isVisitor()) hooks.openManualFind?.(button.dataset.findInManual, button.dataset.findTerm);
    if (button.hasAttribute('data-anchor-citation')) {
      if (!isVisitor() || hooks.visitorMode() !== 'ask' || conversation?.settings.generation_strategy !== 'fixed' || openingConversation || asking) return;
      const [turnId, citationId] = button.dataset.anchorCitation.split(':');
      const anchor = {turn_id:turnId, citation_id:Number(citationId)};
      if (!anchorCitation(anchor)) { toast('这段原文已不可用，请重新选择。'); return; }
      questionAnchor = anchor; renderQuestionComposer(); $('#questionInput').focus();
    }
    if (button.id === 'retryVisitorConversation' && isVisitor() && resumeId && !openingConversation) {
      openConversation(resumeId, true);
    }
    if (button.id === 'openQuestionAnchor') {
      const citation = draftCitation();
      if (citation) hooks.openCitation(citation, button, questionAnchor);
    }
    if (button.id === 'clearQuestionAnchor') {
      questionAnchor = null; renderQuestionComposer(); $('#questionInput').focus();
    }
    if (button.hasAttribute('data-citation-id')) {
      const citation = currentCitations.get(button.dataset.citationId);
      if (citation && !hooks.isUnavailable(citation.document_id)) hooks.openCitation(citation, button);
    }
    if (button.hasAttribute('data-conversation')) openConversation(button.dataset.conversation);
    if (button.hasAttribute('data-history')) {
      const item=history()[Number(button.dataset.history)];
      // 最近问题只回填输入，不自动重发；再次检索或生成仍由用户明确提交。
      if (item) { hooks.navigate('ask'); newQuestion(); $('#questionInput').value=item.question; }
    }
    if (button.id === 'clearHistory' && confirm('清除当前浏览器的最近问题？不会删除文档或模型配置。')) { clearHistory(); renderHistory(); }
    if (button.id === 'retryQuestion') runQuestion();
    if (button.id === 'switchEvidence') { $('#answerMode').value='search'; hooks.changed(); runQuestion(); }
  });
}
