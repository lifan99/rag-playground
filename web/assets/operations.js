import {$} from './ui.js';

export function canUseModel(health, session, mode) {
  if (!health?.generation.enabled || !session?.config_revision) return false;
  return !['agent','tools'].includes(mode) || (session.protocol === 'openai' && session.enable_thinking !== true
    && session.thinking !== 'enabled' && session.reasoning_effort == null);
}
export const readyCount = health => health?.retrieval?.ready_documents ?? health?.documents?.total ?? 0;

export function availableOperations({documents, questions, model, retrievalMode, checking}) {
  const documentBusy = documents.uploading || documents.indexing || documents.deleting || documents.confirmingDeletion || documents.backgroundIndexing;
  const queryBusy = questions.asking || documents.preparing || documents.backgroundIndexing;
  const queryAvailable = !queryBusy && !questions.openingConversation && !documentBusy && !checking;
  const configured = !!model.session?.config_revision;
  const formStale = model.formRevision !== (model.session?.config_revision || 'none');
  return {
    ask: queryAvailable && !questions.awaitingRestore && !questions.scopeLoading && !questions.unavailable && readyCount(documents.health)>0
      && (!questions.comparing || questions.selected === 2) && (retrievalMode === 'lexical' || documents.retrieval?.vector.state === 'ready'),
    queryInputs: queryAvailable,
    import: !queryBusy && !documentBusy && !questions.openingConversation,
    prepare: !queryBusy && !documentBusy && documents.retrieval?.model.state === 'ready' && !!documents.health?.documents.total,
    delete: !!documents.health?.deletion?.supported && !documents.loading && !queryBusy && !documentBusy,
    index: !queryBusy && !documentBusy,
    saveModel: !model.busy && !questions.asking && !formStale,
    loadModel: !model.busy && !questions.asking && !!model.session,
    checkModel: !model.busy && !questions.asking && configured && !!documents.health?.generation.enabled,
    clearModel: configured && model.operation !== 'clear',
  };
}

export function renderOperationControls(snapshot) {
  const allowed = availableOperations(snapshot);
  const {documents:docs,questions:q,model} = snapshot;
  $('#modelForm').querySelectorAll('input,select').forEach(element => element.disabled = model.busy);
  const mode = $('#answerMode').value;
  const blocked = mode !== 'search' && !canUseModel(docs.health,model.session,mode);
  $('#answerMode').disabled = !allowed.queryInputs || q.awaitingRestore;
  $('#askForm button[type="submit"]').disabled = !allowed.ask || blocked;
  $('#askForm button[type="submit"]').hidden = q.asking;
  $('#retrievalMode').disabled = !allowed.queryInputs;
  $('#deleteConversation').disabled = q.asking || q.openingConversation;
  $('#importBtn').disabled = !allowed.import;
  $('#attachBtn').disabled = !allowed.import;
  $('#prepareRetrieval').disabled = !allowed.prepare;
  const vectorBlocked = snapshot.retrievalMode !== 'lexical' && docs.retrieval?.vector.state !== 'ready';
  const notice = q.openingConversation ? '正在打开对话…' : snapshot.checking ? '正在连接资料库…'
    : !docs.health ? '没有连上本地服务。' : q.awaitingRestore ? '上次对话暂未恢复，请重试或重新选择资料。'
    : docs.backgroundIndexing || docs.preparing || docs.indexing ? '正在更新资料，完成后即可提问。'
    : q.unavailable ? '无法确认所选资料，请重新选择。'
    : q.scopeLoading ? '正在核对资料和版本…'
    : vectorBlocked ? '检索索引暂不可用，请在模型与检索中切换或重建。'
    : blocked ? '请连接支持此方式的模型，或切换到查原文。'
    : !readyCount(docs.health) ? '' : q.asking ? '可停止等待，上游可能仍在处理。'
    : ({compare:'按问题分别查证两侧原文，不会发送聊天记录。',agent:'根据已找到的证据补查，最多 3 次模型请求。',
      fixed_retry:'证据不足时补查一次，最多 2 次模型请求。',tools:'模型可检索或读页一次，最多 2 次模型请求。',
      search:'只在本机检索，每次查询独立。',ask:'引用可打开核对，追问会发送部分对话历史。'})[mode];
  $('#questionNotice').textContent = notice;
  $('#questionNotice').dataset.state = vectorBlocked || blocked || q.unavailable ? 'warning' : 'info';
  $('#operationNote').textContent = docs.backgroundIndexing ? '后台索引尚未完成，可在下方查看进度。'
    : docs.preparing ? '正在重建索引…' : q.asking ? '正在回答，完成后即可管理资料。'
    : docs.uploading || docs.indexing || docs.deleting ? '正在更新资料…' : '';
  for (const [id, action] of Object.entries({saveModel:'saveModel', loadModelForm:'loadModel', checkModel:'checkModel', clearModel:'clearModel'})) {
    $('#' + id).disabled = !allowed[action];
  }
  document.querySelectorAll('[data-delete]').forEach(button => {
    const doc = docs.records.find(item => item.document_id === button.dataset.delete) || docs.deleteRetries.get(button.dataset.delete)?.doc;
    button.disabled = !allowed.delete || !doc || doc.status === 'received' || doc.index_status === 'indexing';
    button.title = docs.health?.deletion?.supported ? '' : '后端尚未加载删除功能，需经确认重启服务。';
    button.textContent = docs.busyDeletes.has(button.dataset.delete) ? '删除中…'
      : doc?.error?.code === 'DELETE_PENDING' ? '重试清理' : docs.deleteRetries.has(button.dataset.delete) ? '重试删除' : '删除';
  });
  document.querySelectorAll('[data-index]').forEach(button => {
    const doc = docs.records.find(item => item.document_id === button.dataset.index);
    button.disabled = !allowed.index || doc?.index_status === 'indexing';
  });
}
