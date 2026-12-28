// Real frontend controllers; controlled fetch/clock only. No server, PDF upload,
// backend execution, model call, or real network request is made by this suite.
import assert from 'node:assert/strict';
import {randomUUID} from 'node:crypto';
import {File} from 'node:buffer';

const elements = new Map(), listeners = new Map(), stored = new Map(), timers = new Map();
let moduleId = 0, timerId = 0, storageFails = false;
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
globalThis.document = {hidden:false,body:{classList:{add(){},remove(){}}},querySelector:element,
  querySelectorAll(){return [];},addEventListener(name,handler){
    if (!listeners.has(name)) listeners.set(name,[]); listeners.get(name).push(handler);
  }};
globalThis.location = {protocol:'http:',hostname:'127.0.0.1'};
globalThis.window = {confirm:()=>true};
globalThis.localStorage = {getItem:()=>null,setItem(){}};
globalThis.sessionStorage = {
  getItem:key=>stored.get(key) || null,
  setItem(key,value){if(storageFails) throw new Error('synthetic storage denial');stored.set(key,value);},
  removeItem:key=>stored.delete(key),
};
globalThis.setTimeout = (fn,delay) => {const id=++timerId;timers.set(id,{fn,delay});return id;};
globalThis.clearTimeout = id=>timers.delete(id);
if (!globalThis.crypto) globalThis.crypto={randomUUID};
const STORAGE='zhiyuan-upload-requests-v1';
const REQUEST='22222222222222222222222222222222', REQUEST2='33333333333333333333333333333333';
const DOC='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', JOB='11111111111111111111111111111111';
const canonical=value=>value.replaceAll('-','').toLowerCase();
const response=(body,status=200)=>new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});
const notFound=()=>response({error:{code:'UPLOAD_REQUEST_NOT_FOUND',message:'synthetic missing receipt'}},404);
const fresh=name=>import(`../../web/assets/${name}.js?durable-test=${++moduleId}`);
const deferred=()=>{let resolve;const promise=new Promise(done=>resolve=done);return{promise,resolve};};
const job=(state='queued',extra={})=>({job_id:JOB,state,attempts:state==='queued'?0:1,max_attempts:3,
  payload:{version:1,operation:'rebuild',document_ids:[DOC],lexical:'tf'},origin:'http',
  created_at:'2026-11-11T10:00:00Z',updated_at:'2026-11-11T10:00:00Z',error_code:null,result:null,...extra});
const receipt=(extra={})=>({request_id:REQUEST,document_id:DOC,job_id:JOB,policy_version:1,
  state:'pending',upload_state:'parsed',dispatch_state:'pending',error_code:null,
  created_at:'2026-11-11T10:00:00Z',updated_at:'2026-11-11T10:00:00Z',job:null,job_lookup:'missing',...extra});
const accepted=(state='queued',extra={})=>receipt({state:'published',dispatch_state:'accepted',
  job_lookup:'present',job:job(state),...extra});
const uncertain=(extra={})=>receipt({state:'dispatch_uncertain',dispatch_state:'uncertain',...extra});
const uploadBody=()=>{const body=new FormData();body.append('file',new File(['synthetic-bytes-only'],
  'private-synthetic.pdf',{type:'application/pdf'}));body.append('source_url','https://private.invalid/source');
  body.append('document_version','private-version');return body;};
async function settle(){for(let i=0;i<3;i++) await new Promise(resolve=>setImmediate(resolve));}
function reset(){elements.clear();listeners.clear();stored.clear();timers.clear();storageFails=false;document.hidden=false;}
function click(dataset){const event={target:{closest:()=>({disabled:false,dataset,hasAttribute:()=>false})}};
  for(const fn of listeners.get('click')||[]) fn(event);}
