// Real frontend controllers, controlled fetch and clock; no server or PDF upload.
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';

const elements = new Map(), listeners = new Map(), stored = new Map(), timers = new Map();
let timerId = 0, moduleId = 0;
function element(selector) {
  if (!elements.has(selector)) elements.set(selector, {
    value:'', textContent:'', innerHTML:'', dataset:{}, hidden:false, disabled:false, open:false,
    handlers:new Map(), options:[], selectedOptions:[{textContent:'全部可检索文档'}],
    addEventListener(name, handler) { this.handlers.set(name,handler); },
    querySelectorAll(){return [];}, querySelector(){return null;}, insertAdjacentHTML(){},
    setAttribute(){}, removeAttribute(){}, focus(){}, add(){},
    classList:{add(){},remove(){},toggle(){}},
    showModal(){this.open=true;}, close(){this.open=false;},
  });
  return elements.get(selector);
}
globalThis.document = {hidden:false, body:{classList:{add(){},remove(){}}}, querySelector:element,
  querySelectorAll(){return [];}, addEventListener(name,fn) { if (!listeners.has(name)) listeners.set(name,[]); listeners.get(name).push(fn); }};
globalThis.location = {protocol:'http:',hostname:'127.0.0.1'};
globalThis.window = {confirm:()=>true};
globalThis.localStorage = {getItem:()=>null,setItem(){}};
globalThis.sessionStorage = {getItem:key=>stored.get(key) || null,setItem:(key,value)=>stored.set(key,value)};
globalThis.setTimeout = (fn,delay) => {const id=++timerId; timers.set(id,{fn,delay}); return id;};
globalThis.clearTimeout = id => timers.delete(id);
if (!globalThis.crypto) globalThis.crypto = {randomUUID};
const STORAGE = 'zhiyuan-index-requests-v1';
const DOC = 'aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', JOB = '11111111111111111111111111111111';
const response = (body,status=200) => new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});
const deferred = () => {let resolve; const promise=new Promise(done=>resolve=done); return {promise,resolve};};
const fresh = name => import(`../../web/assets/${name}.js?jobs-test=${++moduleId}`);
const job = (state='queued', extra={}) => ({job_id:JOB,state,attempts:state==='queued'?0:1,max_attempts:3,
  payload:{version:1,operation:'rebuild',document_ids:[DOC],lexical:'tf'},origin:'http',
  created_at:'2026-11-11T10:00:00Z',updated_at:'2026-11-11T10:00:00Z',error_code:null,result:null,...extra});
const listing = (items,worker={state:'idle',active_job_id:null,error_code:null}) => ({items,worker});
async function settle() { await new Promise(resolve=>setImmediate(resolve)); }
function reset() { elements.clear(); listeners.clear(); stored.clear(); timers.clear(); document.hidden=false; }
async function setup({items=[],saved=[],confirm=()=>true}={}) {
  reset(); stored.set(STORAGE,JSON.stringify(saved));
  const jobs=await fresh('indexing-jobs'); let refreshes=0;
  jobs.initIndexJobs({changed(){},confirm,refreshCurrent:async()=>{refreshes++;}});
  globalThis.fetch = async path => path.startsWith('/jobs?') ? response(listing(items))
    : response({error:{code:'JOB_NOT_FOUND',message:'not found'}},404);
  jobs.configureJobs({enabled:true,state:'idle'}); await settle();
  return {jobs,refreshes:()=>refreshes};
}
const results=[];
async function check(name,fn) { await fn(); results.push({name,passed:true}); }

await check('disabled capability sends no jobs requests and hides the panel', async()=>{
  reset(); const jobs=await fresh('indexing-jobs'); let calls=0;
  globalThis.fetch=async()=>{calls++;return response({});};
  jobs.initIndexJobs({changed(){},confirm:()=>true});
  jobs.configureJobs({enabled:false}); await jobs.refreshJobs(); await jobs.enqueueIndex(DOC);
  assert.equal(calls,0); assert.equal(element('#indexJobsPanel').hidden,true);
});

