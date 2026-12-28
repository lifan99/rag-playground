"use strict";

const byId = id => document.getElementById(id);
const main = byId("main");
const question = byId("question");
const messages = byId("messages");
const turns = byId("turns");
const sourcePanel = byId("source-panel");
const mobileSource = window.matchMedia("(max-width: 999px)");
const historyPanel = byId("history");
const historyList = byId("history-list");
const confirmation = byId("confirmation");
const sessionKey = "rag-demo.health.current";
const legacySessionKey = "zhiwei.health.current";
const initialPlaceholder = question.placeholder;
let conversationId = null;
let request = null;
let historyRequest = null;
let source = null;
let toastTimer;
let loading = true;

function element(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  return node;
}

function icon(id) {
  const svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
  const use = document.createElementNS(svg.namespaceURI, "use");
  use.setAttribute("href", "#" + id);
  svg.setAttribute("class", id === "mark" ? "mark" : "icon");
  svg.setAttribute("aria-hidden", "true");
  svg.append(use);
  return svg;
}

function button(className, text, onClick) {
  const node = element("button", className, text);
  node.type = "button";
  node.addEventListener("click", onClick);
  return node;
}

function toast(text) {
  const node = byId("toast");
  node.textContent = text;
  node.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { node.hidden = true; }, 4400);
}

async function api(path, method = "GET", data, signal) {
  if (method === "GET" && signal && AbortSignal.any && AbortSignal.timeout) {
    signal = AbortSignal.any([signal, AbortSignal.timeout(8000)]);
  }
  const response = await fetch(path, {
    method, signal: signal || AbortSignal.timeout?.(8000), cache: "no-store", mode: "same-origin",
    headers: data ? { "Content-Type": "application/json" } : undefined,
    body: data && JSON.stringify(data),
  });
  const payload = await response.json();
  if (!response.ok) {
    const failure = new Error("Request failed");
    failure.userMessage = payload?.error?.message;
    throw failure;
  }
  return payload;
}

function selectConversation(id) {
  conversationId = id;
  // Keep only this tab's opaque record key. Text and sources come from the server.
  try {
    if (id) sessionStorage.setItem(sessionKey, id);
    else sessionStorage.removeItem(sessionKey);
    sessionStorage.removeItem(legacySessionKey);
  } catch { /* Storage may be disabled. History is still available. */ }
}

function resizeEditor() {
  question.style.height = "auto";
  question.style.height = question.scrollHeight + "px";
}

function syncControls() {
  const length = Array.from(question.value.trim()).length;
  const limit = byId("limit");
  limit.hidden = length < 900;
  limit.textContent = length + " / 1000";
  limit.classList.toggle("invalid", length > 1000);
  question.setAttribute("aria-invalid", String(length > 1000));
  byId("send").disabled = loading || !length || length > 1000;
  byId("send").hidden = !!request;
  byId("stop").hidden = !request;
  for (const node of document.querySelectorAll(".retry")) node.disabled = !!request || loading;
  resizeEditor();
}

function showHome(home) {
  main.classList.toggle("home", home);
  byId("intro").hidden = !home;
  byId("examples").hidden = !home;
  messages.hidden = home;
  question.rows = home ? 2 : 1;
  question.placeholder = home ? initialPlaceholder : "继续提问…";
  if (home) main.scrollTop = 0;
  syncControls();
}

function updateSourceLayout() {
  const modal = !sourcePanel.hidden && mobileSource.matches;
  byId("app").inert = modal;
  sourcePanel.setAttribute("aria-modal", String(modal));
  resizeEditor();
}

function closeSource(restoreFocus = true) {
  if (!source) return;
  sourcePanel.hidden = true;
  byId("source-content").replaceChildren();
  byId("source-reference").replaceChildren();
  updateSourceLayout();
  source.trigger.setAttribute("aria-expanded", "false");
  messages.scrollTop = source.scrollTop;
  if (restoreFocus) source.trigger.focus({ preventScroll: true });
  source = null;
}

