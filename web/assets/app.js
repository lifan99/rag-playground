import {$, esc, decorateIcons, bookInfo, bookLabel, fileBadge, isStructuredDocument, toast} from './ui.js';
import {localHttp} from './http.js';
import * as documents from './documents.js';
import * as questions from './questions.js';
import {initLibrary} from './library.js';
import {initManualFind} from './manual-find.js';
import * as model from './model-settings.js';
import {availableOperations, canUseModel, readyCount, renderOperationControls} from './operations.js';

let checking = localHttp, choseMode = false, recent = [];
const answerMode = $('#answerMode');
const snapshot = () => ({documents:documents.state(), questions:questions.state(), model:model.state(),
  retrievalMode:$('#retrievalMode').value, checking});
const can = action => availableOperations(snapshot())[action];
const canGenerate = mode => canUseModel(documents.state().health,model.state().session,mode);
const inChat = () => document.body.dataset.view === 'ask';

function recentSources(records) {
  questions.updateScope(records);
  if (documents.state().firstPage) recent = records.filter(d => d.queryable).slice(0,3).map(bookInfo);
  recent = recent.filter(book => !documents.isUnavailable(book.document_id));
  $('#quickSources').innerHTML = recent.map(book => `<button type="button" class="quick-source" data-recent="${esc(book.document_id)}" title="${esc(bookLabel(book))}">
    ${fileBadge(book)}<span><strong>${esc(book.title)}</strong><small>${esc(book.document_version || (book.title !== book.original_filename
      ? book.original_filename : book.page_count + (isStructuredDocument(book) ? ' 处' : ' 页')))}</small></span></button>`).join('');
}
function renderRuntime() {
  const current = snapshot(), docs = current.documents, q = current.questions;
  const {health} = docs, ready = readyCount(health), configured = canGenerate('ask');
  const entry = !q.hasContent && !q.hasConversation && !q.awaitingRestore;
  const blank = entry && !ready;
  const mode = answerMode.value;
  const {session} = current.model;

  $('#runtimeLabel').textContent = health ? '本地服务已连接' : checking ? '正在连接…' : '本地服务未连接';
  $('#runtimeDot').dataset.online = String(!!health);
  $('#libraryCount').textContent = health?.documents.total ?? '';
  $('#modelLabel').textContent = configured ? session.model : '连接模型';
  $('#modelBtn').title = configured ? session.model + ' · ' + session.endpoint : '配置模型以使用连续问答与 Agent';
  $('#generationGuide').hidden = !health || !!health.generation.enabled;
  $('#agentGuide').textContent = canGenerate('agent')
    ? 'Agent 最多请求模型 3 次，请确认模型支持原生工具调用。'
    : 'Agent 查证需要支持原生工具调用的 OpenAI 兼容模型，并关闭思考模式。';
  for (const option of answerMode.options) {
    option.disabled = option.value !== 'search' && !canGenerate(option.value);
    option.hidden = option.disabled && option.value !== mode;
  }
  const singleMode = !configured && mode === 'search';
  $('#modePicker').hidden = singleMode;
  $('#localSearchOnly').hidden = !singleMode;
  $('#agentGuide').hidden = !health?.generation.enabled;
  $('#modelDetails').hidden = !health?.generation.enabled && !session;
  $('#sendQuestion').title = (mode === 'search' ? '查原文' : q.comparing ? '对比资料' : '发送') + ' (Enter)';
  $('#threadTitle').textContent = inChat() ? (q.comparing ? 'PDF 对比' : q.hasConversation ? questions.threadTitle() : '') : '';
  $('#chatStatus').hidden = !inChat() || q.comparing || !q.hasConversation;
  $('#deleteConversation').hidden = $('#chatStatus').hidden;
  $('#askView').classList.toggle('in-thread',q.hasContent);
  $('#askView').classList.toggle('comparing',q.comparing);
  $('#messages').hidden = !q.hasContent;
  $('#pageTitle').textContent = checking ? '正在打开资料库…' : !health ? '本地服务未连接'
    : blank ? health.documents.total ? '资料还没准备好' : '从第一份资料开始'
    : q.comparing ? '想比较哪些内容？' : mode === 'search' ? '想从资料里查什么？' : '想了解什么？';
  $('#pageSubtitle').textContent = blank && !checking && health ? (health.documents.total
    ? '请在资料库核对解析和索引状态。' : '导入手册、表格或笔记，在本机查找原文。') : '';
  $('#firstImport').hidden = !blank || !health || !!health.documents.total;
  $('#noSources').hidden = !blank || !health?.documents.total;
  $('#askForm').hidden = blank;
  $('#quickStart').hidden = !entry || blank || !!q.selected || q.comparing || !recent.length;
  $('#reloadService').hidden = checking || !!health;
  $('#askAction').textContent = mode === 'search' ? '查原文' : q.comparing ? '对比资料' : '发送';
  questions.renderQuestionComposer();
  const selected = documents.currentPageSelection();
  $('#askPageMatch').hidden = !selected || !questions.canAskAboutMatch(selected.anchor.document_id);
  renderOperationControls(current);
}

