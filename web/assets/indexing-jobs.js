import {$, esc, toast} from './ui.js';
import {api, jsonPost} from './http.js';

// The receipt survives a reload; document content and credentials never enter storage.
const STORAGE_KEY = 'zhiyuan-index-requests-v1';
const UPLOAD_STORAGE_KEY = 'zhiyuan-upload-requests-v1', MAX_UPLOAD_REQUESTS = 100;
const POLL_MS = 5000, MAX_POLLS = 60;
const terminal = new Set(['succeeded', 'failed', 'interrupted', 'cancelled']);
const labels = {queued:'等待执行', running:'正在建立索引', succeeded:'已完成', failed:'失败', interrupted:'执行中断 · 结果未确认', cancelled:'已取消索引'};
let enabled = false, worker = null, loading = false, error = '', storageError = '';
let durableImports = false, receiptsAvailable = false, lastUploadRequestId = null, configured = false;
let sequence = 0, timer = null, pollsLeft = 0, paused = false;
let jobs = new Map(), requests = new Map(), issues = new Map();
let uploads = new Map(), uploadRequests = new Set(), uploadIssues = new Map();
const uncertainUploads = new Set(), deletedUploads = new Set(), observedUploads = new Set();
const pending = new Set(), uncertainActions = new Set(), observedTerminals = new Set();
let hooks = {};
function uuid(value) {
  if (typeof value !== 'string' || !/^(?:[a-f\d]{32}|[a-f\d]{8}(?:-[a-f\d]{4}){3}-[a-f\d]{12})$/i.test(value)) return null;
  return value.replaceAll('-', '').toLowerCase();
}
function restoreRequests() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(STORAGE_KEY) || '[]');
    if (Array.isArray(saved)) for (const pair of saved) {
      if (Array.isArray(pair) && pair.length === 2 && uuid(pair[0]) && uuid(pair[1])) requests.set(uuid(pair[0]), uuid(pair[1]));
    }
  } catch { storageError = '浏览器未能恢复任务 ID；可刷新任务列表核对服务端记录。'; }
}
function persistRequests() {
  try { sessionStorage.setItem(STORAGE_KEY, JSON.stringify([...requests])); }
  catch { storageError = '浏览器无法保存任务 ID。刷新前请记下下方任务 ID，以免重复提交。'; }
}
function restoreUploads() {
  try {
    const saved = JSON.parse(sessionStorage.getItem(UPLOAD_STORAGE_KEY) || '[]');
    if (Array.isArray(saved)) uploadRequests = new Set(saved.slice(-MAX_UPLOAD_REQUESTS).map(uuid).filter(Boolean));
  } catch { storageError = '浏览器未能恢复上传请求 ID；请刷新上传回执核对服务端记录。'; }
}
function rememberUpload(id, {strict = false} = {}) {
  const next = new Set(uploadRequests); next.delete(id); next.add(id);
  const bounded = new Set([...next].slice(-MAX_UPLOAD_REQUESTS));
  try { sessionStorage.setItem(UPLOAD_STORAGE_KEY, JSON.stringify([...bounded])); }
  catch {
    storageError = '浏览器无法保存上传请求 ID。为避免丢失回执，本次未开始新的上传。'; changed();
    if (strict) throw new Error(storageError);
    return false;
  }
  uploadRequests = bounded; return true;
}
function canReadUploads() { return durableImports || receiptsAvailable || uploadRequests.size > 0; }
function liveUpload(receipt) {
  return durableImports && (receipt.upload_state === 'receiving' || ['pending','publishing'].includes(receipt.dispatch_state));
}
export function state() {
  return {enabled, worker, loading, error, paused, pollsLeft, items:[...jobs.values()], requests:new Map(requests),
    durableImports, receiptsAvailable, uploads:[...uploads.values()], uploadRequests:new Set(uploadRequests), uploadIssues:new Map(uploadIssues), lastUploadRequestId,
    active: pending.size > 0 || durableImports && uncertainUploads.size > 0 || [...uploads.values()].some(liveUpload)
      || enabled && (uncertainActions.size > 0 || worker?.state === 'working' || [...jobs.values()].some(job => ['queued','running'].includes(job.state)))};
}
function changed() { render(); hooks.changed?.(); }
function stopTimer() { if (timer !== null) clearTimeout(timer); timer = null; }
function wantsPoll() {
  return state().active || enabled && [...requests.values()].some(id => !jobs.has(id))
    || [...uploadRequests].some(id => !uploads.has(id) && !deletedUploads.has(id));
}
function schedule() {
  stopTimer();
  if ((!enabled && !canReadUploads()) || error || loading || pending.size || document.hidden || !wantsPoll()) return;
  // 轮询只读取既有任务和上传回执；次数耗尽只是暂停页面刷新，不会停止后台任务或自动重试。
  if (pollsLeft <= 0) { paused = true; render(); return; }
  timer = setTimeout(() => { timer = null; pollsLeft--; void refreshJobs({manual:false}); }, POLL_MS);
}
export function configureJobs(info) {
  // A failed document request does not revoke the independently discovered capability.
  if (!info) return;
  const next = info.enabled === true;
  const nextDurable = next && info.durable_imports === true, nextReceipts = info.upload_receipts_available === true;
  if (configured && next === enabled && nextDurable === durableImports && nextReceipts === receiptsAvailable) return;
  configured = true;
  enabled = next; durableImports = nextDurable; receiptsAvailable = nextReceipts;
  sequence++; loading = false; stopTimer(); worker = info;
  if (enabled || canReadUploads()) void refreshJobs();
  changed();
}
function documentId(job) { return job.payload?.document_ids?.length === 1 ? uuid(job.payload.document_ids[0]) : null; }
function newestForDocument(ident) {
  const mapped = requests.get(ident);
  if (mapped) return jobs.get(mapped) || {job_id:mapped, state:'unconfirmed'};
  return [...jobs.values()].filter(job => documentId(job) === ident)
    .sort((a,b) => String(b.created_at).localeCompare(String(a.created_at)))[0];
}
function accept(job) {
  const id = uuid(job?.job_id);
  if (!id) throw new Error('服务返回的任务 ID 无效，请刷新核对。');
  // 列表与单条回执可能交错返回，按服务端更新时间拒绝同一任务的旧状态，避免 UI 倒退。
  if (jobs.has(id) && String(jobs.get(id).updated_at) > String(job.updated_at)) return false;
  jobs.set(id, {...job, job_id:id}); issues.delete(id); uncertainActions.delete(id);
  if (['succeeded','cancelled'].includes(job.state)) {
    for (const [doc, request] of requests) if (request === id) requests.delete(doc);
    persistRequests();
  }
  if (!terminal.has(job.state)) return false;
  const marker = `${id}:${job.state}:${job.attempts}:${job.updated_at}`;
  if (observedTerminals.has(marker)) return false;
  observedTerminals.add(marker);
  return true;
}
function acceptUpload(receipt, expectedId = null) {
  const id = uuid(receipt?.request_id), doc = uuid(receipt?.document_id), jobId = uuid(receipt?.job_id);
  const uploadStates = ['receiving','parsed','needs_review','failed','interrupted','deleted'];
  const dispatchStates = ['not_ready','pending','publishing','accepted','uncertain','blocked','deleted'];
  if (!id || !doc || !jobId || expectedId && id !== expectedId || receipt.policy_version !== 1
      || !uploadStates.includes(receipt.upload_state) || !dispatchStates.includes(receipt.dispatch_state)
      || !['receiving','needs_review','parse_failed','upload_interrupted','pending','publishing','published','dispatch_uncertain','deleted'].includes(receipt.state)
      || !['present','missing','unavailable','conflict'].includes(receipt.job_lookup)) {
    throw new Error('上传回执与请求不一致，请保留原请求 ID 刷新核对。');
  }
  if (receipt.job && (uuid(receipt.job.job_id) !== jobId || documentId(receipt.job) !== doc)) {
    throw new Error('上传回执中的任务身份不一致，请刷新核对。');
  }
  if (receipt.dispatch_state === 'accepted' && (!receipt.job || receipt.job_lookup !== 'present')) {
    throw new Error('任务接受记录不完整，请刷新核对。');
  }
  const previous = uploads.get(id);
  if (previous && String(previous.updated_at) > String(receipt.updated_at)) return false;
  uploads.set(id, {...receipt, request_id:id, job_id:jobId}); uploadIssues.delete(id); uncertainUploads.delete(id);
  if (receipt.upload_state === 'deleted') deletedUploads.add(id);
  // completed 表示发现了需要刷新界面的状态变化，解析或投递变化也算，不能当作索引成功标志。
  let completed = receipt.job && receipt.upload_state !== 'deleted' ? accept(receipt.job) : false;
  const marker = `${id}:${receipt.upload_state}:${receipt.dispatch_state}:${receipt.updated_at}`;
  if (!observedUploads.has(marker)) { observedUploads.add(marker); completed = true; }
  return completed;
}
function uploadReadFailure(id, failure) {
  if (failure.status === 410 && failure.code === 'DOCUMENT_DELETED') {
    deletedUploads.add(id); uncertainUploads.delete(id);
    uploadIssues.set(id, '文档已删除；此上传请求 ID 不可再次使用。'); return;
  }
  if (deletedUploads.has(id)) return;
  uploadIssues.set(id, failure.status === 404
    ? '尚未查到上传回执；原请求仍可能正在到达。请再次刷新，或明确选择原文件后使用同一请求 ID 重放。不会自动新建上传。'
    : '上传回执未确认：' + failure.message);
  if (failure.status !== 404) error = '部分上传回执未确认，请手动刷新。';
}
// 回执是历史记录；状态变化后还要刷新当前文档与检索状态，不能直接据旧任务结果放开查询。
async function refreshCurrent(needed) {
  if (!needed) return;
  try { await hooks.refreshCurrent?.(); }
  catch { error = '任务状态已更新，但文档与检索状态未刷新。请手动刷新。'; changed(); }
}
export async function refreshJobs({manual = true} = {}) {
  if ((!enabled && !canReadUploads()) || pending.size || (!manual && loading)) return;
  stopTimer();
  if (manual) { pollsLeft = MAX_POLLS; paused = false; }
  const mine = ++sequence; loading = true; error = ''; changed();
  let completed = false;
  try {
    const results = await Promise.allSettled([
      enabled ? api('/jobs?limit=100&offset=0&newest_first=true') : Promise.resolve(null),
      canReadUploads() ? api('/upload-requests?limit=100&offset=0&newest_first=true') : Promise.resolve(null),
    ]);
    if (mine !== sequence) return;
    if (results[0].status === 'rejected') error = '任务刷新失败：' + results[0].reason.message;
    else if (results[0].value) {
      const listing = results[0].value;
      const listed = new Map(listing.items.map(job => [uuid(job.job_id),job]));
      // 列表分页可能漏掉已知任务，继续按保存的 ID 查询单条回执；不在刷新中重新提交任务。
      const missing = new Set([...requests.values(), ...uncertainActions, ...[...jobs.values()].filter(job => !terminal.has(job.state)).map(job => job.job_id)]);
      if (uuid(listing.worker?.active_job_id)) missing.add(uuid(listing.worker.active_job_id));
      for (const id of listed.keys()) missing.delete(id);
      const extra = await Promise.all([...missing].map(async id => {
        try { return {id, job:await api('/jobs/' + id)}; }
        catch (failure) { return {id, failure}; }
      }));
      if (mine !== sequence) return;
      worker = listing.worker;
      jobs = new Map([...jobs].filter(([id]) => listed.has(id) || missing.has(id)));
      for (const job of listed.values()) completed = accept(job) || completed;
      for (const item of extra) {
        if (item.job) completed = accept(item.job) || completed;
        else {
          issues.set(item.id, item.failure.status === 404
            ? '尚未查到此任务；不能确认先前提交是否完成。可再次刷新，或确认后使用原任务 ID 重新提交。'
            : '任务状态未确认：' + item.failure.message);
          if (item.failure.status !== 404) error = '部分任务状态未确认，请手动刷新。';
        }
      }
    }
    if (results[1].status === 'rejected') error = '上传回执刷新失败：' + results[1].reason.message;
    else if (results[1].value) {
      const listing = results[1].value;
      const listed = new Map(listing.items.map(receipt => [uuid(receipt.request_id),receipt]));
      const missing = new Set([...uploadRequests, ...uncertainUploads,
        ...[...uploads.values()].filter(liveUpload).map(receipt => receipt.request_id)]);
      for (const id of listed.keys()) missing.delete(id);
      const extra = await Promise.all([...missing].map(async id => {
        try { return {id, receipt:await api('/upload-requests/' + id)}; }
        catch (failure) { return {id, failure}; }
      }));
      if (mine !== sequence) return;
      uploads = new Map([...uploads].filter(([id]) => listed.has(id) || missing.has(id)));
      for (const receipt of listed.values()) completed = acceptUpload(receipt) || completed;
      for (const item of extra) {
        if (item.receipt) completed = acceptUpload(item.receipt, item.id) || completed;
        else uploadReadFailure(item.id, item.failure);
      }
    }
  } catch (failure) { if (mine === sequence) error = '任务刷新失败：' + failure.message; }
  finally {
    if (mine === sequence) { loading = false; changed(); schedule(); await refreshCurrent(completed); }
  }
}
function begin(id) { sequence++; loading = false; stopTimer(); pending.add(id); issues.delete(id); error = ''; changed(); }
async function finish(id, completed) {
  // Also reject reads started while the mutation was pending.
  sequence++; loading = false; pending.delete(id); pollsLeft = MAX_POLLS; paused = false; changed(); schedule();
  await refreshCurrent(completed);
}
export async function uploadImport(body, {requestId = null, confirmed = false} = {}) {
  const replay = requestId !== null;
  const id = replay ? uuid(requestId) : uuid(crypto.randomUUID());
  if (!id) throw new Error('上传请求 ID 无效。');
  if ((!replay && !durableImports) || pending.size) return null;
  if (hooks.canSubmit && !hooks.canSubmit()) return null;
  if (deletedUploads.has(id)) { toast('文档已删除；此上传请求 ID 不可再次使用。'); return null; }
  if (replay && uploads.has(id)) { toast('已找到原上传回执；不会重新解析或重试索引。'); return uploads.get(id); }
  if (replay && !uploadRequests.has(id)) throw new Error('请先恢复或核对原上传请求 ID。');
  if (!confirmed && !hooks.confirm?.(replay ? '使用原上传请求 ID 重放此文件 ' : '上传此文件 ')) return null;
  // 发文件前先保存请求 UUID；响应丢失后才能核对原请求，保存失败时不能开始新上传。
  rememberUpload(id, {strict:true}); lastUploadRequestId = id;
  body.set('request_id', id); uploadIssues.delete(id); begin('upload:' + id);
  let completed = false;
  try {
    const receipt = await api('/document-imports', {method:'POST', body});
    completed = acceptUpload(receipt, id); return uploads.get(id);
  } catch (failure) {
    if (failure.status === 410 && failure.code === 'DOCUMENT_DELETED') deletedUploads.add(id);
    uploadIssues.set(id, failure.status === 410 ? '文档已删除；原上传请求 ID 不可再次使用。'
      : '上传结果未确认：' + failure.message + ' 正在用原请求 ID 查询回执。');
    try {
      // POST 结果未知时仅查询原回执，查不到也不自动重传文件或生成新的请求 ID。
      const receipt = await api('/upload-requests/' + id);
      completed = acceptUpload(receipt, id);
      if (failure.code === 'UPLOAD_REQUEST_CONFLICT') {
        uploadIssues.set(id, '所选文件或字段与原请求不一致；当前显示原请求回执，本次未重新上传。');
        return null;
      }
      return uploads.get(id);
    } catch (checkFailure) { uploadReadFailure(id, checkFailure); return null; }
  } finally { await finish('upload:' + id, completed); }
}
function canDispatch(receipt) {
  return durableImports && receipt?.upload_state === 'parsed' && receipt.dispatch_state === 'uncertain'
    && receipt.state !== 'published' && receipt.job_lookup === 'missing' && !receipt.job
    && !deletedUploads.has(receipt.request_id) && !uploadIssues.has(receipt.request_id);
}
export async function dispatchUpload(rawId) {
  const id = uuid(rawId), receipt = uploads.get(id);
  if (!canDispatch(receipt) || pending.size || uncertainUploads.has(id)) return null;
  if (hooks.canSubmit && !hooks.canSubmit()) return null;
  if (!hooks.confirm?.('先前索引可能已经执行，任务历史可能缺失。确认重新投递此上传的索引意图')) return null;
  rememberUpload(id, {strict:true}); begin('dispatch:' + id); uploadIssues.delete(id);
  let completed = false;
  try {
    const result = await api(`/upload-requests/${id}/dispatch`, jsonPost({confirm_uncertain:true}));
    completed = acceptUpload(result, id); return uploads.get(id);
  } catch (failure) {
    uncertainUploads.add(id);
    uploadIssues.set(id, '投递结果未确认：' + failure.message + ' 请先刷新回执；不会自动再次投递。');
    if (failure.status === 410 && failure.code === 'DOCUMENT_DELETED') { deletedUploads.add(id); uncertainUploads.delete(id); }
    return null;
  } finally { await finish('dispatch:' + id, completed); }
}
export async function enqueueIndex(document, {confirmed = false} = {}) {
  const ident = uuid(document);
  if (!enabled || !ident || pending.size) return null;
  if (hooks.canSubmit && !hooks.canSubmit()) { toast('正在处理文档，请完成当前操作后再提交索引任务。'); return null; }
  if ([...uploads.values()].some(receipt => uuid(receipt.document_id) === ident
      && !['deleted','failed','interrupted'].includes(receipt.upload_state) && receipt.dispatch_state !== 'accepted')) {
    toast('此文档已有持久上传意图，请先在上传回执中核对；不会另建索引任务。'); return null;
  }
  const previous = newestForDocument(ident);
  if (previous && ['queued','running','failed','interrupted'].includes(previous.state)) {
    toast('此文档已有任务，请在索引任务中查看状态或手动重试。'); return previous;
  }
  if (!confirmed && !hooks.confirm?.('为此文档提交索引任务')) return null;
  const id = previous?.state === 'unconfirmed' ? previous.job_id : uuid(crypto.randomUUID());
  requests.set(ident, id); persistRequests(); begin(id);
  let completed = false;
  try {
    const job = await api(`/documents/${ident}/index-jobs`, jsonPost({request_id:id}));
    if (uuid(job.job_id) !== id || documentId(job) !== ident) throw new Error('任务回执与请求不一致，请用原任务 ID 刷新核对。');
    completed = accept(job); return job;
  } catch (failure) {
    issues.set(id, '提交结果未确认：' + failure.message + ' 请刷新核对；再次提交会沿用原任务 ID。');
    return null;
  } finally { await finish(id, completed); }
}
export async function cancelJob(rawId) {
  const id = uuid(rawId), job = jobs.get(id);
  if (!enabled || pending.size || uncertainActions.has(id) || job?.state !== 'queued') return;
  if (documentId(job)) { requests.set(documentId(job), id); persistRequests(); }
  begin(id); let completed = false;
  try { completed = accept(await api(`/jobs/${id}/cancel`, jsonPost({}))); }
  catch (failure) { uncertainActions.add(id); issues.set(id, '取消结果未确认：' + failure.message + ' 请刷新核对；运行中的任务不能取消。'); }
  finally { await finish(id, completed); }
}
export async function retryJob(rawId) {
  const id = uuid(rawId), job = jobs.get(id);
  if (!enabled || pending.size || uncertainActions.has(id) || !['failed','interrupted'].includes(job?.state) || job.payload_error || job.attempts >= job.max_attempts) return;
  if (hooks.canSubmit && !hooks.canSubmit()) { toast('正在处理文档，请完成当前操作后再重试索引任务。'); return; }
  const action = job.state === 'interrupted' ? '上次执行中断，索引可能已提交。再次执行此任务' : '重试失败的索引任务';
  if (!hooks.confirm?.(action)) return;
  if (documentId(job)) { requests.set(documentId(job), id); persistRequests(); }
  begin(id); let completed = false;
  try { completed = accept(await api(`/jobs/${id}/retry`, jsonPost({}))); }
  catch (failure) { uncertainActions.add(id); issues.set(id, '重试结果未确认：' + failure.message + ' 请先刷新核对，不会自动再次执行。'); }
  finally { await finish(id, completed); }
}
export function uploadMessage(receipt) {
  if (!receipt) return '上传结果未确认，请用原请求 ID 查询回执。';
  if (receipt.upload_state === 'deleted') return '文档已删除；此上传请求 ID 不可再次使用，也不会重新创建文档。';
  if (receipt.upload_state === 'failed' || receipt.upload_state === 'interrupted') return '上传解析失败或中断，不会自动重新解析。需要重新上传时，请明确开始一次使用新请求 ID 的上传。';
  if (receipt.upload_state === 'needs_review') return '原件已保存，暂无可索引正文。请打开知识库中的文档核对来源。';
  if (receipt.upload_state === 'receiving') return '上传已登记，解析尚未完成；尚未建立索引。请刷新回执核对。';
  if (receipt.dispatch_state === 'blocked') return '文件已解析保留，但索引投递被阻止。任务历史缺失或不一致，请维护者核对；不会自动另建任务。';
  if (receipt.dispatch_state === 'uncertain') return '文件已解析，索引意图已暂停等待确认。先前索引可能已执行、任务历史可能缺失；不会自动再次投递。';
  if (['pending','publishing'].includes(receipt.dispatch_state)) return durableImports
    ? '文件已解析保存，索引意图已提交，正在等待服务端投递；尚未确认索引任务完成。无需页面再次提交。'
    : '文件已解析保存，存在尚未投递的索引意图。后台投递未启用，当前不会自动执行。';
  if (receipt.dispatch_state === 'accepted') return '文件已解析，索引任务已接受。任务接受不等于索引完成；请核对下方任务及当前文档、检索状态。';
  return '上传回执已记录，请刷新核对解析和索引状态。';
}
function renderUploads() {
  const panel = $('#uploadRequestsPanel'), list = $('#uploadRequestsList');
  if (!panel || !list) return;
  panel.hidden = !canReadUploads() && uploads.size === 0;
  if (panel.hidden) return;
  const disabled = pending.size ? 'disabled' : '';
  const unknown = [...uploadRequests].filter(id => !uploads.has(id));
  list.innerHTML = unknown.map(id => `<article class="index-job" data-upload-request="${id}" data-upload-state="${deletedUploads.has(id) ? 'deleted' : 'unknown'}"><div class="index-job-summary"><strong>${deletedUploads.has(id) ? '上传已删除' : '上传回执未确认'}</strong><p>${esc(uploadIssues.get(id) || '正在查询原请求；刷新或重新打开页面只读取回执，不会重新上传。')}</p><p>上传请求 ID：${id}</p></div><div class="index-job-actions"><button type="button" class="text-button" data-upload-reconcile="${id}" ${disabled}>刷新回执</button>${deletedUploads.has(id) ? '' : `<button type="button" class="secondary-button" data-upload-replay="${id}" ${disabled}>选择原文件，以原 ID 重放</button>`}</div></article>`).join('')
    + [...uploads.values()].sort((a,b) => String(b.created_at).localeCompare(String(a.created_at))).map(receipt => {
      const id = receipt.request_id;
      const title = ({receiving:'已登记 · 解析中',needs_review:'原件已保存 · 待复核',failed:'解析失败',interrupted:'上传中断',deleted:'已删除'})[receipt.upload_state]
        || ({pending:'已解析 · 等待投递',publishing:'已解析 · 投递中',accepted:'已解析 · 任务已接受',uncertain:'已解析 · 投递待确认',blocked:'已解析 · 投递被阻止'})[receipt.dispatch_state] || '上传状态待确认';
      const dispatch = canDispatch(receipt) && !uncertainUploads.has(id)
        ? `<button type="button" class="secondary-button" data-upload-dispatch="${id}" ${disabled}>确认风险并投递</button>` : '';
      const fresh = ['failed','interrupted'].includes(receipt.upload_state)
        ? `<button type="button" class="secondary-button" data-upload-new="${id}" ${disabled}>开始一次新上传</button>` : '';
      return `<article class="index-job" data-upload-request="${id}" data-upload-state="${esc(receipt.upload_state)}" data-upload-dispatch-state="${esc(receipt.dispatch_state)}"><div class="index-job-summary"><strong>${esc(title)}</strong><p>${esc(uploadMessage(receipt))}${receipt.error_code ? ' [' + esc(receipt.error_code) + ']' : ''}</p>${uploadIssues.has(id) ? `<p class="state-error">${esc(uploadIssues.get(id))}</p>` : ''}<details><summary>上传、文档与任务 ID</summary><p>上传请求 ID：${id}<br>文档 ID：${esc(receipt.document_id)}<br>索引任务 ID：${receipt.job_id}</p></details></div>${dispatch || fresh}</article>`;
    }).join('') || '<p class="empty-state">暂无持久上传回执。</p>';
}
function render() {
  const panel = $('#indexJobsPanel');
  if (!panel) return;
  panel.hidden = !enabled && !canReadUploads() && uploads.size === 0;
  if (panel.hidden) return;
  $('#indexJobsTitle').textContent = canReadUploads() ? '上传回执与索引任务' : '索引任务';
  if ($('#indexJobsDescription')) $('#indexJobsDescription').textContent = !enabled
    ? '后台任务未启用。这里只读核对已有上传和任务历史，不会自动投递或重试。'
    : '上传回执、任务接受和索引完成分别记录。刷新只查询状态，不会自动重放。';
  $('#refreshIndexJobs').disabled = loading || pending.size > 0;
  const workerLabels = {idle:'空闲', working:'执行中', failed:'后台执行器失败', stopped:'已停止', not_started:'尚未启动'};
  $('#indexJobsStatus').textContent = error || (loading ? '正在刷新任务状态…' : paused ? '自动刷新已暂停；点击刷新可继续。'
    : !enabled ? '后台执行未启用；正在显示只读历史回执。'
    : `本地任务服务：${workerLabels[worker?.state] || '状态未确认'}${worker?.error_code ? ' [' + worker.error_code + ']' : ''}。`);
  $('#indexJobsStatus').dataset.state = error || worker?.state === 'failed' ? 'error' : 'info';
  $('#indexJobsStorage').textContent = storageError;
  renderUploads();
  const rows = [...jobs.values()].sort((a,b) => String(b.created_at).localeCompare(String(a.created_at)));
  const unknown = enabled ? [...requests].filter(([,id]) => !jobs.has(id)) : [];
  $('#indexJobsList').innerHTML = unknown.map(([doc,id]) => `<article class="index-job"><div class="index-job-summary"><strong>提交结果未确认</strong><p>${esc(issues.get(id) || '正在核对先前任务；刷新页面不会自动提交。')}</p><p>任务 ID：${id}<br>文档 ID：${doc}</p></div><button type="button" class="secondary-button" data-job-resubmit="${doc}" ${pending.size ? 'disabled' : ''}>确认并重新提交</button></article>`).join('')
    + rows.map(job => {
      const id = job.job_id, failed = ['failed','interrupted'].includes(job.state), disabled = pending.size || uncertainActions.has(id) ? 'disabled' : '';
      const action = !enabled ? '' : job.state === 'queued' ? `<button type="button" class="text-button" data-job-cancel="${id}" ${disabled}>取消索引</button>`
        : failed && !job.payload_error && job.attempts < job.max_attempts ? `<button type="button" class="secondary-button" data-job-retry="${id}" ${disabled}>确认并重试</button>` : '';
      return `<article class="index-job"><div class="index-job-summary"><strong class="${failed ? 'state-error' : ''}">${esc(labels[job.state] || job.state)}</strong><span class="count-badge">执行 ${esc(job.attempts)} / ${esc(job.max_attempts)}</span><p>${job.state === 'running' ? '已开始执行，不能取消。' : job.error_code === 'VECTOR_INDEX_PRESERVED' ? '已保留原向量索引。请在检索管理中显式重建以纳入文档。' : job.state === 'interrupted' ? '索引可能已提交。请核对当前检索状态后决定是否重试。' : job.state === 'cancelled' ? '仅取消索引，原文件 仍保留。' : job.state === 'succeeded' ? '这是任务完成记录；当前可检索状态以文档及检索状态为准。' : failed && job.attempts >= job.max_attempts ? '已达到执行次数上限。' : ''}${job.error_code ? ' [' + esc(job.error_code) + ']' : ''}</p>${job.result_error ? `<p class="state-error">任务结果记录损坏 [${esc(job.result_error)}]；请刷新当前文档及检索状态核对。</p>` : ''}${job.payload_error ? `<p class="state-error">任务参数不可用 [${esc(job.payload_error)}]，无法重试。</p>` : ''}${issues.has(id) ? `<p class="state-error">${esc(issues.get(id))}</p>` : ''}<details><summary>任务与文档 ID</summary><p>任务 ID：${id}<br>文档 ID：${esc((job.payload?.document_ids || []).join(', '))}${job.result?.index_id ? '<br>完成时的索引 ID（历史）：' + esc(job.result.index_id) : ''}</p></details></div>${action}</article>`;
    }).join('') || '<p class="empty-state">暂无索引任务。</p>';
}
export function initIndexJobs(callbacks) {
  hooks = callbacks; restoreRequests(); restoreUploads();
  $('#refreshIndexJobs')?.addEventListener('click', () => refreshJobs());
  document.addEventListener('visibilitychange', () => { if (document.hidden) stopTimer(); else schedule(); });
  document.addEventListener('click', event => {
    const button = event.target.closest('button');
    if (!button || button.disabled) return;
    if (button.dataset.jobCancel) void cancelJob(button.dataset.jobCancel);
    if (button.dataset.jobRetry) void retryJob(button.dataset.jobRetry);
    if (button.dataset.jobResubmit) void enqueueIndex(button.dataset.jobResubmit);
    if (button.dataset.uploadReconcile) void refreshJobs();
    if (button.dataset.uploadReplay && !pending.size && !deletedUploads.has(button.dataset.uploadReplay)) hooks.replayUpload?.(button.dataset.uploadReplay);
    if (button.dataset.uploadNew && !pending.size) hooks.replayUpload?.(null);
    if (button.dataset.uploadDispatch) void dispatchUpload(button.dataset.uploadDispatch).catch(failure => toast(failure.message));
  });
  render();
}
