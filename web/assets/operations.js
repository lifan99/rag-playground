import {$} from './ui.js';

// 跨功能可用性只在这里推导；各模块只报告自己拥有的状态。
export function availableOperations({documents, questions, model, retrievalMode, visitor, checking}) {
  const documentBusy = documents.uploading || documents.indexing || documents.deleting || documents.confirmingDeletion || documents.backgroundIndexing;
  const queryBusy = questions.asking || documents.preparing || documents.backgroundIndexing;
  const visitorUnavailable = visitor && (checking || !documents.health || documents.health.documents.total === 0);
  const queryAvailable = !queryBusy && !visitorUnavailable && !questions.openingConversation;
  const configured = !!model.session?.config_revision;
  const formStale = model.formRevision !== (model.session?.config_revision || 'none');
  return {
    ask: queryAvailable && !(visitor && questions.awaitingRestore) && (retrievalMode === 'lexical' || documents.retrieval?.vector.state === 'ready'),
    queryInputs: queryAvailable,
    import: !documents.preparing && !documents.backgroundIndexing,
    prepare: !queryBusy && !documentBusy && documents.retrieval?.model.state === 'ready' && !!documents.health?.documents.total,
    delete: !!documents.health?.deletion?.supported && !documents.loading && !queryBusy && !documentBusy,
    index: !documents.preparing && !documents.confirmingDeletion && !documents.deleting && !documents.indexing && !documents.backgroundIndexing,
    saveModel: !model.busy && !questions.asking && !formStale,
    loadModel: !model.busy && !questions.asking && !!model.session,
    checkModel: !model.busy && !questions.asking && configured && !!documents.health?.generation.enabled,
    clearModel: configured && model.operation !== 'clear',
  };
}

export function renderOperationControls(snapshot) {
  const allowed = availableOperations(snapshot);
  $('#modelForm').querySelectorAll('input,select').forEach(element => element.disabled = snapshot.model.busy);
  const docs = snapshot.documents;
  $('#askForm').querySelectorAll('button,select').forEach(element => element.disabled = !allowed.queryInputs);
  $('#askForm button[type="submit"]').disabled = !allowed.ask;
  $('#retrievalMode').disabled = !allowed.queryInputs;
  $('#importBtn').disabled = !allowed.import;
  $('#prepareRetrieval').disabled = !allowed.prepare;
  // 高级设置可以收起，但当前不能提交的原因必须留在操作附近。
  const vectorBlocked = snapshot.retrievalMode !== 'lexical' && docs.retrieval?.vector.state !== 'ready';
  const generationReady = docs.health?.generation.enabled && snapshot.model.session?.config_revision;
  if (snapshot.visitor) {
    $('#questionNotice').textContent = snapshot.questions.openingConversation ? '正在打开对话…' : snapshot.checking ? '正在连接资料库…'
      : !docs.health ? '暂时连不上资料库，请刷新页面重试。'
      : docs.backgroundIndexing || docs.preparing ? '资料正在更新，请稍后再问。'
      : docs.health.documents.total === 0 ? '资料库还没有文档，请稍后再来。'
      : vectorBlocked ? '这个对话使用的检索暂不可用，可以新建对话继续提问。'
      : generationReady ? '' : '现在可以独立查找原文，连续问答暂不可用。';
  } else {
    $('#questionNotice').textContent = docs.backgroundIndexing ? '后台索引任务正在等待或执行。请在管理页查看状态，完成后再查询。'
      : docs.preparing ? '正在重建索引，完成后才能查询。'
      : vectorBlocked ? '所选向量或混合检索尚未就绪；请到管理 → 高级检索设置查看原因，或改选词法。'
      : !docs.health ? '服务状态未确认；请求失败时会显示原因，可手动重试。'
      : $('#answerMode').value === 'compare' ? (generationReady ? '对比分别检索所选 PDF A / B 的证据；不发送对话历史。请核对两侧引用。' : 'PDF 对比需要启用生成并在管理页配置模型；当前可检索原文证据。')
      : !generationReady ? '当前提供原文证据检索；生成回答未启用或模型未配置。'
      : '生成回答发送本次问题、选中证据及当前对话最近最多 4 轮有效背景。';
  }
  $('#questionNotice').dataset.state = vectorBlocked ? 'warning' : 'info';
  $('#operationNote').textContent = docs.backgroundIndexing ? '后台索引任务尚未完成。可刷新任务状态；只有等待执行的任务可以取消。'
    : docs.preparing ? '索引重建中，请等待完成后再上传、删除或查询。'
    : snapshot.questions.asking ? '问答处理中；删除、向量重建及保存模型暂不可用，可先停止等待。'
    : docs.uploading || docs.indexing || docs.deleting || docs.confirmingDeletion ? '文档操作尚未完成；完成后恢复相关按钮。'
    : docs.retrieval?.model.state !== 'ready' ? '准备向量暂不可用：请先按运行说明配置本地向量模型。词法检索仍可用。'
    : !docs.health?.documents.total ? '上传并解析文档后，才能准备向量索引。' : '';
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
