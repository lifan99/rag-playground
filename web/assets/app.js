import {$, decorateIcons} from './ui.js';
import {localHttp} from './http.js';
import * as documents from './documents.js';
import * as questions from './questions.js';
import * as model from './model-settings.js';
import {availableOperations, renderOperationControls} from './operations.js';

function snapshot() {
  return {documents: documents.state(), questions: questions.state(), model: model.state(), retrievalMode: $('#retrievalMode').value};
}
const can = action => availableOperations(snapshot())[action];
function renderRuntime() {
  const {health} = documents.state();
  const generationReady = !!health?.generation.enabled && !!model.state().session?.config_revision;
  $('#runtimeLabel').textContent = health ? '本地服务已连接' : '本地服务未连接';
  $('#runtimeDescription').textContent = generationReady ? '可检索证据或生成回答' : '仅检索原文，不生成回答';
  $('#modeNote').textContent = generationReady ? '模型回答请核对引用' : '原文证据检索';
  const option = $('#answerMode option[value="ask"]');
  option.disabled = !generationReady;
  if (option.disabled && $('#answerMode').value === 'ask') $('#answerMode').value = 'search';
  const comparing = $('#answerMode').value === 'compare';
  questions.setComparisonMode(comparing);
  $('#askAction').textContent = comparing ? '对比 PDF' : $('#answerMode').value === 'ask' ? '生成回答' : '查找证据';
  $('#compareOptions').hidden = !comparing;
  $('#queryOptions').hidden = comparing;
  $('#strategyOptions').hidden = comparing;
  $('#chatTranscript').hidden = comparing;
  $('#chatToolbar').hidden = comparing;
  $('#questionInput').placeholder = comparing ? '例如：比较两篇 PDF 中的索引方式、适用场景和限制…' : '描述问题，或继续追问…';
  renderOperationControls(snapshot());
}

// app 只连接状态所有者；切换页面不清除答案，也不重置正在编辑的模型配置。
documents.initDocuments({changed: renderRuntime, can,
  listChanged: records => questions.updateScope(records),
  unavailable: ident => questions.invalidateDocument(ident)});
questions.initQuestions({changed: renderRuntime, can, navigate,
  openCitation: citation => documents.openArticle(citation.document_id, citation.page_number, citation),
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
  const view = ['manage', 'docs', 'favorites'].includes(next) ? 'manage' : 'ask';
  document.body.dataset.view = view;
  $('#askView').hidden = view !== 'ask';
  $('#manageView').hidden = view !== 'manage';
  $('#pageTitle').textContent = view === 'ask' ? '有什么问题需要查证？' : '管理知识库与模型';
  $('#pageSubtitle').textContent = view === 'ask' ? '描述问题，从文档中找到答案和出处。' : '本地单用户演示；管理视图不代表账号权限。';
  $('#breadcrumbCurrent').textContent = view === 'ask' ? '问答' : '管理';
  document.querySelectorAll('.main-nav [data-view]').forEach(link => {
    const active = link.dataset.view === view;
    link.classList.toggle('active', active);
    if (active) link.setAttribute('aria-current', 'page'); else link.removeAttribute('aria-current');
  });
  setMenu(false);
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
$('#newQuestion').addEventListener('click', () => {navigate('ask'); questions.newQuestion();});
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
  $('#infoContent').innerHTML = '<ol><li>直接提问，查看原文证据和物理页引用。</li><li>需要生成回答时，由维护者在管理页配置模型并确认服务开关。</li><li>导入、删除文档和检索高级设置都在管理页。</li></ol><p>生成回答支持连续对话：历史保存在本机，最近最多 4 轮有效背景会随追问发送。旧引用不能替代本轮证据；重启不自动继续调用。原文证据检索仍独立提交。</p><p>Ctrl / ⌘ + Enter 提交；Ctrl / ⌘ + K 筛选文档；Esc 关闭弹窗或侧栏。</p>';
  $('#infoDialog').showModal();
});
window.addEventListener('hashchange', () => setView(location.hash.slice(1)));
questions.renderHistory(); setView(location.hash.slice(1)); renderRuntime();
if (!localHttp) {
  $('#connectionBanner').hidden = false;
  documents.showConnectionError();
} else {
  $('#connectionBanner').hidden = true;
  documents.loadDocuments(); model.refreshModel();
}