async function setup({enabled=true,durable=true,available=true,uploads=[],jobs:items=[],saved=[],
  direct=[],confirm=()=>true}={}) {
  reset();stored.set(STORAGE,JSON.stringify(saved));
  const jobs=await fresh('indexing-jobs'), calls=[], server={uploads,items,direct:new Map(direct.map(x=>[canonical(x.request_id),x]))};
  let refreshes=0;const replays=[];
  jobs.initIndexJobs({changed(){},confirm,canSubmit:()=>true,
    refreshCurrent:async()=>{refreshes++;},replayUpload:id=>replays.push(id)});
  function read(path,options={}) {
    assert.notEqual(options.method,'POST','unexpected mutation in read-only handler');
    if(path.startsWith('/upload-requests?')) return response({items:server.uploads,total:server.uploads.length,limit:100,offset:0});
    if(path.startsWith('/upload-requests/')) {
      const id=path.split('/').at(-1), value=server.uploads.find(x=>canonical(x.request_id)===id)||server.direct.get(id);
      return value?response(value):notFound();
    }
    if(path.startsWith('/jobs?')) return response({items:server.items,worker:{state:'idle',active_job_id:null,error_code:null}});
    if(path.startsWith('/jobs/')) {const found=server.items.find(x=>x.job_id===path.split('/').at(-1));return found?response(found):response({error:{code:'JOB_NOT_FOUND',message:'missing'}},404);}
    throw new Error('unexpected route '+path);
  }
  const setFetch=handler=>{globalThis.fetch=async(path,options={})=>{calls.push({path,options});return handler(path,options);};};
  setFetch(read);
  jobs.configureJobs({enabled,durable_imports:durable,upload_receipts_available:available,state:'idle'});
  await settle();
  return {jobs,calls,server,read,setFetch,replays,refreshes:()=>refreshes};
}
const results=[];
async function check(name,fn){await fn();results.push({name,passed:true});}

await check('default-disabled mode sends no durable reads or mutations',async()=>{
  const env=await setup({enabled:false,durable:false,available:false});
  await env.jobs.refreshJobs();await env.jobs.uploadImport(uploadBody(),{confirmed:true});
  assert.equal(env.calls.length,0);assert.equal(element('#indexJobsPanel').hidden,true);
  assert.equal(env.jobs.state().durableImports,false);
});

await check('UUID is stored before the first combined POST and storage contains no document metadata',async()=>{
  const env=await setup();let sent;
  env.setFetch((path,options)=>{
    if(options.method!=='POST') return env.read(path,options);
    assert.equal(path,'/document-imports');sent=options.body.get('request_id');
    assert.match(sent,/^[0-9a-f]{32}$/);assert.ok(JSON.parse(stored.get(STORAGE)).includes(sent));
    assert.deepEqual([...options.body.keys()].sort(),['document_version','file','request_id','source_url']);
    return response(receipt({request_id:sent}),202);
  });
  const result=await env.jobs.uploadImport(uploadBody(),{confirmed:true});
  assert.equal(result.request_id,sent);assert.equal(env.jobs.state().lastUploadRequestId,sent);
  assert.equal(env.jobs.state().uploads[0].dispatch_state,'pending');
  const persisted=[...stored.values()].join(' ');
  assert.doesNotMatch(persisted,/private-synthetic|private\.invalid|private-version|synthetic-bytes/);
  assert.ok(JSON.parse(stored.get(STORAGE)).every(value=>/^[0-9a-f]{32}$/.test(value)));
  assert.match(element('#uploadRequestsList').innerHTML,/已解析/);
  assert.doesNotMatch(element('#uploadRequestsList').innerHTML,/词法索引已就绪/);
});

await check('a review-only original has a receipt without an index job',async()=>{
  const pendingReview = receipt({upload_state:'needs_review',state:'needs_review',dispatch_state:'not_ready'});
  const env = await setup({uploads:[pendingReview]});
  assert.equal(env.jobs.state().uploads[0].upload_state,'needs_review');
  assert.match(element('#uploadRequestsList').innerHTML,/待复核/);
  assert.match(env.jobs.uploadMessage(pendingReview),/暂无可索引正文/);
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
});

await check('storage failure prevents a new upload POST',async()=>{
  const env=await setup({saved:[REQUEST]});const previous=stored.get(STORAGE);
  env.calls.length=0;storageFails=true;
  await assert.rejects(()=>env.jobs.uploadImport(uploadBody(),{confirmed:true}));
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  assert.equal(stored.get(STORAGE),previous);
  assert.deepEqual([...env.jobs.state().uploadRequests],[REQUEST]);
  assert.equal(env.jobs.state().lastUploadRequestId,null);
});

