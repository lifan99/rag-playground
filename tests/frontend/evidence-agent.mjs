import assert from 'node:assert/strict';
import {toolActions} from '../../web/assets/tool-actions.js';

const old = {mode:'agent', model_rounds:1, max_model_rounds:3, tool_calls:0, max_tool_calls:3,
  actions:[], stop_reason:'completed'};
assert.match(toolActions(old), /回答已完成/);

const agent = {...old, max_queries:3, queries:['E15 <model>', 'Pump & seal'],
  actions:[{tool:'search_documents', status:'completed', query:'unexecuted proposal'}]};
const html = toolActions({...agent, stop_reason:'answered'});
assert.match(html, /检索 2 \/ 3 次/);
assert.ok(html.indexOf('E15 &lt;model&gt;') >= 0);
assert.ok(html.indexOf('Pump &amp; seal') > html.indexOf('E15 &lt;model&gt;'));
assert.doesNotMatch(html, /<model>|unexecuted proposal/);
for (const [reason, label] of [
  ['answered', '已有证据支持回答'], ['no_new_fact', '没有可核对的新线索'],
  ['no_new_evidence', '补查没有新增可用证据'], ['query_budget', '已用完检索预算'],
  ['insufficient_evidence', '现有证据不足'], ['needs_clarification', '问题需要澄清'],
  ['no_evidence', '首查没有证据'], ['context_budget', '新证据超出模型上下文预算'],
]) {
  assert.ok(toolActions({...agent, stop_reason:reason}).includes(label), reason);
}
console.log('evidence agent rendering passed');
