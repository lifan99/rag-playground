// Focused module tests: real controllers + deferred fetch, only the DOM properties they use.
import assert from 'node:assert/strict';

const elements = new Map();
const listeners = new Map();
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, {
    value: '', checked: false, textContent: '', innerHTML: '', hidden: false, dataset: {},
    open: false, disabled: false, selectedOptions: [{textContent:'全部可检索文档'}], options: [],
    classList: {add(){}, remove(){}, toggle(){}, contains(){return false;}},
    addEventListener(){}, setAttribute(){}, removeAttribute(){}, focus(){}, scrollIntoView(){},
    querySelectorAll(){return [];}, querySelector(){return null;}, insertAdjacentHTML(){},
    showModal(){this.open=true;}, close(){this.open=false;}, add(option){this.options.push(option);},
  });
  return elements.get(selector);
}
globalThis.document = {
  hidden: false, body: {classList: {add(){}, remove(){}}},
  querySelector: element, querySelectorAll(){return [];},
  addEventListener(name, fn) { if (!listeners.has(name)) listeners.set(name, []); listeners.get(name).push(fn); },
};
globalThis.location = {protocol:'http:', hostname:'127.0.0.1'};
globalThis.window = {confirm:()=>true};
globalThis.confirm = () => true;
const saved = new Map([['zhiyuan-api-ui-v1', JSON.stringify({favorites:['existing-favorite'],history:[{question:'existing question',time:'2026-11-01T00:00:00Z'}]})]]);
globalThis.localStorage = {getItem:key=>saved.get(key) || null, setItem:(key,value)=>saved.set(key,value)};
globalThis.setInterval = () => 1;
const {availableOperations} = await import('../../web/assets/operations.js');
let moduleNumber = 0;
const fresh = name => import(`../../web/assets/${name}.js?test=${++moduleNumber}`);
const deferred = () => { let resolve; const promise = new Promise(done => resolve=done); return {promise, resolve}; };
const response = (body, status=200) => new Response(JSON.stringify(body), {status, headers:{'Content-Type':'application/json'}});
const summary = (revision, model='synthetic') => ({config_revision:revision, model, state:'configured', provider_id:'openai_compatible_a', protocol:'openai', endpoint:'https://synthetic.invalid/v1', context_window:8192, generation_enabled:true});
const readyDocs = () => ({records:[], total:1, health:{generation:{enabled:true}, documents:{total:1}, deletion:{supported:true}},
  loading:false, uploading:false, preparing:false, confirmingDeletion:false, indexing:false, deleting:false,
  busyDeletes:new Set(), deleteRetries:new Map(), retrieval:{model:{state:'ready'},vector:{state:'ready'}}});
function reset() { elements.clear(); listeners.clear(); saved.clear(); }
async function setupModel() {
  reset();
  const model = await fresh('model-settings');
  let clearCount = 0;
  const can = action => availableOperations({documents:readyDocs(), questions:{asking:false}, model:model.state(), retrievalMode:'lexical'})[action];
  model.initModelSettings({changed(){}, generationEnabled:()=>true, can, cleared(){clearCount++;}});
  for (const [id,value] of Object.entries({modelProvider:'openai_compatible_a',modelName:'model-A',modelEndpoint:'https://synthetic.invalid/v1',modelKey:'synthetic-canary',modelContext:'8192',modelOutput:'1024',modelTimeout:'60',modelOutputField:'max_tokens'})) element('#'+id).value=value;
  element('#modelJson').checked=true;
  return {model, can, clearCount:()=>clearCount};
}
const results = [];
async function check(name, fn) { await fn(); results.push({name, passed:true}); }

await check('latest model summary wins; old read cannot roll it back', async () => {
  const {model} = await setupModel();
  const old = deferred(), newer = deferred(); let calls=0;
  globalThis.fetch = () => (++calls===1 ? old.promise : newer.promise);
  const first=model.refreshModel(), second=model.refreshModel();
  newer.resolve(response(summary('cfg_B','model-B'))); await second;
  old.resolve(response(summary('cfg_A','model-A'))); await first;
  assert.equal(model.state().session.config_revision, 'cfg_B');
  assert.equal(model.state().formRevision, 'cfg_B');
});

await check('readonly refresh preserves editing revision and blocks stale save', async () => {
  const {model, can} = await setupModel();
  let calls=0;
  globalThis.fetch = async () => response(summary(++calls===1?'cfg_A':'cfg_B'));
  await model.refreshModel();
  element('#modelName').value='unsaved-A';
  await model.refreshModel();
  assert.equal(model.state().formRevision,'cfg_A');
  assert.equal(element('#modelName').value,'unsaved-A');
  assert.equal(can('saveModel'),false);
  await model.saveModel({preventDefault(){}});
  assert.equal(calls,2);
});

