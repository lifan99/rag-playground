// Real settings controller; every fetch is an in-memory local API response.
import assert from 'node:assert/strict';
import {readFileSync} from 'node:fs';

const elements = new Map(), stored = new Map();
function element(selector) {
  if (!elements.has(selector)) {
    const listeners = new Map();
    elements.set(selector, {
      value:'', checked:false, textContent:'', hidden:false, dataset:{},
      scrollIntoView() {},
      addEventListener(name, fn) { listeners.set(name, fn); },
      dispatch(name) { return listeners.get(name)?.({preventDefault(){}}); },
    });
  }
  return elements.get(selector);
}
globalThis.document = {hidden:false, querySelector:element, addEventListener(){}};
globalThis.location = {protocol:'http:', hostname:'127.0.0.1'};
globalThis.localStorage = {getItem:key=>stored.get(key) || null, setItem:(key,value)=>stored.set(key,value)};
globalThis.setInterval = () => 1;
globalThis.confirm = () => true;
const response = body => new Response(JSON.stringify(body), {headers:{'Content-Type':'application/json'}});
const modeFields = ['enable_thinking', 'thinking', 'reasoning_effort'];
let nextModule = 0;
const results = [];
async function check(name, test) { await test(); results.push({name, passed:true}); }

function summary(values = {}) {
  return {provider_id:'openai_compatible_a', protocol:'openai', model:'synthetic-model',
    endpoint:'https://synthetic.invalid/v1', context_window:8192, max_output_tokens:1024,
    timeout_seconds:45, supports_json_mode:true, output_limit_field:'max_tokens',
    enable_thinking:null, thinking:null, reasoning_effort:null,
    state:'configured', config_revision:'cfg_saved', generation_enabled:true, credential_present:true,
    idle_expires_at:'synthetic expiry', ...values};
}
async function setup(initial = {state:'unconfigured', config_revision:null}) {
  elements.clear(); stored.clear();
  for (const [id,value] of Object.entries({modelProvider:'openai_compatible_a', modelName:'',
    modelEndpoint:'', modelKey:'', modelContext:'8192', modelOutput:'1024',
    modelTimeout:'45', modelOutputField:'max_tokens'})) element('#'+id).value=value;
  element('#modelJson').checked=true;
  const calls = [];
  let saved = initial;
  globalThis.fetch = async (path, options = {}) => {
    assert.ok(['/model-session', '/model-session/check'].includes(path), 'Only mocked local endpoints allowed');
    const body = options.body ? JSON.parse(options.body) : null;
    calls.push({path, method:options.method || 'GET', body, headers:options.headers});
    if (path === '/model-session/check') return response({...saved, state:'verified'});
    if (options.method === 'POST') {
      const {api_key, ...publicBody} = body;
      saved = summary({...publicBody, config_revision:'cfg_'+calls.length});
    }
    return response(saved);
  };
  const model = await import(`../../web/assets/model-settings.js?presets=${++nextModule}`);
  model.initModelSettings({changed(){}, generationEnabled:()=>true, cleared(){},
    can:()=>!model.state().busy});
  await model.refreshModel(); calls.length=0;
  return {model, calls};
}
function choose(provider) {
  element('#modelProvider').value=provider;
  element('#modelProvider').dispatch('change');
}
const save = model => model.saveModel({preventDefault(){}});
const expected = {
  qwen:{model:'qwen3.7-plus-2026-05-26', endpoint:'https://dashscope.aliyuncs.com/compatible-mode/v1',
    field:'enable_thinking', value:false, output:'max_tokens'},
  kimi:{model:'kimi-k3.1-pro', endpoint:'https://api.moonshot.cn/v1',
    field:'reasoning_effort', value:'low', output:'max_completion_tokens'},
  deepseek:{model:'deepseek-flash', endpoint:'https://api.deepseek.com',
    field:'thinking', value:'disabled', output:'max_tokens'},
};

