import {$} from './ui.js';
import {api, jsonPost, localHttp} from './http.js';

let session = null, formRevision = null, operation = null;
let summarySequence = 0, operationSequence = 0, hooks;
let formProviderParameters = {};
const providerNames = {qwen:'Qwen', kimi:'Kimi', deepseek:'DeepSeek',
  openai_compatible_a:'兼容服务 A', openai_compatible_b:'兼容服务 B', ollama:'本地 Ollama'};
const modeFields = {qwen:'enable_thinking', kimi:'reasoning_effort', deepseek:'thinking'};
const presets = {
  qwen:{model:'qwen3.7-plus-2026-05-26', endpoint:'https://dashscope.aliyuncs.com/compatible-mode/v1',
    outputField:'max_tokens', parameters:{enable_thinking:false}},
  kimi:{model:'kimi-k3.1-pro', endpoint:'https://api.moonshot.cn/v1',
    outputField:'max_completion_tokens', parameters:{reasoning_effort:'low'}},
  deepseek:{model:'deepseek-flash', endpoint:'https://api.deepseek.com',
    outputField:'max_tokens', parameters:{thinking:'disabled'}},
};
export const state = () => ({session, formRevision, operation, busy: operation !== null});
export const revision = () => session?.config_revision || 'none';
function changed() { renderStatus(); hooks.changed(); }
function feedback(kind, message) {
  $('#modelFeedback').dataset.state = kind;
  $('#modelFeedback').textContent = message;
}
function renderKeyHint() {
  const sameTarget = session?.provider_id === $('#modelProvider').value &&
    session?.endpoint === $('#modelEndpoint').value.trim();
  $('#modelKeyHint').textContent = sameTarget && session?.credential_present
    ? '密钥已保存在本次服务会话内存中。输入框留空可沿用；清空输入框不代表密钥丢失。服务重启或会话到期后需重填。'
    : '密钥仅在本次服务会话内存中使用，不回显、不写入配置文件。更换服务或地址需填写对应密钥；本地 Ollama 可留空。';
}

function renderPresetNote() {
  const provider = $('#modelProvider').value, field = modeFields[provider];
  const value = formProviderParameters[field];
  const mode = provider === 'qwen' ? `请求思考${value === false ? '关闭' : value === true ? '开启' : '未指定'}`
    : provider === 'deepseek' ? `请求思考${value === 'disabled' ? '关闭' : value === 'enabled' ? '开启' : '未指定'}`
    : provider === 'kimi' ? `推理强度 ${value || '未指定'}（仍包含思考）` : '';
  $('#modelPresetNote').textContent = presets[provider]
    ? `${providerNames[provider]} · ${mode}。初始预设按官方文档准备，尚未真实验证；模型和地址可编辑，修改后需重新核对兼容性。输出 Token 上限不是费用硬上限。`
    : '手动填写此服务的模型、地址和上下文限制；不附带 Qwen、Kimi 或 DeepSeek 的专用参数。';
}

function renderStatus() {
  const configured = !!session?.config_revision;
  $('#saveModel').textContent = operation === 'save' ? '保存中…' : '保存配置';
  renderKeyHint();
  $('#modelStatus').textContent = configured
    ? `${providerNames[session.provider_id] || '模型服务'} · ${session.model} · ${session.state === 'verified' ? '本配置探针通过，RAG 效果未验收' : '已配置，未验证真实调用'} · 会话到期 ${session.idle_expires_at}`
    : '模型会话未配置或已过期；原文检索仍可使用。';
  if (!session?.generation_enabled && !hooks.generationEnabled()) $('#modelStatus').textContent += ' 生成总开关关闭。';
  if (formRevision !== null && formRevision !== revision()) $('#modelStatus').textContent += ' 配置已在其他操作中改变，当前输入保留；请先载入当前配置再编辑。';
}

