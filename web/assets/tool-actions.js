import {esc} from './ui.js';

export const strategyNames = {fixed:'固定 RAG（基线）', tools:'只读工具调用', agent:'有限 Agent'};

export function toolActions(agent) {
  if (!agent || !['tools','agent'].includes(agent.mode)) return '';
  const names = {search_documents:'检索文档', read_page:'读取原文页'};
  const states = {completed:'完成', running:'进行中', stopped:'已停止'};
  const reasons = {completed:'回答已完成', cancelled:'已取消', MODEL_CALL_CANCELLED:'已取消',
    no_evidence:'初次检索无证据，未调用模型', needs_clarification:'需要补充问题，未调用模型',
    AGENT_LIMIT_REACHED:'达到次数上限', UPSTREAM_TIMEOUT:'达到总时限', AGENT_SCOPE_REJECTED:'文档范围校验拒绝',
    AGENT_TOOL_REJECTED:'工具参数校验拒绝', AGENT_TOOL_REQUIRED:'模型未调用工具',
    GENERATION_INVALID_OUTPUT:'回答或工具格式校验未通过', CONTEXT_BUDGET_EXCEEDED:'上下文预算不足',
    AGENT_MODE_UNSUPPORTED:'当前模型配置不支持此模式'};
  const actions = Array.isArray(agent.actions) ? agent.actions.slice(0,3) : [];
  return `<details class="tool-actions" aria-label="只读工具执行记录"><summary>${strategyNames[agent.mode]} · 展开工具过程</summary>
    <p>模型请求 ${esc(agent.model_rounds)} / ${esc(agent.max_model_rounds)} 次 · 工具 ${esc(agent.tool_calls)} / ${esc(agent.max_tool_calls)} 次</p>
    ${actions.length ? `<ol>${actions.map(action => `<li>${esc(names[action.tool] || '未知工具')} · ${esc(states[action.status] || '已停止')}${Number.isInteger(action.evidence_count) ? ` · ${action.evidence_count} 条证据` : ''}</li>`).join('')}</ol>` : '<p>没有执行工具。</p>'}
    <p><strong>停止原因：</strong>${esc(reasons[agent.stop_reason] || '请求已停止，请查看错误提示。')}</p>
    <small>这里只显示工具动作；回答仍需核对引用。</small></details>`;
}