for (const [provider, preset] of Object.entries(expected)) {
  await check(`${provider} preset is editable, clears key, and sends only its explicit mode on local save`, async () => {
    const {model,calls} = await setup();
    element('#modelKey').value='synthetic-prior-destination-key';
    choose(provider);
    assert.equal(calls.length,0);
    assert.equal(element('#modelKey').value,'');
    assert.equal(element('#modelName').value,preset.model);
    assert.equal(element('#modelEndpoint').value,preset.endpoint);
    assert.equal(Number(element('#modelContext').value),32768);
    assert.equal(Number(element('#modelOutput').value),8192);
    assert.equal(element('#modelOutputField').value,preset.output);
    assert.equal(element('#modelTimeout').value,'45');
    assert.match(element('#modelPresetNote').textContent,/尚未真实验证/);
    assert.match(element('#modelPresetNote').textContent,/不是费用硬上限/);
    element('#modelKey').value='synthetic-current-destination-key';
    await save(model);
    assert.equal(calls.length,1);
    assert.equal(calls[0].path,'/model-session');
    assert.equal(calls[0].method,'POST');
    const body=calls[0].body;
    assert.equal(body.provider_id,provider); assert.equal(body.protocol,'openai');
    assert.equal(body[preset.field],preset.value);
    for (const field of modeFields.filter(field=>field!==preset.field)) assert.equal(Object.hasOwn(body,field),false);
    assert.equal(body.api_key,'synthetic-current-destination-key');
    assert.equal(body.timeout_seconds,45);
    assert.equal(body.max_output_tokens,8192);
    assert.equal(element('#modelKey').value,'');
    assert.match(element('#modelStatus').textContent,/已配置，未验证真实调用/);
    assert.equal([...stored.values()].join('').includes('synthetic-current-destination-key'),false);
  });
}

for (const provider of ['openai_compatible_a','openai_compatible_b','ollama']) {
  await check(`${provider} remains usable and receives no named-provider parameters`, async () => {
    const {model,calls} = await setup();
    choose('kimi'); choose('qwen'); choose('deepseek'); choose(provider);
    assert.equal(calls.length,0);
    assert.equal(element('#modelName').value,'');
    assert.equal(element('#modelEndpoint').value,'');
    element('#modelName').value='manual-model';
    element('#modelEndpoint').value=provider==='ollama' ? 'http://127.0.0.1:11434' : 'https://synthetic.invalid/v1';
    element('#modelContext').value='8192';
    await save(model);
    assert.equal(calls.length,1);
    assert.equal(calls[0].body.protocol,provider==='ollama'?'ollama':'openai');
    assert.equal(calls[0].body.api_key,null);
    for (const field of modeFields) assert.equal(Object.hasOwn(calls[0].body,field),false);
  });
}

await check('editing endpoint clears a typed credential without sending a request', async () => {
  const {model,calls} = await setup(); choose('qwen');
  element('#modelKey').value='synthetic-key-for-old-address';
  element('#modelEndpoint').value='https://edited.synthetic.invalid/v1';
  element('#modelEndpoint').dispatch('input');
  element('#modelName').value='edited-model-id';
  assert.equal(element('#modelKey').value,''); assert.equal(calls.length,0);
  await save(model);
  assert.equal(calls[0].body.endpoint,'https://edited.synthetic.invalid/v1');
  assert.equal(calls[0].body.model,'edited-model-id');
  assert.equal(calls[0].body.enable_thinking,false);
  assert.equal(calls[0].body.api_key,null);
});

for (const [provider, field, value] of [['qwen','enable_thinking',true],['kimi','reasoning_effort','high'],['deepseek','thinking','enabled']]) {
  await check(`loading saved ${provider} preserves its mode rather than silently applying a preset`, async () => {
    const original = summary({provider_id:provider, [field]:value, model:'custom-'+provider,
      endpoint:'https://saved.synthetic.invalid/v1', context_window:16384,
      max_output_tokens:2048, timeout_seconds:30,
      output_limit_field:provider==='kimi'?'max_completion_tokens':'max_tokens'});
    const {model,calls} = await setup(original);
    choose('kimi'); element('#modelKey').value='synthetic-unsaved-key';
    await model.loadModelForm();
    assert.equal(calls.length,1); assert.equal(calls[0].method,'GET');
    assert.equal(element('#modelProvider').value,provider);
    assert.equal(element('#modelName').value,original.model);
    assert.equal(element('#modelEndpoint').value,original.endpoint);
    assert.equal(element('#modelKey').value,'');
    assert.equal(Number(element('#modelTimeout').value),30);
    await save(model);
    assert.equal(calls.at(-1).body[field],value);
    for (const other of modeFields.filter(name=>name!==field)) assert.equal(Object.hasOwn(calls.at(-1).body,other),false);
  });
}

