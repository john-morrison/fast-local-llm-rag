"use strict";

const el = id => document.getElementById(id);
const state = { chat: null, files: [], attachments: [], pending: null, uploads: 0 };
const view = () => location.hash === "#library" ? "library" : location.hash === "#updates" ? "updates" : "chat";
const chatId = () => /^#chat\/([a-f0-9]{32})$/.exec(location.hash)?.[1] || null;
const fileURL = id => "/api/files/" + encodeURIComponent(id);

function node(tag, text, className) {
  const item = document.createElement(tag);
  if (text !== undefined) item.textContent = text;
  if (className) item.className = className;
  return item;
}

function button(text, action, className) {
  const item = node("button", text, className);
  item.type = "button";
  item.addEventListener("click", action);
  return item;
}

async function request(path, options = {}) {
  const response = await fetch(path, {
    ...options,
    headers: {"X-Local-Rag": "workspace", ...options.headers}
  });
  if (!response.ok) {
    const body = await response.json().catch(() => ({}));
    throw new Error(body.error || `Request failed (${response.status}).`);
  }
  return response;
}

async function api(path, method = "GET", data) {
  const options = {method};
  if (data !== undefined) {
    options.body = JSON.stringify(data);
    options.headers = {"Content-Type": "application/json"};
  }
  return (await request(path, options)).json();
}

function notice(id, message = "") {
  el(id).textContent = message;
  el(id).hidden = !message;
}

function closeMenu() {
  el("sidebar").classList.remove("open");
  el("menu").setAttribute("aria-expanded", "false");
}

function navigate(hash) {
  if (location.hash === hash || (!location.hash && hash === "#")) renderRoute();
  else location.hash = hash;
  closeMenu();
}

async function renderRoute() {
  const route = view();
  const id = chatId();
  el("chat-view").hidden = route !== "chat";
  el("library-view").hidden = route !== "library";
  el("updates-view").hidden = route !== "updates";
  el("chat-actions").hidden = route !== "chat" || !id;
  el("top-title").textContent = route === "library" ? "Document library" : route === "updates" ? "Updates" : "New chat";
  if (route === "library") return updateFiles();
  if (route === "updates") return updateStatus();
  if (state.chat?.id !== id) {
    state.chat = null;
    renderChat();
  }
  if (!id || state.pending?.chatId === id) {
    renderChat();
    return;
  }
  await loadChat(id, true);
}

async function loadChat(id, scroll = false) {
  try {
    const data = await api("/api/chats/" + id);
    if (chatId() !== id || view() !== "chat") return;
    state.chat = data;
    renderChat(scroll);
  } catch (error) {
    if (chatId() === id) notice("composer-status", error.message);
  }
}

let historySequence = 0;
async function refreshHistory() {
  const sequence = ++historySequence;
  const params = new URLSearchParams({q: el("chat-filter").value});
  try {
    const data = await api("/api/chats?" + params);
    if (sequence !== historySequence) return;
    const list = el("chat-list");
    list.replaceChildren();
    for (const chat of data.chats) {
      const link = button(chat.title, () => navigate("#chat/" + chat.id));
      link.title = chat.title;
      if (chat.id === chatId()) link.setAttribute("aria-current", "true");
      list.append(link);
    }
  } catch {
    el("chat-list").replaceChildren(node("p", "Saved chats are unavailable.", "message-status"));
  }
}

function appendInline(target, text, citations) {
  const pattern = /(\*\*[^*\n]+\*\*|`[^`\n]+`|\[\d+\])/g;
  let offset = 0;
  for (const match of text.matchAll(pattern)) {
    target.append(document.createTextNode(text.slice(offset, match.index)));
    const token = match[0];
    if (token.startsWith("**")) target.append(node("strong", token.slice(2, -2)));
    else if (token.startsWith("`")) target.append(node("code", token.slice(1, -1)));
    else if (citations.has(token)) {
      target.append(button(token, () => {
        const detail = citations.get(token);
        detail.open = true;
        detail.scrollIntoView({block: "nearest", behavior: "smooth"});
      }, "citation"));
    } else target.append(document.createTextNode(token));
    offset = match.index + token.length;
  }
  target.append(document.createTextNode(text.slice(offset)));
}

