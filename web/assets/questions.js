import {$, esc, safeUrl, icon, bookInfo, bookLabel, isStructuredDocument, toast, rememberQuestion, history, clearHistory} from './ui.js';
import {api, jsonPost} from './http.js';
import {toolActions, retryActions} from './tool-actions.js';

let hooks, asking = false, openingConversation = false, resumeId = null;
let questionSequence = 0, questionController = null, activeSubmission = null, historySequence = 0;
let conversation = null, conversationList = [], questionAnchor = null;
let questionPanel = null, comparisonPanel = null, comparisonVisible = false;
let ordinaryDraft = '', comparisonDraft = null;
let draftIds = null, selectedBooks = [], comparisonBooks = [], scopeRecords = [];
const currentCitations = new Map();
const chatEnabled = () => $('#chatTranscript')?.dataset?.chat === 'enabled';
const draftScopeKey = 'ragVisitorDraftDocument';
const activeKey = 'ragActiveConversation';
function storedConversation() {
  // Another tab may have opened a different conversation after this one.
  try {
    const active = sessionStorage.getItem(activeKey);
    if (active !== null) return active === 'none' ? null : active;
  } catch {}
  try { return localStorage.getItem(activeKey); } catch { return null; }
}
function rememberConversation(id) {
  try { sessionStorage.setItem(activeKey, id || 'none'); } catch {}
  try {
    if (id) localStorage.setItem(activeKey, id);
    else localStorage.removeItem(activeKey);
  } catch {}
}

// Persist identifiers only. A single ID also reads back in an existing tab from the previous UI.
function rememberScope(ids) {
  draftIds = ids;
  try {
    if (ids) sessionStorage.setItem(draftScopeKey, ids.length === 1 ? ids[0] : JSON.stringify(ids));
    else sessionStorage.removeItem(draftScopeKey);
  } catch {}
}
function restoreScope() {
  let stored;
  try { stored = sessionStorage.getItem(draftScopeKey); } catch { return null; }
  if (!stored) return null;
  try {
    const ids = stored.startsWith('[') ? JSON.parse(stored) : [stored];
    if (Array.isArray(ids) && ids.length && ids.length <= 20 && ids.every(id => typeof id === 'string' && id)) return ids;
  } catch {}
  return ['']; // Fail closed until the selection is replaced.
}
const mode = () => $('#answerMode').value;
const strategy = () => mode() === 'ask' ? 'fixed' : mode();
const generates = () => !['search', 'compare'].includes(mode());
const retrievalNames = {lexical:'词法 TF / BM25',dense:'本地 BGE 向量',hybrid:'词法 + 向量混合'};
const sameIds = (a,b) => a === b || (a?.length === b?.length && !!a && a.every((id,i) => b[i] === id));
const normalIds = () => conversation ? conversation.settings.document_ids : draftIds;

export function sourceContext() {
  const ids = comparisonVisible ? comparisonBooks.map(b => b.document_id) : normalIds();
  const books = comparisonVisible ? comparisonBooks : selectedBooks;
  return {documentIds:ids, books, comparing:comparisonVisible, hasConversation:!!conversation,
    awaitingRestore:!!resumeId, busy:asking || openingConversation};
}
function sourceBlocked(id) {
  return !id || hooks.isUnavailable(id) || hooks.scopeUnavailable?.(id)
    || scopeRecords.some(doc => doc.document_id === id && !doc.queryable);
}
export const savedMode = () => {
  const method = conversation?.settings.generation_strategy;
  return method === 'fixed' ? 'ask' : method;
};
export const threadTitle = () => conversation?.turns[0]?.question || conversation?.title || '新对话';
export function state() {
  const ids = sourceContext().documentIds;
  return {asking, openingConversation, awaitingRestore:!!resumeId,
    unavailable:!!ids?.some(sourceBlocked), scopeLoading:!!ids?.some(id => hooks.scopeLoading?.(id)),
    comparing:comparisonVisible, selected:ids?.length || 0,
    hasConversation:!!conversation, activeId:conversation?.id,
    hasContent:comparisonVisible ? !!comparisonPanel : !!(conversation?.turns.length || questionPanel)};
}
export function updateScope(records) {
  scopeRecords = records;
  hooks.renderLibraryScope?.();
}

function resetThread({keepScope = false, keepText = false} = {}) {
  const text = keepText ? $('#questionInput').value : '';
  const ids = keepScope ? normalIds() : null;
  const wasGenerating = asking && !!activeSubmission;
  stopQuestion();
  questionSequence++;
  openingConversation = false; resumeId = null; questionAnchor = null;
  conversation = null; questionPanel = null;
  rememberConversation(null); rememberScope(ids);
  if (!keepScope) selectedBooks = [];
  if (chatEnabled()) renderHistoryList();
  $('#questionInput').value = text;
  if (wasGenerating) toast('已停止等待，上游可能仍在处理或计费。');
}