await check('a lost upload response reconciles the original UUID with GET without reposting',async()=>{
  const env=await setup();let sent;env.calls.length=0;
  env.setFetch((path,options)=>{
    if(options.method==='POST') {sent=options.body.get('request_id');throw new TypeError('synthetic lost response');}
    if(path===`/upload-requests/${sent}`) return response(receipt({request_id:sent}));
    return env.read(path,options);
  });
  await env.jobs.uploadImport(uploadBody(),{confirmed:true});
  assert.equal(env.calls.filter(x=>x.options.method==='POST').length,1);
  assert.ok(env.calls.some(x=>x.path===`/upload-requests/${sent}`&&x.options.method!=='POST'));
  assert.equal(env.jobs.state().uploads.find(x=>x.request_id===sent).upload_state,'parsed');
});

await check('lost response plus GET 404 keeps the original UUID for explicit manual replay',async()=>{
  const env=await setup();const sent=[];
  env.setFetch((path,options)=>{
    if(options.method==='POST') {sent.push(options.body.get('request_id'));throw new TypeError('synthetic lost response');}
    return env.read(path,options);
  });
  await env.jobs.uploadImport(uploadBody(),{confirmed:true});
  const original=sent[0];assert.ok(env.jobs.state().uploadRequests.has(original));
  const before=sent.length;await env.jobs.refreshJobs();assert.equal(sent.length,before);
  assert.match(element('#uploadRequestsList').innerHTML,/未确认|未查到|尚未/);
  env.setFetch((path,options)=>{
    if(options.method==='POST') {sent.push(options.body.get('request_id'));return response(receipt({request_id:original}),202);}
    return env.read(path,options);
  });
  await env.jobs.uploadImport(uploadBody(),{requestId:original,confirmed:true});
  assert.deepEqual(sent,[original,original]);
});

await check('reload performs read-only receipt lookups and canonicalizes the saved request ID',async()=>{
  const dashed='22222222-2222-2222-2222-222222222222';
  const env=await setup({saved:[dashed]});
  assert.ok(env.jobs.state().uploadRequests.has(REQUEST));
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  assert.ok(env.calls.some(x=>x.path===`/upload-requests/${REQUEST}`));
  click({uploadReplay:REQUEST});await settle();
  assert.deepEqual(env.replays,[REQUEST]);
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false,'replay action only requests explicit file reselection');
});

await check('old tracked upload receipts remain readable outside the bounded recent list',async()=>{
  const env=await setup({enabled:false,durable:false,available:true,saved:[REQUEST],direct:[uncertain()]});
  assert.ok(env.calls.some(x=>x.path===`/upload-requests/${REQUEST}`));
  assert.equal(env.jobs.state().uploads[0].request_id,REQUEST);
  assert.equal(env.calls.some(x=>x.path.startsWith('/jobs')),false);
  for(const call of env.calls.filter(x=>x.path.startsWith('/upload-requests?'))){
    const params=new URL(call.path,'http://test.invalid').searchParams;
    assert.ok(Number(params.get('limit'))<=100);assert.equal(params.get('offset'),'0');
  }
});

await check('disabled worker keeps receipt and embedded job display read-only',async()=>{
  const env=await setup({enabled:false,durable:false,available:true,uploads:[accepted('failed')]});
  assert.equal(element('#indexJobsPanel').hidden,false);
  assert.equal(env.jobs.state().items[0].state,'failed');
  assert.equal(env.jobs.state().active,false);
  assert.equal(env.calls.some(x=>x.path.startsWith('/jobs')),false);
  env.calls.length=0;await env.jobs.retryJob(JOB);await env.jobs.cancelJob(JOB);await env.jobs.dispatchUpload(REQUEST);
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  assert.doesNotMatch(element('#indexJobsList').innerHTML,/data-job-retry|data-job-cancel/);
});

await check('an untracked explicit UUID cannot create a new durable upload while disabled',async()=>{
  const env=await setup({enabled:false,durable:false,available:true});env.calls.length=0;
  await assert.rejects(()=>env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true}));
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
});

await check('dormant pending receipts do not block default synchronous operations',async()=>{
  const env=await setup({enabled:false,durable:false,available:true,uploads:[receipt()]});
  assert.equal(env.jobs.state().active,false);
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,0);
  await env.jobs.refreshJobs();assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
});