await check('save invalidates an already pending summary; Key is not stored', async () => {
  const {model} = await setupModel();
  globalThis.fetch = async () => response(summary('cfg_A'));
  await model.refreshModel();
  const old=deferred(); let sent;
  globalThis.fetch = (path, options={}) => {
    if(options.method==='POST') {sent=options; return Promise.resolve(response(summary('cfg_B','model-B')));}
    return old.promise;
  };
  const refreshing=model.refreshModel();
  await model.saveModel({preventDefault(){}});
  old.resolve(response(summary('cfg_A'))); await refreshing;
  assert.equal(sent.headers['X-Model-Revision'],'cfg_A');
  assert.equal(model.state().session.config_revision,'cfg_B');
  assert.equal(model.state().formRevision,'cfg_B');
  assert.equal(element('#modelKey').value,'');
  assert.equal([...saved.values()].join('').includes('synthetic-canary'),false);
});

await check('clear supersedes a late probe success and releases busy state', async () => {
  const {model,clearCount} = await setupModel();
  globalThis.fetch = async () => response(summary('cfg_A'));
  await model.refreshModel();
  const late=deferred();
  globalThis.fetch = (path,options={}) => options.method==='DELETE'
    ? Promise.resolve(response({state:'unconfigured',config_revision:null})) : late.promise;
  const checking=model.checkModel();
  await model.clearModel();
  late.resolve(response({...summary('cfg_A'),state:'verified'})); await checking;
  assert.equal(model.state().session,null);
  assert.equal(model.state().formRevision,'none');
  assert.equal(model.state().busy,false);
  assert.equal(clearCount(),1);
  assert.match(element('#modelFeedback').textContent,/会话已清除/);
});

await check('unconfirmed save remains an error and preserves form baseline', async () => {
  const {model} = await setupModel();
  globalThis.fetch = async () => response(summary('cfg_A'));
  await model.refreshModel();
  globalThis.fetch = async () => {throw new TypeError('synthetic response loss');};
  await model.saveModel({preventDefault(){}});
  assert.equal(model.state().formRevision,'cfg_A');
  assert.equal(model.state().busy,false);
  assert.match(element('#modelFeedback').textContent,/未取得保存成功确认/);
});

async function setupQuestion(refresh=async()=>{}) {
  reset();
  const questions=await fresh('questions');
  element('#askScope').value='all'; element('#questionInput').value='synthetic question';
  element('#answerMode').value='ask'; element('#retrievalMode').value='lexical';
  questions.initQuestions({changed(){}, can:()=>!questions.state().asking,
    navigate(){}, retrieval:()=>({vector:{state:'ready'}}), modelRevision:()=> 'cfg_A',
    isUnavailable:()=>false, invalidateDocument(){}, refreshModel:refresh, refreshRetrieval:async()=>{}});
  return questions;
}
const answer = text => ({outcome:'evidence_found', answer:text, citations:[]});
await check('unready vector keyboard submission explains readiness and sends nothing', async () => {
  reset();
  const questions=await fresh('questions');
  element('#askScope').value='all'; element('#questionInput').value='synthetic question';
  element('#answerMode').value='search'; element('#retrievalMode').value='dense';
  questions.initQuestions({changed(){}, can:action=>action==='queryInputs', navigate(){},
    retrieval:()=>({vector:{state:'index_missing'}}), modelRevision:()=> 'none',
    isUnavailable:()=>false, invalidateDocument(){}, refreshModel:async()=>{}, refreshRetrieval:async()=>{}});
  let requests=0;
  globalThis.fetch=async()=>{requests++; return response(answer('should not run'));};
  await questions.runQuestion();
  assert.equal(requests,0);
  assert.equal(questions.state().asking,false);
  assert.match(element('#toast').textContent,/所选检索方式尚未就绪/);
});
await check('late successful response cannot overwrite a new query after stop', async () => {
  const questions=await setupQuestion(), old=deferred(); let count=0;
  globalThis.fetch = () => ++count===1 ? old.promise : Promise.resolve(response(answer('NEW RESULT')));
  const first=questions.runQuestion();
  questions.stopQuestion();
  element('#answerMode').value='search';
  await questions.runQuestion();
  old.resolve(response(answer('OLD RESULT'))); await first;
  assert.match(element('#answerPanel').innerHTML,/NEW RESULT/);
  assert.doesNotMatch(element('#answerPanel').innerHTML,/OLD RESULT/);
  assert.equal(questions.state().asking,false);
});

await check('cancel during error-side refresh cannot overwrite or finish new query', async () => {
  const refreshing=deferred(), entered=deferred();
  const questions=await setupQuestion(() => {entered.resolve(); return refreshing.promise;});
  const newResponse=deferred(); let count=0;
  globalThis.fetch = () => ++count===1
    ? Promise.resolve(response({error:{code:'MODEL_CONFIG_CHANGED',message:'old config'}},409)) : newResponse.promise;
  const first=questions.runQuestion(); await entered.promise;
  questions.stopQuestion();
  element('#answerMode').value='search';
  const second=questions.runQuestion();
  refreshing.resolve(); await first;
  assert.equal(questions.state().asking,true);
  assert.doesNotMatch(element('#answerPanel').innerHTML,/old config/);
  newResponse.resolve(response(answer('NEW EVIDENCE'))); await second;
  assert.match(element('#answerPanel').innerHTML,/NEW EVIDENCE/);
});