function openSource(citation, trigger, sentence) {
  const offset = trigger.getBoundingClientRect().top;
  const scrollTop = source ? source.scrollTop : messages.scrollTop;
  source?.trigger.setAttribute("aria-expanded", "false");
  source = { trigger, scrollTop };
  trigger.setAttribute("aria-expanded", "true");
  const content = byId("source-content");
  const { section, page_number: page, publisher, published_at: date } = citation;
  const quote = element("p", "quote", citation.quote);
  // A source may support several statements. Only highlight the one clicked.
  const start = sentence ? citation.quote.indexOf(sentence) : -1;
  if (start !== -1) {
    quote.replaceChildren(citation.quote.slice(0, start), element("mark", "", sentence),
                          citation.quote.slice(start + sentence.length));
  }
  const location = element("p", "source-type", "依据 " + citation.citation_id + "  ·  本地科普摘编");
  if (section && page) location.append(element("span", "location", "摘编第 " + page + " 页"));
  content.replaceChildren(
    location,
    element("h3", "", section || (page ? "第 " + page + " 页" : "科普内容")),
    quote,
  );
  // Keep attribution in view while reading a long excerpt or jumping to a highlight.
  const reference = byId("source-reference");
  const metadata = element("div", "attribution");
  if (publisher) metadata.append(element("p", "", publisher));
  if (date) metadata.append(element("time", "", date));
  reference.replaceChildren(element("h3", "", citation.document_title), metadata);
  if (citation.source_url) {
    try {
      const url = new URL(citation.source_url);
      if (url.protocol === "https:" && !url.username && !url.password) {
        const link = element("a", "external", "查阅发布原文");
        link.href = url.href;
        link.target = "_blank";
        link.rel = "noopener noreferrer";
        link.referrerPolicy = "no-referrer";
        link.append(icon("open"));
        reference.append(link);
      }
    } catch { /* A citation may have no public link. */ }
  }
  sourcePanel.hidden = false;
  updateSourceLayout();
  messages.scrollTop += trigger.getBoundingClientRect().top - offset;
  content.scrollTop = 0;
  reference.scrollTop = 0;
  const highlight = quote.querySelector("mark");
  if (highlight && highlight.getBoundingClientRect().bottom > content.getBoundingClientRect().bottom) {
    highlight.scrollIntoView({ block: "center" });
  }
  byId("close-source").focus({ preventScroll: true });
}

byId("close-source").addEventListener("click", () => closeSource());
mobileSource.addEventListener("change", updateSourceLayout);
document.addEventListener("keydown", event => {
  if (!source || historyPanel.open) return;
  if (event.key === "Escape") closeSource();
  if (event.key === "Tab" && mobileSource.matches) {
    const first = byId("close-source");
    const last = sourcePanel.querySelector("a") || byId("source-content");
    if (event.shiftKey && document.activeElement === first) {
      event.preventDefault();
      last.focus();
    } else if (!event.shiftKey && document.activeElement === last) {
      event.preventDefault();
      first.focus();
    }
  }
});

// Only a marker with a matching citation from this answer becomes a control.
function answerText(text, citations) {
  const body = element("div", "answer");
  const evidence = new Map(citations.map(item => [String(item.citation_id), item]));
  let cursor = 0;
  for (const match of text.matchAll(/\[(\d+)\]/g)) {
    const citation = evidence.get(match[1]);
    if (!citation) continue;
    const phrase = text.slice(cursor, match.index);
    // Keep the reference on the line with the end of its sentence.
    const ending = phrase.match(/[^\s。！？]{1,2}[。！？]?[ \t]*$/u)?.[0] || "";
    body.append(phrase.slice(0, phrase.length - ending.length));
    const group = element("span", "cited-ending", ending);
    const node = button("citation", match[1], () => openSource(citation, node, phrase.trim()));
    node.setAttribute("aria-label", "查看依据 " + match[1]);
    node.setAttribute("aria-controls", "source-panel");
    node.setAttribute("aria-haspopup", "dialog");
    node.setAttribute("aria-expanded", "false");
    group.append(node);
    body.append(group);
    cursor = match.index + match[0].length;
  }
  body.append(text.slice(cursor));
  return body;
}

const outcomeLabels = {
  partial: "部分回答",
  needs_clarification: "需要补充信息",
  insufficient_evidence: "资料不足",
  out_of_scope: "超出回答范围",
  urgent: "紧急提示",
};

function renderResult(response, result) {
  const header = element("h3", "assistant");
  header.append(icon("mark"), "HealthRAG");
  const label = outcomeLabels[result.outcome];
  if (label) header.append(element("span", "outcome", label));
  response.classList.toggle("urgent", result.outcome === "urgent");
  response.replaceChildren(header, answerText(result.answer, result.citations || []));
  if (result.notice) response.append(element("p", "notice", result.notice));
  for (const item of result.follow_up_questions || []) {
    if (item && !result.answer.includes(item)) response.append(element("p", "follow-up", item));
  }
}

function addTurn(text) {
  const turn = element("article", "turn");
  const response = element("div", "response");
  turn.append(element("div", "question", text), response);
  turns.append(turn);
  return response;
}