await check('live pending and publishing intents remain distinct from accepted jobs',async()=>{
  const env=await setup({uploads:[receipt()]});
  assert.equal(env.jobs.state().active,true);assert.equal(env.jobs.state().items.length,0);
  env.server.uploads=[receipt({state:'publishing',dispatch_state:'publishing'})];await env.jobs.refreshJobs();
  assert.equal(env.jobs.state().uploads[0].dispatch_state,'publishing');assert.equal(env.jobs.state().items.length,0);
  env.server.uploads=[accepted('queued')];await env.jobs.refreshJobs();
  assert.equal(env.jobs.state().uploads[0].dispatch_state,'accepted');
  assert.equal(env.jobs.state().items.find(x=>x.job_id===JOB).state,'queued');
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
});

await check('job completion refreshes current state and is not presented as current index readiness',async()=>{
  const env=await setup({uploads:[accepted('queued')]});
  const before=env.refreshes();
  env.server.uploads=[accepted('succeeded',{job:job('succeeded',{result:{index_id:'historical-index',chunk_count:3}})})];
  await env.jobs.refreshJobs();await env.jobs.refreshJobs();
  assert.equal(env.refreshes(),before+1);assert.equal(env.jobs.state().active,false);
  assert.match(element('#indexJobsList').innerHTML,/历史|当前可检索状态/);
  assert.equal([...stored.values()].some(value=>value.includes('historical-index')),false);
});

await check('manual uncertainty does not automatically dispatch on load or refresh',async()=>{
  const env=await setup({uploads:[uncertain()]});
  assert.equal(env.jobs.state().active,false);
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,0);
  await env.jobs.refreshJobs();
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  assert.match(element('#uploadRequestsList').innerHTML,/data-upload-dispatch=/);
  env.setFetch(()=>{throw new TypeError('synthetic lost dispatch response');});
  await env.jobs.dispatchUpload(REQUEST);
  assert.equal(env.jobs.state().active,true,'enabled mode retains the unresolved mutation fence');
  env.calls.length=0;
  env.jobs.configureJobs({enabled:false,durable_imports:false,upload_receipts_available:true,state:'disabled'});
  assert.equal(env.jobs.state().active,false,'disabled durable history must not block ordinary operations');
  await settle();
  assert.equal(env.jobs.state().active,false,'a failed history read does not reactivate disabled work');
  assert.equal(env.calls.some(x=>x.path.startsWith('/jobs')||x.options.method==='POST'),false);
});

await check('uncertain dispatch requires confirmation and sends the fixed request with literal true',async()=>{
  let permitted=false;const confirmations=[];
  const env=await setup({uploads:[uncertain()],confirm:message=>{confirmations.push(message);return permitted;}});
  env.calls.length=0;
  env.setFetch((path,options)=>options.method==='POST'?response(accepted('queued'),202):env.read(path,options));
  await env.jobs.dispatchUpload(REQUEST);assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  permitted=true;await env.jobs.dispatchUpload(REQUEST);
  const posts=env.calls.filter(x=>x.options.method==='POST');assert.equal(posts.length,1);
  assert.equal(posts[0].path,`/upload-requests/${REQUEST}/dispatch`);
  assert.deepEqual(JSON.parse(posts[0].options.body),{confirm_uncertain:true});
  assert.match(confirmations.at(-1),/可能|先前/);assert.match(confirmations.at(-1),/历史|记录/);
});

await check('published missing history, blocked source, deleted, and failed receipts never offer dispatch',async()=>{
  const variants=[receipt({state:'published',dispatch_state:'blocked',error_code:'JOB_RECEIPT_MISSING'}),
    uncertain({dispatch_state:'blocked',error_code:'SOURCE_CHANGED'}),
    receipt({state:'deleted',upload_state:'deleted',dispatch_state:'deleted',error_code:'DOCUMENT_DELETED'}),
    receipt({state:'parse_failed',upload_state:'failed',dispatch_state:'not_ready'})];
  for(const value of variants){
    const env=await setup({uploads:[value]});env.calls.length=0;
    await env.jobs.dispatchUpload(REQUEST);
    assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
    assert.doesNotMatch(element('#uploadRequestsList').innerHTML,/data-upload-dispatch=/);
  }
});