function messageElement(message) {
  const container = node("article", undefined, "message " + message.role);
  container.setAttribute("aria-label", message.role === "user" ? "Your message" : "Assistant reply");
  if (message.attachments?.length) {
    const images = node("div", undefined, "thumbnails");
    for (const file of message.attachments) {
      const link = node("a");
      link.href = fileURL(file.id);
      const image = node("img");
      image.src = fileURL(file.id) + "?preview=1";
      image.alt = file.name;
      image.loading = "lazy";
      link.append(image);
      images.append(link);
    }
    container.append(images);
  }
  const body = node("div", undefined, "body");
  container.append(body);
  const sources = node("div", undefined, "sources");
  const citations = new Map();
  for (const source of message.sources || []) {
    const detail = node("details");
    detail.append(node("summary", `[${source.citation}] ${source.name} · ${source.locator}`),
                  node("p", source.text));
    if (source.file_id) {
      const download = node("a", "Download source");
      download.href = fileURL(source.file_id);
      detail.append(download);
    }
    sources.append(detail);
    citations.set("[" + source.citation + "]", detail);
  }
  if (message.role === "assistant" && message.status !== "streaming") {
    const blocks = message.content.split(/```(?:[^\n`]*\n)?/);
    blocks.forEach((block, index) => {
      if (index % 2) {
        const pre = node("pre");
        pre.append(node("code", block.trimEnd()));
        body.append(pre);
      } else appendInline(body, block, citations);
    });
  } else {
    body.textContent = message.content || (message.role === "assistant" ? "Preparing reply…" : "");
  }
  if (citations.size) container.append(sources);
  if (message.error) container.append(node("p", message.error, "message-status"));
  return container;
}

function renderChat(scroll = false) {
  if (view() !== "chat") return;
  const messages = state.chat?.messages || [];
  el("top-title").textContent = state.chat?.title || "New chat";
  el("welcome").hidden = Boolean(messages.length);
  el("messages").replaceChildren(...messages.map(messageElement));
  if (scroll) endOfConversation();
  updateComposer();
}

function endOfConversation() {
  const panel = el("conversation");
  panel.scrollTop = panel.scrollHeight;
}

function updateComposer() {
  el("send").disabled = Boolean(state.pending || state.uploads);
  el("stop").hidden = !state.pending;
  el("attachments").replaceChildren();
  for (const file of state.attachments) {
    const chip = node("span", file.name, "attachment");
    const remove = button("×", () => {
      state.attachments = state.attachments.filter(item => item.id !== file.id);
      updateComposer();
      if (file.draft) api(fileURL(file.id), "DELETE").catch(() => {});
    });
    remove.setAttribute("aria-label", "Remove " + file.name);
    chip.append(remove);
    el("attachments").append(chip);
  }
}

async function upload(files, purpose) {
  const message = purpose === "library" ? "library-status" : "composer-status";
  const errors = [];
  state.uploads++;
  updateComposer();
  for (const file of files) {
    if (purpose === "chat" && state.attachments.length >= 2) {
      errors.push("Attach up to two images per message.");
      break;
    }
    notice(message, "Uploading " + file.name + "…");
    try {
      const params = new URLSearchParams({purpose, name: file.name});
      const response = await request("/api/files?" + params, {method: "POST", body: file});
      const result = await response.json();
      if (purpose === "chat") state.attachments.push({...result, draft: true});
    } catch (error) {
      errors.push(file.name + " · " + error.message);
    }
  }
  state.uploads--;
  notice(message, errors.join(" "));
  updateComposer();
  if (purpose === "library") await updateFiles();
}