function defaultMode() {
  if (checking || questions.state().asking || questions.state().openingConversation) return;
  const saved = questions.savedMode();
  if (saved && !choseMode && !$('#questionInput').value) answerMode.value = canGenerate(saved) ? saved : 'search';
  else if (!choseMode && !questions.state().hasContent && !$('#questionInput').value) {
    answerMode.value = canGenerate('ask') ? 'ask' : 'search';
  }
}
const article = $('#articleDialog');
let citationLink, returnToQuestion = false, replayingSource = false;
let lastReadMatch = null, citationOrigin = null;
$('#askPageMatch').addEventListener('click', () => {
  const selected = documents.currentPageSelection();
  if (!selected || !questions.selectManualMatch(selected.anchor, selected.preview, selected.sourceLabel)) return;
  returnToQuestion = true;
  if ($('#manualFindDialog').open) $('#manualFindDialog').close();
  article.close();
});
function openCitation(citation, link, origin = link) {
  if (inChat() && !article.open) {
    // 草稿按钮会被不同选段复用。前进只能重开创建该历史条目的那一段。
    if (replayingSource && citationOrigin !== origin) return;
    citationOrigin = origin;
    // 只有浏览器前进重放同一来源入口时才恢复阅读位置；访客重新点入口仍按其原始锚点打开。
    if (replayingSource && citationLink === link && Number.isInteger(citation.start_offset) && citation.end_offset === undefined
        && lastReadMatch?.document_id === citation.document_id && lastReadMatch.page_number === citation.page_number) {
      citation = {...citation,start_offset:lastReadMatch.start_offset,quote:lastReadMatch.match};
    }
    lastReadMatch = null;
    citationLink = link;
    $('#articleReturnLabel').textContent = link.hasAttribute('data-find-hit') ? '返回查词结果' : '返回对话';
    if (!window.history.state?.visitorSource) window.history.pushState({visitorSource:true}, '');
  }
  documents.openArticle(citation.document_id, citation.page_number, citation);
}
// 引用页占一个本地历史条目。系统返回和弹窗返回都回到原会话，不重新提问。
window.addEventListener('popstate', event => {
  if (event.state?.visitorSource) {
    if (inChat() && citationLink?.isConnected && !article.open) {
      replayingSource = true;
      try { citationLink.click(); } finally { replayingSource = false; }
    }
  } else if (inChat() && article.open) article.close();
});
function returnFromArticle(match) {
  if (!inChat()) return;
  lastReadMatch = returnToQuestion ? null : match;
  if (returnToQuestion) citationLink = null;
  if (window.history.state?.visitorSource) window.history.back();
  // 历史回读可能替换刚才点过的临时轮次；恢复阅读焦点时不要在手机上弹出键盘。
  const target = returnToQuestion ? $('#questionInput') : citationLink?.isConnected && citationLink.getClientRects().length ? citationLink : $('#main');
  returnToQuestion = false;
  target.focus({preventScroll:true});
}


const manualFind = initManualFind(openCitation,questions.canAskAboutMatch,questions.selectManualMatch);
const library = initLibrary({context:questions.sourceContext, select:questions.selectSources,
  updateReader:manualFind.setScope, isUnavailable:documents.isUnavailable, changed:renderRuntime});

function useBook(book) {
  if (questions.state().asking || questions.state().openingConversation) { toast('请等当前请求结束后再换资料。'); return; }
  if (questions.state().comparing) {
    const previous = questions.savedMode() || 'ask';
    answerMode.value = canGenerate(previous) ? previous : 'search';
    questions.setComparisonMode(false);
  }
  if (!questions.selectSources([book])) { toast('这份资料已经不可用，请重新选择。'); return; }
  navigate('ask');
  $('#questionInput').focus();
}
documents.initDocuments({changed:renderRuntime, can, articleClosed:returnFromArticle, listChanged:recentSources,
  useBook, unavailable:questions.invalidateDocument});
questions.initQuestions({changed:renderRuntime, can, canGenerate, openCitation, openManualFind:manualFind.open,
  renderLibraryScope:library.renderScope, scopeUnavailable:library.isScopeUnavailable, scopeLoading:library.isLoading,
  pickSources:library.open, sourceLabel:library.label, navigate:next => {choseMode = false; navigate(next);},
  canSubmit:()=>can('ask'), retrieval:()=>documents.state().retrieval, modelRevision:model.revision,
  isUnavailable:documents.isUnavailable, invalidateDocument:documents.invalidateDocument,
  refreshModel:model.refreshModel, refreshRetrieval:documents.refreshRetrieval});
