import {$, esc, safeUrl, docTitle, toast, rememberQuestion, history, clearHistory} from './ui.js';
import {api, jsonPost} from './http.js';
import {strategyNames, toolActions, retryActions} from './tool-actions.js';

let asking = false, questionSequence = 0, questionController = null, lastResultIds = new Set();
let currentCitations = new Map();
let activeSubmission = null;
let hooks, scopeRecords = [];
let conversation = null, conversationList = [];
// Confirmed chat answers belong to conversation.turns. Other panel states retain
// their data and owner, never a second HTML/citation snapshot of the same result.
let comparisonVisible = false, questionPanel = null;
const chatEnabled = () => $('#chatTranscript')?.dataset?.chat === 'enabled';
const storedConversation = () => { try { return localStorage.getItem('ragActiveConversation'); } catch { return null; } };
function rememberConversation(id) { try { if (id) localStorage.setItem('ragActiveConversation', id); else localStorage.removeItem('ragActiveConversation'); } catch {} }
const retrievalNames = {lexical:'词法 TF / BM25',dense:'本地 BGE 向量',hybrid:'词法 + 向量混合'};
export const state = () => ({asking});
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
  $('#askScope').innerHTML = '<option value="all">全部可检索文档</option>' + records.filter(doc => doc.queryable && !hooks.isUnavailable(doc.document_id)).map(doc => `<option value="${esc(doc.document_id)}">${esc(docTitle(doc))}</option>`).join('');
  // A missing page entry is not deletion. Even an unavailable selection stays explicit.
  if (previous && previous !== 'all' && ![...$('#askScope').options].some(option => option.value === previous)) {
    const option = new Option(previousLabel || '已选文档', previous);
    option.disabled = !!unavailable;
    if (unavailable && !option.textContent.endsWith('（不可用，请重新选择）')) option.textContent += '（不可用，请重新选择）';
    $('#askScope').add(option);
  }
  if ([...$('#askScope').options].some(option => option.value === previous)) $('#askScope').value = previous;
  for (const side of ['A', 'B']) {
    const select = $('#compare' + side);
    if (!select) continue;
    const saved = select.value, label = select.selectedOptions[0]?.textContent;
    const current = records.find(doc => doc.document_id === saved);
    const unavailable = hooks.isUnavailable(saved) || (current && !current.queryable);
    select.innerHTML = '<option value="">选择已就绪的 PDF</option>' + records.filter(doc => doc.queryable && !hooks.isUnavailable(doc.document_id)).map(doc => `<option value="${esc(doc.document_id)}">${esc(doc.summary.original_filename)} · ${esc(docTitle(doc))}</option>`).join('');
    if (saved && !current && !unavailable && label) select.add(new Option(label, saved));
    if (!unavailable && [...select.options].some(option => option.value === saved)) select.value = saved;
  }
  const ready = records.filter(doc => doc.queryable && !hooks.isUnavailable(doc.document_id)).length;
  if ($('#compareAvailability')) $('#compareAvailability').textContent = ready < 2 ? '本页不足两篇已就绪 PDF；可在管理页切换文档页，或上传并完成索引后刷新。跨页已选文档会保留。' : '可选择本页文档；跨页已选文档会保留。对比问题会保留在输入框中。';
}
export function invalidateDocument(ident) {
  let changed = false;
  if (conversation) {
    for (const turn of conversation.turns) if (turn.result?.citations?.some(c => c.document_id === ident)) {
      invalidateTurn(turn); changed = true;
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
  if (submission.mode === 'compare') return `<section class="qa-submission-context" data-submission-context aria-label="本次对比"><p><strong>对比问题：</strong>${esc(submission.question)}</p><p><strong>PDF A：</strong>${esc(submission.labels[0])}</p><p><strong>PDF B：</strong>${esc(submission.labels[1])}</p><p>按问题检索的证据对比 · ${esc(retrievalNames[submission.retrievalMode])}</p></section>`;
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
    return c ? `<button class="inline-citation" data-citation-id="compare:${id}">${c.side.toUpperCase()} · 物理第 ${c.page_number} 页 [${id}]</button>` : '';
  }).join(' ')}`;
  const table = result.rows.length ? `<div class="comparison-table-wrap"><table class="comparison-table"><caption>PDF 证据对比表</caption><thead><tr><th scope="col">对比点</th><th scope="col">PDF A 内容</th><th scope="col">PDF B 内容</th><th scope="col">差异结论</th></tr></thead><tbody>${result.rows.map(row => `<tr><th scope="row">${esc(row.topic)}</th><td data-label="PDF A 内容">${cell(row.a)}</td><td data-label="PDF B 内容">${cell(row.b)}</td><td data-label="差异结论">${cell(row.difference)}</td></tr>`).join('')}</tbody></table></div>` : '<div class="qa-empty-state"><h3>两侧均未找到依据</h3><p>请具体描述要比较的主题，或更换文档后重新提交；不能据此判断两篇文档相同。</p></div>';
  const evidence = sources.map(c => `<article class="response-source evidence-item"><h3><button class="evidence-open" data-citation-id="compare:${c.citation_id}">${c.side.toUpperCase()} [${c.citation_id}] ${esc(c.document_title)} · 物理第 ${c.page_number} 页 ↗</button></h3><details><summary>查看原文证据</summary><blockquote class="quote-text">${esc(c.quote)}</blockquote></details></article>`).join('');
  $('#answerPanel').innerHTML = submissionContext(submission) + '<div class="qa-result-header"><h2>PDF 对比</h2><span class="result-label">请核对两侧引用</span></div>' + `<p class="qa-answer-note">${esc(result.notice)}</p>` + table + (sources.length ? `<section class="qa-evidence" aria-label="对比来源">${evidence}</section>` : '');
  document.body.classList.add('has-results'); $('#answerPanel').hidden = false;
}
function renderResult(result, submission) {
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
  const sourceCards = sources.map(citation => {
    const sourceUrl = safeUrl(citation.source_url);
    const quote = `<blockquote class="quote-text">${esc(citation.quote)}</blockquote>`;
    return `<article class="response-source evidence-item"><h3><button class="evidence-open" data-citation-id="${citation.citation_id}">[${citation.citation_id}] ${esc(citation.document_title)} · 物理第 ${citation.page_number} 页 ↗</button></h3>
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