// Fit a short response in the viewport. A long one should start at the top.
function revealLatest() {
  const response = turns.lastElementChild?.lastElementChild;
  if (!response) return;
  const offset = response.getBoundingClientRect().top - messages.getBoundingClientRect().top;
  messages.scrollTop += offset - 24;
}

function renderFailure(response, text, message, showHelp = false) {
  const row = element("div", "failure");
  const retry = button("retry", "重试", () => sendQuestion(text, response));
  retry.prepend(icon("retry"));
  row.append(element("span", "", message), retry);
  response.replaceChildren(row);
  if (showHelp) {
    response.prepend(element("p", "urgent-help", "如遇急症，请立即联系当地急救服务，不要等待重试。"));
  }
}

function cancelRequest() {
  if (!request) return;
  const { controller, response, text } = request;
  request = null;
  controller.abort();
  renderFailure(response, text, "已停止回答");
  syncControls();
}

async function sendQuestion(text, retryResponse) {
  if (request || loading || !text || Array.from(text).length > 1000) return;
  closeSource(false);
  if (!retryResponse) question.value = "";
  showHome(false);
  // A retry after later turns is a new question, never a rewrite of history.
  let response = retryResponse;
  if (!response || response.parentNode !== turns.lastElementChild) {
    if (response) response.parentNode.remove();
    response = addTurn(text);
  }
  const controller = new AbortController();
  const current = { text, response, controller };
  request = current;
  const pending = element("p", "pending", "正在查阅资料");
  pending.prepend(icon("mark"));
  response.replaceChildren(pending);
  syncControls();
  messages.scrollTop = messages.scrollHeight;
  const timeout = setTimeout(() => controller.abort(), 68000);
  try {
    if (!conversationId) {
      const chat = await api("/conversations", "POST", {}, controller.signal);
      if (request !== current) return;
      selectConversation(chat.id);
    }
    const result = await api("/ask", "POST", {
      question: text, conversation_id: conversationId,
    }, controller.signal);
    if (request !== current) return;
    const readingLatest = messages.scrollHeight - messages.clientHeight - messages.scrollTop < 40;
    renderResult(response, result);
    if (readingLatest && !source) revealLatest();
    if (!byId("status").hidden) checkService();
  } catch (error) {
    if (request !== current) return;
    const fallback = controller.signal.aborted ? "等待超时，请稍后重试。" : "暂时无法回答，请检查连接后重试。";
    const readingLatest = messages.scrollHeight - messages.clientHeight - messages.scrollTop < 40;
    renderFailure(response, text, error.userMessage || fallback, true);
    if (readingLatest && !source) revealLatest();
  } finally {
    clearTimeout(timeout);
    if (request === current) {
      request = null;
      syncControls();
      if (historyPanel.open && historyList.querySelector(".history-row, .empty-list")) loadHistory();
    }
  }
}

byId("ask-form").addEventListener("submit", event => {
  event.preventDefault();
  sendQuestion(question.value.trim());
});
byId("stop").addEventListener("click", cancelRequest);
question.addEventListener("input", syncControls);
question.addEventListener("keydown", event => {
  if (event.key !== "Enter" || event.isComposing || event.keyCode === 229 || event.shiftKey) return;
  if (window.matchMedia("(pointer: coarse)").matches && !event.ctrlKey && !event.metaKey) return;
  event.preventDefault();
  byId("ask-form").requestSubmit();
});
window.addEventListener("resize", resizeEditor);
for (const node of document.querySelectorAll(".suggestions button")) {
  node.addEventListener("click", () => {
    question.value = node.textContent.trim();
    syncControls();
    question.focus();
  });
}

function newChat() {
  historyRequest?.abort();
  closeSource(false);
  cancelRequest();
  selectConversation(null);
  turns.replaceChildren();
  question.value = "";
  showHome(true);
  question.focus();
}
byId("new-chat").addEventListener("click", newChat);