await check('lost enqueue response persists only UUIDs and explicit replay uses the same key', async()=>{
  const {jobs,refreshes}=await setup(); const sent=[];
  globalThis.fetch=async(path,options)=>{
    assert.match(path,/\/index-jobs$/); assert.equal(options.method,'POST');
    const id=JSON.parse(options.body).request_id; sent.push(id);
    assert.deepEqual(JSON.parse(stored.get(STORAGE)),[[DOC,id]],'receipt must be saved before POST');
    if(sent.length===1) throw new TypeError('response lost');
    return response(job('succeeded',{job_id:id,result:{index_id:'historical',vector_state:'index_missing',chunk_count:2}}),202);
  };
  await jobs.enqueueIndex(DOC);
  assert.equal(jobs.state().items.length,0); assert.match(element('#indexJobsList').innerHTML,/提交结果未确认/);
  await jobs.enqueueIndex(DOC);
  assert.equal(sent.length,2); assert.equal(sent[0],sent[1]);
  assert.equal(refreshes(),1); assert.equal(jobs.state().items[0].state,'succeeded');
  assert.match(element('#indexJobsList').innerHTML,/历史/);
  assert.equal([...stored.values()].some(value=>value.includes('historical')),false);
});

await check('reload only checks saved receipts; even a 404 reuses the original canonical key', async()=>{
  const dashed='11111111-1111-1111-1111-111111111111';
  const {jobs}=await setup({saved:[[DOC,dashed]]});
  assert.equal(jobs.state().requests.get(DOC),JOB);
  assert.match(element('#indexJobsList').innerHTML,/尚未查到此任务/);
  const calls=[];
  globalThis.fetch=async(path,options={})=>{calls.push({path,options});return options.method==='POST'
    ? response(job(),202) : path.startsWith('/jobs?') ? response(listing([])) : response({error:{message:'not found'}},404);};
  await jobs.refreshJobs();
  assert.equal(calls.some(call=>call.options.method==='POST'),false);
  await jobs.enqueueIndex(DOC);
  assert.equal(JSON.parse(calls.at(-1).options.body).request_id,JOB);
});

await check('an older poll cannot roll back the newest terminal task state', async()=>{
  const {jobs,refreshes}=await setup({items:[job()]}); const old=deferred(); let reads=0;
  globalThis.fetch=()=>++reads===1 ? old.promise : Promise.resolve(response(listing([job('succeeded')])));
  const first=jobs.refreshJobs(); await jobs.refreshJobs();
  old.resolve(response(listing([job('running')]))); await first;
  assert.equal(jobs.state().items[0].state,'succeeded'); assert.equal(refreshes(),1);
});

await check('polls started both before and during cancellation cannot restore queued state', async()=>{
  const {jobs}=await setup({items:[job()]}); const before=deferred(), during=deferred(), cancelling=deferred(); let reads=0;
  globalThis.fetch=(path,options={})=>options.method==='POST' ? cancelling.promise : ++reads===1 ? before.promise : during.promise;
  const old=jobs.refreshJobs(), cancellation=jobs.cancelJob(JOB), middle=jobs.refreshJobs();
  cancelling.resolve(response(job('cancelled'))); await cancellation;
  before.resolve(response(listing([job()]))); during.resolve(response(listing([job()])));
  await Promise.all([old,middle]); assert.equal(jobs.state().items[0].state,'cancelled');
});

await check('queued cancellation touches only the job; running work cannot be cancelled', async()=>{
  const {jobs}=await setup({items:[job()]}); const paths=[];
  globalThis.fetch=async(path,options)=>{paths.push(path);assert.equal(options.method,'POST');assert.equal(options.body,'{}');return response(job('cancelled'));};
  await jobs.cancelJob(JOB); assert.deepEqual(paths,[`/jobs/${JOB}/cancel`]);
  globalThis.fetch=async()=>response(listing([job('running')])); await jobs.refreshJobs();
  const before=paths.length;
  globalThis.fetch=async path=>{paths.push(path);throw Error('unexpected cancellation');};
  await jobs.cancelJob(JOB); assert.equal(paths.length,before);
  assert.doesNotMatch(element('#indexJobsList').innerHTML,/data-job-cancel/);
});

