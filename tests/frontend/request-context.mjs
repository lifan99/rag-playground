// Real controllers with in-memory fetch and the DOM surface used by these flows.
// This verifies state/markup, not real browser layout or a live backend.
import assert from 'node:assert/strict';

const elements=new Map(),listeners=new Map(),storage=new Map(),tabStorage=new Map(),timers=new Map(),calls=[];
let serial=0,timerSerial=0,fetchHandler;
const decode=text=>text.replace(/&(amp|lt|gt|quot|#39);/g,(_,name)=>({amp:'&',lt:'<',gt:'>',quot:'"','#39':"'"}[name]));
const attributes=text=>Object.fromEntries([...text.matchAll(/([\w-]+)(?:="([^"]*)")?/g)].map(([,name,value])=>[name,decode(value||'')]));
function classes(){const set=new Set();return {add:(...names)=>names.forEach(name=>set.add(name)),remove:(...names)=>names.forEach(name=>set.delete(name)),contains:name=>set.has(name),toggle(name,force){const on=force??!set.has(name);on?set.add(name):set.delete(name);return on;}};}
function node(attrs={}) {
  let html='',value='',options=[],mark=null;
  const handlers=new Map();
  const item={id:attrs.id||'',attrs,dataset:{},checked:false,disabled:false,hidden:false,open:false,
    textContent:'',classList:classes(),scrollTop:0,isConnected:true,
    addEventListener(name,fn){if(!handlers.has(name))handlers.set(name,[]);handlers.get(name).push(fn);},
    emit(name,event={}){for(const fn of handlers.get(name)||[])fn(event);},
    hasAttribute:name=>Object.hasOwn(attrs,name),getAttribute:name=>attrs[name]??null,
    setAttribute(name,text){attrs[name]=String(text);},removeAttribute(name){delete attrs[name];},
    showModal(){this.open=true;},close(){this.open=false;this.emit('close');},
    focus(){document.activeElement=this;},scrollIntoView(){},
    add(option){options.push(option);},contains(){return false;},getClientRects(){return [{}];},
    insertAdjacentHTML(_position,text){this.innerHTML+=text;},
    querySelectorAll(selector){return this===element('#askForm')&&selector==='button,select'
      ? [element('#answerMode'),element('#askForm button[type="submit"]')] : [];},
    querySelector(selector){
      if(selector!=='#citationHighlight')return null;
      if(mark)return mark;
      const match=html.match(/<mark\b([^>]*)>([\s\S]*?)<\/mark>/);if(!match)return null;
      mark=node(attributes(match[1]));mark.textContent=decode(match[2]);return mark;
    },
  };
  Object.defineProperties(item,{
    value:{get:()=>value,set:text=>{value=String(text);}},options:{get:()=>options},
    selectedOptions:{get:()=>options.filter(option=>option.value===value)},
    innerHTML:{get:()=>html,set:text=>{
      html=String(text);mark=null;
    }},
  });
  for(const [key,text] of Object.entries(attrs))if(key.startsWith('data-'))item.dataset[key.slice(5).replace(/-([a-z])/g,(_,letter)=>letter.toUpperCase())]=text;
  return item;
}
function element(selector){if(!elements.has(selector))elements.set(selector,node());return elements.get(selector);}
globalThis.document={hidden:false,body:{classList:classes(),dataset:{}},activeElement:null,
  querySelector:selector=>selector==='#citationHighlight'?element('#articleContent').querySelector(selector):element(selector),
  querySelectorAll:()=>[],addEventListener(name,fn){if(!listeners.has(name))listeners.set(name,[]);listeners.get(name).push(fn);}};
globalThis.location={protocol:'http:',hostname:'127.0.0.1',hash:'#ask'};
globalThis.window={confirm:()=>true,history:{pushState(){}},addEventListener(){}};
globalThis.confirm=()=>true;globalThis.matchMedia=()=>({matches:false,addEventListener(){}});
globalThis.Option=function(text,value){return {textContent:text,value};};
globalThis.localStorage={getItem:key=>storage.get(key)||null,setItem:(key,value)=>storage.set(key,value),removeItem:key=>storage.delete(key)};
globalThis.sessionStorage={getItem:key=>tabStorage.get(key)??null,setItem:(key,value)=>tabStorage.set(key,String(value)),removeItem:key=>tabStorage.delete(key)};
globalThis.setTimeout=(fn,delay)=>{const id=++timerSerial;timers.set(id,{fn,delay});return id;};
globalThis.clearTimeout=id=>timers.delete(id);globalThis.setInterval=()=>1;globalThis.clearInterval=()=>{};
globalThis.fetch=(url,options={})=>{
  assert.equal(typeof url,'string');assert.match(url,/^\/(?:documents|library|search|ask|health|retrieval|model-session|conversations)(?:[/?]|$)/);
  calls.push({url,method:options.method||'GET',body:options.body?JSON.parse(options.body):null});return fetchHandler(url,options);
};
const reply=(body,status=200)=>new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});
const deferred=()=>{let resolve;const promise=new Promise(done=>resolve=done);return {promise,resolve};};
const fresh=name=>import(`../../web/assets/${name}.js?context-test=${++serial}`);
const settle=async()=>{for(let i=0;i<4;i++)await new Promise(resolve=>setImmediate(resolve));};
const DOC='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa';
const metadata=(title='Synthetic scope A')=>({document_id:DOC,status:'parsed',queryable:true,index_status:'ready',metadata:{title},summary:{original_filename:'synthetic.pdf',page_count:2,text_length:100},provenance:{document_version:'v1'}});
const citation=(quote='SYNTHETIC_QUOTE',page=2)=>({citation_id:1,document_id:DOC,document_title:'Synthetic source',page_number:page,quote,document_version:'v1',section:null,source_url:null});
const result=(text,items=[])=>({outcome:items.length?'evidence_found':'insufficient_evidence',answer:text,citations:items});
const panel=()=>element('#answerPanel').innerHTML;
const context=()=>panel().match(/<section\b[^>]*data-submission-context[^>]*>[\s\S]*?<\/section>/)?.[0]||'';
const submitted=field=>decode(context().match(new RegExp(`<span data-submitted-${field}>([\\s\\S]*?)</span>`))?.[1]||'');
function renderedButton(selector,predicate){return [...element(selector).innerHTML.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)]
  .map(([,attrs,text])=>{const button=node(attributes(attrs));button.textContent=decode(text);return button;}).find(predicate);}
async function click(button){assert.ok(button,'Expected rendered button');for(const fn of listeners.get('click')||[])fn({target:{closest:()=>button}});await settle();}
function reset(reload=false){elements.clear();listeners.clear();calls.length=0;timers.clear();
  if(!reload){storage.clear();tabStorage.clear();}
  document.body={classList:classes(),dataset:{}};document.activeElement=null;
  element('#answerMode').value='search';element('#retrievalMode').value='lexical';element('#questionInput').value='Question A';
  fetchHandler=()=>{throw new Error('Unexpected controlled request');};
}
async function setup(title='Synthetic scope A', chat=false, initialMode=null, {reload=false,library=false,initialFetch}={}) {
  reset(reload);const questions=await fresh('questions'),documents=await fresh('documents'),operations=await fresh('operations');
  if(chat){element('#chatTranscript').dataset.chat='enabled';fetchHandler=async()=>reply({conversations:[]});}
  if(initialFetch)fetchHandler=initialFetch;
  const catalog=library?(await fresh('library')).initLibrary({context:questions.sourceContext,select:questions.selectSources,isUnavailable:documents.isUnavailable}):null;
  const model={session:{config_revision:'cfg_synthetic'},formRevision:'cfg_synthetic',busy:false};
  const snapshot=()=>({documents:documents.state(),questions:questions.state(),model,retrievalMode:element('#retrievalMode').value});
  const can=action=>operations.availableOperations(snapshot())[action],changed=()=>operations.renderOperationControls(snapshot());
  // Same controller connection as app.js, without its automatic initial GETs.
  documents.initDocuments({changed,can,listChanged:records=>questions.updateScope(records),unavailable:id=>questions.invalidateDocument(id)});
  questions.initQuestions({changed,can,renderLibraryScope:catalog?.renderScope,scopeUnavailable:catalog?.isScopeUnavailable,
    canGenerate:()=>initialMode!=='search',navigate(){},openCitation:item=>documents.openArticle(item.document_id,item.page_number,item),
    retrieval:()=>({vector:{state:'ready'}}),modelRevision:()=> 'cfg_synthetic',isUnavailable:documents.isUnavailable,
    invalidateDocument:documents.invalidateDocument,refreshModel:async()=>{},refreshRetrieval:async()=>{}});
  questions.updateScope([metadata(title)]);
  if(initialMode) element('#answerMode').value=initialMode;
  else questions.selectSources([{document_id:DOC,title,document_version:'v1'}]);
  return {questions,documents};
}
const results=[];
async function check(name,fn){try{await fn();results.push({name,passed:true});}catch(error){results.push({name,passed:false,error:error.message});console.error(error.stack);process.exitCode=1;}}

await check('waiting and empty-evidence result retain original question, scope UUID/label and modes despite form edits',async()=>{
  const {questions}=await setup(),pending=deferred();fetchHandler=()=>pending.promise;
  const run=questions.runQuestion();const original=context();
  assert.ok(original);assert.equal(submitted('question'),'Question A');assert.equal(submitted('scope'),'Synthetic scope A · v1');assert.ok(original.includes(DOC));
  assert.equal(submitted('mode'),'原文证据 · 词法 TF / BM25');assert.equal(element('#questionInput').disabled,false);
  element('#questionInput').value='Question B';questions.updateScope([metadata('Renamed later')]);
  assert.equal(context(),original);
  pending.resolve(reply(result('Answer for A')));await run;
  element('#answerMode').value='ask';element('#retrievalMode').value='dense';
  questions.updateScope([]);assert.equal(context(),original);
  assert.deepEqual(calls[0].body,{question:'Question A',document_ids:[DOC],retrieval_mode:'lexical'});assert.equal(calls.length,1);
});

await check('generated answer shows all-documents and captured hybrid mode without inventing a document ID',async()=>{
  const {questions}=await setup();questions.selectSources(null);element('#answerMode').value='ask';element('#retrievalMode').value='hybrid';
  fetchHandler=async()=>reply({...result('Generated [1]',[citation()]),outcome:'answered'});await questions.runQuestion();
  assert.equal(calls[0].url,'/ask');assert.equal(calls[0].body.document_ids,null);
  assert.equal(submitted('scope'),'全部可检索文档');assert.equal(submitted('mode'),'生成回答 · 词法 + 向量混合');
  assert.equal(context().includes('文档 ID'),false);assert.equal(context().includes(DOC),false);
});

await check('failed request retains its snapshot, prevents a mid-flight scope change and retries current input',async()=>{
  const {questions}=await setup(),pending=deferred();fetchHandler=()=>pending.promise;const run=questions.runQuestion(),original=context();
  element('#questionInput').value='Question B';assert.equal(questions.selectSources(null),false);
  pending.resolve(reply({error:{code:'SYNTHETIC_FAILURE',message:'Controlled failure'}},500));await run;
  assert.equal(context(),original);assert.equal(calls.length,1);
  const retry=renderedButton('#answerPanel',button=>button.id==='retryQuestion');assert.equal(retry.textContent,'按当前输入重新提交');
  fetchHandler=async()=>reply(result('Answer B'));await click(retry);
  assert.equal(calls.length,2);assert.equal(calls[1].body.question,'Question B');assert.deepEqual(calls[1].body.document_ids,[DOC]);
  assert.equal(submitted('question'),'Question B');assert.equal(submitted('scope'),'Synthetic scope A · v1');
});

await check('switch-to-evidence explicitly submits current input as a new snapshot',async()=>{
  const {questions}=await setup();element('#answerMode').value='ask';
  fetchHandler=async()=>reply({error:{code:'GENERATION_NOT_CONFIGURED',message:'Synthetic generation disabled'}},503);await questions.runQuestion();
  assert.match(submitted('mode'),/^生成回答/);element('#questionInput').value='Current evidence question';
  const button=renderedButton('#answerPanel',button=>button.id==='switchEvidence');assert.equal(button.textContent,'按当前输入检索原文');
  fetchHandler=async()=>reply(result('Evidence result'));await click(button);
  assert.equal(calls.length,2);assert.equal(calls[1].url,'/search');assert.equal(calls[1].body.question,'Current evidence question');
  assert.equal(submitted('question'),'Current evidence question');assert.match(submitted('mode'),/^原文证据/);
});

await check('snapshot safely preserves multiline Chinese emoji and hostile HTML as literal text',async()=>{
  const question='中文 😀 <img src=x onerror="boom"> &\nsecond line',title='<svg onload="boom">标题 & 😀';
  const {questions}=await setup(title);element('#questionInput').value='  '+question+'  ';
  fetchHandler=async()=>reply(result('Plain result'));await questions.runQuestion();
  assert.equal(submitted('question'),question);assert.equal(submitted('scope'),title+' · v1');
  assert.doesNotMatch(context(),/<(?:img|svg|script)\b/);assert.ok(context().includes('&lt;img'));assert.ok(context().includes('&lt;svg'));
  assert.equal(JSON.stringify([...storage]).includes(DOC),false);
});

await check('stopping retains the stopped snapshot and old response cannot replace a newer result',async()=>{
  const {questions}=await setup(),pending=deferred();fetchHandler=()=>pending.promise;
  const old=questions.runQuestion(),original=context();element('#questionInput').value='Question B';questions.stopQuestion();
  assert.equal(context(),original);assert.equal(questions.state().asking,false);
  fetchHandler=async()=>reply(result('New result'));await questions.runQuestion();const latest=panel();
  pending.resolve(reply(result('Old result')));await old;assert.equal(panel(),latest);assert.equal(submitted('question'),'Question B');
});

await check('new question clears pending snapshot and late failure cannot restore it',async()=>{
  const {questions}=await setup(),pending=deferred();fetchHandler=()=>pending.promise;const old=questions.runQuestion();
  questions.newQuestion();assert.equal(panel(),'');assert.equal(element('#answerPanel').hidden,true);assert.equal(element('#questionInput').value,'');
  pending.resolve(reply({error:{code:'SYNTHETIC_FAILURE',message:'Old failure'}},500));await old;
  assert.equal(panel(),'');assert.equal(element('#answerPanel').hidden,true);
});

await check('PAGE_NOT_FOUND preserves answer/scope and first-page button opens ordinary reading without old quote',async()=>{
  const {questions,documents}=await setup();fetchHandler=async()=>reply(result('Existing answer',[citation()]));await questions.runQuestion();const existing=panel();
  fetchHandler=async url=>url.includes('/pages/')?reply({error:{code:'PAGE_NOT_FOUND',message:'Missing page'}},404):reply(metadata());
  await documents.openArticle(DOC,2,citation('SYNTHETIC_QUOTE'));
  assert.equal(documents.isUnavailable(DOC),false);assert.equal(panel(),existing);assert.equal(questions.sourceContext().documentIds[0],DOC);
  assert.match(element('#articleContent').innerHTML,/data-page-error="PAGE_NOT_FOUND"/);
  assert.ok(renderedButton('#articleContent',button=>button.hasAttribute('data-retry-article')));
  const first=renderedButton('#articleContent',button=>button.dataset.doc===DOC&&button.dataset.sourcePage==='1');
  fetchHandler=async url=>reply(url.includes('/pages/')?{document:metadata(),text:'SYNTHETIC_QUOTE appears here'}:metadata());await click(first);
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);assert.equal(element('#articleContent').querySelector('#citationHighlight'),null);
  assert.equal(panel(),existing);assert.equal(questions.sourceContext().documentIds[0],DOC);
});

