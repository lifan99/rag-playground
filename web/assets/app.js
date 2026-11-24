import {$, decorateIcons} from './ui.js';
import {localHttp} from './http.js';
import * as documents from './documents.js';
import * as questions from './questions.js';
import {initLibrary} from './library.js';
import {initManualFind} from './manual-find.js';
import * as model from './model-settings.js';
import {availableOperations, renderOperationControls} from './operations.js';

const isVisitor = () => document.body.dataset.view === 'ask';
let checkingConnection = localHttp;
const visitorMode = () => documents.state().health?.generation.enabled && model.revision() !== 'none' ? 'ask' : 'search';

function snapshot() {
  const docs = documents.state(), modelState = model.state();
  return {
    documents: docs, questions: questions.state(), model: modelState, visitor: isVisitor(),
    checking: checkingConnection && (!docs.health || !modelState.session),
    retrievalMode: isVisitor() ? questions.visitorRetrievalMode() : $('#retrievalMode').value,
  };
}
const can = action => availableOperations(snapshot())[action];
function renderRuntime() {
  const current = snapshot(), visitor = current.visitor, health = current.documents.health;
  const readyMode = visitorMode();
  const generationReady = readyMode === 'ask';
  document.body.classList.toggle('visitor-can-follow-source', visitor && generationReady && !current.questions.openingConversation && !current.questions.asking);
  $('#runtimeLabel').textContent = health ? '本地服务已连接' : '本地服务未连接';
  $('#runtimeDescription').textContent = generationReady ? '可以提问并继续对话' : '仅可查原文';
  $('#modeNote').textContent = generationReady ? '模型回答请核对引用' : '原文证据检索';
  const option = $('#answerMode option[value="ask"]');
  option.disabled = !generationReady;
  if (option.disabled && $('#answerMode').value === 'ask') $('#answerMode').value = 'search';
  const mode = visitor ? readyMode : $('#answerMode').value;
  const comparing = mode === 'compare';
  questions.setComparisonMode(comparing);
  $('#askAction').textContent = visitor ? (mode === 'ask' ? '发送' : '查原文')
    : comparing ? '对比资料' : mode === 'ask' ? '生成回答' : '查找证据';
  $('#compareOptions').hidden = !comparing;
  $('#queryOptions').hidden = comparing;
  $('#strategyOptions').hidden = comparing;
  $('#chatTranscript').hidden = comparing;
  $('#chatToolbar').hidden = comparing;
  questions.renderQuestionComposer();
  const selected = documents.currentPageSelection();
  $('#askPageMatch').hidden = !selected || !questions.canAskAboutMatch(selected.anchor.document_id);
  renderOperationControls(current);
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
  if (isVisitor() && !article.open) {
    // 草稿按钮会被不同选段复用。前进只能重开创建该历史条目的那一段。
    if (replayingSource && citationOrigin !== origin) return;
    citationOrigin = origin;
    // 只有浏览器前进重放同一来源入口时才恢复阅读位置；访客重新点入口仍按其原始锚点打开。
    if (replayingSource && citationLink === link && Number.isInteger(citation.start_offset)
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
    if (isVisitor() && citationLink?.isConnected && !article.open) {
      replayingSource = true;
      try { citationLink.click(); } finally { replayingSource = false; }
    }
  } else if (isVisitor() && article.open) article.close();
});
function returnFromArticle(match) {
  if (!isVisitor()) return;
  lastReadMatch = returnToQuestion ? null : match;
  if (returnToQuestion) citationLink = null;
  if (window.history.state?.visitorSource) window.history.back();
  // 历史回读可能替换刚才点过的临时轮次；恢复阅读焦点时不要在手机上弹出键盘。
  const target = returnToQuestion ? $('#questionInput') : citationLink?.isConnected && citationLink.getClientRects().length ? citationLink : $('#main');
  returnToQuestion = false;
  target.focus({preventScroll:true});
}

// app 只连接状态所有者；切换页面不清除答案，也不重置正在编辑的模型配置。
const manualFind = initManualFind(openCitation, questions.canAskAboutMatch, questions.selectManualMatch);
const library = initLibrary({
  updateReader:manualFind.setScope,
  context:questions.visitorLibraryContext, select:questions.selectVisitorSource, isUnavailable:documents.isUnavailable,
});
documents.initDocuments({changed: renderRuntime, can, articleClosed:returnFromArticle,
  listChanged: records => questions.updateScope(records),
  unavailable: ident => questions.invalidateDocument(ident)});
questions.initQuestions({changed: renderRuntime, can, isVisitor, visitorMode, openCitation, openManualFind:manualFind.open,
  renderLibraryScope:library.renderScope, visitorScopeUnavailable:library.isScopeUnavailable,
  navigate: next => navigate(next === 'ask' && document.body.dataset.view === 'workbench' ? 'workbench' : next),
  retrieval: () => documents.state().retrieval, modelRevision: model.revision,
  isUnavailable: documents.isUnavailable, invalidateDocument: documents.invalidateDocument,
  refreshModel: model.refreshModel, refreshRetrieval: documents.refreshRetrieval});