await check('failed tasks require confirmation and cannot bypass retry limits through enqueue', async()=>{
  let permitted=false, confirmations=0;
  const {jobs}=await setup({items:[job('failed')],confirm:()=>{confirmations++;return permitted;}});
  let posts=0;
  globalThis.fetch=async(path,options)=>{posts++;assert.equal(path,`/jobs/${JOB}/retry`);assert.equal(options.body,'{}');return response(job('queued',{attempts:1}));};
  await jobs.retryJob(JOB); assert.equal(posts,0);
  await jobs.enqueueIndex(DOC,{confirmed:true}); assert.equal(posts,0);
  permitted=true; await jobs.retryJob(JOB); assert.equal(posts,1); assert.equal(confirmations,2);
  globalThis.fetch=async()=>response(listing([job('failed',{attempts:3})])); await jobs.refreshJobs();
  globalThis.fetch=async()=>{posts++;throw Error('attempt limit bypassed');};
  await jobs.retryJob(JOB); await jobs.enqueueIndex(DOC,{confirmed:true});
  assert.equal(posts,1); assert.doesNotMatch(element('#indexJobsList').innerHTML,/data-job-retry/);
});

await check('interrupted retry explicitly warns that the index may already have committed', async()=>{
  const confirmations=[];
  const {jobs,refreshes}=await setup({items:[job('interrupted')],confirm:text=>{confirmations.push(text);return true;}});
  assert.equal(confirmations.length,0); assert.equal(refreshes(),1);
  let posts=0;
  globalThis.fetch=async(path,options)=>{posts++;assert.equal(path,`/jobs/${JOB}/retry`);assert.equal(options.method,'POST');return response(job('queued',{attempts:1}));};
  await jobs.retryJob(JOB);
  assert.equal(posts,1); assert.match(confirmations[0],/索引可能已提交/);
});

await check('lost retry response requires read reconciliation before another mutation', async()=>{
  const {jobs}=await setup({items:[job('failed')]}); let posts=0;
  globalThis.fetch=async()=>{posts++;throw new TypeError('retry response lost');};
  await jobs.retryJob(JOB);
  assert.equal(jobs.state().active,true); assert.deepEqual(JSON.parse(stored.get(STORAGE)),[[DOC,JOB]]);
  assert.match(element('#indexJobsList').innerHTML,/请先刷新核对/);
  await jobs.retryJob(JOB); await jobs.cancelJob(JOB); assert.equal(posts,1);
  globalThis.fetch=async()=>response(listing([job('failed',{attempts:2,updated_at:'2026-11-11T11:00:00Z'})]));
  await jobs.refreshJobs(); assert.equal(jobs.state().active,false);
  globalThis.fetch=async()=>{posts++;return response(job('queued',{attempts:2}));};
  await jobs.retryJob(JOB); assert.equal(posts,2);
});

await check('refresh waits for an in-flight mutation so its delayed receipt cannot regress a newer read', async()=>{
  const {jobs}=await setup({items:[job('failed')]}); const post=deferred(); let reads=0;
  globalThis.fetch=(path,options={})=>options.method==='POST' ? post.promise
    : (reads++,Promise.resolve(response(listing([job('succeeded',{attempts:2})]))));
  const retry=jobs.retryJob(JOB); await jobs.refreshJobs();
  assert.equal(reads,0); assert.equal(element('#refreshIndexJobs').disabled,true);
  post.resolve(response(job('queued',{attempts:1}))); await retry;
  await jobs.refreshJobs(); assert.equal(jobs.state().items[0].state,'succeeded');
});

await check('completion refreshes current documents/retrieval once per terminal observation', async()=>{
  const {jobs,refreshes}=await setup({items:[job('running')]});
  globalThis.fetch=async()=>response(listing([job('succeeded',{result:{index_id:'past-index'}})]));
  await jobs.refreshJobs(); await jobs.refreshJobs();
  assert.equal(refreshes(),1); assert.equal(jobs.state().active,false);
  assert.match(element('#indexJobsList').innerHTML,/当前可检索状态以文档及检索状态为准/);
});

await check('corrupt historical result shows a diagnostic and still refreshes current status', async()=>{
  const {jobs,refreshes}=await setup({items:[job('succeeded',{result_error:'JOB_RESULT_INVALID'})]});
  assert.equal(jobs.state().items[0].state,'succeeded'); assert.equal(refreshes(),1);
  assert.match(element('#indexJobsList').innerHTML,/任务结果记录损坏/);
  assert.match(element('#indexJobsList').innerHTML,/JOB_RESULT_INVALID/);
});