await check('failed and interrupted uploads require an explicit fresh upload ID',async()=>{
  for(const value of [receipt({state:'parse_failed',upload_state:'failed',dispatch_state:'not_ready'}),
    receipt({state:'upload_interrupted',upload_state:'interrupted',dispatch_state:'not_ready'})]){
    const env=await setup({uploads:[value],saved:[REQUEST]});env.calls.length=0;
    await env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true});
    assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
    let id;env.setFetch((path,options)=>{if(options.method!=='POST')return env.read(path,options);
      id=options.body.get('request_id');return response(receipt({request_id:id}),202);});
    await env.jobs.uploadImport(uploadBody(),{confirmed:true});
    assert.match(id,/^[0-9a-f]{32}$/);assert.notEqual(id,REQUEST);
  }
});

await check('deleted GET receipts cannot be replayed with the same request ID',async()=>{
  const env=await setup({uploads:[receipt({state:'deleted',upload_state:'deleted',dispatch_state:'deleted'})],saved:[REQUEST]});
  env.calls.length=0;await env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true});
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  assert.doesNotMatch(element('#uploadRequestsList').innerHTML,/data-upload-replay/);
});

await check('deleted POST 410 blocks later same-ID replay even when reconciliation is unavailable',async()=>{
  const env=await setup({saved:[REQUEST]});let posts=0;
  env.setFetch((path,options)=>{
    if(options.method==='POST'){posts++;return response({document_id:DOC,error:{code:'DOCUMENT_DELETED',message:'deleted'}},410);}
    throw new TypeError('synthetic read unavailable');
  });
  await env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true});
  await env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true});
  assert.equal(posts,1);assert.doesNotMatch(element('#uploadRequestsList').innerHTML,/data-upload-replay/);
});

await check('pending upload POST freezes controller activity and suppresses refresh reads',async()=>{
  const env=await setup();const pending=deferred();env.calls.length=0;let id;
  env.setFetch((path,options)=>{if(options.method==='POST'){id=options.body.get('request_id');return pending.promise;}
    return env.read(path,options);});
  const upload=env.jobs.uploadImport(uploadBody(),{confirmed:true});
  assert.equal(env.jobs.state().active,true);assert.equal(element('#refreshIndexJobs').disabled,true);
  const before=env.calls.length;await env.jobs.refreshJobs();assert.equal(env.calls.length,before);
  pending.resolve(response(uncertain({request_id:id}),202));await upload;
  assert.equal(env.jobs.state().active,false);
});

await check('pending same-ID replay also freezes activity while jobs are disabled',async()=>{
  const env=await setup({enabled:false,durable:false,available:true,saved:[REQUEST]});const pending=deferred();
  env.setFetch((path,options)=>options.method==='POST'?pending.promise:env.read(path,options));
  const replay=env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true});
  assert.equal(env.jobs.state().active,true);
  pending.resolve(response(uncertain(),202));await replay;
  assert.equal(env.jobs.state().active,false);assert.equal(env.calls.some(x=>x.path.startsWith('/jobs')),false);
});

await check('a delayed pre-upload poll cannot replace the newer upload receipt',async()=>{
  const env=await setup();const old=deferred(),post=deferred();let uploadReads=0,id;
  env.setFetch((path,options)=>{
    if(options.method==='POST'){id=options.body.get('request_id');return post.promise;}
    if(path.startsWith('/upload-requests?')){uploadReads++;return old.promise;}
    return env.read(path,options);
  });
  const polling=env.jobs.refreshJobs();await settle();
  const upload=env.jobs.uploadImport(uploadBody(),{confirmed:true});await env.jobs.refreshJobs();
  assert.equal(uploadReads,1);
  post.resolve(response(accepted('succeeded',{request_id:id}),202));await upload;
  old.resolve(response({items:[receipt({request_id:id,state:'receiving',upload_state:'receiving',dispatch_state:'not_ready'})],total:1,limit:100,offset:0}));
  await polling;
  assert.equal(env.jobs.state().uploads.find(x=>x.request_id===id).dispatch_state,'accepted');
  assert.equal(env.jobs.state().items.find(x=>x.job_id===JOB).state,'succeeded');
});