export async function refreshModel() {
  if (operation !== null) return false;
  const sequence = ++summarySequence;
  try {
    const value = await api('/model-session');
    if (sequence !== summarySequence || operation !== null) return false;
    session = value;
    if (formRevision === null) formRevision = revision();
    if (!session?.config_revision && $('#modelFeedback').dataset.state === 'saved') {
      feedback('info', '本次会话已失效或清除，请重新配置。未自动发送模型请求。');
    }
  } catch(error) {
    if (sequence !== summarySequence || operation !== null) return false;
    session = null;
    feedback('unknown', `未能读取当前会话状态；请稍后刷新摘要核对。${error.message}`);
  }
  changed();
  return true;
}

function beginOperation(kind) {
  // 新写操作使此前发出的摘要读取失效；clear 还会撤销旧 probe/save 响应的 UI 所有权。
  summarySequence++;
  const sequence = ++operationSequence;
  operation = kind;
  if (kind === 'save') feedback('saving', '正在保存到本次会话… 保存不会发送模型请求，请等待结果。');
  changed();
  return sequence;
}
function owns(sequence) { return sequence === operationSequence; }
function finishOperation(sequence) {
  if (!owns(sequence)) return;
  operation = null;
  changed();
}

export async function saveModel(event) {
  event.preventDefault();
  if (!hooks.can('saveModel')) return;
  const expectedRevision = formRevision;
  const sequence = beginOperation('save');
  const provider = $('#modelProvider').value;
  // Key 仅存在于输入框及本次提交对象，finally 释放对象中的引用。
  const body = {provider_id:provider, protocol:provider === 'ollama' ? 'ollama' : 'openai',
    model:$('#modelName').value, endpoint:$('#modelEndpoint').value,
    api_key:$('#modelKey').value || null, context_window:Number($('#modelContext').value),
    max_output_tokens:Number($('#modelOutput').value), timeout_seconds:Number($('#modelTimeout').value),
    supports_json_mode:$('#modelJson').checked, output_limit_field:$('#modelOutputField').value};
  const modeField = modeFields[provider];
  if (modeField) body[modeField] = formProviderParameters[modeField];
  let refresh = false;
  try {
    const value = await api('/model-session', {...jsonPost(body), headers:{'Content-Type':'application/json', 'X-Model-Revision':expectedRevision}});
    if (!owns(sequence)) return;
    session = value; formRevision = revision();
    $('#modelKey').value = '';
    feedback('saved', '✓ 本次会话已保存。尚未验证连接；保存未发出模型请求。密钥输入框已安全清空，服务重启或会话到期后需重新配置。');
    $('#modelFeedback').scrollIntoView({block:'nearest', behavior:'instant'});
  } catch(error) {
    if (!owns(sequence)) return;
    const rejected = error.status >= 400 && error.status < 500;
    feedback(rejected ? 'error' : 'unknown', rejected
      ? `保存被拒绝，本次提交未保存。请核对输入或刷新摘要。[${error.code || 'REJECTED'}] ${error.message}`
      : `未取得保存成功确认；结果未知，请刷新摘要核对当前配置，不要重复提交。[${error.code || 'UNKNOWN'}] ${error.message}`);
    refresh = error.code === 'MODEL_CONFIG_CHANGED';
  } finally {
    body.api_key = null;
    if (owns(sequence)) {
      finishOperation(sequence);
      if (refresh) await refreshModel();
    }
  }
}

export async function loadModelForm() {
  if (!hooks.can('loadModel')) return;
  if (!confirm('将用当前配置替换表单输入并清空 Key 输入框。尚未保存的编辑会丢弃，继续吗？')) return;
  if (!await refreshModel() || !session) return;
  const current = session;
  $('#modelProvider').value = current.provider_id || 'openai_compatible_a';
  $('#modelName').value = current.model || ''; $('#modelEndpoint').value = current.endpoint || '';
  $('#modelContext').value = current.context_window || ''; $('#modelKey').value = '';
  $('#modelOutput').value = current.max_output_tokens ?? 1024;
  $('#modelTimeout').value = current.timeout_seconds ?? 60;
  $('#modelOutputField').value = current.output_limit_field || 'max_tokens';
  $('#modelJson').checked = current.supports_json_mode ?? true;
  const modeField = modeFields[current.provider_id];
  formProviderParameters = modeField ? {[modeField]:current[modeField]} : {};
  renderPresetNote();
  formRevision = revision();
  feedback('info', '已载入当前配置；尚未保存或发出模型请求。');
  changed();
}