await check('tracked old tasks remain observable outside the recent 100', async()=>{
  const {jobs}=await setup({saved:[[DOC,JOB]]}); const paths=[];
  globalThis.fetch=async path=>{paths.push(path);return path.startsWith('/jobs?') ? response(listing([])) : response(job('running'));};
  await jobs.refreshJobs();
  assert.deepEqual(paths,['/jobs?limit=100&offset=0&newest_first=true',`/jobs/${JOB}`]);
  assert.equal(jobs.state().items[0].state,'running');
});

await check('refresh failure is explicit, stops polling, and manual refresh recovers', async()=>{
  const {jobs}=await setup({items:[job()]});
  globalThis.fetch=async()=>{throw new TypeError('offline');}; await jobs.refreshJobs();
  assert.match(jobs.state().error,/任务刷新失败/); assert.equal([...timers.values()].some(timer=>timer.delay===5000),false);
  globalThis.fetch=async()=>response(listing([job()])); await jobs.refreshJobs();
  assert.equal(jobs.state().error,''); assert.equal([...timers.values()].filter(timer=>timer.delay===5000).length,1);
});

await check('polling pauses while hidden and stops after its bounded refresh budget', async()=>{
  const {jobs}=await setup({items:[job()]}); let reads=0;
  globalThis.fetch=async()=>{reads++;return response(listing([job()]));};
  document.hidden=true; for(const fn of listeners.get('visibilitychange')) fn();
  assert.equal([...timers.values()].some(timer=>timer.delay===5000),false);
  document.hidden=false; for(const fn of listeners.get('visibilitychange')) fn();
  for(let i=0;i<60;i++) {
    const next=[...timers].find(([,timer])=>timer.delay===5000); assert.ok(next);
    timers.delete(next[0]); next[1].fn(); await settle();
  }
  assert.equal(reads,60); assert.equal(jobs.state().paused,true);
  assert.equal([...timers.values()].some(timer=>timer.delay===5000),false);
});

await check('absent jobs capability preserves confirmed synchronous indexing', async()=>{
  reset(); const documents=await fresh('documents'); let confirmations=0, permitted=false;
  globalThis.window.confirm=()=>{confirmations++;return permitted;};
  documents.initDocuments({changed(){},listChanged(){},unavailable(){},can:()=>true});
  const paths=[];
  globalThis.fetch=async(path,options={})=>{
    paths.push({path,method:options.method});
    if(path==='/health') return response({documents:{total:1},deletion:{pending:0}});
    if(path.startsWith('/documents?')) return response({items:[{document_id:DOC,status:'parsed',index_status:'not_indexed',queryable:false,summary:{original_filename:'synthetic.pdf',page_count:1},provenance:{}}],total:1});
    return response({vector:{state:'index_missing'},model:{state:'ready'}});
  };
  await documents.loadDocuments();
  const event={target:{closest:()=>({disabled:false,dataset:{index:DOC},hasAttribute:()=>false})}};
  for(const fn of listeners.get('click')) fn(event); await settle();
  assert.equal(paths.some(call=>call.method==='POST'),false);
  permitted=true; for(const fn of listeners.get('click')) fn(event); await settle();
  assert.equal(confirmations,2);
  assert.equal(paths.filter(call=>call.method==='POST').length,1);
  assert.equal(paths.find(call=>call.method==='POST').path,`/documents/${DOC}/index`);
  assert.equal(paths.some(call=>call.path.startsWith('/jobs')),false);
});

await check('document busy errors preserve background job discovery and task reads', async()=>{
  reset(); const documents=await fresh('documents');
  documents.initDocuments({changed(){},listChanged(){},unavailable(){},can:()=>true});
  const paths=[];
  globalThis.fetch=async path=>{
    paths.push(path);
    if(path==='/health') return response({jobs:{enabled:true,state:'working'},documents:{total:1},deletion:{pending:0}});
    if(path.startsWith('/jobs?')) return response(listing([job('running')],{state:'working',active_job_id:JOB}));
    return response({error:{code:'DOCUMENT_BUSY',message:'index in progress'}},409);
  };
  await documents.loadDocuments(); await settle();
  assert.equal(documents.state().health.jobs.enabled,true);
  assert.equal(documents.state().backgroundIndexing,true);
  assert.equal(element('#indexJobsPanel').hidden,false);
  assert.ok(paths.some(path=>path.startsWith('/jobs?')));
});

console.log(JSON.stringify({tests:results.length,passed:results.length,failed:0,results},null,2));