async function sendMessage(event) {
  event.preventDefault();
  const text = el("prompt").value.trim();
  if (state.pending || state.uploads || (!text && !state.attachments.length)) return;
  const attachments = state.attachments.slice();
  const controller = new AbortController();
  const pending = {controller, chatId: chatId()};
  state.pending = pending;
  notice("composer-status");
  updateComposer();
  let saved = false;
  let finished = false;
  let pendingReply;
  try {
    if (!pending.chatId) {
      const created = await api("/api/chats", "POST");
      pending.chatId = created.id;
      history.replaceState(null, "", "#chat/" + pending.chatId);
      state.chat = {...created, messages: []};
      el("chat-actions").hidden = false;
    }
    const response = await request("/api/chats/" + pending.chatId + "/turn", {
      method: "POST",
      signal: controller.signal,
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify({text, files: attachments.map(file => file.id), use_library: el("use-library").checked}),
    });
    const reader = response.body.getReader();
    const decoder = new TextDecoder();
    let buffer = "";
    for (;;) {
      const {done, value} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {stream: true});
      let split = buffer.indexOf("\n");
      while (split !== -1) {
        const event = JSON.parse(buffer.slice(0, split));
        buffer = buffer.slice(split + 1);
        split = buffer.indexOf("\n");
        if (event.type === "turn") {
          saved = true;
          el("prompt").value = "";
          state.attachments = [];
          updateComposer();
          if (chatId() === pending.chatId && state.chat?.id === pending.chatId) {
            pendingReply = {id: event.assistant_id, role: "assistant", content: "", status: "streaming"};
            state.chat.title = event.title;
            state.chat.messages.push({id: event.user_id, role: "user", content: text, attachments}, pendingReply);
            renderChat(true);
          }
          refreshHistory();
        } else if (event.type === "sources") {
          if (pendingReply) pendingReply.sources = event.sources;
          if (event.warning) notice("composer-status", event.warning);
        } else if (event.type === "token" && pendingReply) {
          pendingReply.content += event.text;
          if (chatId() === pending.chatId && view() === "chat") {
            const panel = el("conversation");
            const nearBottom = panel.scrollHeight - panel.scrollTop - panel.clientHeight < 80;
            const reply = el("messages").lastElementChild?.querySelector(".body");
            if (reply) reply.textContent = pendingReply.content;
            if (nearBottom) endOfConversation();
          }
        } else if (event.type === "done") finished = true;
        else if (event.type === "error") throw new Error(event.error);
      }
    }
    if (!finished) throw new Error("The reply ended early. You can send a follow-up.");
  } catch (error) {
    notice("composer-status", error.name === "AbortError" ? "Reply stopped." : error.message);
  } finally {
    state.pending = null;
    updateComposer();
    if (pending.chatId && chatId() === pending.chatId) {
      await loadChat(pending.chatId, saved);
    }
    refreshHistory();
  }
}

async function updateFiles() {
  try {
    const data = await api("/api/files");
    if (JSON.stringify(data.files) !== JSON.stringify(state.files) || !el("file-list").hasChildNodes()) {
      state.files = data.files;
      renderFiles();
    }
    el("file-count").textContent = state.files.length ? state.files.length : "";
  } catch (error) {
    if (view() === "library") notice("library-status", error.message);
  }
}

const statuses = {queued: "Queued", indexing: "Indexing", ready: "Ready", error: "Needs attention"};

function renderFiles() {
  const list = el("file-list");
  const filter = el("file-filter").value.trim().toLowerCase();
  const files = state.files.filter(file => file.name.toLowerCase().includes(filter));
  list.replaceChildren();
  if (!files.length) list.append(node("p", filter ? "No files match the filter." : "No files uploaded yet.", "message-status"));
  for (const file of files) {
    const row = node("article", undefined, "file-row");
    const title = node("div");
    title.append(node("strong", file.name), node("small", file.error || (file.size / 1024).toFixed(1) + " KiB"));
    const status = node("span", statuses[file.status] || file.status, "file-status " + file.status);
    const actions = node("div", undefined, "file-actions");
    const download = node("a", "Download");
    download.href = fileURL(file.id);
    actions.append(download);
    if (file.status === "error") actions.append(button("Retry", () => fileAction(file, "retry")));
    if (file.mime.startsWith("image/")) actions.append(button("Attach", () => {
      if (state.attachments.length >= 2 || state.attachments.some(item => item.id === file.id)) return;
      state.attachments.push(file);
      navigate(state.chat ? "#chat/" + state.chat.id : "#");
      updateComposer();
    }));
    actions.append(button("Delete", () => dialog("Delete file", `Remove ${file.name} from the library?`,
                  "Delete", () => fileAction(file, "delete")), "danger"));
    row.append(title, status, actions);
    list.append(row);
  }
}

async function fileAction(file, action) {
  await api(fileURL(file.id) + (action === "retry" ? "/retry" : ""), action === "retry" ? "POST" : "DELETE")
    .then(updateFiles).catch(error => notice("library-status", error.message));
}

let dialogAction;
function dialog(title, text, label, action, value) {
  el("dialog-title").textContent = title;
  el("dialog-text").textContent = text;
  el("dialog-confirm").textContent = label;
  el("dialog-label").hidden = value === undefined;
  el("dialog-input").value = value || "";
  dialogAction = action;
  el("action-dialog").showModal();
  if (value !== undefined) el("dialog-input").select();
}