await check('verification confirms the saved destination, warns of cost, and cancellation sends nothing', async () => {
  const {model,calls}=await setup(summary({provider_id:'qwen', model:expected.qwen.model,
    endpoint:expected.qwen.endpoint, enable_thinking:false}));
  choose('kimi');
  let prompt=''; globalThis.confirm=text=>{prompt=text;return false;};
  await model.checkModel();
  assert.equal(calls.length,0);
  assert.ok(prompt.includes(expected.qwen.endpoint));
  assert.ok(prompt.includes(expected.qwen.model));
  assert.match(prompt,/可能产生费用/);
  assert.match(prompt,/尚未保存的表单不会用于本次验证/);
  globalThis.confirm=()=>true;
  await model.checkModel();
  assert.equal(calls.length,1); assert.equal(calls[0].path,'/model-session/check');
  assert.deepEqual(calls[0].body,{});
  assert.match(element('#modelStatus').textContent,/RAG 效果未验收/);
});

await check('page exposes three named presets, editable destinations, and visible verification warning', async () => {
  const html=readFileSync(new URL('../../web/index.html',import.meta.url),'utf8');
  for (const provider of ['qwen','kimi','deepseek','openai_compatible_a','openai_compatible_b','ollama']) {
    assert.ok(html.includes(`option value="${provider}"`));
  }
  assert.match(html,/id="modelPresetNote"[^>]*role="status"/);
  assert.match(html,/id="checkModel">验证连接（可能计费）/);
  for (const id of ['modelName','modelEndpoint']) {
    const input=html.match(new RegExp(`<input[^>]+id="${id}"[^>]*>`))[0];
    assert.doesNotMatch(input,/readonly|disabled/);
  }
});

await check('save has pending and explicit session success feedback without a probe', async () => {
  const {model} = await setup(); choose('deepseek');
  element('#modelKey').value='synthetic-save-feedback';
  let resolve, count=0;
  globalThis.fetch=()=>{count++;return new Promise(done=>resolve=done);};
  const pending=save(model);
  assert.equal(element('#saveModel').textContent,'保存中…');
  assert.equal(element('#modelFeedback').dataset.state,'saving');
  assert.equal(model.state().busy,true);
  resolve(response(summary({provider_id:'deepseek', endpoint:expected.deepseek.endpoint})));
  await pending;
  assert.equal(count,1);
  assert.equal(element('#saveModel').textContent,'保存配置');
  assert.equal(element('#modelFeedback').dataset.state,'saved');
  assert.match(element('#modelFeedback').textContent,/本次会话已保存/);
  assert.match(element('#modelFeedback').textContent,/尚未验证连接/);
  assert.match(element('#modelKeyHint').textContent,/留空可沿用/);
  assert.equal(element('#modelKey').value,'');
  assert.ok(!element('#modelFeedback').textContent.includes('synthetic-save-feedback'));
  element('#modelForm').dispatch('input');
  assert.equal(element('#modelFeedback').dataset.state,'info');
  assert.match(element('#modelFeedback').textContent,/未保存的修改/);
  assert.equal(count,1);
});

for (const status of [422,503,0]) {
  await check(`save ${status || 'network loss'} has accurate state and no automatic retry or probe`, async () => {
    const {model}=await setup(); choose('deepseek'); let count=0;
    globalThis.fetch=async()=>{count++;if(!status)throw new TypeError('synthetic loss');
      return new Response(JSON.stringify({error:{code:'SYNTHETIC',message:'synthetic failure'}}),{status});};
    await save(model);
    assert.equal(count,1);assert.equal(model.state().busy,false);
    assert.equal(element('#modelFeedback').dataset.state,status===422?'error':'unknown');
    assert.match(element('#modelFeedback').textContent,status===422?/保存被拒绝/:/结果未知/);
    assert.equal(element('#saveModel').textContent,'保存配置');
  });
}

await check('expiry replaces a prior save confirmation and removes credential reuse hint', async () => {
  const {model}=await setup();choose('deepseek');await save(model);
  globalThis.fetch=async()=>response({state:'unconfigured',config_revision:null});
  await model.refreshModel();
  assert.equal(element('#modelFeedback').dataset.state,'info');
  assert.match(element('#modelFeedback').textContent,/失效或清除/);
  assert.doesNotMatch(element('#modelKeyHint').textContent,/留空可沿用/);
});

console.log(JSON.stringify({tests:results.length,passed:results.length,failed:0,fetch_mode:'in_memory',results},null,2));