await check('retry after PAGE_NOT_FOUND preserves the same physical page and exact quote',async()=>{
  const {documents}=await setup();let pageReads=0;
  fetchHandler=async url=>url.includes('/pages/')?(++pageReads===1?reply({error:{code:'PAGE_NOT_FOUND',message:'Temporary missing page'}},404):reply({document:metadata(),text:'prefix EXACT_QUOTE suffix'})):reply(metadata());
  await documents.openArticle(DOC,2,citation('EXACT_QUOTE'));
  await click(renderedButton('#articleContent',button=>button.hasAttribute('data-retry-article')));
  assert.deepEqual(calls.filter(call=>call.url.includes('/pages/')).map(call=>call.url),[`/documents/${DOC}/pages/2`,`/documents/${DOC}/pages/2`]);
  assert.equal(element('#articleContent').querySelector('#citationHighlight').textContent,'EXACT_QUOTE');assert.equal(documents.isUnavailable(DOC),false);
});

await check('explicit document-not-found and actual410 still invalidate document and referenced answer',async()=>{
  for(const [status,code] of [[404,'DOCUMENT_NOT_FOUND'],[410,'DOCUMENT_DELETED']]){
    const {questions,documents}=await setup();fetchHandler=async()=>reply(result('Old answer',[citation()]));await questions.runQuestion();
    fetchHandler=async()=>reply({error:{code,message:'Missing document'}},status);await documents.openArticle(DOC,1);
    assert.equal(documents.isUnavailable(DOC),true);assert.equal(panel().includes('Old answer'),false);assert.equal(questions.sourceContext().documentIds[0],DOC);
  }
});

await check('unclassified404 stays a retryable reader error instead of deleting a document locally',async()=>{
  const {documents}=await setup();fetchHandler=async()=>reply({error:{code:'OTHER_NOT_FOUND',message:'Unknown route item'}},404);
  await documents.openArticle(DOC,1);assert.equal(documents.isUnavailable(DOC),false);
  assert.ok(renderedButton('#articleContent',button=>button.hasAttribute('data-retry-article')));
});

await check('late page-not-found cannot replace a newer page or reopen a closed reader',async()=>{
  const {documents}=await setup(),pending=deferred();let pageReads=0;
  fetchHandler=async url=>url.includes('/pages/')?(++pageReads===1?pending.promise:reply({document:metadata(),text:'New valid page'})):reply(metadata());
  const old=documents.openArticle(DOC,2);await settle();await documents.openArticle(DOC,1);const newer=element('#articleContent').innerHTML;
  pending.resolve(reply({error:{code:'PAGE_NOT_FOUND',message:'Old missing page'}},404));await old;
  assert.equal(element('#articleContent').innerHTML,newer);assert.equal(documents.isUnavailable(DOC),false);
  const closed=deferred();fetchHandler=async url=>url.includes('/pages/')?closed.promise:reply(metadata());
  const opening=documents.openArticle(DOC,2);await settle();element('#articleDialog').close();const before=element('#articleContent').innerHTML;
  closed.resolve(reply({error:{code:'PAGE_NOT_FOUND',message:'Closed page'}},404));await opening;
  assert.equal(element('#articleDialog').open,false);assert.equal(element('#articleContent').innerHTML,before);assert.equal(documents.isUnavailable(DOC),false);
});

await check('agent selection sends explicit strategy and shows safe tool actions on success and failure',async()=>{
  const {questions}=await setup();element('#answerMode').value='agent';
  const agent={mode:'agent',model_rounds:2,max_model_rounds:3,tool_calls:1,max_tool_calls:3,
    actions:[{tool:'search_documents',status:'completed',evidence_count:1}],stop_reason:'completed'};
  fetchHandler=async()=>reply({...result('Supported answer',[citation()]),outcome:'answered',generation:{agent}});
  await questions.runQuestion();assert.equal(calls[0].body.generation_strategy,'agent');
  assert.ok(panel().includes('检索文档 · 完成'));assert.ok(panel().includes('回答已完成'));
  assert.ok(panel().includes('有限 Agent'));assert.ok(panel().includes('data-citation-id="1"'));
  agent.stop_reason='AGENT_LIMIT_REACHED';fetchHandler=async()=>reply({error:{code:'AGENT_LIMIT_REACHED',message:'已停止'},agent},502);
  await questions.runQuestion();assert.ok(panel().includes('达到次数上限'));assert.ok(panel().includes('检索文档 · 完成'));
});