model.initModelSettings({changed: renderRuntime, can,
  generationEnabled: () => !!documents.state().health?.generation.enabled,
  cleared: questions.stopQuestion});

function setMenu(open) {
  const narrow = matchMedia('(max-width:760px)').matches;
  $('#main').inert = narrow && open;
  if (!open && narrow && $('#sidebar').contains(document.activeElement)) $('#menuBtn').focus();
  $('#sidebar').classList.toggle('open', open);
  $('#menuBtn').setAttribute('aria-expanded', String(open));
  $('#menuBtn').setAttribute('aria-label', open ? '关闭导航与历史' : '打开导航与历史');
  $('#menuBackdrop').hidden = !narrow || !open;
  $('#sidebar').inert = narrow && !open;
  if (open && narrow) $('#newQuestion').focus();
}
function setView(next) {
  // 旧收藏/文档书签进入管理；不迁移或删除浏览器数据。
  const view = ['manage', 'docs', 'favorites'].includes(next) ? 'manage' : next === 'workbench' ? 'workbench' : 'ask';
  const previous = document.body.dataset.view;
  document.body.dataset.view = view;
  $('#askView').hidden = view === 'manage';
  $('#manageView').hidden = view !== 'manage';
  const heading = {
    ask: ['资料问答', '从资料中找答案', '输入一个问题，点开回答中的引用就能核对原文。'],
    workbench: ['本地工作台', '问答工作台', '选择资料范围和回答方式，或对比两份资料。'],
    manage: ['管理', '管理知识库与模型', '本地单用户演示；管理视图不代表账号权限。'],
  }[view];
  $('#breadcrumbCurrent').textContent = heading[0];
  $('#pageTitle').textContent = heading[1];
  $('#pageSubtitle').textContent = heading[2];
  document.querySelectorAll('.main-nav [data-view]').forEach(link => {
    const active = link.dataset.view === view;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
  });
  setMenu(false);
  renderRuntime();
  if (view !== 'manage' && previous !== view) questions.renderQuestionView();
  if (view === 'manage') model.refreshModel();
}
function navigate(next) {
  if (location.hash !== '#' + next) window.history.pushState(null, '', '#' + next);
  setView(next);
}
function focusSearch() {
  navigate('manage');
  setTimeout(() => $('#docSearch').focus(), 0);
}

decorateIcons();
$('#retrievalMode').addEventListener('change', renderRuntime);
$('#answerMode').addEventListener('change', renderRuntime);
$('#newQuestion').addEventListener('click', () => {
  navigate(document.body.dataset.view === 'workbench' ? 'workbench' : 'ask');
  questions.newQuestion();
  renderRuntime();
});
document.querySelectorAll('.main-nav [data-view]').forEach(link => link.addEventListener('click', event => {
  if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
  event.preventDefault();
  navigate(link.dataset.view);
}));
$('#menuBtn').addEventListener('click', () => setMenu(!$('#sidebar').classList.contains('open')));
$('#menuBackdrop').addEventListener('click', () => setMenu(false));
matchMedia('(max-width:760px)').addEventListener('change', () => setMenu(false));
document.addEventListener('keydown', event => {
  if (event.key === 'Escape') setMenu(false);
  if ((event.ctrlKey || event.metaKey) && event.key.toLowerCase() === 'k' && !document.querySelector('dialog[open]')) {
    event.preventDefault(); focusSearch();
  }
  if (event.key === 'Tab' && matchMedia('(max-width:760px)').matches && $('#sidebar').classList.contains('open')) {
    const controls = [...$('#sidebar').querySelectorAll('a,button')].filter(node => !node.disabled && node.getClientRects().length);
    const target = event.shiftKey && document.activeElement === controls[0] ? controls.at(-1)
      : !event.shiftKey && document.activeElement === controls.at(-1) ? controls[0] : null;
    if (target) {event.preventDefault(); target.focus();}
  }
});
document.addEventListener('click', event => {
  const button = event.target.closest('button');
  if (button && !button.disabled && button.dataset.close) $('#' + button.dataset.close).close();
});
$('#helpBtn').addEventListener('click', () => {
  setMenu(false);
  $('#infoTitle').textContent = '使用说明';
  $('#infoContent').innerHTML = '<ol><li>直接提问，查看原文证据和来源位置。</li><li>需要生成回答时，由维护者在管理页配置模型并确认服务开关。</li><li>导入、删除文档和检索高级设置都在管理页。</li></ol><p>生成回答支持连续对话：历史保存在本机，最近最多 4 轮有效背景会随追问发送。旧引用不能替代本轮证据；重启不自动继续调用。原文证据检索仍独立提交。</p><p>Ctrl / ⌘ + Enter 提交；Ctrl / ⌘ + K 筛选文档；Esc 关闭弹窗或侧栏。</p>';
  $('#infoDialog').showModal();
});
window.addEventListener('hashchange', () => setView(location.hash.slice(1)));
setView(location.hash.slice(1));
if (!localHttp) {
  $('#connectionBanner').hidden = false;
  documents.showConnectionError();
} else {
  $('#connectionBanner').hidden = true;
  Promise.allSettled([documents.loadDocuments(), model.refreshModel()]).then(() => {
    checkingConnection = false;
    renderRuntime();
  });
}
