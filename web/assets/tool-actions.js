import {esc} from './ui.js';

export const strategyNames = {fixed:'固定 RAG（基线）', fixed_retry:'固定 RAG · 补查一次', tools:'只读工具调用', agent:'有限 Agent'};

export function toolActions(agent) {
  if (!agent || !['tools','agent'].includes(agent.mode)) return '';
  const names = {search_documents:'检索文档', read_page:'读取原文页'};
  const states = {completed:'完成', running:'进行中', stopped:'已停止'};
  const reasons = {completed:'回答已完成', cancelled:'已取消', MODEL_CALL_CANCELLED:'已取消',
    answered:'已有证据支持回答', no_evidence:'首查没有证据', needs_clarification:'问题需要澄清',
    no_new_fact:'没有可核对的新线索', no_new_evidence:'补查没有新增可用证据',
    insufficient_evidence:'现有证据不足', query_budget:'已用完检索预算', context_budget:'新证据超出模型上下文预算',
    AGENT_LIMIT_REACHED:'达到次数上限', UPSTREAM_TIMEOUT:'达到总时限', AGENT_SCOPE_REJECTED:'文档范围校验拒绝',
    AGENT_TOOL_REJECTED:'工具参数校验拒绝', AGENT_TOOL_REQUIRED:'模型未调用工具',
    GENERATION_INVALID_OUTPUT:'回答或工具格式校验未通过', CONTEXT_BUDGET_EXCEEDED:'上下文预算不足',
    AGENT_MODE_UNSUPPORTED:'当前模型配置不支持此模式'};
  const stopReason = esc(reasons[agent.stop_reason] || '请求已停止，请查看错误提示。');
  if (agent.mode === 'agent' && Array.isArray(agent.queries)) {
    const queries = agent.queries;
    return `<details class="tool-actions"><summary>有限 Agent · 已检索 ${queries.length} 次 · 查看过程</summary>
      <p>检索 ${queries.length} / ${esc(agent.max_queries)} 次 · 模型请求 ${esc(agent.model_rounds)} / ${esc(agent.max_model_rounds)} 次</p>
      ${queries.length ? `<ol>${queries.map(query => `<li>${esc(query)}</li>`).join('')}</ol>` : ''}
      <p><strong>停止原因：</strong>${stopReason}</p></details>`;
  }
  const actions = Array.isArray(agent.actions) ? agent.actions.slice(0,3) : [];
  return `<details class="tool-actions" aria-label="只读工具执行记录"><summary>${strategyNames[agent.mode]} · 展开工具过程</summary>
    <p>模型请求 ${esc(agent.model_rounds)} / ${esc(agent.max_model_rounds)} 次 · 工具 ${esc(agent.tool_calls)} / ${esc(agent.max_tool_calls)} 次</p>
    ${actions.length ? `<ol>${actions.map(action => `<li>${esc(names[action.tool] || '未知工具')} · ${esc(states[action.status] || '已停止')}${Number.isInteger(action.evidence_count) ? ` · ${action.evidence_count} 条证据` : ''}</li>`).join('')}</ol>` : '<p>没有执行工具。</p>'}
    <p><strong>停止原因：</strong>${stopReason}</p>
    <small>这里只显示工具动作；回答仍需核对引用。</small></details>`;
}

export function retryActions(retry) {
  if (!retry) return '';
  const reasons = {no_initial_evidence:'首查没有证据', needs_clarification:'需要补充问题',
    answered_initially:'首轮证据已足够', no_grounded_anchor:'没有可核验的补查线索',
    query_unchanged:'补查查询没有变化', insufficient_time:'剩余时间不足',
    no_new_evidence:'补查没有新证据', new_evidence_excluded_by_budget:'新证据无法装入上下文',
    answered_after_retry:'补查后完成回答', still_insufficient:'补查后仍缺少依据'};
  return `<details class="tool-actions"><summary>补查${retry.performed ? '已执行' : '未执行'} · 模型请求 ${esc(retry.model_requests)} / 2 次</summary><p>${esc(reasons[retry.stop_reason] || '请求已停止')}</p></details>`;
}