function exportChat() {
  if (!state.chat) return;
  const text = ["# " + state.chat.title];
  for (const message of state.chat.messages) {
    text.push("## " + (message.role === "user" ? "You" : "Library Chat"), message.content);
    for (const file of message.attachments || []) text.push("Attachment: " + file.name);
    for (const source of message.sources || []) text.push(`[${source.citation}] ${source.name}, ${source.locator}\n\n> ${source.text.replaceAll("\n", "\n> ")}`);
  }
  const url = URL.createObjectURL(new Blob([text.join("\n\n")], {type: "text/markdown"}));
  const link = node("a");
  link.href = url;
  link.download = (state.chat.title.replace(/[^\w.-]+/g, "-").slice(0, 60) || "conversation") + ".md";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 1000);
}

async function updateStatus() {
  try {
    const data = await api("/api/updates");
    el("update-check").disabled = !data.managed || data.busy;
    el("update-apply").disabled = !data.managed || data.busy || !data.available;
    el("update-state").textContent = data.message;
    const output = el("update-details");
    output.replaceChildren();
    if (data.items?.length) {
      const headings = node("div", undefined, "update-item update-headings");
      headings.append(node("strong", "Component"), node("strong", "Installed"), node("strong", "Available"));
      output.append(headings);
    }
    for (const item of data.items || []) {
      const row = node("div", undefined, "update-item");
      row.append(node("strong", item.label), node("span", item.current || "Unknown"),
                 node("span", item.latest || "Unknown"), node("small", item.detail || ""));
      output.append(row);
    }
  } catch (error) {
    el("update-state").textContent = "The service is reconnecting. " + error.message;
  }
}

async function queueUpdate(action) {
  try {
    await api("/api/updates/" + action, "POST");
    await updateStatus();
  } catch (error) {
    el("update-state").textContent = error.message;
  }
}

el("composer").addEventListener("submit", sendMessage);
el("prompt").addEventListener("keydown", event => {
  if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
    event.preventDefault();
    el("composer").requestSubmit();
  }
});
el("stop").onclick = () => state.pending?.controller.abort();
el("chat-files").onchange = event => { upload([...event.target.files], "chat"); event.target.value = ""; };
el("library-files").onchange = event => { upload([...event.target.files], "library"); event.target.value = ""; };
el("new-chat").onclick = () => navigate("#");
el("open-library").onclick = el("welcome-library").onclick = () => navigate("#library");
el("open-updates").onclick = () => navigate("#updates");
el("update-check").onclick = () => queueUpdate("check");
el("update-apply").onclick = () => dialog("Apply updates", "The service may briefly restart while updates are installed.",
                                          "Apply updates", () => queueUpdate("apply"));
el("menu").onclick = () => {
  const open = el("sidebar").classList.toggle("open");
  el("menu").setAttribute("aria-expanded", String(open));
};
el("rename-chat").onclick = () => {
  const id = chatId();
  if (!id) return;
  dialog("Rename conversation", "", "Save", async value => {
    await api("/api/chats/" + id, "PATCH", {title: value});
    await loadChat(id);
    refreshHistory();
  }, state.chat?.title || "");
};
el("delete-chat").onclick = () => {
  const id = chatId();
  if (!id) return;
  dialog("Delete conversation", "This removes the saved messages and their chat-only images.", "Delete", async () => {
    await api("/api/chats/" + id, "DELETE");
    navigate("#");
    refreshHistory();
  });
};
el("export-chat").onclick = exportChat;
el("dialog-cancel").onclick = () => el("action-dialog").close();
el("dialog-form").onsubmit = async event => {
  event.preventDefault();
  el("action-dialog").close();
  try {
    await dialogAction(el("dialog-input").value);
  } catch (error) {
    notice("composer-status", error.message);
  }
};
let searchTimer;
el("chat-filter").oninput = () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(refreshHistory, 180);
};
el("file-filter").oninput = renderFiles;
const drop = el("drop-zone");
drop.ondragover = event => { event.preventDefault(); drop.classList.add("drag"); };
drop.ondragleave = () => drop.classList.remove("drag");
drop.ondrop = event => {
  event.preventDefault();
  drop.classList.remove("drag");
  upload([...event.dataTransfer.files], "library");
};
window.addEventListener("hashchange", () => { renderRoute(); refreshHistory(); });
setInterval(() => {
  if (view() === "library" || state.files.some(file => ["queued", "indexing"].includes(file.status))) updateFiles();
  if (view() === "updates") updateStatus();
  if (!state.pending && chatId() && state.chat?.messages.some(message => message.status === "streaming")) {
    loadChat(chatId());
  }
}, 2800);
refreshHistory();
renderRoute();
updateFiles();