await check('mismatched POST receipt never replaces the original request identity',async()=>{
  const env=await setup();let original;
  env.setFetch((path,options)=>{
    if(options.method==='POST'){original=options.body.get('request_id');return response(receipt({request_id:REQUEST2}),202);}
    return env.read(path,options);
  });
  await env.jobs.uploadImport(uploadBody(),{confirmed:true});
  assert.ok(env.jobs.state().uploadRequests.has(original));
  assert.equal(env.jobs.state().uploads.some(x=>x.request_id===REQUEST2),false);
  assert.ok(env.calls.some(x=>x.path===`/upload-requests/${original}`));
});

await check('conflicting same-ID payload remains visibly rejected after the original receipt is found',async()=>{
  const env=await setup({saved:[REQUEST]});env.calls.length=0;
  env.setFetch((path,options)=>{
    if(options.method==='POST')return response({error:{code:'UPLOAD_REQUEST_CONFLICT',message:'synthetic payload conflict'}},409);
    if(path===`/upload-requests/${REQUEST}`)return response(accepted('succeeded'));
    return env.read(path,options);
  });
  const result=await env.jobs.uploadImport(uploadBody(),{requestId:REQUEST,confirmed:true});
  assert.equal(result,null);
  assert.equal(env.calls.filter(x=>x.options.method==='POST').length,1);
  assert.equal(env.jobs.state().uploads.find(x=>x.request_id===REQUEST).dispatch_state,'accepted');
  assert.match(env.jobs.state().uploadIssues.get(REQUEST),/不一致|不匹配|冲突/);
  assert.match(element('#uploadRequestsList').innerHTML,/不一致|不匹配|冲突/);
});

await check('an existing unpublished import intent cannot create a separate ordinary index job',async()=>{
  for(const item of [receipt(),uncertain(),receipt({state:'published',dispatch_state:'blocked'})]){
    const env=await setup({uploads:[item]});env.calls.length=0;
    await env.jobs.enqueueIndex(DOC,{confirmed:true});
    assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
  }
});

await check('receipt polling shares one timer, pauses while hidden, and stops after sixty polls',async()=>{
  const env=await setup({uploads:[receipt()]});let reads=0;
  env.setFetch((path,options)=>{if(path.startsWith('/upload-requests?'))reads++;return env.read(path,options);});
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,1);
  document.hidden=true;for(const fn of listeners.get('visibilitychange')||[])fn();
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,0);
  document.hidden=false;for(const fn of listeners.get('visibilitychange')||[])fn();
  for(let i=0;i<60;i++){
    const next=[...timers].find(([,timer])=>timer.delay===5000);assert.ok(next);
    assert.equal([...timers.values()].filter(t=>t.delay===5000).length,1);
    timers.delete(next[0]);next[1].fn();await settle();
  }
  assert.equal(reads,60);assert.equal(env.jobs.state().paused,true);
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,0);
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
});

await check('a receipt read failure stops polling and manual refresh recovers without dispatch',async()=>{
  const env=await setup({uploads:[receipt()]});
  env.setFetch((path,options)=>{if(path.startsWith('/upload-requests'))throw new TypeError('synthetic offline');return env.read(path,options);});
  await env.jobs.refreshJobs();assert.ok(env.jobs.state().error);
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,0);
  env.setFetch(env.read);await env.jobs.refreshJobs();assert.equal(env.jobs.state().error,'');
  assert.equal([...timers.values()].filter(t=>t.delay===5000).length,1);
  assert.equal(env.calls.some(x=>x.options.method==='POST'),false);
});