export function selectSources(books) {
  if (asking || openingConversation) return false;
  if (books !== null && (!Array.isArray(books) || !books.length || books.length > 20)) return false;
  const ids = books?.map(book => book.document_id) ?? null;
  if (ids && (new Set(ids).size !== ids.length || ids.some(id => !id || hooks.isUnavailable(id)))) return false;
  if (comparisonVisible) {
    if (books?.length !== 2 || books.some(isStructuredDocument)) return false;
    if (!sameIds(ids,comparisonBooks.map(b => b.document_id))) comparisonPanel = null;
    comparisonBooks = books.slice();
  } else {
    if (!sameIds(ids,normalIds()) || resumeId) resetThread({keepText:true});
    selectedBooks = books?.slice() || [];
    if (!conversation) rememberScope(ids);
  }
  renderQuestionView(); hooks.changed();
  return true;
}

export function setComparisonMode(next) {
  if (next === comparisonVisible) return;
  const input = $('#questionInput');
  if (next) {
    ordinaryDraft = input.value;
    input.value = comparisonDraft ?? ordinaryDraft;
  } else {
    comparisonDraft = input.value;
    input.value = ordinaryDraft;
  }
  comparisonVisible = next;
  if (next && !comparisonBooks.length && selectedBooks.length === 2 && !selectedBooks.some(isStructuredDocument)) {
    comparisonBooks = selectedBooks.slice();
  }
  renderQuestionView();
}

function changeSettings() {
  setComparisonMode(mode() === 'compare');
  const saved = conversation?.settings;
  if (saved && !comparisonVisible && ((generates() && saved.generation_strategy !== strategy())
      || saved.retrieval_mode !== $('#retrievalMode').value)) {
    resetThread({keepScope:true,keepText:true});
    toast('已保留资料范围并另开对话。原对话在历史中。');
  }
  if (generates() && strategy() !== 'fixed') questionAnchor = null;
  renderQuestionView(); hooks.changed();
}

export function invalidateDocument(ident) {
  const scope = conversation?.settings.document_ids;
  for (const turn of conversation?.turns || []) {
    if (turnUsesDocument(turn, id => id === ident)) invalidateTurn(turn);
    else if (turn.sources === null && turn.status === 'completed' && (!scope || scope.includes(ident))) {
      turn.status = 'sources_unconfirmed';
    }
  }
  if (questionPanel?.result?.citations?.some(c => c.document_id === ident)
      || questionPanel?.submission.documentIds?.includes(ident)) {
    questionPanel = {...questionPanel, kind:'invalid', result:null};
  }
  if (comparisonPanel?.submission.documentIds.includes(ident)) comparisonPanel = {...comparisonPanel,kind:'invalid',result:null};
  selectedBooks = selectedBooks.filter(b => b.document_id !== ident);
  renderQuestionView();
  if (chatEnabled()) {
    $('#historyPanel').innerHTML = '';
    refreshConversations();
  }
  hooks.changed();
}