await check('search ignores agent selection and cancelling agent discards late tool result',async()=>{
  const {questions}=await setup();element('#answerMode').value='search';fetchHandler=async()=>reply(result('Evidence'));
  await questions.runQuestion();assert.equal(calls[0].body.generation_strategy,undefined);
  element('#answerMode').value='agent';const pending=deferred();fetchHandler=()=>pending.promise;
  const run=questions.runQuestion();questions.stopQuestion();const stopped=panel();
  pending.resolve(reply({...result('Late answer'),generation:{agent:{mode:'agent',actions:[],stop_reason:'completed'}}}));
  await run;assert.equal(panel(),stopped);assert.ok(panel().includes('已停止等待'));
});

function chatServer(){
  const records=new Map();let next=0,turn=0;
  fetchHandler=async(url,options={})=>{
    const method=options.method||'GET',body=options.body?JSON.parse(options.body):null;
    if(url==='/conversations'&&method==='GET')return reply({conversations:[...records.values()].map(r=>({id:r.id,title:r.title,turn_count:r.turns.length}))});
    if(url==='/conversations'&&method==='POST'){const record={id:'conversation-'+ ++next,title:'New',settings:body,turns:[]};records.set(record.id,record);return reply(record);}
    if(url.startsWith('/conversations/')&&method==='GET')return reply(records.get(url.split('/').at(-1)));
    if(url.startsWith('/conversations/')&&method==='DELETE'){records.delete(url.split('/').at(-1));return reply({deleted:true});}
    if(url==='/ask'){
      const record=records.get(body.conversation_id),n=++turn;
      const source={...citation('QUOTE_'+n,n),document_id:body.document_ids?.[0] || DOC,
        start_offset:0,end_offset:('QUOTE_'+n).length};
      const answer={...result('Answer '+n+' [1]',[source]),outcome:'answered',generation:{agent:{mode:'agent',model_rounds:2,tool_calls:1,max_model_rounds:3,max_tool_calls:3,stop_reason:'completed',actions:[{tool:'search_documents',status:'completed',evidence_count:1}]}}};
      const saved={id:'turn-'+n,question:body.question,status:'completed',result:answer};
      if(body.source_anchor)saved.source_anchor=body.source_anchor;
      record.title=body.question;record.turns.push(saved);return reply(answer);
    }
    if(url.includes('/pages/'))return reply({document:metadata(),text:'QUOTE_'+url.split('/').at(-1)});
    if(url.startsWith('/documents/'))return reply(metadata());
    throw new Error('Unexpected chat request '+url);
  };return records;
}
for (const sourceValid of [true,false]) {
  await check('only a confirmed, source-valid turn keeps the live agent query after refresh: '+sourceValid,async()=>{
    const {questions}=await setup('Scope',true);await settle();
    const records=chatServer(), ordinary=fetchHandler;
    element('#answerMode').value='agent';
    const query='Pump-99 acceptance test';
    fetchHandler=async(url,options)=>{
      const response=await ordinary(url,options);
      if(url!=='/ask')return response;
      const live=await response.json();
      live.generation.agent.queries=['E15',query];live.generation.agent.max_queries=3;
      const record=records.get(JSON.parse(options.body).conversation_id), turn=record.turns.at(-1);
      turn.sources=[{document_id:DOC,page_number:1}];
      if(!sourceValid)Object.assign(turn,{status:'source_invalid',result:null,sources:[]});
      return reply(live);
    };
    await questions.runQuestion();await settle();
    assert.equal(visibleQuestion().includes(query),sourceValid);
    assert.ok(![...storage.values(),...tabStorage.values()].some(value=>value.includes(query)));
    await click(renderedButton('#historyPanel',button=>button.dataset.conversation===[...records.keys()][0]));
    assert.ok(!visibleQuestion().includes(query),'history should contain only the persisted summary');
  });
}
await check('two chat turns keep independent citation 1 links and expandable tool histories',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();
  element('#answerMode').value='agent';
  await questions.runQuestion();element('#questionInput').value='Then how?';await questions.runQuestion();
  const transcript=element('#chatTranscript').innerHTML;
  assert.match(transcript,/Answer 1/);assert.match(transcript,/Answer 2/);
  assert.match(transcript,/data-citation-id="turn-1:1"/);assert.match(transcript,/data-citation-id="turn-2:1"/);
  assert.equal((transcript.match(/<details class="tool-actions"/g)||[]).length,2);
  await click(renderedButton('#chatTranscript',b=>b.dataset.citationId==='turn-1:1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
  await click(renderedButton('#chatTranscript',b=>b.dataset.citationId==='turn-2:1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/2`);
  assert.equal(calls.filter(c=>c.url==='/ask').length,2);
  assert.equal([...storage.values()].some(value=>value.includes('Question A')||value.includes('Then how?')),false);
});
await check('asking and following up in the same chat after leaving comparison',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();
  const records=chatServer();
  comparisonMode(questions,true);comparisonMode(questions,false);
  await questions.runQuestion();
  element('#questionInput').value='Which page explains that?';await questions.runQuestion();
  assert.equal(records.size,1);
  const [record]=records.values();
  assert.deepEqual(record.settings,{document_ids:null,retrieval_mode:'lexical',generation_strategy:'fixed'});
  assert.deepEqual(calls.filter(c=>c.url==='/ask').map(c=>c.body),['Question A','Which page explains that?'].map(question=>({
    question,document_ids:null,retrieval_mode:'lexical',conversation_id:record.id
  })));
  assert.match(visibleQuestion(),/Answer 1/);assert.match(visibleQuestion(),/Answer 2/);
  assert.doesNotMatch(visibleQuestion(),/data-submission-context|class="tool-actions"/);
  await click(renderedButton('#chatTranscript',button=>button.dataset.citationId==='turn-1:1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
  assert.equal(element('#articleContent').querySelector('#citationHighlight').textContent,'QUOTE_1');
  assert.equal(calls.filter(c=>c.url==='/ask').length,2);
});
const OTHER_MANUAL='bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const libraryBook=id=>({document_id:id,title:id===DOC?'RX-10 Manual':'RX-20 Manual',document_version:'v1',page_count:2});
const writes=()=>calls.filter(call=>call.method==='POST');

await check('visitor library keeps successive questions on one manual and starts a separate conversation only on explicit scope change',async()=>{
  const {questions}=await setup('Scope',true,'ask');
  await settle();
  const records=chatServer();
  const firstManual=libraryBook(DOC),nextManual=libraryBook(OTHER_MANUAL);
  questions.selectSources([firstManual]);
  assert.equal(element('#questionInput').value,'Question A');
  assert.deepEqual(questions.sourceContext().documentIds,[DOC]);
  assert.deepEqual(writes(),[]);

  await questions.runQuestion();await settle();
  const [original]=records.values();
  questions.selectSources([firstManual]);
  element('#questionInput').value='How does that work?';
  await questions.runQuestion();await settle();
  assert.deepEqual(calls.filter(call=>call.url==='/ask').map(call=>[call.body.document_ids,call.body.conversation_id]),[
    [[DOC],original.id],[[DOC],original.id]
  ]);

  await click(renderedButton('#chatTranscript',button=>button.dataset.anchorCitation==='turn-1:1'));
  assert.equal(element('#questionAnchor').hidden,false);
  const draft='How does the other model work?';
  element('#questionInput').value=draft;
  const before=writes().length;
  questions.selectSources([nextManual]);
  assert.equal(element('#questionInput').value,draft);
  assert.equal(element('#questionAnchor').hidden,true);
  assert.equal(element('#chatTranscript').innerHTML,'');
  assert.equal(writes().length,before,'choosing a different manual neither creates a chat nor asks a question');
  await questions.runQuestion();await settle();
  const replacement=calls.filter(call=>call.url==='/ask').at(-1).body;
  assert.deepEqual(replacement.document_ids,[OTHER_MANUAL]);
  assert.notEqual(replacement.conversation_id,original.id);
  assert.equal(replacement.source_anchor,undefined);
  assert.equal(records.size,2);

  await click(renderedButton('#historyPanel',button=>button.dataset.conversation===original.id));
  assert.deepEqual(questions.sourceContext().documentIds,[DOC]);
  assert.match(visibleQuestion(),/How does that work/);
  assert.doesNotMatch(visibleQuestion(),/How does the other model work/);
  assert.equal(calls.filter(call=>call.url==='/ask').length,3);
});

await check('visitor library scopes evidence search across catalog pages and never widens a withdrawn selection',async()=>{
  const {questions,documents}=await setup('Scope',true,'search');
  await settle();
  questions.updateScope([]);
  const scoped=libraryBook(OTHER_MANUAL);
  questions.selectSources([scoped]);
  fetchHandler=async url=>url==='/search'?reply(result('Synthetic evidence')):reply({conversations:[]});
  await questions.runQuestion();await settle();
  assert.deepEqual(writes().map(call=>[call.url,call.body.document_ids]),[['/search',[OTHER_MANUAL]]]);
  documents.invalidateDocument(OTHER_MANUAL);
  element('#questionInput').value='Another step?';
  await questions.runQuestion();
  assert.equal(writes().length,1);
  assert.deepEqual(questions.sourceContext().documentIds,[OTHER_MANUAL]);
  questions.selectSources(null);
  assert.equal(element('#questionInput').value,'Another step?');
  await questions.runQuestion();
  assert.deepEqual(writes().map(call=>[call.url,call.body.document_ids]),[['/search',[OTHER_MANUAL]],['/search',null]]);
});

await check('opening an existing multi-document conversation preserves its full scope and strategy until the visitor chooses one manual',async()=>{
  const {questions}=await setup('Scope',true,'ask');
  await settle();
  const records=chatServer();
  const original={id:'multi-chat',title:'Saved pair',settings:{document_ids:[OTHER_MANUAL,DOC],retrieval_mode:'hybrid',generation_strategy:'agent'},turns:[]};
  records.set(original.id,original);
  questions.renderHistory();await settle();
  await click(renderedButton('#historyPanel',button=>button.dataset.conversation===original.id));
  assert.deepEqual(questions.sourceContext().documentIds,original.settings.document_ids);
  element('#questionInput').value='About the pair';
  await questions.runQuestion();await settle();
  assert.deepEqual(calls.find(call=>call.url==='/ask').body,{
    question:'About the pair',...original.settings,conversation_id:original.id
  });
  questions.selectSources([libraryBook(OTHER_MANUAL)]);
  element('#questionInput').value='Only this manual';
  await questions.runQuestion();
  const created=writes().filter(call=>call.url==='/conversations');
  assert.deepEqual(created.map(call=>call.body),[{document_ids:[OTHER_MANUAL],retrieval_mode:'hybrid',generation_strategy:'agent'}]);
  assert.deepEqual(records.get(original.id).settings,original.settings);
});

await check('visitor library ignores late catalog pages and uses only the result of the current search',async()=>{
  const {questions,documents}=await setup('Scope',true,'ask');
  await settle();
  const library=await fresh('library');
  const {renderScope}=library.initLibrary({context:questions.sourceContext,select:questions.selectSources,isUnavailable:documents.isUnavailable});
  const older=deferred(),newer=deferred();
  const page=book=>reply({items:[book],total:1,limit:10,offset:0});
  fetchHandler=async url=>new URL(url,'http://localhost').searchParams.get('q')==='RX-20'?newer.promise:older.promise;
  element('#openLibrary').emit('click');
  element('#libraryQuery').value='RX-20';
  element('#librarySearch').emit('submit',{preventDefault(){}});
  newer.resolve(page(libraryBook(OTHER_MANUAL)));await settle();
  const displayed=element('#libraryResults').innerHTML;
  assert.match(displayed,/RX-20 Manual/);

  older.resolve(page(libraryBook(DOC)));await settle();
  assert.equal(element('#libraryResults').innerHTML,displayed);
  assert.match(element('#libraryStatus').textContent,/RX-20/);
  const button=renderedButton('#libraryResults',item=>item.dataset.libraryDocument===OTHER_MANUAL);
  assert.ok(button);
  element('#libraryResults').emit('click',{target:{closest:()=>button}});element('#libraryApply').emit('click');
  renderScope();
  assert.equal(element('#libraryDialog').open,false);
  assert.deepEqual(questions.sourceContext().documentIds,[OTHER_MANUAL]);
  assert.match(element('#visitorScopeLabel').textContent,/RX-20 Manual/);
  assert.deepEqual(writes(),[],'browsing or selecting a manual must not send a question');
});

const draftScopeKey='ragVisitorDraftDocument';
const manualDetail='/library/'+OTHER_MANUAL;

await check('the same visitor tab restores its explicit manual before any ask and after evidence-only use',async()=>{
  const initial=await setup('Scope',true,'search');
  await settle();
  initial.questions.selectSources([libraryBook(OTHER_MANUAL)]);
  assert.equal(sessionStorage.getItem(draftScopeKey),OTHER_MANUAL);
  assert.deepEqual(writes(),[]);

  const readFixture=url=>{
    if(url===manualDetail)return reply(libraryBook(OTHER_MANUAL));
    if(url==='/search')return reply(result('Scoped evidence'));
    assert.equal(url,'/conversations');return reply({conversations:[]});
  };
  const reload={reload:true,library:true,initialFetch:readFixture};
  const evidence=await setup('Scope',true,'search',reload);
  evidence.questions.renderQuestionComposer();await settle();
  assert.match(element('#visitorScopeLabel').textContent,/RX-20 Manual/);
  assert.deepEqual(writes(),[]);
  await evidence.questions.runQuestion();await settle();
  assert.deepEqual(writes().map(call=>[call.url,call.body.document_ids]),[['/search',[OTHER_MANUAL]]]);
  assert.equal(sessionStorage.getItem(draftScopeKey),OTHER_MANUAL);

  const chat=await setup('Scope',true,'ask',reload);
  chat.questions.renderQuestionComposer();await settle();
  assert.deepEqual(writes(),[]);
  chatServer();
  await chat.questions.runQuestion();await settle();
  assert.deepEqual(writes().map(call=>[call.url,call.body.document_ids]),[['/conversations',[OTHER_MANUAL]],['/ask',[OTHER_MANUAL]]]);
  assert.equal(sessionStorage.getItem(draftScopeKey),null,'the saved conversation now owns the scope');
  chat.questions.newQuestion();
  chat.questions.selectSources([libraryBook(DOC)]);
  chat.questions.newQuestion();
  assert.equal(sessionStorage.getItem(draftScopeKey),null);
  chat.questions.selectSources([libraryBook(DOC)]);
  chat.questions.selectSources(null);
  assert.equal(sessionStorage.getItem(draftScopeKey),null);
});

await check('a restored manual blocks search only on confirmed withdrawal and can be selected again when queryable',async()=>{
  for(const [status,code] of [[404,'LIBRARY_DOCUMENT_UNAVAILABLE'],[503,'TEMPORARILY_UNAVAILABLE']]){
    const initial=await setup('Scope',true,'search');await settle();
    initial.questions.selectSources([libraryBook(OTHER_MANUAL)]);
    const book=libraryBook(OTHER_MANUAL);
    const initialFetch=url=>{
      if(url===manualDetail)return reply({error:{code,message:'Controlled catalog failure'}},status);
      if(url.startsWith('/library?'))return reply({items:[book],total:1,limit:10,offset:0});
      if(url==='/search')return reply(result('Scoped evidence'));
      assert.equal(url,'/conversations');return reply({conversations:[]});
    };
    const {questions}=await setup('Scope',true,'search',{reload:true,library:true,initialFetch});
    questions.renderQuestionComposer();await settle();
    assert.ok(calls.some(call=>call.url===manualDetail));
    assert.deepEqual(questions.sourceContext().documentIds,[OTHER_MANUAL]);
    await questions.runQuestion();await settle();
    if(status===404){
      assert.deepEqual(writes(),[]);
      element('#openLibrary').emit('click');await settle();
      const button=renderedButton('#libraryResults',item=>item.dataset.libraryDocument===OTHER_MANUAL);
      assert.ok(button,'the same manual is queryable again');
      element('#libraryResults').emit('click',{target:{closest:()=>button}});element('#libraryApply').emit('click');
      await questions.runQuestion();await settle();
    }
    assert.deepEqual(writes().map(call=>[call.url,call.body.document_ids]),[['/search',[OTHER_MANUAL]]]);
  }
});

// The browser kept the conversation ID, while settings belong to the server record.
function savedVisitorTab(){
  reset();
  const records=chatServer();
  const record=(id,scope)=>({id,title:'Saved '+id,settings:{document_ids:[scope],retrieval_mode:'lexical',generation_strategy:'fixed'},turns:[]});
  const remembered=record('saved-current',OTHER_MANUAL),other=record('saved-other',DOC);
  for(const item of [remembered,other])records.set(item.id,item);
  localStorage.setItem('ragActiveConversation',remembered.id);
  return {remembered,other,ordinary:fetchHandler};
}

await check('cold restore reads the remembered conversation independently of the sidebar and retries without asking',async()=>{
  const {remembered,ordinary}=savedVisitorTab();
  const detail='/conversations/'+remembered.id,pending=deferred();
  let detailReads=0;
  const initialFetch=(url,options)=>{
    if(url===detail && ++detailReads===1)return pending.promise;
    if(url==='/conversations' && !options.method)return reply({error:{code:'LIST_UNAVAILABLE',message:'Controlled list failure'}},503);
    if(url===manualDetail)return reply(libraryBook(OTHER_MANUAL));
    return ordinary(url,options);
  };
  const {questions}=await setup('Scope',true,'ask',{reload:true,library:true,initialFetch});
  await settle();
  assert.equal(detailReads,1,'current detail is read even when the sidebar list failed');
  await questions.runQuestion();
  pending.resolve(reply({error:{code:'TEMPORARILY_UNAVAILABLE',message:'Controlled detail failure'}},503));
  await settle();
  await questions.runQuestion();await settle();
  assert.deepEqual(writes(),[],'neither a pending nor a failed restore may broaden the question');
  await click(node({id:'retryVisitorConversation'}));
  assert.equal(detailReads,2);
  assert.deepEqual(writes(),[],'retry only restores the source settings');
  assert.deepEqual(questions.sourceContext().documentIds,[OTHER_MANUAL]);
  element('#questionInput').value='Continue after recovery';
  await questions.runQuestion();await settle();
  assert.deepEqual(writes().map(call=>[call.url,call.body.conversation_id,call.body.document_ids]),[
    ['/ask',remembered.id,[OTHER_MANUAL]]
  ]);
});

await check('a missing conversation cannot turn into an all-library search until the visitor makes an explicit choice',async()=>{
  for(const choice of ['all','manual','history']){
    const {remembered,ordinary,other}=savedVisitorTab();
    const initialFetch=(url,options)=>{
      if(url==='/conversations/'+remembered.id)return reply({error:{code:'CONVERSATION_NOT_FOUND',message:'Missing conversation'}},404);
      if(url.startsWith('/library?'))return reply({items:[libraryBook(OTHER_MANUAL)],total:1,limit:10,offset:0});
      if(url==='/library/'+DOC)return reply(libraryBook(DOC));
      if(url==='/search')return reply(result('Explicit search'));
      return ordinary(url,options);
    };
    const {questions}=await setup('Scope',true,'search',{reload:true,library:true,initialFetch});
    await settle();await questions.runQuestion();await settle();
    assert.deepEqual(writes(),[]);
    if(choice==='history'){
      await click(renderedButton('#historyPanel',item=>item.dataset.conversation===other.id));
    }else{
      element('#openLibrary').emit('click');await settle();
      if(choice==='all')element('#libraryAll').emit('click');
      else{
        const button=renderedButton('#libraryResults',item=>item.dataset.libraryDocument===OTHER_MANUAL);
        assert.ok(button);
        element('#libraryResults').emit('click',{target:{closest:()=>button}});element('#libraryApply').emit('click');
      }
    }
    assert.deepEqual(writes(),[],'opening a different history or choosing a scope performs no search');
    element('#questionInput').value='Check the selected scope';
    await questions.runQuestion();await settle();
    const expected=choice==='history'?[DOC]:choice==='manual'?[OTHER_MANUAL]:null;
    assert.deepEqual(writes().map(call=>[call.url,call.body.document_ids]),[['/search',expected]]);
  }
});

await check('visitor source anchor asks about an earlier physical page without overwriting the draft or sending it early',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();
  const records=chatServer();
  await questions.runQuestion();
  element('#questionInput').value='Another question';
  await questions.runQuestion();await settle();
  const [record]=records.values();
  const firstSource=()=>renderedButton('#chatTranscript',button=>button.dataset.anchorCitation==='turn-1:1');
  const draft='What does the earlier step require?';
  element('#questionInput').value=draft;
  const before=calls.length;
  await click(firstSource());
  assert.equal(element('#questionInput').value,draft);
  assert.equal(element('#questionAnchor').hidden,false);
  assert.equal(element('#questionInput').placeholder,'关于这段原文，你想问什么？');
  assert.match(element('#questionAnchorLabel').textContent,/Synthetic source.*第\s*1\s*页/);
  await click(node({id:'clearQuestionAnchor'}));
  assert.equal(element('#questionAnchor').hidden,true);
  assert.equal(element('#questionInput').value,draft);
  assert.equal(element('#questionInput').placeholder,'继续追问…');
  await click(firstSource());
  assert.equal(calls.length,before,'choosing or clearing a source does not call the service');
  await questions.runQuestion();await settle();
  const asks=calls.filter(call=>call.url==='/ask');
  assert.equal(asks.length,3);
  assert.deepEqual(asks.at(-1).body,{
    question:draft,document_ids:null,retrieval_mode:'lexical',conversation_id:record.id,
    source_anchor:{turn_id:'turn-1',citation_id:1},
  });
  assert.equal(element('#questionAnchor').hidden,true);
  assert.match(visibleQuestion(),/关于《Synthetic source》第\s*1\s*页/);
  const about=renderedButton('#chatTranscript',button=>button.getAttribute('class')?.split(/\s+/).includes('source-anchor-link'));
  assert.equal(about?.dataset.citationId,'turn-1:1');
  await click(about);
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
  assert.equal(element('#articleContent').querySelector('#citationHighlight').textContent,'QUOTE_1');
  assert.equal(calls.filter(call=>call.url==='/ask').length,3);
});

await check('visitor source anchor stays selected when the answer asks for clarification',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();
  const records=chatServer();
  await questions.runQuestion();await settle();
  await click(renderedButton('#chatTranscript',button=>button.dataset.anchorCitation==='turn-1:1'));
  const ordinary=fetchHandler;
  fetchHandler=async(url,options)=>{
    const response=await ordinary(url,options);
    if(url!=='/ask')return response;
    const [record]=records.values();
    const clarification={...result('Which module do you mean?'),outcome:'needs_clarification',follow_up_questions:['Which module?']};
    record.turns.at(-1).result=clarification;
    return reply(clarification);
  };
  element('#questionInput').value='How do I calibrate it?';
  await questions.runQuestion();await settle();
  const asks=()=>calls.filter(call=>call.url==='/ask');
  assert.equal(asks().length,2,'asking for clarification does not submit a new question');
  assert.match(visibleQuestion(),/Which module do you mean/);
  assert.equal(element('#questionAnchor').hidden,false);
  assert.match(element('#questionAnchorLabel').textContent,/Synthetic source.*第\s*1\s*页/);
  fetchHandler=ordinary;
  element('#questionInput').value='The RX-20 module';
  await questions.runQuestion();await settle();
  assert.equal(asks().length,3);
  assert.deepEqual(asks().slice(1).map(call=>call.body.source_anchor),[
    {turn_id:'turn-1',citation_id:1},{turn_id:'turn-1',citation_id:1},
  ]);
  assert.equal(element('#questionAnchor').hidden,true);
});

await check('visitor source anchor stays explicit after a rejection and never silently retries without the source',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();chatServer();
  await questions.runQuestion();await settle();
  const source=renderedButton('#chatTranscript',button=>button.dataset.anchorCitation==='turn-1:1');
  await click(source);
  const draft='Can I repeat this step?';
  element('#questionInput').value=draft;
  const ordinary=fetchHandler;
  fetchHandler=(url,options)=>url==='/ask'
    ?reply({error:{code:'SOURCE_ANCHOR_UNAVAILABLE',message:'Synthetic source is unavailable'}},409)
    :ordinary(url,options);
  await questions.runQuestion();
  assert.equal(calls.filter(call=>call.url==='/ask').length,2);
  assert.equal(element('#questionInput').value,draft);
  assert.equal(element('#questionAnchor').hidden,false);
  assert.deepEqual([
    !!renderedButton('#chatTranscript',button=>button.dataset.anchorCitation==='turn-1:1'),
    !!renderedButton('#chatTranscript',button=>button.dataset.citationId==='turn-1:1'),
  ],[false,true],'the rejected follow-up action disappears while the original page remains readable');
  assert.doesNotMatch(panel(),/\bsource-anchor-link\b/,'the error does not link to the rejected source');
  await questions.runQuestion();
  assert.equal(calls.filter(call=>call.url==='/ask').length,2,'an unavailable source blocks submission until the visitor changes it');
  await click(node({id:'clearQuestionAnchor'}));
  fetchHandler=ordinary;
  await questions.runQuestion();
  const asks=calls.filter(call=>call.url==='/ask');
  assert.equal(asks.length,3);
  assert.equal(asks.at(-1).body.question,draft);
  assert.equal(Object.hasOwn(asks.at(-1).body,'source_anchor'),false);
});

await check('visitor source anchor appears only after the Fixed turn is confirmed in saved history',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();
  const records=chatServer(),ordinary=fetchHandler;
  fetchHandler=failHistory(ordinary);
  await questions.runQuestion();await settle();
  const hasSourceAction=()=>!!renderedButton('#chatTranscript',button=>button.hasAttribute('data-anchor-citation'));
  assert.match(visibleQuestion(),/Answer 1/);
  assert.equal(hasSourceAction(),false,'the local temporary turn has no server identity');
  const [record]=records.values();
  fetchHandler=ordinary;
  const reopen=()=>click(renderedButton('#historyPanel',button=>button.dataset.conversation===record.id));
  record.settings.generation_strategy='agent';
  await reopen();
  assert.equal(hasSourceAction(),false,'a saved Agent conversation keeps its own strategy');
  record.settings.generation_strategy='fixed';
  await reopen();
  assert.equal(hasSourceAction(),true);
  assert.equal(calls.filter(call=>call.url==='/ask').length,1);
});

