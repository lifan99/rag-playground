// Real frontend modules, controlled fetch and only the DOM surface they use.
// Scroll/focus assertions observe calls; browser layout is verified separately.
import assert from 'node:assert/strict';

const elements = new Map(), listeners = new Map(), stored = new Map(), timers = new Map();
const calls = [], scrolls = [], focuses = [];
let moduleId = 0, timerId = 0, controlledFetchCalls = 0;
const decode = value => value.replace(/&(amp|lt|gt|quot|#39);/g,
  (_, name) => ({amp:'&',lt:'<',gt:'>',quot:'"','#39':"'"}[name]));
const attributes = value => Object.fromEntries([...value.matchAll(/([\w-]+)(?:="([^"]*)")?/g)]
  .map(([, name, text]) => [name, decode(text || '')]));
function classes(initial='') {
  const values = new Set(initial.split(/\s+/).filter(Boolean));
  return {add:(...names)=>names.forEach(name=>values.add(name)), remove:(...names)=>names.forEach(name=>values.delete(name)),
    contains:name=>values.has(name), toggle(name,force){const active=force ?? !values.has(name);active?values.add(name):values.delete(name);return active;}};
}
function node(attrs={}) {
  let html='', derived=new Map();
  const handlers=new Map();
  const value={id:attrs.id || '', value:'', checked:false, textContent:'', hidden:false, open:false,
    disabled:Object.hasOwn(attrs,'disabled'), dataset:{}, options:[], selectedOptions:[{textContent:'全部可检索文档'}],
    classList:classes(attrs.class), handlers, attrs, scrollTop:99, isConnected:true,
    addEventListener(name,fn){if(!handlers.has(name))handlers.set(name,[]);handlers.get(name).push(fn);},
    emit(name,event={}){for(const fn of handlers.get(name)||[])fn(event);},
    hasAttribute:name=>Object.hasOwn(attrs,name), getAttribute:name=>attrs[name] ?? null,
    setAttribute(name,text){attrs[name]=String(text);}, removeAttribute(name){delete attrs[name];},
    focus(options){focuses.push({node:this,options});document.activeElement=this;},
    scrollIntoView(options){scrolls.push({node:this,options});},
    showModal(){this.open=true;}, close(){this.open=false;this.emit('close');},
    add(option){this.options.push(option);}, contains(){return false;}, getClientRects(){return [{}];},
    insertAdjacentHTML(_position,text){this.innerHTML+=text;},
    querySelectorAll(selector){return selector==='button' ? buttons(this.innerHTML) : [];},
    querySelector(selector){
      if(selector!=='#citationHighlight')return null;
      if(!derived.has(selector)) {
        const match=this.innerHTML.match(/<mark\b([^>]*)>([\s\S]*?)<\/mark>/);
        if(!match)return null;
        const mark=node(attributes(match[1]));
        if(mark.id!=='citationHighlight')return null;
        mark.innerHTML=match[2];mark.textContent=decode(match[2]);derived.set(selector,mark);
      }
      return derived.get(selector);
    },
  };
  for(const [name,text] of Object.entries(attrs))if(name.startsWith('data-'))
    value.dataset[name.slice(5).replace(/-([a-z])/g,(_,letter)=>letter.toUpperCase())]=text;
  Object.defineProperty(value,'innerHTML',{get:()=>html,set:text=>{html=String(text);derived=new Map();}});
  return value;
}
function element(selector){if(!elements.has(selector))elements.set(selector,node());return elements.get(selector);}
function buttons(html){return [...html.matchAll(/<button\b([^>]*)>([\s\S]*?)<\/button>/g)].map(([,attrs,text])=>{
  const button=node(attributes(attrs));button.textContent=decode(text);return button;
});}
const buttonWithClass=(selector,name)=>buttons(element(selector).innerHTML).find(button=>button.classList.contains(name));
const mark=()=>element('#articleContent').querySelector('#citationHighlight');
const pageText=()=>decode(element('#articleContent').innerHTML.match(/<pre class="page-text">([\s\S]*?)<\/pre>/)?.[1]
  .replace(/<mark\b[^>]*>|<\/mark>/g,'') || '');
globalThis.document={hidden:false,body:{classList:classes(),dataset:{}},activeElement:null,
  querySelector:selector=>selector==='#citationHighlight'?mark():selector==='dialog[open]'?null:element(selector),
  querySelectorAll:()=>[],addEventListener(name,fn){if(!listeners.has(name))listeners.set(name,[]);listeners.get(name).push(fn);}};
globalThis.location={protocol:'http:',hostname:'127.0.0.1',hash:'#ask'};
globalThis.window={confirm:()=>true,history:{pushState(){}},addEventListener(){}};
globalThis.confirm=()=>true;
globalThis.matchMedia=()=>({matches:false,addEventListener(){}});
globalThis.Option=function(text,value){return {textContent:text,value};};
globalThis.localStorage={getItem:key=>stored.get(key)||null,setItem:(key,value)=>stored.set(key,value)};
globalThis.sessionStorage={getItem:()=>null,setItem(){},removeItem(){}};
globalThis.setTimeout=(fn,delay)=>{const id=++timerId;timers.set(id,{fn,delay});return id;};
globalThis.clearTimeout=id=>timers.delete(id);
globalThis.setInterval=()=>1;globalThis.clearInterval=()=>{};
let fetchHandler=()=>{throw new Error('Unconfigured controlled fetch');};
globalThis.fetch=(path,options={})=>{
  assert.equal(typeof path,'string');assert.match(path,/^\/(?:documents|search|ask|compare|health|retrieval|model-session)/);
  controlledFetchCalls++;calls.push({path,options});return fetchHandler(path,options);
};
const response=(body,status=200)=>new Response(JSON.stringify(body),{status,headers:{'Content-Type':'application/json'}});
const deferred=()=>{let resolve;const promise=new Promise(done=>resolve=done);return {promise,resolve};};
const fresh=name=>import(`../../web/assets/${name}.js?citation-test=${++moduleId}`);
const settle=async()=>{for(let index=0;index<4;index++)await new Promise(resolve=>setImmediate(resolve));};
async function click(button){assert.ok(button,'Expected rendered button');for(const fn of listeners.get('click')||[])fn({target:{closest:()=>button}});await settle();}
function reset(){elements.clear();listeners.clear();stored.clear();timers.clear();calls.length=scrolls.length=focuses.length=0;
  document.body={classList:classes(),dataset:{}};document.activeElement=null;
  element('#questionInput').value='synthetic question';
  element('#answerMode').value='search';element('#retrievalMode').value='lexical';}
const DOC='aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa', OTHER='bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
const metadata=(id=DOC)=>({document_id:id,status:'parsed',queryable:true,metadata:{title:'Synthetic'},
  summary:{original_filename:'synthetic.pdf',page_count:3,text_length:12000},provenance:{document_version:'v1'}});
const citation=(quote,id=1,page=1,documentId=DOC)=>({citation_id:id,quote,page_number:page,document_id:documentId,
  document_title:'Synthetic',document_version:'v1',section:null,source_url:null});
const result=(citations,outcome='evidence_found')=>({outcome,answer:'Check the physical page [1].',citations});
function pages(text){fetchHandler=async path=>path.includes('/pages/')?response({text,document:metadata()}):response(metadata());}
async function setupDocuments(extra={}){reset();const documents=await fresh('documents');
  documents.initDocuments({changed(){},listChanged(){},unavailable(){},can:()=>true,...extra});return documents;}
async function setupQuestions(){reset();const questions=await fresh('questions'), opened=[],unavailable=new Set();
  questions.initQuestions({changed(){},can:()=>!questions.state().asking,navigate(){},retrieval:()=>({vector:{state:'ready'}}),
    modelRevision:()=> 'none',isUnavailable:id=>unavailable.has(id),invalidateDocument(){},
    refreshModel:async()=>{},refreshRetrieval:async()=>{},openCitation:item=>opened.push(item)});
  return {questions,opened,unavailable};}
const results=[];
async function check(name,fn){try{await fn();results.push({name,passed:true});}
  catch(error){results.push({name,passed:false,error:error.message});console.error(error.stack);process.exitCode=1;}}

await check('exact matching includes overlapping duplicates and preserves whitespace and UTF-16 slices',async()=>{
  const {locateQuote}=await import('../../web/assets/citation-location.js');
  for(const [text,quote,status] of [['abc','', 'empty'],['abc',null,'empty'],['abc','ABC','missing'],
    ['a b','ab','missing'],['abc abc','abc','multiple'],['aaaa','aaa','multiple'],['one space',' ','unique']]){
    const found=locateQuote(text,quote);assert.equal(found.status,status);
    if(status!=='unique')assert.deepEqual([found.start,found.end],[null,null]);
  }
  const text='😀 before 🧪 exact 尾段';const found=locateQuote(text,'🧪 exact');
  assert.equal(found.status,'unique');assert.equal(text.slice(found.start,found.end),'🧪 exact');
});

await check('same-page word matches navigate both ways and keep the exact stored character offset',async()=>{
  const {createPageMatchCursor}=await fresh('citation-location');
  const page='🧰 READY: label. Calibration: rEaDy stays blue. Final: ready.';
  const cursor=createPageMatchCursor(page,2,'READY');
  assert.equal(cursor.current.total,3);assert.equal(cursor.current.ordinal,1);
  assert.equal(cursor.move(-1),false);
  assert.ok(cursor.move(1));
  const selected=cursor.current;
  assert.equal(selected.quote,'rEaDy');
  assert.equal(selected.start_offset,[...page.slice(0,page.indexOf('rEaDy'))].length);
  const restored=createPageMatchCursor(page,selected.start_offset,selected.quote);
  assert.equal(restored.current.ordinal,2);assert.ok(restored.move(1));
  assert.equal(restored.current.ordinal,3);assert.equal(restored.move(1),false);
  assert.ok(restored.move(-1));assert.deepEqual(restored.current,selected);
  assert.equal(createPageMatchCursor(page,0,'READY'),null);
  assert.equal(createPageMatchCursor('Été / été',0,'Été').current.total,1);
  assert.equal(createPageMatchCursor('aaaa',1,'aa').current.ordinal,2);
  const longPage='🧰'.repeat(77)+'READY'+'🔧'.repeat(66);
  assert.equal(createPageMatchCursor(longPage,77,'READY').preview,'🧰'.repeat(48)+'READY'+'🔧'.repeat(48));
});

await check('closing a page hands back the selected occurrence while a fresh open uses the original hit',async()=>{
  const closed=[];
  const documents=await setupDocuments({articleClosed:anchor=>closed.push(anchor)});
  const text='🧰 READY red. Calibration: rEaDy blue.';
  const first={...citation('READY',1,3),start_offset:2};
  const second={document_id:DOC,page_number:3,start_offset:[...text.slice(0,text.indexOf('rEaDy'))].length,match:'rEaDy'};
  pages(text);await documents.openArticle(DOC,3,first);
  element('#nextPageMatch').onclick();
  assert.deepEqual(documents.currentPageSelection().anchor,second);
  element('#articleDialog').close();
  assert.deepEqual(closed,[second]);assert.equal(documents.currentPageSelection(),null);
  assert.deepEqual(calls.map(call=>call.path),[`/documents/${DOC}/pages/3`]);
  await documents.openArticle(DOC,3,first);
  assert.equal(documents.currentPageSelection().anchor.start_offset,2);
});

await check('unique long-page tail highlights only safe literal text and requests centered scroll and focus',async()=>{
  const documents=await setupDocuments();const quote='🧪 <img src=x onerror="boom"> & exact 尾段';
  const text='<script>prefix</script>\n'+'ordinary line 😀\n'.repeat(900)+quote+'\n<svg onload="boom">suffix</svg>';
  pages(text);await documents.openArticle(DOC,3,citation(quote,7,3));
  assert.deepEqual(calls.map(call=>call.path), [`/documents/${DOC}/pages/3`]);
  const highlight=mark();assert.ok(highlight);assert.equal(highlight.textContent,quote);
  assert.equal(highlight.getAttribute('tabindex'),'-1');assert.equal(pageText(),text);
  assert.equal((element('#articleContent').innerHTML.match(/<mark\b/g)||[]).length,1);
  assert.doesNotMatch(element('#articleContent').innerHTML,/<(?:script|img|svg)\b/);
  assert.match(element('#articleContent').innerHTML,/data-citation-location="unique"/);
  assert.equal(element('#articleDialog').scrollTop,0);
  assert.deepEqual(scrolls.map(item=>item.options),[{block:'center'}]);
  assert.equal(scrolls[0].node,highlight);assert.equal(document.activeElement,highlight);
  assert.deepEqual(focuses.at(-1).options,{preventScroll:true});
});

await check('a numbered citation with a full span selects only that occurrence and never becomes a word search',async()=>{
  const documents=await setupDocuments();
  const text='🪁 雨后 · 雨后', ref={...citation('雨后',4),start_offset:7,end_offset:9};
  pages(text);await documents.openArticle(DOC,1,ref);
  assert.equal(mark().textContent,'雨后');
  assert.match(element('#articleContent').innerHTML,/雨后 · <mark/);
  assert.match(element('#articleContent').innerHTML,/引用 \[4\]/);
  assert.equal(documents.currentPageSelection(),null);
  for(const changed of [{end_offset:8},{start_offset:1},{start_offset:null}]){
    await documents.openArticle(DOC,1,{...ref,...changed});
    assert.equal(mark(),null);
    assert.equal(documents.currentPageSelection(),null);
  }
});

await check('empty missing duplicate and overlapping quotes leave the whole page unmarked without scrolling',async()=>{
  const documents=await setupDocuments();
  for(const [text,quote,status] of [['abc','', 'empty'],['abc','other','missing'],['abc abc','abc','multiple'],['aaaa','aaa','multiple']]){
    pages(text);await documents.openArticle(DOC,1,citation(quote));
    assert.equal(mark(),null);assert.equal(pageText(),text);
    assert.match(element('#articleContent').innerHTML,new RegExp(`data-citation-location="${status}"`));
    assert.match(element('#articleContent').innerHTML,/无法唯一定位/);
  }
  assert.equal(scrolls.length,0);assert.equal(focuses.length,0);
});

await check('ordinary document open and rendered page controls clear citation positioning',async()=>{
  const documents=await setupDocuments();pages('prefix exact suffix');
  await documents.openArticle(DOC,1,citation('exact'));assert.ok(mark());
  await documents.openArticle(DOC,1);assert.equal(mark(),null);
  assert.doesNotMatch(element('#articleContent').innerHTML,/data-citation-location=/);
  await documents.openArticle(DOC,1,citation('exact'));
  const next=buttons(element('#articleContent').innerHTML).find(button=>button.dataset.sourcePage==='2');
  await click(next);assert.equal(calls.at(-1).path,`/documents/${DOC}/pages/2`);
  assert.equal(mark(),null);assert.doesNotMatch(element('#articleContent').innerHTML,/data-citation-location=/);
  assert.equal(scrolls.length,2);
});

await check('DOCX citations highlight the row and link to a versioned original without a PDF page anchor',async()=>{
  const documents = await setupDocuments();
  const doc = metadata();
  doc.metadata.source_format = 'docx';
  doc.provenance.same_bytes_other_documents = 2;
  doc.summary.original_filename = 'plan.docx';
  const text = '华东 · FY25（万元） 21.4';
  const unit = {kind:'table_row',label:'表 1，第 2 行',quality:'ready',
    cells:[{column:3,column_span:1,header:'FY25（万元）',value:'21.4'}]};
  fetchHandler = async () => response({document:doc,source_unit:unit,text});
  await documents.openArticle(DOC,2,citation('21.4',1,2));
  assert.equal(mark().textContent,'21.4');
  const html = element('#articleContent').innerHTML;
  assert.match(html,/表 1，第 2 行/);assert.match(html,/版本 v1/);
  assert.match(html,/另有 2 条文档记录的原件字节完全相同/);
  assert.match(html,/<th scope="row">3<\/th><td>FY25（万元）<\/td><td>21.4<\/td>/);
  assert.ok(html.includes('href="/documents/' + DOC + '/file" download'));
  assert.doesNotMatch(html,/物理第|#page=/);
});

await check('a review-only scanned PDF can be opened on its original physical page',async()=>{
  const documents = await setupDocuments();
  const doc = {...metadata(),status:'needs_review',queryable:false};
  fetchHandler = async () => response({document:doc,source_unit:{quality:'needs_ocr'},text:''});
  await documents.openArticle(DOC,2);
  const html = element('#articleContent').innerHTML;
  assert.match(html,/物理第 2 \/ 3 页/);assert.match(html,/待识别/);
  assert.ok(html.includes('href="/documents/' + DOC + '/file#page=2"'));
  assert.doesNotMatch(html,/data-upload|data-index=/);
});

await check('same-page newer citation wins when an earlier page response arrives later',async()=>{
  const documents=await setupDocuments(),old=deferred();let pageCalls=0;
  fetchHandler=path=>Promise.resolve(path.includes('/pages/')?(++pageCalls===1?old.promise:response({document:metadata(),text:'FIRST then SECOND'})):response(metadata()));
  const first=documents.openArticle(DOC,1,citation('FIRST',1));await settle();
  await documents.openArticle(DOC,1,citation('SECOND',2));assert.equal(mark().textContent,'SECOND');
  old.resolve(response({document:metadata(),text:'FIRST then SECOND'}));await first;
  assert.equal(mark().textContent,'SECOND');assert.equal(scrolls.length,1);
});

await check('late old deletion error cannot invalidate the newer loaded page',async()=>{
  const documents=await setupDocuments(),oldPage=deferred();
  fetchHandler=path=>path.endsWith('/pages/1')?oldPage.promise:Promise.resolve(response({document:metadata(),text:'new quote'}));
  const old=documents.openArticle(DOC,1,citation('old quote'));await documents.openArticle(DOC,2,citation('new quote',2,2));
  oldPage.resolve(response({error:{code:'DOCUMENT_DELETED',message:'old deletion'}},410));await old;
  assert.equal(documents.isUnavailable(DOC),false);assert.equal(mark().textContent,'new quote');
  assert.deepEqual(calls.map(call=>call.path),[`/documents/${DOC}/pages/1`,`/documents/${DOC}/pages/2`]);
});

await check('an unparsed manual can still show its recorded reason and be reuploaded',async()=>{
  const documents=await setupDocuments();
  fetchHandler=async path=>path.includes('/pages/')
    ? response({error:{code:'DOCUMENT_NOT_PARSED',message:'尚未解析'}},409)
    : response({...metadata(),status:'failed',error:{message:'无法提取文字'}});
  await documents.openArticle(DOC,1);
  assert.match(element('#articleContent').innerHTML,/无法提取文字/);
  assert.match(element('#articleContent').innerHTML,/data-upload/);
  assert.deepEqual(calls.map(call=>call.path),[`/documents/${DOC}/pages/1`,`/documents/${DOC}`]);
});

await check('closing a pending reader revokes its response and scroll ownership',async()=>{
  const documents=await setupDocuments(),late=deferred();
  fetchHandler=path=>path.includes('/pages/')?late.promise:Promise.resolve(response(metadata()));
  const opening=documents.openArticle(DOC,1,citation('quote'));await settle();
  element('#articleDialog').close();late.resolve(response({document:metadata(),text:'quote'}));await opening;
  assert.equal(element('#articleDialog').open,false);assert.equal(mark(),null);assert.equal(scrolls.length,0);
});

await check('deletion invalidates a pending reader and prevents another request for that document',async()=>{
  const documents=await setupDocuments(),late=deferred();
  fetchHandler=path=>path.includes('/pages/')?late.promise:Promise.resolve(response(metadata()));
  const opening=documents.openArticle(DOC,1,citation('quote'));await settle();documents.invalidateDocument(DOC);
  late.resolve(response({document:metadata(),text:'quote'}));await opening;
  assert.equal(mark(),null);assert.equal(scrolls.length,0);assert.match(element('#articleContent').innerHTML,/原文不可用/);
  const count=calls.length;await documents.openArticle(DOC,1,citation('quote'));assert.equal(calls.length,count);
});

await check('manual article reload preserves exact citation context and close clears the saved retry',async()=>{
  const documents=await setupDocuments();let pageCalls=0;
  fetchHandler=async path=>path.includes('/pages/')?(++pageCalls===1?response({error:{message:'synthetic read failure'}},500):response({document:metadata(),text:'prefix quote suffix'})):response(metadata());
  await documents.openArticle(DOC,3,citation('quote',8,3));
  const retry=buttons(element('#articleContent').innerHTML).find(button=>button.hasAttribute('data-retry-article'));
  assert.ok(retry);assert.equal(retry.hasAttribute('data-doc'),false);assert.equal(mark(),null);
  await click(retry);assert.equal(mark().textContent,'quote');assert.match(element('#articleContent').innerHTML,/引用 \[8\]/);
  assert.deepEqual(calls.filter(call=>call.path.includes('/pages/')).map(call=>call.path),Array(2).fill(`/documents/${DOC}/pages/3`));
  element('#articleDialog').close();const count=calls.length;await click(retry);assert.equal(calls.length,count);
});

await check('evidence cards and answer inline references pass the current full citation through one hook',async()=>{
  const {questions,opened}=await setupQuestions();const item=citation('literal <b>quote</b>');
  fetchHandler=async()=>response(result([item],'answered'));await questions.runQuestion();
  const inline=buttonWithClass('#answerPanel','inline-citation'),card=buttonWithClass('#answerPanel','evidence-open');
  for(const button of [inline,card]){assert.equal(button.dataset.citationId,'1');assert.equal(button.hasAttribute('data-doc'),false);
    assert.equal(button.hasAttribute('data-quote'),false);await click(button);}
  assert.deepEqual(opened,[item,item]);
  assert.doesNotMatch(element('#answerPanel').innerHTML,/<b>quote<\/b>/);
});

await check('Word search results show the stored structural citation label',async()=>{
  const {questions} = await setupQuestions();
  const item = {...citation('21.4'),section:'表 1，第 2 行'};
  fetchHandler = async () => response(result([item]));
  await questions.runQuestion();
  assert.match(buttonWithClass('#answerPanel','evidence-open').textContent,/表 1，第 2 行/);
  assert.doesNotMatch(buttonWithClass('#answerPanel','evidence-open').textContent,/第 1 页/);
});

await check('new question and a replacement request clear old citation mappings before the response',async()=>{
  const {questions,opened}=await setupQuestions();fetchHandler=async()=>response(result([citation('old')]));
  await questions.runQuestion();const oldButton=buttonWithClass('#answerPanel','evidence-open');
  questions.newQuestion();await click(oldButton);assert.equal(opened.length,0);
  element('#questionInput').value='replacement';fetchHandler=async()=>response(result([citation('restored')]));await questions.runQuestion();
  const prior=buttonWithClass('#answerPanel','evidence-open'),pending=deferred();fetchHandler=()=>pending.promise;
  const running=questions.runQuestion();await click(prior);assert.equal(opened.length,0);
  pending.resolve(response(result([citation('NEW same id')])));await running;
  await click(buttonWithClass('#answerPanel','evidence-open'));assert.equal(opened.at(-1).quote,'NEW same id');
  fetchHandler=async()=>response(result([],'insufficient_evidence'));await questions.runQuestion();
  await click(prior);assert.equal(opened.length,1);
});

await check('stopped responses and deleted result documents cannot restore citation mappings',async()=>{
  const {questions,opened,unavailable}=await setupQuestions(),late=deferred();fetchHandler=()=>late.promise;
  const running=questions.runQuestion();questions.stopQuestion();late.resolve(response(result([citation('late')])));await running;
  await click(node({'data-citation-id':'1'}));assert.equal(opened.length,0);
  fetchHandler=async()=>response(result([citation('one'),citation('two',2,1,OTHER)]));await questions.runQuestion();
  const first=buttonWithClass('#answerPanel','evidence-open');unavailable.add(DOC);await click(first);assert.equal(opened.length,0);
  questions.invalidateDocument(DOC);await click(node({'data-citation-id':'2'}));assert.equal(opened.length,0);
  assert.match(element('#answerPanel').innerHTML,/引用文档已删除/);
});

await check('actual app connects rendered citation clicks to physical-page reader highlighting',async()=>{
  reset();const item=citation('app exact quote',1,2);
  fetchHandler=async path=>{
    if(path.startsWith('/documents?'))return response({items:[metadata()],total:1});
    if(path==='/health')return response({generation:{enabled:false},documents:{total:1},deletion:{supported:true,pending:0},jobs:{enabled:false,durable_imports:false,upload_receipts_available:false}});
    if(path==='/retrieval/status')return response({model:{state:'ready'},vector:{state:'ready'}});
    if(path==='/model-session')return response({config_revision:null,state:'unconfigured'});
    if(path==='/search')return response(result([item]));
    if(path.includes('/pages/'))return response({document:metadata(),text:'before app exact quote after'});
    if(path===`/documents/${DOC}`)return response(metadata());
    throw new Error('Unexpected app controlled path: '+path);
  };
  await import('../../web/assets/app.js');await settle();
  element('#askForm').emit('submit',{preventDefault(){}});await settle();
  await click(buttonWithClass('#answerPanel','evidence-open'));
  assert.equal(mark().textContent,'app exact quote');assert.equal(element('#articleDialog').open,true);
  assert.equal(calls.at(-1).path,`/documents/${DOC}/pages/2`);assert.equal(scrolls.length,1);
});

const comparison = () => ({outcome:'compared',document_ids:[DOC,OTHER],notice:'按提问检索，不是全文逐页差异检查。',
  rows:[{topic:'<topic>',a:{text:'A literal <b>content</b>',citation_ids:[1]},b:{text:'B content',citation_ids:[2]},
    difference:{text:'Different content.',citation_ids:[1,2]}}],citations:[{...citation('A quote',1,1,DOC),side:'a'},{...citation('B quote',2,2,OTHER),side:'b'}]});
const pdf=(id,version)=>({document_id:id,title:'Same name',original_filename:'manual.pdf',document_version:version});
function chooseComparison(questions) {
  element('#answerMode').value='compare';questions.setComparisonMode(true);
  assert.ok(questions.selectSources([pdf(DOC,'v1'),pdf(OTHER,'v2')]));
}

await check('Word stays selectable for questions and only PDFs can be compared',async()=>{
  const {questions}=await setupQuestions();
  const word={document_id:OTHER,title:'Notes',original_filename:'sheet.docx',source_format:'docx'};
  assert.ok(questions.selectSources([word]));
  questions.setComparisonMode(true);
  assert.equal(questions.selectSources([pdf(DOC,'v1'),word]),false);
  assert.deepEqual(questions.sourceContext().documentIds,[]);
  questions.setComparisonMode(false);
  assert.deepEqual(questions.sourceContext().documentIds,[OTHER]);
});

await check('comparison submits exactly two documents, preserves question, escapes content and binds both page citations',async()=>{
  const {questions,opened}=await setupQuestions();chooseComparison(questions);fetchHandler=async()=>response(comparison());
  await questions.runQuestion();const request=calls.find(c=>c.path==='/compare');
  assert.deepEqual(JSON.parse(request.options.body),{question:'synthetic question',document_ids:[DOC,OTHER],retrieval_mode:'lexical'});
  assert.equal(request.options.headers['X-Model-Revision'],'none');assert.equal(element('#questionInput').value,'synthetic question');
  assert.match(element('#answerPanel').innerHTML,/<table class="comparison-table">/);assert.match(element('#answerPanel').innerHTML,/&lt;topic&gt;/);
  assert.doesNotMatch(element('#answerPanel').innerHTML,/<b>content<\/b>/);
  for(const id of ['compare:1','compare:2'])await click(buttons(element('#answerPanel').innerHTML).find(b=>b.dataset.citationId===id));
  assert.deepEqual(opened.map(c=>[c.side,c.document_id,c.page_number]),[['a',DOC,1],['b',OTHER,2]]);
  const shown=element('#answerPanel').innerHTML;
  assert.match(shown,/Same name · v1/);assert.match(shown,/Same name · v2/);
  questions.setComparisonMode(false);questions.setComparisonMode(true);
  assert.equal(element('#answerPanel').innerHTML,shown);
  await click(buttons(shown).find(b=>b.dataset.citationId==='compare:2'));
  assert.equal(opened.at(-1).document_id,OTHER);
  assert.equal(calls.filter(c=>c.path==='/compare').length,1);
});

await check('comparison refuses missing or same selections before HTTP and provides a clear both-empty state',async()=>{
  const {questions}=await setupQuestions();element('#answerMode').value='compare';questions.setComparisonMode(true);
  assert.equal(questions.selectSources([pdf(DOC,'v1'),pdf(DOC,'v1')]),false);await questions.runQuestion();assert.equal(calls.length,0);
  assert.equal(questions.selectSources([pdf(DOC,'v1')]),false);await questions.runQuestion();assert.equal(calls.length,0);
  chooseComparison(questions);fetchHandler=async()=>response({...comparison(),outcome:'insufficient_evidence',rows:[],citations:[]});
  await questions.runQuestion();assert.match(element('#answerPanel').innerHTML,/两侧均未找到依据/);assert.doesNotMatch(element('#answerPanel').innerHTML,/<table/);
});

await check('comparison loading stop late-result and error paths retain input without stale citation actions',async()=>{
  const {questions,opened}=await setupQuestions();chooseComparison(questions);const late=deferred();fetchHandler=()=>late.promise;
  const running=questions.runQuestion();assert.match(element('#answerPanel').innerHTML,/正在分别检索两份资料/);
  questions.stopQuestion();late.resolve(response(comparison()));await running;await click(node({'data-citation-id':'compare:1'}));
  assert.equal(opened.length,0);assert.match(element('#answerPanel').innerHTML,/已停止等待/);
  fetchHandler=async()=>response({error:{code:'DOCUMENT_NOT_QUERYABLE',message:'文档尚未就绪'}},409);
  await questions.runQuestion();assert.match(element('#answerPanel').innerHTML,/文档尚未就绪/);assert.equal(element('#questionInput').value,'synthetic question');
});

await check('leaving comparison restores ordinary citations and deleted saved sources cannot reappear',async()=>{
  const {questions,opened,unavailable}=await setupQuestions();fetchHandler=async()=>response(result([citation('original normal')]));
  await questions.runQuestion();const ordinary=buttonWithClass('#answerPanel','evidence-open');
  questions.setComparisonMode(true);chooseComparison(questions);fetchHandler=async()=>response(comparison());await questions.runQuestion();
  questions.setComparisonMode(false);element('#answerMode').value='search';await click(ordinary);assert.equal(opened.at(-1).quote,'original normal');
  questions.setComparisonMode(true);chooseComparison(questions);await questions.runQuestion();unavailable.add(DOC);questions.invalidateDocument(DOC);
  questions.setComparisonMode(false);await click(ordinary);assert.equal(opened.length,1);assert.match(element('#answerPanel').innerHTML,/引用文档已删除/);
});

for (const [reason, guidance] of [
  ['unbound_table_columns', /列头.*数值|数值.*列头/],
  ['replacement_character', /字符/],
]) {
  await check(`PDF review preview explains ${reason} and opens its physical page`, async () => {
    const documents = await setupDocuments();
    const preview = '<原值> -2 -8 -6';
    const unit = {kind:'page', quality:'review', reason, preview_text:preview};
    fetchHandler = async () => response({document:metadata(), source_unit:unit, text:''});
    await documents.openArticle(DOC, 2);
    const html = element('#articleContent').innerHTML;
    const status = html.match(/<p role="status">([^<]+)<\/p>/)?.[1] || '';
    assert.match(status, guidance);
    assert.match(status, /未纳入索引/);
    assert.match(html, /&lt;原值&gt; -2 -8 -6/);
    assert.ok(html.includes(`href="/documents/${DOC}/file#page=2"`));
    assert.doesNotMatch(html, /<原值>|<mark/);
  });
}

await check('previously indexed PDF review pages keep their readable citation and review status', async () => {
  const documents = await setupDocuments();
  const unit = {kind:'page', quality:'review', reason:'replacement_character'};
  const text = 'A recorded amount is �19.';
  fetchHandler = async () => response({document:metadata(), source_unit:unit, text});
  await documents.openArticle(DOC, 2, citation('recorded amount', 1, 2));
  const html = element('#articleContent').innerHTML;
  assert.match(html, /提取结果需要复核/);
  assert.doesNotMatch(html, /未纳入索引/);
  assert.equal(mark().textContent, 'recorded amount');
});

await check('XLSX shows the native sheet range and never gives review text a highlighted citation',async()=>{
  const documents = await setupDocuments();
  const doc = {...metadata(),status:'needs_review',queryable:false};
  doc.metadata.source_format = 'xlsx';
  doc.summary.original_filename = 'readings.xlsx';
  const unit = {kind:'table',label:'工作表「年度」 C2',quality:'review',preview_text:'待复核 <原始数值> 24'};
  fetchHandler = async () => response({document:doc,source_unit:unit,text:''});
  await documents.openArticle(DOC,1);
  const html = element('#articleContent').innerHTML;
  assert.match(html,/工作表.*C2/);
  assert.match(html,/待复核 &lt;原始数值&gt; 24/);
  assert.match(html,/下载原件/);
  assert.doesNotMatch(html,/#page=|<mark/);
});

console.log(JSON.stringify({tests:results.length,passed:results.filter(item=>item.passed).length,
  failed:results.filter(item=>!item.passed).length,mode:'controlled_fetch_light_dom_real_modules_no_browser_layout',
  controlled_fetch_calls:controlledFetchCalls,results},null,2));