function citationPosition(citation) {
  if (citation.section) return citation.section;
  const record = scopeRecords.find(doc => doc.document_id === citation.document_id)
    || selectedBooks.find(b => b.document_id === citation.document_id);
  if (Number.isInteger(citation.start_offset) && citation.end_offset === undefined && !record) return '原文位置 ' + citation.page_number;
  return isStructuredDocument(record) ? '正文位置 ' + citation.page_number : '第 ' + citation.page_number + ' 页';
}
function anchorPage(citation) {
  return `《${citation.document_title}》${citationPosition(citation)}`;
}
function anchorCitation(anchor) {
  if (anchor.match) {
    const ids = normalIds();
    if (anchor.unavailableForFollowup || ids?.length !== 1 || ids[0] !== anchor.document_id || sourceBlocked(anchor.document_id)) return null;
    return {document_id:anchor.document_id, page_number:anchor.page_number, start_offset:anchor.start_offset, quote:anchor.match, section:anchor.sourceLabel};
  }
  const turn = conversation?.turns.find(item => item.id === anchor.turn_id);
  if (turn?.status !== 'completed' || turn.result?.outcome !== 'answered') return null;
  return turn.result.citations.find(item => item.citation_id === anchor.citation_id && !item.unavailableForFollowup && !hooks.isUnavailable(item.document_id));
}
export function canAskAboutMatch(id) {
  const ids = normalIds();
  return !asking && !openingConversation && !resumeId && mode() === 'ask'
    && ids?.length === 1 && ids[0] === id && !sourceBlocked(id);
}
export function selectManualMatch(anchor, preview = '', sourceLabel = '') {
  if (!canAskAboutMatch(anchor.document_id)) return false;
  questionAnchor = {...anchor, preview, sourceLabel};
  const last = conversation?.turns.at(-1);
  if (!$('#questionInput').value.trim() && last?.result?.outcome === 'insufficient_evidence') $('#questionInput').value = last.question;
  renderQuestionComposer();
  return true;
}
function draftCitation() {
  return questionAnchor && mode() === 'ask' && !openingConversation && !resumeId ? anchorCitation(questionAnchor) : null;
}
export function renderQuestionComposer() {
  const anchor = mode() === 'ask' ? questionAnchor : null;
  const citation = draftCitation();
  $('#questionAnchor').hidden = !anchor;
  $('#openQuestionAnchor').hidden = !citation;
  $('#questionAnchorLabel').textContent = !anchor ? '' : !citation ? '所选原文已不可用，请重新选取或取消。'
    : anchor.match ? '关于' + citationPosition(citation) + '的「' + citation.quote + '」' : '追问原文 · ' + anchorPage(citation);
  const preview = citation && anchor?.match ? anchor.preview : '';
  $('#questionAnchorPreview').hidden = !preview;
  $('#questionAnchorPreview').textContent = preview || '';
  hooks.renderLibraryScope?.();
  const followup = generates() && !!conversation?.turns.length;
  $('#questionLabel').textContent = followup ? '继续追问' : '你的问题';
  $('#questionInput').placeholder = mode() === 'compare' ? '两份 PDF 在哪些方面需要对比？'
    : anchor ? '关于这段原文，你想问什么？' : mode() === 'search' ? '输入关键词、错误码或想查的内容…'
    : followup ? '继续追问…' : mode() === 'agent' ? '描述要查明的问题，Agent 会按证据继续检索…' : '问问资料里的内容…';
}
function userMessage(submission, saved = false) {
  const {question, sourceAnchor, scopeLabel, documentIds, retrievalMode, mode} = submission;
  const cited = sourceAnchor && anchorCitation(sourceAnchor);
  let context = '';
  if (cited) {
    const match = Boolean(sourceAnchor.match);
    const key = match ? 'match:' + [cited.document_id, cited.page_number, cited.start_offset, cited.quote.length].join(':')
      : sourceAnchor.turn_id + ':' + cited.citation_id;
    const label = match ? '关于' + citationPosition(cited) + '的「' + cited.quote + '」' : '关于' + anchorPage(cited) + ' · 引用 [' + cited.citation_id + ']';
    currentCitations.set(key, cited);
    context = `<button type="button" class="text-button source-anchor-link" data-citation-id="${esc(key)}">${esc(label)}</button>`;
  }
  if (saved) return `<div class="chat-user">${context}<p>${esc(question)}</p></div>`;
  const labels = mode === 'compare' ? `<p class="pair">A　${esc(submission.labels[0])}<br>B　${esc(submission.labels[1])}</p>` : '';
  const label = mode === 'compare' ? 'PDF 对比' : mode === 'ask' ? '生成回答' : '原文证据';
  return `<section class="chat-user" data-submission-context>${context}${labels}
    <p><span data-submitted-question>${esc(question)}</span></p>
    <details class="query-context"><summary>本次范围</summary><span data-submitted-scope>${esc(scopeLabel)}</span>
    <span data-submitted-mode>${label} · ${esc(retrievalNames[retrievalMode])}</span>${documentIds?.length ? `<small>文档 ID　${esc(documentIds.join(' / '))}</small>` : ''}</details></section>`;
}
function markdown(text, citations, prefix) {
  // Render only the formatting used by the answer protocol. Document/model text stays escaped.
  function inline(value) {
    return esc(value).replace(/`([^`]+)`/g, '<code>$1</code>').replace(/\[(\d+)\]/g, (whole, id) => {
      const citation = citations.find(c => c.citation_id === Number(id));
      return citation ? `<button class="inline-citation" data-citation-id="${esc(prefix)}${citation.citation_id}" aria-label="查看引用 ${id}">${whole}</button>` : whole;
    });
  }
  return text.split('\n').filter(line => line.trim()).map(line => {
    if (/^#{1,3}\s/.test(line)) return `<h3>${inline(line.replace(/^#+\s*/,''))}</h3>`;
    if (/^[-*]\s/.test(line)) return `<p class="answer-item">${inline(line.slice(2))}</p>`;
    return `<p>${inline(line)}</p>`;
  }).join('');
}
function evidence(citations, prefix, found, follow = false) {
  if (!citations.length) return '';
  const items = citations.map(c => {
    const key = esc(prefix + c.citation_id);
    currentCitations.set(prefix + c.citation_id,c);
    const url = safeUrl(c.source_url);
    const title = [c.document_title, c.document_version, citationPosition(c)].filter(Boolean).join(' · ');
    const link = `<button class="evidence-open" data-citation-id="${key}">
      <span class="source-number">${c.side ? esc(c.side.toUpperCase()) + ' ' : ''}[${c.citation_id}]</span>
      <span>${esc(title)}</span>${icon('arrow-up-right')}</button>`;
    const quote = `<blockquote class="quote-text">${esc(c.quote)}</blockquote>`;
    const action = follow && !c.unavailableForFollowup
      ? `<button type="button" class="text-button source-followup" data-anchor-citation="${key}" aria-label="就${esc(anchorPage(c))}的引用 [${c.citation_id}] 追问">就这段追问</button>` : '';
    const origin = url ? `<a href="${esc(url)}" target="_blank" rel="noopener noreferrer">登记来源 ↗</a>` : '';
    return `<li><div class="evidence-heading">${link}${action}</div>${found ? quote + origin : `<details><summary>查看摘录</summary>${quote}${origin}</details>`}</li>`;
  }).join('');
  return `<section class="evidence" aria-label="引用与原文"><h3>${found ? '相关摘录' : '引用来源'} <small>${citations.length}</small></h3><ol>${items}</ol></section>`;
}

function answer(result, submission, turnId = null) {
  const sources = result.citations || [];
  if (sources.some(c => hooks.isUnavailable(c.document_id))) return invalidNotice;
  const prefix = turnId ? turnId + ':' : '';
  const found = result.outcome === 'evidence_found';
  const follow = !!turnId && !turnId.startsWith('local-') && submission.strategy === 'fixed' && result.outcome === 'answered';
  const title = {needs_clarification:'需要补充信息', insufficient_evidence:'资料依据不足'}[result.outcome];
  const followUps = (result.follow_up_questions || []).map(question => `<li>${esc(question)}</li>`).join('');
  // Report only what can be checked in these excerpts. The rest of a book may contain the term.
  const input = submission.question.trim();
  const literal = input.length <= 100 && /^[\p{Script=Latin}\p{N}][\p{Script=Latin}\p{N}\p{P}\p{S}]*$/u.test(input)
    ? input : '';
  const partial = found && submission.mode === 'search' && literal &&
    !sources.some(c => c.quote?.toLowerCase().includes(literal.toLowerCase()));
  const note = partial ? '<p class="partial-match">这些摘录里没有连续出现「' + esc(literal) + '」。请核对原词。</p>' : '';
  let find = '';
  const ids = normalIds();
  const lookup = partial || result.outcome === 'insufficient_evidence'
    || (literal && !sources.length && result.outcome === 'needs_clarification');
  if (lookup && ids?.length === 1 && ids[0] === submission.documentIds?.[0]) {
    const labels = [...new Set(submission.question.match(/\b[A-Z][A-Z0-9_-]{1,63}\b/g) || [])];
    const term = literal || (labels.length === 1 ? labels[0] : '');
    const text = term ? '查本书中的「' + term + '」' : '在这份资料中查原词';
    find = `<button type="button" class="text-button" data-find-in-manual="${esc(ids[0])}" data-find-term="${esc(term)}">${esc(text)}</button>`;
  }
  const agent = ['tools','agent'].includes(submission.strategy) && result.generation?.agent;
  const actions = toolActions(agent) + retryActions(result.generation?.retry);
  const label = submission.mode === 'search' ? '原文检索' : submission.strategy === 'agent' ? 'Agent 查证' : '资料问答';
  return `<div class="chat-answer"><div class="chat-assistant-label">${icon(submission.mode === 'search' ? 'search' : 'layers')}${label}</div>
    ${actions}${title ? `<h3>${title}</h3>` : ''}<div class="answer-prose">${markdown(result.answer, sources, prefix)}</div>
    ${followUps ? `<ul class="follow-up">${followUps}</ul>` : ''}${note}${find}
    ${evidence(sources,prefix,found,follow)}</div>`;
}

function comparison(result, submission) {
  const sources = result.citations || [];
  if (submission.documentIds.some(id => hooks.isUnavailable(id))) return invalidNotice;
  if (!sameIds(result.document_ids,submission.documentIds)
      || sources.some(c => !['a','b'].includes(c.side) || c.document_id !== submission.documentIds[c.side === 'a' ? 0 : 1])) {
    return '<p class="state-error">对比来源与所选文档不一致，请重新提交。</p>';
  }
  const cell = value => `<p>${esc(value.text)}</p>` + value.citation_ids.map(id => {
    const c = sources.find(source => source.citation_id === id);
    return c ? `<button class="inline-citation" data-citation-id="compare:${id}">${c.side.toUpperCase()} · ${esc(citationPosition(c))} [${id}]</button>` : '';
  }).join(' ');
  const rows = result.rows.map(row => `<tr><th scope="row">${esc(row.topic)}</th>
    <td data-label="资料 A">${cell(row.a)}</td><td data-label="资料 B">${cell(row.b)}</td>
    <td data-label="差异">${cell(row.difference)}</td></tr>`).join('');
  const table = rows ? `<div class="comparison-table-wrap"><table class="comparison-table"><caption>资料证据对比</caption>
    <thead><tr><th scope="col">对比点</th><th scope="col">资料 A</th><th scope="col">资料 B</th><th scope="col">差异</th></tr></thead>
    <tbody>${rows}</tbody></table></div>` : '<h3>两侧均未找到依据</h3><p>请具体描述要比较的内容，或更换资料后重试。</p>';
  return `<div class="chat-answer"><div class="chat-assistant-label">${icon('compare')}PDF 对比</div>
    ${table}<p class="qa-answer-note">${esc(result.notice)}</p>${evidence(sources,'compare:',false)}</div>`;
}

const invalidNotice = '<p class="chat-terminal">引用文档已删除或撤下，请重新选择资料。</p>';
function turnUsesDocument(turn, matchesId) {
  const refs = [...(turn.sources ?? []), ...(turn.result?.citations ?? [])];
  return refs.some(ref => matchesId(ref.document_id));
}
function invalidateTurn(turn) {
  turn.status = 'source_invalid'; turn.question = '关联来源已删除，历史内容已清理'; turn.result = null; turn.sources = [];
}
function panelContent({kind, submission, error, result}) {
  if (kind === 'result') return submission.mode === 'compare' ? comparison(result,submission) : answer(result,submission);
  if (kind === 'error') {
    return `${toolActions(error.agent)}<div class="chat-terminal state-error"><h3>本次请求失败</h3>
      <p>${esc(error.message)}</p><button class="secondary-button" id="retryQuestion">按当前输入重新提交</button>
      ${error.code === 'GENERATION_NOT_CONFIGURED' ? '<button class="secondary-button" id="switchEvidence">按当前输入检索原文</button>' : ''}
      ${error.traceId ? `<small>诊断编号　${esc(error.traceId)}</small>` : ''}</div>`;
  }
  if (kind === 'stopped') return '<p class="chat-terminal">已停止等待。上游可能仍在处理或计费，不会自动重发。</p>';
  if (kind === 'invalid') return invalidNotice;
  const label = submission.mode === 'compare' ? '正在分别检索两份资料并生成对比'
    : submission.mode === 'search' ? '正在检索原文' : submission.strategy === 'agent' ? 'Agent 正在查证资料' : '正在检索并生成回答';
  return `<p class="pending" role="status">${label}…</p>`;
}
function showPanel(view) {
  if (view.submission.mode === 'compare') comparisonPanel = view;
  else questionPanel = view;
  renderQuestionView();
  hooks.changed();
}
function renderTurn(turn) {
  if (turnUsesDocument(turn, hooks.isUnavailable)) invalidateTurn(turn);
  let html;
  if (turn.result && turn.status === 'completed') {
    const settings = conversation.settings;
    const submission = {question:turn.question, documentIds:settings.document_ids, mode:'ask',
      strategy:settings.generation_strategy, retrievalMode:settings.retrieval_mode, sourceAnchor:turn.source_anchor};
    html = userMessage(submission,true) + answer(turn.result,submission,turn.id);
  } else if (turn.status === 'sources_unconfirmed') {
    html = '<p class="chat-terminal">内容暂时隐藏，请重新打开当前会话核对删除后的历史。</p>';
  } else {
    const message = turn.status === 'source_invalid' ? '来源已删除或变更，此轮内容已清理。'
      : `本轮未完成（${esc(turn.error_code || '已停止')}）。可以继续提问。`;
    html = `<div class="chat-user"><p>${esc(turn.question)}</p></div>${toolActions(turn.agent)}<p class="chat-terminal">${message}</p>`;
  }
  return `<article class="chat-turn" data-turn-id="${esc(turn.id)}">${html}</article>`;
}

export function renderQuestionView() {
  currentCitations.clear();
  const turns = conversation?.turns || [];
  if (chatEnabled()) {
    $('#chatTranscript').innerHTML = comparisonVisible ? '' : turns.map(renderTurn).join('');
    $('#chatStatus').textContent = conversation ? `${turns.length} / 40 轮` : '';
    $('#deleteConversation').hidden = !conversation || comparisonVisible;
  }
  const panel = comparisonVisible ? comparisonPanel : questionPanel;
  $('#answerPanel').innerHTML = panel ? (panel.kind === 'invalid' ? '' : userMessage(panel.submission)) + panelContent(panel) : '';
  $('#answerPanel').hidden = !panel;
  renderQuestionComposer();
}
function revealLatest() {
  if ($('#askView').hidden || document.querySelector('dialog[open]')) return;
  const target = $('#answerPanel').hidden ? $('#chatTranscript').lastElementChild : $('#answerPanel');
  if (target && $('#messages').contains(target)) target.scrollIntoView({block:'start'});
}

async function ensureConversation(settings, sequence, signal) {
  if (!conversation) {
    // Establish the owner's httpOnly cookie before creating a thread.
    await api('/conversations',{signal});
    if (sequence !== questionSequence) return null;
    const created = await api('/conversations', {...jsonPost(settings),signal});
    if (sequence !== questionSequence) return null;
    conversation = created; resumeId = null; rememberConversation(created.id); rememberScope(null);
  }
  return conversation.id;
}
async function openConversation(id, restore = false) {
  stopQuestion();
  const sequence = ++questionSequence;
  openingConversation = true; hooks.changed();
  try {
    const record = await api('/conversations/' + encodeURIComponent(id));
    if (sequence !== questionSequence) return;
    if (record.id !== id) { toast('历史归属不匹配，当前对话未替换。'); return; }
    questionAnchor = null; selectedBooks = []; rememberScope(null);
    conversation = record; resumeId = null; questionPanel = null; rememberConversation(id);
    if (comparisonVisible) comparisonDraft = $('#questionInput').value;
    comparisonVisible = false;
    $('#retrievalMode').value = record.settings.retrieval_mode;
    const savedMode = record.settings.generation_strategy === 'fixed' ? 'ask' : record.settings.generation_strategy;
    $('#answerMode').value = hooks.canGenerate?.(savedMode) === false ? 'search' : savedMode;
    if (!restore) { $('#questionInput').value = ''; hooks.navigate('ask'); }
    renderQuestionView(); renderHistoryList(); hooks.changed();
    if (!$('#questionInput').value) revealLatest();
  } catch (error) { if (sequence === questionSequence) toast(error.message); }
  finally {
    if (sequence === questionSequence) { openingConversation = false; hooks.changed(); }
  }
}

function renderHistoryList() {
  $('#historyPanel').innerHTML = conversationList.length
    ? conversationList.map(item => `<button class="history-row" data-conversation="${esc(item.id)}" title="${esc(item.title)}"
          ${conversation?.id === item.id ? 'aria-current="true"' : ''}>${icon('chat')}<span>${esc(item.title)}</span></button>`).join('')
    : '<p class="history-empty">生成的对话会保存在这里</p>';
}
async function refreshConversations() {
  const sequence = ++historySequence;
  try {
    const result = await api('/conversations');
    if (sequence !== historySequence) return;
    conversationList = result.conversations;
    renderHistoryList();
  } catch {
    if (sequence !== historySequence) return;
    conversationList = [];
    $('#historyPanel').innerHTML = '<button class="text-button" id="refreshHistory">重试读取对话</button>';
  }
}

function captureSubmission() {
  const question = $('#questionInput').value.trim();
  if (!question) { toast('请先描述问题。'); $('#questionInput').focus(); return null; }
  const retrievalMode = $('#retrievalMode').value;
  const action = generates() ? 'ask' : mode();
  const {documentIds, books} = sourceContext();
  if (documentIds?.some(sourceBlocked)) {
    toast('所选资料不可检索，请重新选择资料。'); return null;
  }
  if (retrievalMode !== 'lexical' && hooks.retrieval()?.vector.state !== 'ready') {
    toast('所选检索方式尚未就绪，请切换检索方式或准备索引。'); return null;
  }
  if (action === 'compare' && books.length !== 2) {
    toast('请选择两份不同的 PDF。'); hooks.pickSources?.(); return null;
  }
  if (action !== 'search' && hooks.canGenerate?.(mode()) === false) {
    toast('当前模型无法使用此方式，请检查模型设置。'); return null;
  }
  const labels = documentIds?.map(id => {
    const book = books.find(b => b.document_id === id) || scopeRecords.find(doc => doc.document_id === id);
    return book ? bookLabel(bookInfo(book)) : hooks.sourceLabel?.(id) || id.slice(0,8);
  });
  const submission = {question, mode:action, retrievalMode, strategy:strategy(), documentIds, labels,
    scopeLabel:labels?.join('、') || '全部可检索文档'};
  if (action === 'ask' && questionAnchor) {
    const anchor = questionAnchor;
    if (!draftCitation()) { toast('所选原文已不可用，请重新选取或取消。'); return null; }
    submission.sourceAnchor = anchor.match
      ? {document_id:anchor.document_id, page_number:anchor.page_number, start_offset:anchor.start_offset, match:anchor.match}
      : {turn_id:anchor.turn_id, citation_id:anchor.citation_id};
  }
  return submission;
}

async function confirmTurn(result, submission, sequence, signal) {
  const {question, sourceAnchor} = submission;
  const id = conversation.id;
  const sources = result.generation?.status === 'not_called' ? [] : null;
  conversation.turns.push({id:`local-${sequence}`, question, status:'completed', result, sources, source_anchor:sourceAnchor});
  if (result.outcome !== 'needs_clarification') questionAnchor = null;
  questionPanel = null; activeSubmission = null;
  renderQuestionView(); hooks.changed();
  if ($('#questionInput').value.trim() === question) {
    $('#questionInput').value = '';
    revealLatest();
  }
  let saved;
  try {
    saved = await api('/conversations/' + encodeURIComponent(id), {signal});
  } catch {
    if (sequence === questionSequence) toast('回答已完成，但历史未能刷新。已保留答案和引用，请勿重复生成。');
    return;
  }
  if (sequence !== questionSequence || conversation?.id !== id) return;
  if (saved.id !== id) { toast('回答已完成，但历史归属不匹配，当前答案和引用已保留。'); return; }
  const localTurn = conversation.turns.at(-1);
  const savedTurn = saved.turns.at(-1);
  const live = result.generation?.agent;
  const summary = savedTurn?.result?.generation?.agent;
  // Only show transient query text on the matching, source-verified turn. Reopening uses server summaries.
  if (Array.isArray(live?.queries) && summary?.mode === 'agent' && saved.turns.length === conversation.turns.length
      && localTurn.status === 'completed' && localTurn.result === result
      && savedTurn.status === 'completed' && savedTurn.question === question && savedTurn.result.answer === result.answer
      && Array.isArray(savedTurn.sources) && !turnUsesDocument(savedTurn, hooks.isUnavailable)) {
    summary.queries = live.queries; summary.max_queries = live.max_queries;
  }
  conversation = saved; renderQuestionView();
}

export async function runQuestion() {
  if (asking || openingConversation || !hooks.can('queryInputs')) return;
  if (resumeId) { toast('上次对话尚未恢复，请重试恢复，或重新选择资料。'); return; }
  const submission = captureSubmission();
  if (!submission || hooks.canSubmit?.() === false) return;
  const {question,mode:action,documentIds,retrievalMode,strategy:method} = submission;
  const sequence = ++questionSequence;
  const anchor = questionAnchor;
  activeSubmission = submission;
  questionController = new AbortController();
  const signal = questionController.signal, revision = hooks.modelRevision();
  $('#stopQuestion').hidden = false;
  asking = true; $('#askForm').setAttribute('aria-busy','true');
  showPanel({kind:'waiting',submission}); revealLatest();
  try {
    const payload = {question, document_ids:documentIds, retrieval_mode:retrievalMode};
    if (action === 'ask' && method !== 'fixed') payload.generation_strategy = method;
    if (action === 'ask' && chatEnabled()) {
      const settings = {document_ids:documentIds, retrieval_mode:retrievalMode, generation_strategy:method};
      payload.conversation_id = await ensureConversation(settings, sequence, signal);
      if (!payload.conversation_id || sequence !== questionSequence) return;
      if (anchor) {
        if (!anchorCitation(anchor)) throw new Error('所选原文已不可用，请重新选取或取消。');
        payload.source_anchor = submission.sourceAnchor;
      }
    }
    const options = jsonPost(payload);
    if (action !== 'search') options.headers['X-Model-Revision'] = revision;
    const result = await api('/'+action, {...options, signal});
    if (sequence !== questionSequence) return;
    if (payload.conversation_id) {
      if (conversation?.id !== payload.conversation_id) return;
      await confirmTurn(result,submission,sequence,signal);
      if (sequence !== questionSequence) return;
    } else {
      showPanel({kind:'result',result,submission}); revealLatest();
      if (!chatEnabled() && action !== 'compare') rememberQuestion(question);
    }
    if (payload.conversation_id || !chatEnabled()) renderHistory();
  } catch(error) {
    if (sequence !== questionSequence) return;
    if (['MODEL_CONFIG_CHANGED','MODEL_SESSION_EXPIRED','MODEL_SESSION_MISSING'].includes(error.code)) await hooks.refreshModel();
    if (sequence !== questionSequence) return;
    if (documentIds?.length === 1 && (error.status === 410 || error.code === 'DOCUMENT_NOT_FOUND')) {
      hooks.invalidateDocument(documentIds[0]); toast('所选文档已不存在，请选择新范围。');
    }
    if (action === 'ask' && anchor && error.code === 'SOURCE_ANCHOR_UNAVAILABLE') {
      const cited = anchorCitation(anchor);
      if (anchor.match) anchor.unavailableForFollowup = true;
      else if (cited) cited.unavailableForFollowup = true;
    }
    showPanel({kind:'error', error, submission}); revealLatest();
    if (conversation && action === 'ask') refreshConversations();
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

export function newQuestion({keepScope=false}={}) {
  resetThread({keepScope});
  comparisonPanel = null; comparisonBooks = []; comparisonVisible = false;
  comparisonDraft = null; ordinaryDraft = '';
  if (mode() === 'compare') $('#answerMode').value = hooks.canGenerate?.('ask') ? 'ask' : 'search';
  renderQuestionView();
  hooks.changed();
  $('#questionInput').focus();
}

function finishQuestion() {
  asking = false; questionController = null; activeSubmission = null;
  $('#stopQuestion').hidden = true;
  $('#askForm').removeAttribute('aria-busy');
  hooks.changed();
}
export function stopQuestion() {
  if (!asking) return;
  questionSequence++;
  questionController?.abort();
  if (activeSubmission) showPanel({kind:'stopped', submission:activeSubmission});
  else { renderQuestionView(); toast('已停止等待历史刷新，回答保留。'); }
  finishQuestion();
}

export function initQuestions(callbacks) {
  hooks = callbacks;
  draftIds = restoreScope();
  $('#answerMode').addEventListener('change',changeSettings);
  $('#retrievalMode').addEventListener('change',changeSettings);
  $('#askForm').addEventListener('submit', event => { event.preventDefault(); runQuestion(); });
  $('#questionInput').addEventListener('keydown', event => {
    if (event.key !== 'Enter' || event.shiftKey || event.isComposing || event.keyCode === 229 || event.repeat) return;
    event.preventDefault(); runQuestion();
  });
  $('#stopQuestion').addEventListener('click', stopQuestion);
  if (chatEnabled()) {
    $('#deleteConversation').addEventListener('click', async () => {
      if (!conversation || asking || !confirm('删除当前本地对话？资料会保留。')) return;
      const id = conversation.id, sequence = questionSequence;
      try {
        await api('/conversations/' + encodeURIComponent(id), {method:'DELETE',headers:{'Content-Type':'application/json'},body:'{}'});
        if (sequence === questionSequence && conversation?.id === id) newQuestion({keepScope:true});
        await refreshConversations();
      } catch (error) { toast(error.message); }
    });
    refreshConversations();
    resumeId = draftIds ? null : storedConversation();
    if (resumeId) openConversation(resumeId,true);
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.hasAttribute('data-find-in-manual')) hooks.openManualFind?.(button.dataset.findInManual, button.dataset.findTerm);
    if (button.hasAttribute('data-anchor-citation')) {
      if (conversation?.settings.generation_strategy !== 'fixed' || openingConversation || asking) return;
      const [turnId,citationId] = button.dataset.anchorCitation.split(':');
      const anchor = {turn_id:turnId, citation_id:Number(citationId)};
      if (!anchorCitation(anchor)) { toast('这段原文已不可用，请重新选择。'); return; }
      if (hooks.canGenerate?.('ask') === false) { toast('请先连接模型再追问。'); return; }
      $('#answerMode').value = 'ask';
      questionAnchor = anchor; hooks.changed(); renderQuestionComposer(); $('#questionInput').focus();
    }
    if (button.id === 'retryVisitorConversation' && resumeId && !openingConversation) openConversation(resumeId,true);
    if (button.id === 'refreshHistory') refreshConversations();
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
      if (item) { hooks.navigate('ask'); newQuestion(); $('#questionInput').value=item.question; }
    }
    if (button.id === 'clearHistory' && confirm('清除当前浏览器的最近问题？不会删除文档或模型配置。')) { clearHistory(); renderHistory(); }
    if (button.id === 'retryQuestion') runQuestion();
    if (button.id === 'switchEvidence') { $('#answerMode').value='search'; changeSettings(); runQuestion(); }
  });
}