export async function checkModel() {
  if (!hooks.can('checkModel')) return;
  if (!confirm(`验证已保存的 ${providerNames[session.provider_id] || '模型服务'} / ${session.model}（${session.endpoint}）会发送固定公开探针，可能产生费用；不发送知识库内容。尚未保存的表单不会用于本次验证。继续吗？`)) return;
  const expectedRevision = revision();
  const sequence = beginOperation('probe');
  let refresh = false;
  try {
    const value = await api('/model-session/check', {...jsonPost({}), headers:{'Content-Type':'application/json', 'X-Model-Revision':expectedRevision}});
    if (!owns(sequence)) return;
    session = value;
    feedback('info', '探针通过；不代表知识库问答或正式效果验收通过。费用以服务账单为准。');
  } catch(error) {
    if (!owns(sequence)) return;
    feedback('error', `[${error.code || 'UNKNOWN'}] ${error.message}`);
    refresh = true;
  } finally {
    if (owns(sequence)) {
      finishOperation(sequence);
      if (refresh) await refreshModel();
    }
  }
}

export async function clearModel() {
  if (!hooks.can('clearModel')) return;
  const expectedRevision = revision();
  const sequence = beginOperation('clear');
  let refresh = false;
  try {
    await api('/model-session', {method:'DELETE', headers:{'Content-Type':'application/json','X-Model-Revision':expectedRevision}, body:'{}'});
    if (!owns(sequence)) return;
    session = null; formRevision = 'none'; $('#modelKey').value = '';
    hooks.cleared();
    feedback('info', '会话已清除；已发送的上游请求可能仍在处理。文档、收藏和最近问题保留。');
  } catch(error) {
    if (!owns(sequence)) return;
    feedback('unknown', error.message);
    refresh = true;
  } finally {
    if (owns(sequence)) {
      finishOperation(sequence);
      if (refresh) await refreshModel();
    }
  }
}

export function initModelSettings(callbacks) {
  hooks = callbacks;
  $('#modelForm').addEventListener('submit', saveModel);
  $('#modelForm').addEventListener('input', () => {
    if (operation !== null) return;
    feedback('info', '表单有未保存的修改；已保存的会话配置尚未改变。');
    renderKeyHint();
  });
  $('#checkModel').addEventListener('click', checkModel);
  $('#clearModel').addEventListener('click', clearModel);
  $('#refreshModel').addEventListener('click', refreshModel);
  $('#loadModelForm').addEventListener('click', loadModelForm);
  $('#modelProvider').addEventListener('change', () => {
    $('#modelKey').value=''; $('#modelEndpoint').value=''; $('#modelName').value=''; $('#modelContext').value='';
    const preset = presets[$('#modelProvider').value];
    formProviderParameters = preset ? {...preset.parameters} : {};
    $('#modelOutputField').value = preset?.outputField || 'max_tokens';
    if (preset) {
      $('#modelName').value=preset.model; $('#modelEndpoint').value=preset.endpoint;
      $('#modelContext').value=32768; $('#modelOutput').value=8192; $('#modelJson').checked=true;
    }
    renderPresetNote();
    feedback('info', '已切换表单服务并清空 Key；尚未保存或发出模型请求。请核对目标地址和对应凭据后再保存。');
    renderKeyHint();
  });
  $('#modelEndpoint').addEventListener('input', () => {
    $('#modelKey').value='';
    feedback('info', '地址已修改，Key 输入已清空。请核对目标地址和对应凭据；尚未保存或验证。');
    renderKeyHint();
  });
  renderPresetNote();
  document.addEventListener('visibilitychange', () => { if (!document.hidden && localHttp) refreshModel(); });
  setInterval(() => { if (localHttp && !document.hidden) refreshModel(); }, 30000);
}
