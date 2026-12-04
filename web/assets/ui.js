const paths={grid:'M3 3h7v7H3zM14 3h7v7h-7zM3 14h7v7H3zM14 14h7v7h-7z',book:'M12 5c-3-2-7-2-10-1v15c3-1 7-1 10 1 3-2 7-2 10-1V4c-3-1-7-1-10 1Zm0 0v15',bookmark:'M6 3h12v18l-6-4-6 4Z',history:'M3 11a9 9 0 1 1 2 7M3 4v7h7M12 7v5l3 2',sparkles:'m12 3 2.5 6.5L21 12l-6.5 2.5L12 21l-2.5-6.5L3 12l6.5-2.5ZM20 2v4M18 4h4',layers:'m12 2 10 5-10 5L2 7Zm-10 10 10 5 10-5M2 17l10 5 10-5',shield:'m12 2 8 3v6c0 5-4 9-8 11-4-2-8-6-8-11V5Zm-4 10 3 3 5-6',help:'M9 9a3 3 0 1 1 5 2c-1 1-2 1-2 3M12 17h.01M22 12A10 10 0 1 1 2 12a10 10 0 0 1 20 0',settings:'M9 3h6l1 3 3 1 2 5-2 5-3 1-1 3H9l-1-3-3-1-2-5 2-5 3-1Zm6 9a3 3 0 1 1-6 0 3 3 0 0 1 6 0',search:'m21 21-5-5M18 10a8 8 0 1 1-16 0 8 8 0 0 1 16 0',upload:'M12 16V3m-5 5 5-5 5 5M4 15v6h16v-6','arrow-right':'M4 12h16m-6-6 6 6-6 6','arrow-up-right':'M5 19 19 5M5 5h14v14',code:'m8 5-6 7 6 7m8-14 6 7-6 7m-3-17-2 20',activity:'M2 12h4l4-9 4 18 4-9h4',link:'M10 13a5 5 0 0 0 7 0l4-4a5 5 0 0 0-7-7l-2 2m2 7a5 5 0 0 0-7 0l-4 4a5 5 0 0 0 7 7l2-2',chart:'M4 20h16M7 16V9m5 7V4m5 12v-5',database:'M21 5c0 2-4 3-9 3S3 7 3 5s4-3 9-3 9 1 9 3Zm0 0v14c0 2-4 3-9 3s-9-1-9-3V5m0 7c0 2 4 3 9 3s9-1 9-3',bulb:'M9 18h6m-5 3h4M8 15a7 7 0 1 1 8 0l-1 3H9Z',sort:'M4 5h16M4 12h11M4 19h6',file:'M5 2h9l5 5v15H5Zm9 0v6h5M8 12h8M8 16h6',x:'m6 6 12 12M6 18 18 6',chevrons:'m8 8 4-4 4 4m-8 8 4 4 4-4',menu:'M3 6h18M3 12h18M3 18h18',check:'m4 12 5 5L20 6',trash:'M3 6h18M9 6V3h6v3M5 6l1 15h12l1-15M10 10v7m4-7v7',download:'M12 3v13m-5-5 5 5 5-5M4 16v5h16v-5',folder:'M3 5h7l2 3h9v12H3Z',clock:'M12 7v5l3 2M22 12A10 10 0 1 1 2 12a10 10 0 0 1 20 0'};
// Served from the same local origin. Browser demo documents are intentionally not loaded.
export const $ = s => document.querySelector(s);
export const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
export const icon = name => `<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="${paths[name] || paths.file}"/></svg>`;

export function decorateIcons() {
  document.querySelectorAll('[data-icon]').forEach(element => element.innerHTML = icon(element.dataset.icon));
}
let toastTimer;
export function toast(message) {
  $('#toast').textContent = message;
  $('#toast').hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => $('#toast').hidden = true, 4500);
}
export function safeUrl(value) {
  try {
    const url = new URL(value);
    return ['http:', 'https:'].includes(url.protocol) && !url.username && !url.password ? url.href : '';
  } catch { return ''; }
}
export function isStructuredDocument(doc) {
  const format = doc?.metadata?.source_format || doc?.source_format;
  const filename = doc?.summary?.original_filename || doc?.original_filename || '';
  return format ? format !== 'pdf' : Boolean(filename && !/\.pdf$/i.test(filename));
}
export function docTitle(doc) { return doc.metadata?.title || doc.summary.original_filename; }

// 这里只持久化明确允许的收藏与问题文本；模型配置/Key 不进入该对象。
const STORE = 'zhiyuan-api-ui-v1';
let preferences = {favorites: [], history: []};
try {
  const value = JSON.parse(localStorage.getItem(STORE) || 'null');
  if (value && Array.isArray(value.favorites) && Array.isArray(value.history)) preferences = value;
} catch {}
function savePreferences() {
  try { localStorage.setItem(STORE, JSON.stringify(preferences)); }
  catch { toast('浏览器记录未保存；服务端文档 不受影响。'); }
}
export const history = () => preferences.history;
export function removeFavorite(ident) {
  preferences.favorites = preferences.favorites.filter(value => value !== ident);
  savePreferences();
}
export function rememberQuestion(question) {
  preferences.history = [{question, time: new Date().toISOString()},
    ...preferences.history.filter(item => item.question !== question)].slice(0, 40);
  savePreferences();
}
export function clearHistory() { preferences.history = []; savePreferences(); }
