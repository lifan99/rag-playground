// Real rendering helper; state/escaping only, not a browser or live model test.
import assert from 'node:assert/strict';
import {retryActions, strategyNames} from '../../web/assets/tool-actions.js';
assert.match(strategyNames.fixed_retry, /补查一次/);
assert.equal(retryActions(null), '');
for (const [performed, count, reason, label] of [
  [true, 2, 'answered_after_retry', '补查后完成回答'],
  [true, 1, 'no_new_evidence', '补查没有新证据'],
  [false, 1, 'answered_initially', '首轮证据已足够'],
  [false, 0, 'no_initial_evidence', '首查没有证据'],
]) {
  const html=retryActions({performed,model_requests:count,stop_reason:reason});
  assert.ok(html.includes(label));
  assert.ok(html.includes(`模型请求 ${count} / 2 次`));
}
assert.ok(!retryActions({model_requests:'<script>',stop_reason:'<script>'}).includes('<script>'));
console.log('fixed_retry rendering: 11 assertions passed');