model.initModelSettings({changed:()=>{defaultMode();renderRuntime();}, can,
  generationEnabled:()=>!!documents.state().health?.generation.enabled, cleared:questions.stopQuestion});

const narrow = matchMedia('(max-width:760px)');
let collapsed = false;
function setMenu(open) {
  const modal = narrow.matches && open;
  if (!narrow.matches) collapsed = !open;
  if (!open && $('#sidebar').contains(document.activeElement)) $('#menuBtn').focus();
  $('#main').inert = modal;
  $('#sidebar').inert = !open;
  $('#sidebar').classList.toggle('open',open);
  $('#menuBtn').setAttribute('aria-expanded',String(open));
  $('#menuBtn').setAttribute('aria-label',open ? '收起侧栏' : '打开侧栏');
  $('#menuBackdrop').hidden = !modal;
  if (modal) $('#newQuestion').focus();
}
function closeMenu() { setMenu(!narrow.matches && !collapsed); }
function setView(next) {
  // Old bookmarks point to the same composer and never change its settings.
  const view = ['manage','docs','favorites'].includes(next) ? 'manage' : 'ask';
  document.body.dataset.view = view;
  $('#askView').hidden = view !== 'ask';
  $('#manageView').hidden = view !== 'manage';
  $('#backToChat').hidden = view !== 'manage';
  closeMenu(); renderRuntime();
}
function navigate(next) {
  if (location.hash !== '#' + next) window.history.pushState(null,'','#'+next);
  setView(next);
}
function openSettings(retrieval = false) {
  closeMenu();
  if ($('#importDialog').open) $('#importDialog').close();
  $('#generationGuide').hidden = !!documents.state().health?.generation.enabled;
  $('#modelDetails').open = !retrieval && $('#generationGuide').hidden;
  $('#retrievalAdvanced').open = retrieval;
  $('#settingsDialog').showModal();
  model.refreshModel();
  if (retrieval) documents.refreshRetrieval();
}
decorateIcons();
answerMode.addEventListener('change',() => {
  choseMode = true;
  if (questions.state().comparing && questions.state().selected !== 2) library.open();
});
$('#newQuestion').addEventListener('click',() => {
  navigate('ask');
  const q = questions.state();
  if (q.openingConversation) { toast('正在恢复对话，请稍候。'); return; }
  if (q.awaitingRestore || (!q.comparing && q.unavailable)) {
    toast('请先确认新对话要使用的资料。');
    library.open();
    return;
  }
  questions.newQuestion({keepScope:true});
});
$('#showLibrary').addEventListener('click',library.open);
$('#settingsBtn').addEventListener('click',()=>openSettings());
$('#modelBtn').addEventListener('click',()=>openSettings());
$('#menuBtn').addEventListener('click',()=>setMenu(!$('#sidebar').classList.contains('open')));
$('#menuBackdrop').addEventListener('click',closeMenu);
narrow.addEventListener('change',closeMenu);
document.addEventListener('keydown',event => {
  if (document.querySelector('dialog[open]')) return;
  if (event.key === 'Escape') closeMenu();
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k') {
    event.preventDefault(); closeMenu();
    if (inChat()) library.open();
    else $('#docSearch').focus();
  }
  if (event.key === 'Tab' && narrow.matches && $('#sidebar').classList.contains('open')) {
    const controls = [...$('#sidebar').querySelectorAll('a,button')].filter(node => !node.disabled && node.getClientRects().length);
    const target = event.shiftKey && document.activeElement === controls[0] ? controls.at(-1)
      : !event.shiftKey && document.activeElement === controls.at(-1) ? controls[0] : null;
    if (target) {event.preventDefault();target.focus();}
  }
});
document.querySelectorAll('a[data-view]').forEach(link=>link.addEventListener('click',event=>{
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();navigate(link.dataset.view);
}));
document.addEventListener('click',event => {
  const button = event.target.closest('button');
  if (!button || button.disabled) return;
  if (button.dataset.close) $('#' + button.dataset.close).close();
  if (button.hasAttribute('data-open-retrieval')) openSettings(true);
  const book = recent.find(item=>item.document_id === button.dataset.recent);
  if (book) useBook(book);
});
window.addEventListener('hashchange',()=>setView(location.hash.slice(1)));
async function connect() {
  checking = true; renderRuntime();
  await Promise.allSettled([documents.loadDocuments(),model.refreshModel()]);
  checking = false;
  defaultMode(); renderRuntime();
}
$('#reloadService').addEventListener('click',connect);
setView(location.hash.slice(1));
$('#connectionBanner').hidden = localHttp;
if (localHttp) connect();
else documents.showConnectionError();