await check('DOCX documents choose the combined route and freeze queries during the pending POST',async()=>{
  reset();const documents=await fresh('documents');const operations=await fresh('operations');
  const pending=deferred(),paths=[],confirmations=[];let requestId;
  window.confirm=message=>{confirmations.push(message);return true;};
  documents.initDocuments({changed(){},listChanged(){},unavailable(){},can:()=>true});
  globalThis.fetch=async(path,options={})=>{
    paths.push({path,options});
    if(options.method==='POST'){
      assert.equal(path,'/document-imports');requestId=options.body.get('request_id');
      assert.ok(JSON.parse(stored.get(STORAGE)).includes(requestId));return pending.promise;
    }
    if(path==='/health')return response({jobs:{enabled:true,durable_imports:true,upload_receipts_available:true,state:'idle'},documents:{total:0},deletion:{pending:0,supported:true}});
    if(path.startsWith('/documents?'))return response({items:[],total:0});
    if(path.startsWith('/upload-requests?'))return response({items:[],total:0,limit:100,offset:0});
    if(path.startsWith('/jobs?'))return response({items:[],worker:{state:'idle',active_job_id:null,error_code:null}});
    if(path==='/retrieval/status')return response({vector:{state:'index_missing'},model:{state:'ready'}});
    return notFound();
  };
  await documents.loadDocuments();await settle();
  const file=new File(['synthetic-only'],'synthetic.docx',{type:'application/vnd.openxmlformats-officedocument.wordprocessingml.document'});
  const upload=element('#fileInput').handlers.get('change')({target:{files:[file]}});
  assert.equal(documents.state().backgroundIndexing,true);
  const allowed=operations.availableOperations({documents:documents.state(),questions:{asking:false},
    model:{busy:false,session:null,formRevision:'none'},retrievalMode:'lexical'});
  assert.equal(allowed.ask,false);assert.equal(allowed.queryInputs,false);
  assert.match(confirmations[0],/向量/);
  pending.resolve(response(uncertain({request_id:requestId}),202));await upload;await settle();
  assert.deepEqual(paths.filter(x=>x.options.method==='POST').map(x=>x.path),['/document-imports']);
  assert.doesNotMatch(element('#importFeedback').textContent,/词法索引已就绪/);
});

await check('ordinary upload keeps a review-only original without sending an index request',async()=>{
  reset();
  const documents = await fresh('documents'), writes = [];
  window.confirm = () => true;
  documents.initDocuments({changed(){},listChanged(){},unavailable(){},can:()=>true});
  globalThis.fetch = async (path,options={}) => {
    if (options.method === 'POST') {
      writes.push(path);
      return response({document_id:DOC,status:'needs_review',summary:{page_count:1}},201);
    }
    if (path === '/health') return response({jobs:{enabled:false},deletion:{pending:0}});
    if (path.startsWith('/documents?')) return response({items:[],total:0});
    if (path === '/retrieval/status') return response({vector:{state:'index_missing'}});
    return notFound();
  };
  await documents.loadDocuments();await settle();
  const file = new File(['synthetic-only'],'synthetic.pdf',{type:'application/pdf'});
  await element('#fileInput').handlers.get('change')({target:{files:[file]}});
  assert.deepEqual(writes,['/documents']);
  assert.match(element('#importFeedback').textContent,/原件已保存，暂无可索引正文/);
});

await check('consecutive uploads from one open dialog do not reuse the previous source or version', async()=>{
  reset();
  const documents=await fresh('documents'), received=[];
  window.confirm=()=>true;
  documents.initDocuments({changed(){},listChanged(){},unavailable(){},can:()=>true});
  globalThis.fetch=async(path,options={})=>{
    if (options.method==='POST') {
      assert.equal(path,'/documents');
      received.push([options.body.get('source_url'),options.body.get('document_version')]);
      return response({document_id:DOC,status:'needs_review',summary:{page_count:1}},201);
    }
    if (path==='/health') return response({jobs:{enabled:false},deletion:{pending:0}});
    if (path.startsWith('/documents?')) return response({items:[],total:0});
    if (path==='/retrieval/status') return response({vector:{state:'index_missing'}});
    return notFound();
  };
  await documents.loadDocuments();await settle();
  element('#documentVersion').value='Winter';
  element('#sourceUrl').value='https://manual.invalid/catalog';
  for (const name of ['specification.pdf','unrelated.pdf']) {
    const file=new File(['test-only'],name,{type:'application/pdf'});
    await element('#fileInput').handlers.get('change')({target:{files:[file]}});
    assert.equal(element('#documentVersion').value,'');assert.equal(element('#sourceUrl').value,'');
    assert.equal(element('#useUpload').hidden,true);
  }
  assert.deepEqual(received,[['https://manual.invalid/catalog','Winter'],['','']]);
});

console.log(JSON.stringify({tests:results.length,passed:results.length,failed:0,
  mode:'controlled_frontend_only_no_server_upload_or_models',results},null,2));