await check('visitor cannot send an anchored draft to the old conversation while opening another one',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();
  const records=chatServer();
  await questions.runQuestion();await settle();
  const [first]=records.values();
  questions.newQuestion();element('#questionInput').value='Separate conversation';
  await questions.runQuestion();await settle();
  await click(renderedButton('#chatTranscript',button=>button.dataset.anchorCitation==='turn-2:1'));
  element('#questionInput').value='Does this still apply?';
  const opening=deferred(),ordinary=fetchHandler;
  const url='/conversations/'+first.id;
  fetchHandler=(path,options)=>path===url?opening.promise:ordinary(path,options);
  await click(renderedButton('#historyPanel',button=>button.dataset.conversation===first.id));
  assert.equal(calls.at(-1).url,url);
  await questions.runQuestion();
  assert.equal(calls.filter(call=>call.url==='/ask').length,2);
  opening.resolve(reply(first));await settle();
  assert.equal(element('#questionAnchor').hidden,true);
  assert.match(visibleQuestion(),/Answer 1/);
  assert.doesNotMatch(visibleQuestion(),/Answer 2/);
});

await check('visitor evidence-only submission opens the source without creating a chat or calling the model',async()=>{
  const {questions}=await setup('Scope',true,'search');await settle();
  chatServer();const ordinary=fetchHandler;
  fetchHandler=(url,options)=>url==='/search'?reply(result('Matching passage',[citation('QUOTE_2',2)])):ordinary(url,options);
  await questions.runQuestion();
  assert.doesNotMatch(visibleQuestion(),/data-anchor-citation/);
  await click(citationButton());
  assert.deepEqual(calls.filter(c=>c.method==='POST'),[{url:'/search',method:'POST',body:{
    question:'Question A',document_ids:null,retrieval_mode:'lexical'
  }}]);
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/2`);
  assert.equal(element('#articleContent').querySelector('#citationHighlight').textContent,'QUOTE_2');
});
await check('new chat isolates display and payload; opening saved chat sends no model request',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();element('#answerMode').value='ask';
  await questions.runQuestion();await settle();const first=calls.find(c=>c.url==='/ask').body.conversation_id;
  questions.newQuestion();assert.equal(element('#chatTranscript').innerHTML,'');
  element('#questionInput').value='Different topic';await questions.runQuestion();await settle();
  const asks=calls.filter(c=>c.url==='/ask');assert.notEqual(asks[1].body.conversation_id,first);
  await click(renderedButton('#historyPanel',b=>b.dataset.conversation===first));
  assert.match(element('#chatTranscript').innerHTML,/Answer 1/);assert.doesNotMatch(element('#chatTranscript').innerHTML,/Answer 2/);
  assert.equal(calls.filter(c=>c.url==='/ask').length,2);
});
await check('cancel preserves old chat citations and late answer cannot enter a new chat',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();element('#answerMode').value='ask';
  await questions.runQuestion();const before=element('#chatTranscript').innerHTML;
  const pending=deferred(),ordinary=fetchHandler;fetchHandler=(url,options)=>url==='/ask'?pending.promise:ordinary(url,options);
  element('#questionInput').value='Pending';const run=questions.runQuestion();await settle();questions.stopQuestion();
  assert.equal(element('#chatTranscript').innerHTML,before);
  await click(renderedButton('#chatTranscript',b=>b.dataset.citationId==='turn-1:1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
  questions.newQuestion();pending.resolve(reply({...result('LATE_SECRET_ANSWER',[citation()]),outcome:'answered'}));await run;
  assert.equal(element('#chatTranscript').innerHTML,'');assert.doesNotMatch(panel(),/LATE_SECRET_ANSWER/);
});
await check('chat completion preserves the next question drafted while waiting',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();element('#answerMode').value='ask';
  const pending=deferred(),ordinary=fetchHandler;let submittedOptions;
  fetchHandler=(url,options)=>{if(url==='/ask'){submittedOptions=options;return pending.promise;}return ordinary(url,options);};
  const run=questions.runQuestion();await settle();element('#questionInput').value='Unsent next question B';
  pending.resolve(await ordinary('/ask',submittedOptions));await run;
  assert.equal(element('#questionInput').value,'Unsent next question B');
});


await check('fixed retry sends explicit strategy and displays actual request count without changing search',async()=>{
  const {questions}=await setup();element('#answerMode').value='fixed_retry';
  fetchHandler=async()=>reply({...result('Supported answer',[citation()]),outcome:'answered',
    generation:{retry:{performed:true,model_requests:2,stop_reason:'answered_after_retry'}}});
  await questions.runQuestion();assert.equal(calls[0].body.generation_strategy,'fixed_retry');
  assert.match(panel(),/补查后完成回答/);assert.match(panel(),/模型请求 2 \/ 2 次/);
  element('#answerMode').value='search';fetchHandler=async()=>reply(result('Evidence'));
  await questions.runQuestion();assert.equal(calls.at(-1).url,'/search');
  assert.equal(calls.at(-1).body.generation_strategy,undefined);
});


await check('refresh keeps an unavailable PDF selected and submit never widens its scope',async()=>{
  const {questions}=await setup();
  questions.updateScope([{...metadata(),queryable:false}]);
  await questions.runQuestion();assert.equal(calls.length,0);
  assert.equal(questions.sourceContext().documentIds[0],DOC);
  assert.match(element('#toast').textContent,/不可|就绪|选择/);
  questions.selectSources(null);fetchHandler=async()=>reply(result('All explicitly selected'));
  await questions.runQuestion();assert.equal(calls.at(-1).body.document_ids,null);
});
await check('a selected PDF absent from the current page keeps its explicit ID',async()=>{
  const {questions}=await setup();questions.updateScope([]);
  fetchHandler=async()=>reply(result('Cross-page result'));
  await questions.runQuestion();assert.deepEqual(calls.at(-1).body.document_ids,[DOC]);
});
await check('confirmed missing scope stays blocked until an explicit replacement',async()=>{
  const {questions}=await setup();fetchHandler=async()=>reply({error:{code:'DOCUMENT_NOT_FOUND',message:'Missing'}},404);
  await questions.runQuestion();const before=calls.length;
  await questions.runQuestion();assert.equal(calls.length,before);
  assert.equal(questions.sourceContext().documentIds[0],DOC);
  questions.selectSources(null);fetchHandler=async()=>reply(result('All explicitly selected'));
  await questions.runQuestion();assert.equal(calls.at(-1).body.document_ids,null);
});
await check('saved-history GET failure cannot turn a rendered successful ask into generation failure',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();
  const ordinary=fetchHandler;
  fetchHandler=(url,options)=>url.startsWith('/conversations/')&&(!options?.method||options.method==='GET')
    ? reply({error:{code:'INTERNAL_ERROR',message:'History unavailable'}},503):ordinary(url,options);
  element('#answerMode').value='ask';await questions.runQuestion();
  assert.match(visibleQuestion(),/Answer 1/);assert.doesNotMatch(visibleQuestion(),/本次请求失败|id="retryQuestion"/);
  assert.match(element('#toast').textContent,/历史.*刷新/);
  assert.equal(calls.filter(c=>c.url==='/ask').length,1);
  fetchHandler=async url=>url.includes('/pages/')?reply({document:metadata(),text:'QUOTE_1'}):reply(metadata());
  await click(citationButton());
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
});


await check('a failed ask POST still shows generation failure and never claims history refresh failure',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();const ordinary=fetchHandler;
  fetchHandler=(url,options)=>url==='/ask'?reply({error:{code:'GENERATION_UNAVAILABLE',message:'Model unavailable'}},503):ordinary(url,options);
  element('#answerMode').value='ask';await questions.runQuestion();
  assert.match(panel(),/本次请求失败/);assert.match(panel(),/id="retryQuestion"/);
  assert.doesNotMatch(element('#toast').textContent,/历史.*刷新/);
});
await check('late history failure cannot restore a completed answer after new question',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();const ordinary=fetchHandler,pending=deferred();
  fetchHandler=(url,options)=>url.startsWith('/conversations/')?pending.promise:ordinary(url,options);
  element('#answerMode').value='ask';const run=questions.runQuestion();await settle();
  assert.match(visibleQuestion(),/Answer 1/);questions.newQuestion();const toastBeforeLateFailure=element('#toast').textContent;
  pending.resolve(reply({error:{code:'INTERNAL_ERROR',message:'Late history failure'}},503));await run;
  assert.doesNotMatch(visibleQuestion(),/Answer 1|本次请求失败/);
  assert.equal(element('#toast').textContent,toastBeforeLateFailure);
});

function visibleQuestion(){return element('#chatTranscript').innerHTML+panel();}
function comparisonMode(questions,on){element('#answerMode').value=on?'compare':'ask';questions.setComparisonMode(on);}
function failHistory(ordinary){return (url,options)=>url.startsWith('/conversations/')&&(!options?.method||options.method==='GET')
  ? reply({error:{code:'INTERNAL_ERROR',message:'History unavailable'}},503):ordinary(url,options);}
function citationButton(){return renderedButton('#answerPanel',b=>b.hasAttribute('data-citation-id'))
  ||renderedButton('#chatTranscript',b=>b.hasAttribute('data-citation-id'));}

await check('confirmed chat answer and physical-page citation survive failed history refresh and compare round trip',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();fetchHandler=failHistory(fetchHandler);
  element('#answerMode').value='ask';await questions.runQuestion();
  comparisonMode(questions,true);comparisonMode(questions,false);
  assert.match(visibleQuestion(),/Answer 1/);assert.equal(calls.filter(c=>c.url==='/ask').length,1);
  assert.equal(element('#questionInput').value,'');assert.doesNotMatch(visibleQuestion(),/id="retryQuestion"/);
  fetchHandler=async url=>url.includes('/pages/')?reply({document:metadata(),text:'QUOTE_1'}):reply(metadata());
  await click(citationButton());assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
});
await check('failed refresh of a second answer preserves both turns with separate citations',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();element('#answerMode').value='ask';
  await questions.runQuestion();fetchHandler=failHistory(fetchHandler);
  element('#questionInput').value='Second confirmed question';await questions.runQuestion();
  comparisonMode(questions,true);comparisonMode(questions,false);
  const html=visibleQuestion();assert.match(html,/Answer 1/);assert.match(html,/Answer 2/);
  const buttons=[...html.matchAll(/data-citation-id="([^"]+)"/g)].map(m=>m[1]);
  assert.ok(new Set(buttons).size>=2);assert.equal(calls.filter(c=>c.url==='/ask').length,2);
  fetchHandler=async url=>url.includes('/pages/')?reply({document:metadata(),text:'QUOTE_'+url.split('/').at(-1)}):reply(metadata());
  await click(renderedButton('#chatTranscript',b=>b.dataset.citationId==='turn-1:1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/1`);
  await click(renderedButton('#chatTranscript',b=>b.hasAttribute('data-citation-id') && b.dataset.citationId!=='turn-1:1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/2`);
});
await check('reopening the same saved chat replaces the local display without duplicating a successful turn',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();const ordinary=fetchHandler;
  fetchHandler=failHistory(ordinary);element('#answerMode').value='ask';await questions.runQuestion();await settle();
  const id=calls.find(c=>c.url==='/ask').body.conversation_id;fetchHandler=ordinary;
  await click(renderedButton('#historyPanel',b=>b.dataset.conversation===id));
  comparisonMode(questions,true);comparisonMode(questions,false);
  assert.equal((visibleQuestion().match(/Answer 1/g)||[]).length,1);
  assert.equal(calls.filter(c=>c.url==='/ask').length,1);
});
await check('late history success from another chat cannot replace the active chat or its citations',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();element('#answerMode').value='ask';
  await questions.runQuestion();await settle();const first=calls.find(c=>c.url==='/ask').body.conversation_id;
  questions.newQuestion();element('#questionInput').value='Chat B';await questions.runQuestion();await settle();
  const second=calls.filter(c=>c.url==='/ask')[1].body.conversation_id;
  await click(renderedButton('#historyPanel',b=>b.dataset.conversation===first));
  const pending=deferred(),ordinary=fetchHandler;
  fetchHandler=(url,options)=>url===`/conversations/${first}`?pending.promise:ordinary(url,options);
  element('#questionInput').value='Pending A followup';const run=questions.runQuestion();await settle();
  await click(renderedButton('#historyPanel',b=>b.dataset.conversation===second));
  pending.resolve(await ordinary(`/conversations/${first}`));await run;
  comparisonMode(questions,true);comparisonMode(questions,false);
  assert.match(visibleQuestion(),/Answer 2/);assert.doesNotMatch(visibleQuestion(),/Answer 1|Answer 3|Pending A followup/);
  assert.equal(calls.filter(c=>c.url==='/ask').length,3);
  await click(citationButton());assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/2`);
});
await check('deleting a source while compare is visible cannot restore its confirmed answer or quote',async()=>{
  const {questions,documents}=await setup('Scope',true);await settle();chatServer();fetchHandler=failHistory(fetchHandler);
  element('#answerMode').value='ask';await questions.runQuestion();const oldButton=citationButton();
  comparisonMode(questions,true);documents.invalidateDocument(DOC);comparisonMode(questions,false);
  assert.doesNotMatch(visibleQuestion(),/Answer 1|QUOTE_1/);assert.match(visibleQuestion(),/已删除|已清理/);
  const before=calls.length;await click(oldButton);assert.equal(calls.length,before);
  assert.equal(calls.filter(c=>c.url==='/ask').length,1);
});
await check('stopping only the history wait retains the already confirmed answer across compare',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();const ordinary=fetchHandler,pending=deferred();
  fetchHandler=(url,options)=>url.startsWith('/conversations/')?pending.promise:ordinary(url,options);
  element('#answerMode').value='ask';const run=questions.runQuestion();await settle();questions.stopQuestion();
  comparisonMode(questions,true);comparisonMode(questions,false);
  assert.match(visibleQuestion(),/Answer 1/);assert.equal(calls.filter(c=>c.url==='/ask').length,1);
  pending.resolve(reply({error:{code:'INTERNAL_ERROR',message:'Old failure'}},503));await run;
  assert.match(visibleQuestion(),/Answer 1/);
});
await check('search result in an existing chat survives compare without being replaced by older history',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();element('#answerMode').value='ask';await questions.runQuestion();
  const ordinary=fetchHandler;fetchHandler=(url,options)=>url==='/search'?reply(result('NEW_SEARCH_RESULT',[citation('SEARCH_QUOTE',2)])):ordinary(url,options);
  element('#answerMode').value='search';element('#questionInput').value='Evidence question';await questions.runQuestion();
  comparisonMode(questions,true);comparisonMode(questions,false);
  assert.match(panel(),/NEW_SEARCH_RESULT/);assert.equal(calls.filter(c=>c.url==='/ask').length,1);
  await click(renderedButton('#answerPanel',b=>b.dataset.citationId==='1'));
  assert.equal(calls.at(-1).url,`/documents/${DOC}/pages/2`);
});
await check('deleting the current conversation while comparing cannot restore its local confirmed answer',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();fetchHandler=failHistory(fetchHandler);
  element('#answerMode').value='ask';await questions.runQuestion();comparisonMode(questions,true);
  element('#deleteConversation').emit('click');await settle();comparisonMode(questions,false);
  assert.doesNotMatch(visibleQuestion(),/Answer 1|QUOTE_1/);
  assert.equal(calls.filter(c=>c.method==='DELETE').length,1);assert.equal(calls.filter(c=>c.url==='/ask').length,1);
});
await check('a late successful history read cannot revive a source invalidated while it was waiting',async()=>{
  const {questions,documents}=await setup('Scope',true);await settle();chatServer();const ordinary=fetchHandler,pending=deferred();
  fetchHandler=(url,options)=>url.startsWith('/conversations/')?pending.promise:ordinary(url,options);
  element('#answerMode').value='ask';const run=questions.runQuestion();await settle();
  const id=calls.find(c=>c.url==='/ask').body.conversation_id;
  comparisonMode(questions,true);documents.invalidateDocument(DOC);
  pending.resolve(await ordinary(`/conversations/${id}`));await run;comparisonMode(questions,false);
  assert.doesNotMatch(visibleQuestion(),/Answer 1|QUOTE_1/);assert.match(visibleQuestion(),/已删除|已清理/);
  assert.equal(calls.filter(c=>c.url==='/ask').length,1);
});
await check('deletion invalidates saved source and citation matches immediately and after a stale history response',async()=>{
  const {questions,documents}=await setup('Scope',true);await settle();const records=chatServer();
  const a='bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb', b=DOC, id='saved-history';
  function savedTurn(label,sources,cited){
    const citations=cited?[{...citation('quote-'+label),document_id:cited}]:[];
    return {id:label,status:'completed',question:'question-'+label,result:result('answer-'+label,citations),
      sources:sources.map(document_id=>({document_id,page_number:2}))};
  }
  const record={id,title:'Saved history',settings:{document_ids:null,retrieval_mode:'lexical',generation_strategy:'fixed'},
    turns:[savedTurn('model-source',[a,b],b),savedTurn('direct',[a],a),savedTurn('other',[b],b),savedTurn('empty',[],null)]};
  records.set(id,record);questions.renderHistory();await settle();
  const reopen=()=>click(renderedButton('#historyPanel',button=>button.dataset.conversation===id));
  await reopen();
  const visible=()=>record.turns.map(t=>[t.question,t.result.answer].map(text=>visibleQuestion().includes(text)));
  assert.deepEqual(visible(),record.turns.map(()=>[true,true]));
  // This detail GET snapshots the old server record before deletion, then arrives after the notification.
  const old=structuredClone(record),pending=deferred(),ordinary=fetchHandler;
  old.turns[2].result.answer+=' (late snapshot)';
  fetchHandler=(url,options)=>url==='/conversations/'+id?pending.promise:ordinary(url,options);
  await reopen();
  assert.equal(calls.at(-1).url,'/conversations/'+id);
  documents.invalidateDocument(a);
  const immediate=visible();
  pending.resolve(reply(old));await settle();
  assert.match(visibleQuestion(),/late snapshot/);
  const expected=[[false,false],[false,false],[true,true],[true,true]];
  assert.deepEqual(immediate,expected,'immediately after the deletion notification');
  assert.deepEqual(visible(),expected,'after rendering delayed history');
  assert.equal(calls.filter(c=>c.url==='/ask').length,0);
});
for (const scope of ['all',DOC]) {
  await check('failed history refresh handles unrelated deletion for '+(scope==='all'?'an unscoped':'a scoped')+' temporary turn',async()=>{
    const {questions,documents}=await setup('Scope',true);await settle();const records=chatServer(),ordinary=fetchHandler;
    fetchHandler=failHistory(ordinary);
    if(scope==='all')questions.selectSources(null);
    element('#answerMode').value='ask';await questions.runQuestion();await settle();
    assert.match(visibleQuestion(),/Question A/);assert.match(visibleQuestion(),/Answer 1/);
    const ask=calls.find(c=>c.url==='/ask'),id=ask.body.conversation_id;
    assert.deepEqual(ask.body.document_ids,scope==='all'?null:[DOC]);
    documents.invalidateDocument('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb');
    if(scope==='all'){
      assert.doesNotMatch(visibleQuestion(),/Question A|Answer 1|QUOTE_1/);
      assert.match(visibleQuestion(),/重新打开/);
    }else{
      assert.match(visibleQuestion(),/Question A/);assert.match(visibleQuestion(),/Answer 1/);
    }
    records.get(id).turns[0].sources=[{document_id:DOC,page_number:1}];
    fetchHandler=ordinary;await settle();
    await click(renderedButton('#historyPanel',button=>button.dataset.conversation===id));
    assert.match(visibleQuestion(),/Question A/);assert.match(visibleQuestion(),/Answer 1/);
    assert.equal(calls.filter(c=>c.url==='/ask').length,1);
  });
}
await check('history returned for a different conversation is not allowed to replace the confirmed result',async()=>{
  const {questions}=await setup('Scope',true);await settle();chatServer();const ordinary=fetchHandler;
  fetchHandler=(url,options)=>url.startsWith('/conversations/')?reply({id:'unrelated-chat',settings:{},turns:[]}):ordinary(url,options);
  element('#answerMode').value='ask';await questions.runQuestion();comparisonMode(questions,true);comparisonMode(questions,false);
  assert.match(visibleQuestion(),/Answer 1/);assert.match(element('#toast').textContent,/归属不匹配/);
  assert.equal(calls.filter(c=>c.url==='/ask').length,1);
});
await check('standalone failure state survives compare and still requires an explicit retry',async()=>{
  const {questions}=await setup();fetchHandler=async()=>reply({error:{code:'SYNTHETIC_FAILURE',message:'Controlled failure'}},500);
  await questions.runQuestion();comparisonMode(questions,true);comparisonMode(questions,false);
  assert.match(panel(),/Controlled failure/);assert.match(panel(),/id="retryQuestion"/);assert.equal(calls.length,1);
});

await check('manual find reads only the selected PDF, adds physical pages, and ignores a late result after switching books', async()=>{
  reset();
  const opened = [];
  const finder = (await fresh('manual-find')).initManualFind(hit => opened.push(hit));
  const pending = deferred();
  const hit = (page, word) => ({page_number:page, start_offset:3, before:'x  ', match:word, after:' label'});
  fetchHandler = async url => {
    const q = new URL(url, 'http://fixture.invalid').searchParams;
    if (q.get('q') === 'late') return pending.promise;
    return reply(q.get('after_page') === '0'
      ? {items:[hit(2,'READY')],next_after_page:2} : {items:[hit(6,'ready')],next_after_page:null});
  };
  finder.setScope(DOC,'B 手册');
  element('#openManualFind').emit('click');
  const form = element('#manualFindForm'), rows = element('#manualFindResults');
  element('#manualFindQuery').value='ReAdY'; form.emit('submit',{preventDefault(){}}); await settle();
  assert.match(rows.innerHTML,/物理第 2 页/);
  element('#manualFindMore').emit('click'); await settle();
  assert.match(rows.innerHTML,/物理第 6 页/); assert.equal(element('#manualFindMore').hidden,true);
  rows.emit('click',{target:{closest:()=>({dataset:{findHit:'1'}})}});
  assert.deepEqual(opened,[{document_id:DOC,page_number:6,start_offset:3,quote:'ready'}]);
  element('#manualFindQuery').value='late'; form.emit('submit',{preventDefault(){}}); await settle();
  finder.setScope('bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb','A 手册');
  pending.resolve(reply({items:[hit(9,'STALE')],next_after_page:null})); await settle();
  assert.equal(rows.innerHTML,''); assert.equal(element('#manualFindDialog').open,false);
  assert.equal(calls.length,3);
  assert.ok(calls.every(call=>call.method==='GET' && call.url.startsWith('/library/'+DOC+'/find?')));
});

await check('choosing a found passage preserves a draft, requires an explicit send and never follows it into another manual', async()=>{
  const anchor={document_id:DOC,page_number:2,start_offset:4,match:'READY'};
  let {questions}=await setup('Manual',true,'search');await settle();
  questions.selectSources([libraryBook(DOC)]);
  assert.equal(questions.selectManualMatch(anchor),false);
  assert.equal(writes().length,0);
  ({questions}=await setup('Manual',true,'ask'));await settle();
  const records=chatServer();
  questions.selectSources([libraryBook(DOC)]);
  const draft='为什么 READY 灯闪烁？';element('#questionInput').value=draft;
  assert.ok(questions.selectManualMatch(anchor,'This READY lamp flashes blue.'));
  assert.equal(element('#questionAnchorPreview').textContent,'This READY lamp flashes blue.');
  assert.equal(element('#questionInput').value,draft);
  assert.match(element('#questionAnchorLabel').textContent,/第 2 页.*READY/);
  assert.equal(writes().length,0);
  await questions.runQuestion();await settle();
  const asked=calls.filter(call=>call.url==='/ask');
  assert.equal(asked.length,1);
  assert.deepEqual(asked[0].body.source_anchor,anchor);
  assert.equal(asked[0].body.question,draft);
  assert.match(element('#chatTranscript').innerHTML,/关于第 2 页的「READY」/);
  assert.equal(records.size,1);
  assert.ok(questions.selectManualMatch(anchor));questions.selectSources([libraryBook(OTHER_MANUAL)]);
  assert.equal(element('#questionAnchor').hidden,true);
  assert.equal(questions.selectManualMatch(anchor),false);
  assert.equal(calls.filter(call=>call.url==='/ask').length,1);
});

await check('a draft reopens its exact manual occurrence without sending and drops the link on switching books',async()=>{
  const {questions,documents}=await setup('Manual',true,'ask');await settle();
  const text='READY red. Calibration: rEaDy blue.', offset=text.indexOf('rEaDy');
  const draft='Which color confirms calibration?';
  const anchor={document_id:DOC,page_number:2,start_offset:offset,match:'rEaDy'};
  questions.selectSources([libraryBook(DOC)]);
  element('#questionInput').value=draft;
  assert.ok(questions.selectManualMatch(anchor,text));
  const button=element('#openQuestionAnchor');button.id='openQuestionAnchor';
  assert.equal(button.hidden,false);
  const start=calls.length;
  fetchHandler=async url=>{
    assert.equal(url,'/documents/'+DOC+'/pages/2');
    return reply({document:metadata(),text});
  };
  await click(button);
  assert.deepEqual(documents.currentPageSelection()?.anchor,anchor);
  element('#articleDialog').close();
  assert.equal(element('#questionInput').value,draft);
  assert.equal(element('#questionAnchorPreview').textContent,text);
  questions.selectSources([libraryBook(OTHER_MANUAL)]);
  assert.equal(button.hidden,true);
  await click(button);
  assert.deepEqual(calls.slice(start).map(call=>call.url),['/documents/'+DOC+'/pages/2']);
});

await check('page lookup uses verified Unicode code point offsets even when a word repeats', async()=>{
  const {locatePageMatch, locateQuote} = await fresh('citation-location');
  const page='🔧 READY / READY';
  assert.deepEqual(locatePageMatch(page,2,'READY'),{status:'position',start:3,end:8});
  assert.equal(locatePageMatch(page,3,'READY').status,'missing');
  assert.equal(locateQuote(page,'READY').status,'multiple');
});


await check('source selection is explicit, ordered, versioned and retained across reload without auto-sending',async()=>{
  const ids=[DOC,OTHER_MANUAL];
  for(const order of [ids,ids.slice().reverse()]){
    const {questions}=await setup('Scope',true,'search');await settle();
    const books=order.map(id=>({...libraryBook(id),title:'同一标题',document_version:id===DOC?'2024.08':'2026.09'}));
    assert.ok(questions.selectSources(books));
    assert.deepEqual(questions.sourceContext().documentIds,order);
    assert.equal(questions.selectSources([]),false,'an empty explicit selection must never expand to the library');
    assert.equal(questions.selectSources([books[0],books[0]]),false);
    assert.equal(writes().length,0);
    const restored=await setup('Scope',true,'search',{reload:true});await settle();
    assert.equal(writes().length,0);
    fetchHandler=async()=>reply(result('Scoped evidence'));
    await restored.questions.runQuestion();
    assert.deepEqual(writes().map(r=>r.body.document_ids),[order]);
    restored.documents.invalidateDocument(order[1]);
    await restored.questions.runQuestion();
    assert.equal(writes().length,1);
    assert.deepEqual(restored.questions.sourceContext().documentIds,order);
  }
});

await check('switching from a chat to Agent keeps both books, keeps a draft and opens a different conversation before sending',async()=>{
  const {questions}=await setup('Scope',true,'ask');await settle();chatServer();
  const ids=[OTHER_MANUAL,DOC];
  questions.selectSources(ids.map(libraryBook));
  await questions.runQuestion();await settle();
  const original=calls.find(r=>r.url==='/ask').body;
  element('#questionInput').value='Second independent problem';
  element('#answerMode').value='agent';element('#answerMode').emit('change');
  assert.equal(calls.filter(r=>r.url==='/ask').length,1);
  assert.doesNotMatch(visibleQuestion(),/Answer 1/);
  assert.deepEqual(questions.sourceContext().documentIds,ids);
  await questions.runQuestion();await settle();
  const next=calls.filter(r=>r.url==='/ask').at(-1).body;
  assert.equal(next.generation_strategy,'agent');
  assert.equal(next.question,'Second independent problem');
  assert.deepEqual(next.document_ids,ids);
  assert.notEqual(next.conversation_id,original.conversation_id);
});

await check('Enter submits once while IME confirmation and Shift-Enter leave the draft alone',async()=>{
  await setup('Scope',true,'search');await settle();
  fetchHandler=async()=>reply(result('Local result'));
  const type=async options=>{element('#questionInput').emit('keydown',{key:'Enter',preventDefault(){},...options});await settle();};
  await type({isComposing:true});await type({keyCode:229});await type({shiftKey:true});await type({repeat:true});
  assert.equal(writes().length,0);
  await type({});
  assert.deepEqual(writes().map(call=>[call.url,call.body.question]),[['/search','Question A']]);
});

await check('an explicit tab conversation and its manual win over another tab opening a different chat',async()=>{
  const {remembered,other,ordinary}=savedVisitorTab();
  const first=await setup('Scope',true,'ask',{reload:true,initialFetch:ordinary});await settle();
  assert.equal(first.questions.state().activeId,remembered.id);
  localStorage.setItem('ragActiveConversation',other.id);
  const reopened=await setup('Scope',true,'ask',{reload:true,initialFetch:ordinary});await settle();
  assert.equal(reopened.questions.state().activeId,remembered.id);
  assert.deepEqual(reopened.questions.sourceContext().documentIds,[OTHER_MANUAL]);
  assert.deepEqual(writes(),[]);
});

await check('a query string missing from all excerpts can be checked in the selected book without a second automatic query',async()=>{
  const {questions}=await setup();
  fetchHandler=async()=>reply(result('Related passages',[citation('ABC/723 only')]));
  element('#questionInput').value='MN/723';
  await questions.runQuestion();
  assert.match(panel(),/没有连续出现/);
  assert.match(panel(),/data-find-term="MN\/723"/);
  assert.equal(writes().length,1);
  for (const query of ['abc/723','怎样看到检修记录？','Where is a control?']) {
    element('#questionInput').value=query;await questions.runQuestion();
    assert.doesNotMatch(panel(),/没有连续出现|data-find-term/);
  }
  for (const outcome of ['insufficient_evidence','needs_clarification']) {
    fetchHandler=async()=>reply({...result('No evidence'),outcome});
    for (const term of ['I#','T++','k*','Unit:020','MR/824']) {
      element('#questionInput').value=term;await questions.runQuestion();
      const button=renderedButton('#answerPanel',node=>node.hasAttribute('data-find-in-manual'));
      assert.equal(button.dataset.findTerm,term);
      assert.doesNotMatch(panel(),/没有连续出现/);
    }
  }
  fetchHandler=async()=>reply(result('Related passages',[citation('ABC/723 only')]));
  questions.selectSources(null);
  element('#questionInput').value='MN/723';await questions.runQuestion();
  assert.match(panel(),/没有连续出现/);assert.doesNotMatch(panel(),/data-find-term/);
});

await check('changing modes keeps the chat draft separate from a PDF comparison draft',async()=>{
  const {questions}=await setup('Draft',true,'ask');await settle();
  element('#questionInput').value='Regular follow-up';
  comparisonMode(questions,true);
  element('#questionInput').value='Difference between editions';
  comparisonMode(questions,false);assert.equal(element('#questionInput').value,'Regular follow-up');
  comparisonMode(questions,true);assert.equal(element('#questionInput').value,'Difference between editions');
  questions.newQuestion({keepScope:true});assert.equal(element('#questionInput').value,'');
  comparisonMode(questions,true);assert.equal(element('#questionInput').value,'');
  assert.deepEqual(writes(),[]);
});

console.log(JSON.stringify({tests:results.length,passed:results.filter(item=>item.passed).length,failed:results.filter(item=>!item.passed).length,
  mode:'real_controllers_controlled_fetch_light_dom_no_browser_layout',results},null,2));