function settingsFor(submission) {
  return {document_ids: submission.scope === 'all' ? null : [submission.scope],
    retrieval_mode: submission.retrievalMode, generation_strategy: submission.strategy};
}
function invalidateTurn(turn) {
  turn.status = 'source_invalid'; turn.question = '关联来源已删除，历史内容已清理'; turn.result = null;
}
function renderPanel(view) {
  const {kind, submission, error} = view;
  if (kind === 'result') { renderResult(view.result, submission); return; }
  let message;
  if (kind === 'error') {
    message = `${toolActions(error.agent)}<div class="qa-empty-state state-error"><h3>本次请求失败</h3><p>${esc(error.message)}${error.traceId ? ' · 诊断编号 ' + esc(error.traceId) : ''}</p><button class="secondary-button" id="retryQuestion">按当前输入重新提交</button>${error.code === 'GENERATION_NOT_CONFIGURED' ? '<button class="secondary-button" id="switchEvidence">按当前输入检索原文</button>' : ''}</div>`;
  } else if (kind === 'stopped') {
    message = '<div class="qa-empty-state"><h3>已停止等待</h3><p>上游请求可能仍在处理或计费；不会自动重发，也不会显示迟到结果。</p></div>';
  } else if (kind === 'invalid') {
    message = '<div class="qa-empty-state"><h3>引用文档已删除或撤下</h3><p>先前结果已清除，请重新查询。</p></div>';
  } else {
    message = `<div class="qa-empty-state" role="status"><h3>${submission.mode === 'compare' ? '正在分别检索两篇 PDF 并生成对比…' : submission.mode === 'ask' ? '正在检索并生成回答…' : '正在检索 PDF 原文…'}</h3><p>请稍候，本次请求不会重复提交。</p></div>`;
  }
  $('#answerPanel').innerHTML = submissionContext(submission) + message;
  $('#answerPanel').hidden = false;
}
function showPanel(view) {
  if (view.submission.mode !== 'compare') questionPanel = {...view, conversationId:conversation?.id || null};
  renderPanel(view);
}
function renderQuestionView() {
  if (comparisonVisible) return;
  if (chatEnabled()) renderConversation();
  else {
    currentCitations.clear(); lastResultIds.clear();
    $('#answerPanel').innerHTML = ''; $('#answerPanel').hidden = true;
  }
  if (questionPanel && questionPanel.conversationId === (conversation?.id || null)) renderPanel(questionPanel);
}
function renderConversation() {
  if (!chatEnabled()) return;
  currentCitations.clear(); lastResultIds.clear();
  const turns = conversation?.turns || [];
  const cards = [];
  for (const turn of turns) {
    // A late history read cannot bring a locally deleted source back into view.
    if (turn.result?.citations?.some(c => hooks.isUnavailable(c.document_id))) invalidateTurn(turn);
    let html;
    if (turn.result && turn.status === 'completed') {
      const settings = conversation.settings;
      const scope = settings.document_ids?.[0] || 'all';
      renderResult(turn.result, {question: turn.question, scope, scopeLabel: scope === 'all' ? '全部可检索文档' : scope,
        mode: 'ask', strategy: settings.generation_strategy, retrievalMode: settings.retrieval_mode});
      // 每轮都可能出现引用 [1]，点击映射必须带上轮次 ID，避免历史引用跳到另一轮的原文。
      html = $('#answerPanel').innerHTML.replace(/data-citation-id="(\d+)"/g, (_, id) => `data-citation-id="${turn.id}:${id}"`);
      html = html.replace(/<section\b[^>]*data-submission-context[^>]*>[\s\S]*?<\/section>/,
        `<div class="chat-user"><small>你</small><p>${esc(turn.question)}</p></div>`);
      html = html.replace('<div class="qa-result-header">', '<div class="chat-assistant-label">知援</div><div class="qa-result-header">');
      for (const citation of turn.result.citations || []) {
        currentCitations.delete(String(citation.citation_id));
        currentCitations.set(`${turn.id}:${citation.citation_id}`, citation);
      }
    } else {
      html = `<div class="chat-user">${esc(turn.question)}</div>${toolActions(turn.agent)}<p class="chat-terminal">${turn.status === 'source_invalid'
        ? '来源已删除或变更，此轮内容已清理，不会再作为对话背景发送。'
        : `本轮未完成（${esc(turn.error_code || '已停止')}）。可继续提出新问题；不会自动重发。`}</p>`;
    }
    cards.push(`<article class="chat-turn" data-turn-id="${esc(turn.id)}">${html}</article>`);
  }
  $('#chatTranscript').innerHTML = cards.join('');
  $('#answerPanel').innerHTML = ''; $('#answerPanel').hidden = true;
  $('#chatStatus').textContent = conversation ? `${turns.length} / 40 轮 · 本机保存 · 最近最多 4 轮作为背景` : '新对话 · 不会自动调用模型';
  $('#deleteConversation').hidden = !conversation;
}
async function ensureConversation(submission, sequence) {
  const settings = settingsFor(submission);
  if (conversation && JSON.stringify(conversation.settings) !== JSON.stringify(settings)) {
    conversation = null; questionPanel = null; rememberConversation(null); renderConversation();
    toast('范围或回答方式已变化，已开始新对话。旧对话仍保存在左侧。');
  }
  if (!conversation) {
    await api('/conversations');
    if (sequence !== questionSequence) return null;
    const created = await api('/conversations', jsonPost(settings));
    if (sequence !== questionSequence) return null;
    conversation = created; rememberConversation(created.id);
  }
  return conversation.id;
}
// 切换历史也使用问答请求序号，旧会话的答案或历史回读都不能替换新选中的会话。
async function openConversation(id) {
  stopQuestion();
  const sequence = ++questionSequence;
  try {
    const record = await api('/conversations/' + encodeURIComponent(id));
    if (sequence !== questionSequence) return;
    if (record.id !== id) { toast('历史归属不匹配，当前对话未替换。'); return; }
    conversation = record; questionPanel = null; rememberConversation(id);
    $('#generationStrategy').value = record.settings.generation_strategy;
    $('#retrievalMode').value = record.settings.retrieval_mode;
    const scope = record.settings.document_ids?.[0] || 'all';
    if (![...$('#askScope').options].some(option => option.value === scope)) $('#askScope').add(new Option('已保存的文档范围', scope));
    $('#askScope').value = scope;
    // Restoring history does not restore a credential or start a request.
    $('#answerMode').value = !$('#answerMode option[value="ask"]')?.disabled ? 'ask' : 'search';
    $('#questionInput').value = '';
    renderQuestionView(); hooks.navigate('ask'); hooks.changed();
  } catch (error) { if (sequence === questionSequence) toast(error.message); }
}
async function refreshConversations(restore = false) {
  const sequence = questionSequence;
  try {
    const result = await api('/conversations');
    conversationList = result.conversations;
    $('#historyPanel').innerHTML = '<div class="history-heading"><h2>本地对话</h2></div>' + (conversationList.length
      ? conversationList.map(item => `<div class="history-row"><button data-conversation="${esc(item.id)}" title="${esc(item.title)}">${esc(item.title)}</button><small>${item.turn_count} 轮</small></div>`).join('')
      : '<p class="history-empty">生成回答后会保存在本机。</p>');
    // 列表刷新只更新侧栏；自动恢复当前会话还须确认期间没有新提交、切换或正在进行的问答。
    if (restore && sequence === questionSequence && !asking && !conversation && conversationList.some(item => item.id === storedConversation())) await openConversation(storedConversation());
  } catch (error) { $('#historyPanel').innerHTML = '<p class="history-empty">本地对话暂时不可用；不会自动重试。</p>'; }
}
export async function runQuestion() {
  if (!hooks.can('queryInputs')) return;
  const question = $('#questionInput').value.trim();
  if (!question) { toast('请先描述问题。'); $('#questionInput').focus(); return; }
  const mode = $('#answerMode').value, scope = $('#askScope').value, retrievalMode = $('#retrievalMode').value;
  const selected = scopeRecords.find(doc => doc.document_id === scope);
  if (mode !== 'compare' && scope !== 'all' && (!scope || hooks.isUnavailable(scope) || selected?.queryable === false || $('#askScope').selectedOptions[0]?.disabled)) {
    toast('所选文档不可检索，请显式选择其他已就绪文档或全部范围。'); return;
  }
  if (retrievalMode !== 'lexical' && hooks.retrieval()?.vector.state !== 'ready') { toast('所选检索方式尚未就绪，请刷新状态或准备索引。'); return; }
  const strategy = $('#generationStrategy')?.value || 'fixed';
  // 固定提交时的问题、范围和模式；等待期间输入可变，回包不能用当下表单重新解释这次请求。
  const submission = {question, scope, mode, retrievalMode, strategy,
    scopeLabel: $('#askScope').selectedOptions[0]?.textContent || (scope === 'all' ? '全部可检索文档' : scope)};
  if (mode === 'compare') {
    submission.documentIds = [$('#compareA').value, $('#compareB').value];
    submission.labels = [$('#compareA').selectedOptions[0]?.textContent || 'PDF A', $('#compareB').selectedOptions[0]?.textContent || 'PDF B'];
    if (submission.documentIds.some(id => !id || hooks.isUnavailable(id)) || submission.documentIds[0] === submission.documentIds[1]) {
      toast('请选择两篇不同的已就绪 PDF。'); return;
    }
  }
  // 检索、问答和 PDF 对比共用序号；回包与收尾都须核对，旧请求不能覆盖结果或解除新请求的忙碌状态。
  const sequence = ++questionSequence;
  activeSubmission = submission;
  if (!conversation || mode === 'compare') currentCitations.clear();
  questionController = new AbortController();
  const signal = questionController.signal, revision = hooks.modelRevision();
  $('#stopQuestion').hidden = false;
  asking = true; hooks.changed(); $('#askForm').setAttribute('aria-busy','true');
  showPanel({kind:'waiting', submission});
  try {
    const payload = {question, document_ids: scope === 'all' ? null : [scope], retrieval_mode:retrievalMode};
    if (mode === 'compare') payload.document_ids = submission.documentIds;
    if (mode === 'ask' && strategy !== 'fixed') payload.generation_strategy = strategy;
    if (mode === 'ask' && chatEnabled()) {
      payload.conversation_id = await ensureConversation(submission, sequence);
      if (!payload.conversation_id || sequence !== questionSequence) return;
      showPanel({kind:'waiting', submission});
    }
    const options = jsonPost(payload);
    if (mode === 'ask' || mode === 'compare') options.headers['X-Model-Revision'] = revision;
    const result = await api(mode === 'compare' ? '/compare' : mode === 'ask' ? '/ask' : '/search', {...options, signal});
    if (sequence !== questionSequence) return;
    if (mode === 'ask' && payload.conversation_id) {
      if (conversation?.id !== payload.conversation_id) return;
      // /ask returns only after committing this turn. Show that confirmed result
      // now; GET merely replaces its temporary display ID with canonical history.
      conversation.turns.push({id:`local-${sequence}`, question, status:'completed', result});
      questionPanel = null;
      renderQuestionView();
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
      if (saved && saved.id === payload.conversation_id) { conversation = saved; renderQuestionView(); }
      else if (saved) toast('回答已完成，但历史归属不匹配；当前答案和引用已保留。');
    } else showPanel({kind:'result', result, submission});
    if (!payload.conversation_id && mode !== 'compare') rememberQuestion(question);
    renderHistory();
  } catch(error) {
    if (sequence !== questionSequence) return;
    if (['MODEL_CONFIG_CHANGED','MODEL_SESSION_EXPIRED','MODEL_SESSION_MISSING'].includes(error.code)) await hooks.refreshModel();
    if (sequence !== questionSequence) return;
    if (mode !== 'compare' && scope !== 'all' && (error.status === 410 || error.code === 'DOCUMENT_NOT_FOUND')) {
      hooks.invalidateDocument(scope); updateScope(); toast('范围文档已删除或不存在，请显式选择新范围；不会自动重问。');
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
  conversation = null; rememberConversation(null);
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
    refreshConversations(true);
  }
  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.hasAttribute('data-citation-id')) {
      const citation = currentCitations.get(button.dataset.citationId);
      if (citation && !hooks.isUnavailable(citation.document_id)) hooks.openCitation(citation);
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
