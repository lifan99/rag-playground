export const localHttp = ['http:', 'https:'].includes(location.protocol) && ['localhost', '127.0.0.1', '[::1]'].includes(location.hostname);

export async function api(path, options = {}) {
  if (!localHttp) throw new Error('请从 http://127.0.0.1:8765 打开本地服务页面。');
  // 取消或超时只停止浏览器等待，不能证明服务端已停止；响应能否更新 UI 仍由各模块的请求序号决定。
  const controller = new AbortController(), timer = setTimeout(() => controller.abort(), 70000);
  const cancel = () => controller.abort();
  if (options.signal?.aborted) controller.abort();
  options.signal?.addEventListener('abort', cancel, {once:true});
  try {
    const response = await fetch(path, {...options, signal: controller.signal});
    const body = await response.json();
    if (!response.ok) { const error = new Error(body.error?.message || '服务请求失败。'); error.code = body.error?.code; error.documentId = body.document_id; error.status = response.status; error.traceId = response.headers.get('X-Trace-ID'); error.agent = body.agent; throw error; }
    return body;
  } catch (error) {
    if (error.name === 'AbortError') throw new Error('请求等待已停止，结果未确认。请刷新相关状态，不要自动重放请求。');
    if (error instanceof TypeError || error instanceof SyntaxError) throw new Error('本地服务未连接或响应无法读取。请检查服务并手动重试；本次结果未确认。');
    throw error;
  } finally { clearTimeout(timer); options.signal?.removeEventListener('abort', cancel); }
}
export const jsonPost = body => ({method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