await check('document read sequence discards older list and retrieval summaries', async () => {
  reset();
  const documents=await fresh('documents');
  documents.initDocuments({changed(){}, listChanged(){}, unavailable(){}, can:()=>true});
  const oldList=deferred(); let lists=0;
  globalThis.fetch = path => {
    if (path.startsWith('/documents?')) return ++lists===1 ? oldList.promise : Promise.resolve(response({items:[],total:2}));
    if(path==='/health') return Promise.resolve(response({documents:{total:2},deletion:{pending:0}}));
    return Promise.resolve(response({vector:{state:'index_missing'},model:{state:'ready'}}));
  };
  const first=documents.loadDocuments(); await documents.loadDocuments();
  oldList.resolve(response({items:[],total:1})); await first;
  assert.equal(documents.state().total,2);
  const oldRetrieval=deferred(); let reads=0;
  globalThis.fetch = () => ++reads===1 ? oldRetrieval.promise
    : Promise.resolve(response({vector:{state:'index_missing'},model:{state:'ready'}}));
  const old=documents.refreshRetrieval(); await documents.refreshRetrieval();
  oldRetrieval.resolve(response({vector:{state:'ready'},model:{state:'ready'}})); await old;
  assert.equal(documents.state().retrieval.vector.state,'index_missing');
});

await check('operation availability is recomputed from current owners after upload', async () => {
  const documents=readyDocs();
  const snapshot={documents,questions:{asking:false},model:{session:summary('cfg_A'),formRevision:'cfg_A',busy:false,operation:null},retrievalMode:'lexical'};
  assert.equal(availableOperations(snapshot).prepare,true);
  documents.uploading=true;
  assert.equal(availableOperations(snapshot).prepare,false);
  documents.uploading=false;
  assert.equal(availableOperations(snapshot).prepare,true);
  documents.retrieval.vector.state='index_missing'; snapshot.retrievalMode='dense';
  assert.equal(availableOperations(snapshot).ask,false);
  snapshot.retrievalMode='lexical';
  assert.equal(availableOperations(snapshot).ask,true);
});

await check('new question preserves history/favorites and rejects the late answer', async () => {
  const questions=await setupQuestion(), late=deferred();
  const preferences=await import('../../web/assets/ui.js');
  const before=JSON.stringify(preferences.history());
  globalThis.fetch=()=>late.promise;
  const pending=questions.runQuestion();
  questions.newQuestion();
  assert.equal(questions.state().asking,false);
  assert.equal(element('#questionInput').value,'');
  assert.equal(element('#answerPanel').hidden,true);
  assert.equal(element('#answerPanel').innerHTML,'');
  assert.equal(JSON.stringify(preferences.history()),before);
  late.resolve(response(answer('LATE DISCARDED'))); await pending;
  assert.equal(element('#answerPanel').innerHTML,'');
  assert.equal(JSON.stringify(preferences.history()),before);
  preferences.rememberQuestion('new public question');
  assert.deepEqual(JSON.parse(saved.get('zhiyuan-api-ui-v1')).favorites,['existing-favorite']);
});

await check('history selection fills without sending; clear cancellation preserves records', async () => {
  const questions=await setupQuestion();
  const preferences=await import('../../web/assets/ui.js');
  const before=JSON.stringify(preferences.history()); let requests=0;
  globalThis.fetch=async()=>{requests++;return response(answer('UNEXPECTED'));};
  function click(button) { for (const listener of listeners.get('click')) listener({target:{closest:()=>button}}); }
  click({disabled:false,dataset:{history:'0'},hasAttribute:name=>name==='data-history'});
  assert.equal(element('#questionInput').value,preferences.history()[0].question);
  assert.equal(requests,0);
  assert.equal(element('#answerPanel').hidden,true);
  globalThis.confirm=()=>false;
  click({id:'clearHistory',disabled:false,dataset:{},hasAttribute:()=>false});
  assert.equal(JSON.stringify(preferences.history()),before);
  globalThis.confirm=()=>true;
  click({id:'clearHistory',disabled:false,dataset:{},hasAttribute:()=>false});
  assert.deepEqual(preferences.history(),[]);
  assert.deepEqual(JSON.parse(saved.get('zhiyuan-api-ui-v1')).favorites,['existing-favorite']);
  assert.equal(requests,0);
});

console.log(JSON.stringify({tests:results.length,passed:results.length,failed:0,results},null,2));