function historyRow(chat) {
  const row = element("div", "history-row");
  const open = button("history-item", "", () => openChat(chat.id));
  if (chat.id === conversationId) open.setAttribute("aria-current", "true");
  const date = new Date(chat.updated * 1000);
  const dateText = date.toLocaleString("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
  const title = chat.title || "新对话";
  open.append(element("span", "", title), element("small", "", dateText + "  ·  " + chat.turn_count + " 轮对话"));
  const remove = button("icon-button delete-chat", "", () => {
    byId("confirm-text").textContent = "“" + title + "”删除后将无法恢复。";
    byId("confirm-delete").onclick = () => deleteChat(chat.id);
    confirmation.showModal();
  });
  remove.setAttribute("aria-label", "删除对话 “" + title + "”");
  remove.append(icon("delete"));
  row.append(open, remove);
  return row;
}

function historyError(error, retryAction) {
  historyList.replaceChildren(
    element("p", "empty", error?.userMessage || "无法读取对话记录，请检查连接。"),
    button("history-retry", "重试", retryAction),
  );
}

function beginHistoryRequest() {
  historyRequest?.abort();
  historyRequest = new AbortController();
  return historyRequest.signal;
}

async function loadHistory() {
  const signal = beginHistoryRequest();
  historyList.replaceChildren(element("p", "empty", "正在读取记录…"));
  try {
    const { conversations } = await api("/conversations", "GET", null, signal);
    if (signal.aborted) return;
    const items = conversations.filter(chat => chat.turn_count);
    if (items.length) historyList.replaceChildren(...items.map(historyRow));
    else historyList.replaceChildren(element("p", "empty empty-list", "还没有保存的对话"));
  } catch (error) {
    if (!signal.aborted) historyError(error, loadHistory);
  }
}

async function openChat(id, restore = false) {
  const signal = beginHistoryRequest();
  if (!restore) historyList.replaceChildren(element("p", "empty", "正在打开对话…"));
  try {
    const chat = await api("/conversations/" + encodeURIComponent(id), "GET", null, signal);
    if (signal.aborted) return;
    closeSource(false);
    cancelRequest();
    if (!restore) {
      question.value = "";
      historyPanel.close();
    }
    selectConversation(chat.id);
    turns.replaceChildren();
    for (const turn of chat.turns) {
      const response = addTurn(turn.question);
      if (turn.status === "completed" && turn.result) renderResult(response, turn.result);
      else renderFailure(response, turn.question, turn.status === "source_invalid" ? "这条回答的依据已更新，请重新提问。" : "这条回答未完成。");
    }
    showHome(!turns.childElementCount);
    revealLatest();
  } catch (error) {
    if (signal.aborted) return;
    if (restore) toast("未能恢复上次对话，可以从历史记录重新打开。");
    else historyError(error, loadHistory);
  }
}

async function deleteChat(id) {
  const confirm = byId("confirm-delete");
  confirm.disabled = true;
  try {
    await api("/conversations/" + encodeURIComponent(id), "DELETE", {});
    confirmation.close();
    if (conversationId === id) newChat();
    if (historyPanel.open) loadHistory();
  } catch (error) {
    byId("confirm-text").textContent = error.userMessage || "删除失败，请重试。";
  } finally {
    confirm.disabled = false;
  }
}

byId("history-toggle").addEventListener("click", () => {
  closeSource(false);
  historyPanel.showModal();
  loadHistory();
});
byId("close-history").addEventListener("click", () => historyPanel.close());
historyPanel.addEventListener("close", () => {
  historyRequest?.abort();
  historyList.replaceChildren();
});
historyPanel.addEventListener("click", event => {
  if (event.clientX > historyPanel.getBoundingClientRect().right) historyPanel.close();
});
byId("cancel-delete").addEventListener("click", () => confirmation.close());
confirmation.addEventListener("close", () => {
  byId("confirm-text").textContent = "";
  byId("confirm-delete").onclick = null;
});

async function checkService() {
  const status = byId("status");
  try {
    const health = await api("/health");
    byId("model-target").textContent = health.external ? "外部模型 DeepSeek" :
      health.configured ? "本机模型 Ollama" : "所配置的模型";
    if (!health.configured) status.textContent = "回答模型尚未配置，常规问答暂不可用。";
    else if (!health.source_count) status.textContent = "科普资料尚未就绪，常规问答暂不可用。";
    else status.textContent = "";
  } catch {
    byId("model-target").textContent = "回答模型，可能由外部服务处理";
    status.textContent = "暂时无法连接健康问答服务，请检查连接。";
  }
  status.hidden = !status.textContent;
}

async function initialize() {
  // Establish the server's conversation cookie before asking or restoring.
  try {
    const { conversations } = await api("/conversations");
    let savedId;
    try {
      savedId = sessionStorage.getItem(sessionKey) ?? sessionStorage.getItem(legacySessionKey);
    } catch { /* optional */ }
    if (conversations.some(chat => chat.id === savedId && chat.turn_count)) {
      await openChat(savedId, true);
    }
  } catch {
    toast("暂时无法读取历史记录，请检查连接。");
  } finally {
    await checkService();
    loading = false;
    byId("new-chat").disabled = false;
    byId("history-toggle").disabled = false;
    syncControls();
  }
}
initialize();
