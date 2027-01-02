/* ClawSaaS Telegram Mini App */
"use strict";

const API_BASE = "/api/miniapp";
const KNOWLEDGE_CATEGORY_NAME_MAX = 50;

const state = {
  tg: null,
  me: null,
  history: [],
  chats: [],
  currentChatId: null,
  renamingChatId: null,
  tasks: [],
  goals: [],
  taskView: "all",
  taskEditingId: null,
  reminders: [],
  knowledge: [],
  knowledgeCategories: [],
  knowledgeCategory: "",
  knowledgeSearch: [],
  knowledgeSearchQuery: "",
  knowledgeLoaded: false,
  knowledgeContent: {},
  knowledgeEditingId: null,
  knowledgeCategoryEditingId: null,
  knowledgeUploading: false,
  knowledgeAddMode: "note",
  attachment: null,
  sending: false,
  generatingImage: false,
  generatingVideo: false,
  genMode: "image",
  settingsDirty: false,
  activeTab: "chat",
  blocked: false,
};

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.name = "ApiError";
    this.status = status || 0;
  }
}

const PRIORITY_META = {
  low: { label: "Низкий" },
  medium: { label: "Средний" },
  high: { label: "Высокий" },
  urgent: { label: "Срочный" },
};

function knowledgeCategoryLabel(value) {
  if (!value) return "";
  const found = state.knowledgeCategories.find((c) => c.id === value);
  return found ? found.name : "";
}

function knowledgeItemCategoryLabel(item) {
  if (!item) return "";
  return item.category_label || knowledgeCategoryLabel(item.category_id);
}

function formatBytes(bytes) {
  const n = Number(bytes) || 0;
  if (n < 1024) return n + " Б";
  if (n < 1024 * 1024) return (n / 1024).toFixed(1) + " КБ";
  return (n / (1024 * 1024)).toFixed(1) + " МБ";
}

function pluralRu(n, one, few, many) {
  const mod10 = Math.abs(n) % 10;
  const mod100 = Math.abs(n) % 100;
  if (mod10 === 1 && mod100 !== 11) return one;
  if (mod10 >= 2 && mod10 <= 4 && (mod100 < 12 || mod100 > 14)) return few;
  return many;
}

function $(id) {
  return document.getElementById(id);
}

function esc(value) {
  return String(value == null ? "" : value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

// Inline SVG icon from the sprite defined in index.html.
function iconSvg(name) {
  const id = String(name || "").replace(/[^a-z0-9-]/gi, "");
  return (
    '<svg class="icon" aria-hidden="true"><use href="#i-' + id + '"></use></svg>'
  );
}

function isSafeDataUrl(url, prefixes) {
  if (typeof url !== "string") return false;
  const value = url.trim().toLowerCase();
  return prefixes.some((p) => value.indexOf(p) === 0);
}

function isSafeUrl(url) {
  if (typeof url !== "string") return false;
  const value = url.trim();
  return /^https?:\/\//i.test(value) || value.indexOf("/") === 0;
}

function fmtDate(iso) {
  if (!iso) return "—";
  const raw = String(iso);
  let normalized = raw;
  if (/^\d{4}-\d{2}-\d{2}$/.test(raw)) {
    normalized = raw + "T00:00:00Z";
  } else if (!/(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw)) {
    normalized = raw + "Z";
  }
  const date = new Date(normalized);
  if (isNaN(date.getTime())) return raw;
  const tz = (state.me && state.me.user && state.me.user.timezone) || "UTC";
  const opts = {
    day: "2-digit",
    month: "2-digit",
    year: "numeric",
    hour: "2-digit",
    minute: "2-digit",
  };
  try {
    return new Intl.DateTimeFormat("ru-RU", Object.assign({ timeZone: tz }, opts)).format(date);
  } catch (err) {
    try {
      return new Intl.DateTimeFormat("ru-RU", opts).format(date);
    } catch (err2) {
      return raw;
    }
  }
}

function fmtPrice(cents, currency) {
  const value = ((Number(cents) || 0) / 100).toFixed(2);
  return value + " " + (currency || "EUR");
}

function priorityMeta(priority) {
  return PRIORITY_META[priority] || PRIORITY_META.medium;
}

// Convert an ISO timestamp to the value format of <input type="datetime-local">
// in the user's timezone.
function toLocalInputValue(iso) {
  if (!iso) return "";
  const raw = String(iso);
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw) ? raw : raw + "Z";
  const date = new Date(normalized);
  if (isNaN(date.getTime())) return "";
  const tz = (state.me && state.me.user && state.me.user.timezone) || "UTC";
  try {
    const parts = new Intl.DateTimeFormat("en-CA", {
      timeZone: tz,
      year: "numeric",
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
      hourCycle: "h23",
    }).formatToParts(date);
    const map = {};
    for (const part of parts) map[part.type] = part.value;
    return (
      map.year + "-" + map.month + "-" + map.day +
      "T" + map.hour + ":" + map.minute
    );
  } catch (err) {
    const pad = (n) => String(n).padStart(2, "0");
    return (
      date.getFullYear() + "-" + pad(date.getMonth() + 1) + "-" + pad(date.getDate()) +
      "T" + pad(date.getHours()) + ":" + pad(date.getMinutes())
    );
  }
}

function isTaskOverdue(task) {
  if (!task || !task.due_at) return false;
  if (task.status === "done" || task.status === "completed") return false;
  const raw = String(task.due_at);
  const normalized = /(?:Z|[+-]\d{2}:?\d{2})$/i.test(raw) ? raw : raw + "Z";
  const due = new Date(normalized);
  return !isNaN(due.getTime()) && due.getTime() < Date.now();
}

function haptic(type) {
  const tg = state.tg;
  if (!tg || !tg.HapticFeedback) return;
  try {
    if (type === "success" || type === "error" || type === "warning") {
      tg.HapticFeedback.notificationOccurred(type);
    } else {
      tg.HapticFeedback.impactOccurred(type || "light");
    }
  } catch (err) {
    /* ignore Telegram API errors */
  }
}

let toastTimer = null;
function toast(message, kind) {
  const el = $("toast");
  if (!el) return;
  if (kind === "error") haptic("error");
  el.textContent = message || "";
  el.className = "toast show" + (kind === "error" ? " toast-error" : "");
  if (toastTimer) clearTimeout(toastTimer);
  toastTimer = setTimeout(() => {
    el.className = "toast";
  }, 3200);
}

function confirmDialog(message) {
  return new Promise((resolve) => {
    if (state.tg && typeof state.tg.showConfirm === "function") {
      try {
        state.tg.showConfirm(message, (ok) => resolve(!!ok));
        return;
      } catch (err) {
        /* fall through */
      }
    }
    resolve(window.confirm(message));
  });
}

function readFileAsDataURL(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader();
    reader.onload = () => resolve(String(reader.result || ""));
    reader.onerror = () => reject(new Error("Не удалось прочитать файл"));
    reader.readAsDataURL(file);
  });
}

function autoGrow(el) {
  el.style.height = "auto";
  el.style.height = Math.min(el.scrollHeight, 120) + "px";
}

async function api(path, options) {
  const opts = options || {};
  const method = opts.method || "GET";
  const json = opts.json !== undefined ? opts.json : null;
  const headers = {
    "X-Telegram-Init-Data": state.tg ? state.tg.initData : "",
  };
  let body;
  if (json !== null) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(json);
  }

  let res;
  try {
    res = await fetch(API_BASE + path, { method, headers, body });
  } catch (err) {
    throw new ApiError("Нет соединения с сервером", 0);
  }

  if (res.status === 401 || res.status === 403) {
    showBlocked("Доступ запрещён. Откройте приложение через Telegram.");
    throw new ApiError("Доступ запрещён", res.status);
  }

  let data = null;
  const raw = await res.text();
  if (raw) {
    try {
      data = JSON.parse(raw);
    } catch (err) {
      data = null;
    }
  }

  if (!res.ok) {
    let detail = res.statusText || "Ошибка запроса";
    if (data) {
      const d = data.detail != null ? data.detail : data.error;
      if (typeof d === "string" && d) detail = d;
      else if (d != null) detail = JSON.stringify(d);
    }
    throw new ApiError(detail, res.status);
  }

  return data;
}

function handleLoadError(err) {
  if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
  toast((err && err.message) || "Ошибка загрузки", "error");
}

function showBlocked(message) {
  state.blocked = true;
  const app = $("app");
  if (app) app.classList.add("hidden");
  const noTg = $("no-tg");
  const text = $("no-tg-text");
  if (text) text.textContent = message || "Откройте приложение через Telegram";
  if (noTg) noTg.classList.remove("hidden");
}

async function loadMe() {
  const me = await api("/me");
  state.me = me;
  if (me && me.app_name) document.title = me.app_name;
  renderSubscription();
  renderChatTools();
}


function videoDurationBounds() {
  const limits = (state.me && state.me.limits) || {};
  let min = Number(limits.video_min_duration);
  let max = Number(limits.video_max_duration);
  if (!Number.isFinite(min) || min < 1) min = 5;
  if (!Number.isFinite(max) || max < min) max = Math.max(min, 10);
  let def = Number(limits.video_default_duration);
  if (!Number.isFinite(def) || def < min || def > max) {
    def = Math.min(Math.max(5, min), max);
  }
  return { min: min, max: max, def: def };
}

function renderVideoDurations(reset) {
  const select = $("video-duration");
  if (!select) return;
  const bounds = videoDurationBounds();
  const current = Number(select.value);
  select.innerHTML = "";
  for (let d = bounds.min; d <= bounds.max; d++) {
    const opt = document.createElement("option");
    opt.value = String(d);
    opt.textContent = d + " с";
    select.appendChild(opt);
  }
  const keep =
    !reset && Number.isFinite(current) && current >= bounds.min && current <= bounds.max;
  select.value = String(keep ? current : bounds.def);
}

function renderChatTools() {
  const videoTab = $("gen-tab-video");
  if (!videoTab) return;
  const enabled = !!(state.me && state.me.features && state.me.features.video);
  videoTab.classList.toggle("hidden", !enabled);
  if (!enabled && state.genMode === "video") setGenMode("image");
  renderVideoDurations(false);
}

function currentChat() {
  return state.chats.find((c) => c.id === state.currentChatId) || null;
}

function renderCurrentChatTitle() {
  const el = $("current-chat-title");
  if (!el) return;
  const chat = currentChat();
  el.textContent = chat ? chat.title : "";
  el.title = chat ? chat.title : "";
}

async function loadChats() {
  const data = await api("/chats");
  state.chats = (data && data.chats) || [];
  if (!state.chats.length) {
    const created = await api("/chats", { method: "POST", json: {} });
    if (created && created.chat) state.chats = [created.chat];
  }
  if (
    !state.currentChatId ||
    !state.chats.some((c) => c.id === state.currentChatId)
  ) {
    state.currentChatId = state.chats.length ? state.chats[0].id : null;
  }
  renderChats();
  renderCurrentChatTitle();
}

function renderChats() {
  const list = $("chats-list");
  if (!list) return;
  list.innerHTML = "";
  if (!state.chats.length) {
    const empty = document.createElement("div");
    empty.className = "chats-empty";
    empty.textContent = "Чатов пока нет";
    list.appendChild(empty);
    return;
  }
  for (const chat of state.chats) {
    const item = document.createElement("div");
    item.className =
      "chat-item" + (chat.id === state.currentChatId ? " active" : "");
    item.setAttribute("data-chat-id", chat.id);

    const main = document.createElement("button");
    main.type = "button";
    main.className = "chat-item-main";
    const title = document.createElement("span");
    title.className = "chat-item-title";
    title.textContent = chat.title || "Новый чат";
    const date = document.createElement("span");
    date.className = "chat-item-date";
    date.textContent = fmtDate(chat.updated_at || chat.created_at);
    main.appendChild(title);
    main.appendChild(date);
    main.addEventListener("click", () => switchChat(chat.id));

    const actions = document.createElement("div");
    actions.className = "chat-item-actions";
    const renameBtn = document.createElement("button");
    renameBtn.type = "button";
    renameBtn.className = "chat-item-btn";
    renameBtn.setAttribute("aria-label", "Переименовать чат");
    renameBtn.innerHTML = iconSvg("pencil");
    renameBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      openRenameChatModal(chat.id);
    });
    const deleteBtn = document.createElement("button");
    deleteBtn.type = "button";
    deleteBtn.className = "chat-item-btn";
    deleteBtn.setAttribute("aria-label", "Удалить чат");
    deleteBtn.innerHTML = iconSvg("trash");
    deleteBtn.addEventListener("click", (event) => {
      event.stopPropagation();
      deleteChat(chat.id);
    });
    actions.appendChild(renameBtn);
    actions.appendChild(deleteBtn);

    item.appendChild(main);
    item.appendChild(actions);
    list.appendChild(item);
  }
}

function openChatsModal() {
  renderChats();
  const modal = $("chats-modal");
  if (modal) modal.classList.remove("hidden");
  haptic("light");
}

function closeChatsModal() {
  const modal = $("chats-modal");
  if (modal) modal.classList.add("hidden");
}

async function createChat() {
  const btn = $("chat-new");
  if (btn) btn.disabled = true;
  try {
    const data = await api("/chats", { method: "POST", json: {} });
    if (data && data.chat) {
      state.chats.unshift(data.chat);
      state.currentChatId = data.chat.id;
      renderChats();
      renderCurrentChatTitle();
      closeChatsModal();
      await loadHistory();
      toast("Новый чат создан");
      const input = $("chat-input");
      if (input) setTimeout(() => input.focus(), 100);
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось создать чат", "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function switchChat(chatId) {
  if (!chatId) return;
  if (chatId === state.currentChatId) {
    closeChatsModal();
    return;
  }
  state.currentChatId = chatId;
  renderChats();
  renderCurrentChatTitle();
  closeChatsModal();
  haptic("light");
  try {
    await loadHistory();
  } catch (err) {
    handleLoadError(err);
  }
}

function openRenameChatModal(chatId) {
  const chat = state.chats.find((c) => c.id === chatId);
  if (!chat) return;
  state.renamingChatId = chatId;
  const input = $("chat-rename-input");
  if (input) input.value = chat.title || "";
  const modal = $("chat-rename-modal");
  if (modal) modal.classList.remove("hidden");
  if (input) setTimeout(() => input.focus(), 100);
}

function closeRenameChatModal() {
  state.renamingChatId = null;
  const modal = $("chat-rename-modal");
  if (modal) modal.classList.add("hidden");
}

async function submitRenameChat(event) {
  event.preventDefault();
  const chatId = state.renamingChatId;
  const input = $("chat-rename-input");
  if (!chatId || !input) return;
  const title = input.value.trim();
  if (!title) {
    toast("Введите название чата", "error");
    return;
  }
  try {
    const data = await api("/chats/" + encodeURIComponent(chatId), {
      method: "PATCH",
      json: { title: title },
    });
    if (data && data.chat) {
      const index = state.chats.findIndex((c) => c.id === chatId);
      if (index >= 0) state.chats[index] = data.chat;
      renderChats();
      renderCurrentChatTitle();
      closeRenameChatModal();
      toast("Чат переименован");
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось переименовать чат", "error");
  }
}

async function deleteChat(chatId) {
  const ok = await confirmDialog("Удалить чат и всю его историю?");
  if (!ok) return;
  try {
    const data = await api("/chats/" + encodeURIComponent(chatId), {
      method: "DELETE",
    });
    if (data && data.ok) {
      state.chats = data.chats || state.chats.filter((c) => c.id !== chatId);
      if (!state.chats.some((c) => c.id === state.currentChatId)) {
        state.currentChatId = state.chats.length ? state.chats[0].id : null;
      }
      renderChats();
      renderCurrentChatTitle();
      if (state.currentChatId) await loadHistory();
      else {
        state.history = [];
        renderHistory();
      }
      toast("Чат удалён");
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось удалить чат", "error");
  }
}

async function loadHistory() {
  if (!state.currentChatId) {
    await loadChats();
  }
  const query = state.currentChatId
    ? "?limit=50&chat_id=" + encodeURIComponent(state.currentChatId)
    : "?limit=50";
  const data = await api("/history" + query);
  if (data && data.chat_id && !state.currentChatId) {
    state.currentChatId = data.chat_id;
  }
  state.history = (data && data.messages) || [];
  renderHistory();
  renderCurrentChatTitle();
}

function renderHistory() {
  const list = $("chat-messages");
  if (!list) return;
  list.innerHTML = "";
  if (!state.history.length) {
    const empty = document.createElement("div");
    empty.className = "msg-empty";
    empty.textContent =
      "Напишите сообщение, чтобы начать общение с ассистентом.\n" +
      "Например: «Создай задачу завтра в 10:00 оплатить счёт».";
    list.appendChild(empty);
    return;
  }
  for (const m of state.history) {
    appendMsg({
      role: m.role === "user" ? "user" : "assistant",
      text: m.content || "",
      html: m.content_html || "",
      images: m.images || [],
      files: m.files || [],
      video: m.video || null,
      scroll: false,
    });
  }
  scrollChat();
}

function wireExternalLinks(root) {
  for (const link of root.querySelectorAll("a[href]")) {
    link.setAttribute("target", "_blank");
    link.setAttribute("rel", "noopener noreferrer");
    link.addEventListener("click", (event) => {
      const url = link.getAttribute("href") || "";
      if (!/^https?:\/\//i.test(url)) return;
      if (state.tg && typeof state.tg.openLink === "function") {
        event.preventDefault();
        state.tg.openLink(url);
      }
    });
  }
}

function appendMsg(opts) {
  const o = opts || {};
  const iconName = o.icon || "";
  const role = o.role || "assistant";
  const text = o.text || "";
  const html = o.html || "";
  const images = o.images || [];
  const files = o.files || [];
  const video = o.video || null;
  const system = !!o.system;
  const isError = !!o.error;
  const scroll = o.scroll !== false;

  const list = $("chat-messages");
  if (!list) return null;
  const empty = list.querySelector(".msg-empty");
  if (empty) empty.remove();

  const wrap = document.createElement("div");
  wrap.className = "msg " + (system ? "msg-system" : role === "user" ? "msg-user" : "msg-assistant");
  if (isError) wrap.classList.add("msg-error");

  const bubble = document.createElement("div");
  bubble.className = "bubble";

  if (text || html) {
    const t = document.createElement("div");
    t.className = "msg-text";
    if (role === "assistant" && html) {
      t.innerHTML = html;
      wireExternalLinks(t);
    } else if (system && iconName) {
      t.classList.add("msg-text-icon");
      t.innerHTML =
        '<span class="msg-system-icon">' + iconSvg(iconName) + "</span><span></span>";
      t.lastElementChild.textContent = text;
    } else {
      t.textContent = text;
    }
    bubble.appendChild(t);
  }

  for (const img of images) {
    if (!isSafeDataUrl(img, ["data:image/"]) && !isSafeUrl(img)) continue;
    const el = document.createElement("img");
    el.className = "msg-img";
    el.src = img;
    el.alt = "Изображение";
    el.loading = "lazy";
    bubble.appendChild(el);
  }

  for (const f of files) {
    if (!f || f.is_image) continue;
    if (
      !isSafeDataUrl(f.data_url, ["data:application/", "data:text/", "data:image/"]) &&
      !isSafeUrl(f.data_url)
    ) continue;
    const a = document.createElement("a");
    a.className = "msg-file";
    a.href = f.data_url;
    a.download = f.name || "file";
    a.innerHTML = iconSvg("paperclip") + "<span>" + esc(f.name || "Файл") + "</span>";
    bubble.appendChild(a);
  }

  if (video && (isSafeDataUrl(video, ["data:video/"]) || isSafeUrl(video))) {
    const v = document.createElement("video");
    v.className = "msg-video";
    v.controls = true;
    v.playsInline = true;
    v.preload = "metadata";
    v.src = video;
    bubble.appendChild(v);
  }

  if (!bubble.childNodes.length) return null;
  wrap.appendChild(bubble);
  list.appendChild(wrap);
  if (scroll) scrollChat();
  return wrap;
}

function appendSystem(text, isError, iconName) {
  return appendMsg({ system: true, text: text, error: !!isError, icon: iconName || "" });
}

function scrollChat() {
  const list = $("chat-messages");
  if (!list) return;
  list.scrollTop = list.scrollHeight;
}

function initPullToRefresh() {
  const messages = $("chat-messages");
  const indicator = $("chat-pull");
  if (!messages || !indicator) return;
  const label = indicator.querySelector(".pull-label");
  const THRESHOLD = 56;
  const MAX_PULL = 88;
  const REFRESH_HEIGHT = 44;
  let startY = 0;
  let startX = 0;
  let pulling = false;
  let distance = 0;
  let refreshing = false;

  function isAtBottom() {
    return (
      messages.scrollTop + messages.clientHeight >=
      messages.scrollHeight - 2
    );
  }

  function setDistance(value, animate) {
    distance = value;
    messages.classList.toggle("dragging", !animate);
    messages.style.transform = value > 0 ? "translateY(-" + value + "px)" : "";
    indicator.classList.toggle("visible", value > 0 || refreshing);
  }

  function reset() {
    pulling = false;
    indicator.classList.remove("ready", "refreshing");
    if (label) label.textContent = "Потяните вверх для обновления";
    setDistance(0, true);
  }

  async function refresh() {
    if (refreshing) return;
    refreshing = true;
    pulling = false;
    indicator.classList.remove("ready");
    indicator.classList.add("visible", "refreshing");
    if (label) label.textContent = "Обновление…";
    setDistance(REFRESH_HEIGHT, true);
    haptic("light");
    try {
      await loadHistory();
      haptic("success");
      toast("История обновлена");
    } catch (err) {
      handleLoadError(err);
    } finally {
      refreshing = false;
      reset();
    }
  }

  messages.addEventListener(
    "touchstart",
    (event) => {
      if (refreshing || state.sending || state.generatingImage) return;
      if (event.touches.length !== 1) return;
      if (!isAtBottom()) return;
      startY = event.touches[0].clientY;
      startX = event.touches[0].clientX;
      pulling = true;
      distance = 0;
    },
    { passive: true }
  );

  messages.addEventListener(
    "touchmove",
    (event) => {
      if (!pulling || refreshing) return;
      if (event.touches.length !== 1) return;
      const touch = event.touches[0];
      const dy = touch.clientY - startY;
      const dx = touch.clientX - startX;
      if (dy >= 0 || Math.abs(dx) > Math.abs(dy)) {
        if (distance > 0) reset();
        else pulling = false;
        return;
      }
      if (!isAtBottom()) {
        reset();
        return;
      }
      event.preventDefault();
      const resisted = Math.min(MAX_PULL, -dy * 0.5);
      setDistance(resisted, false);
      const ready = resisted >= THRESHOLD;
      indicator.classList.toggle("ready", ready);
      if (label) {
        label.textContent = ready
          ? "Отпустите для обновления"
          : "Потяните вверх для обновления";
      }
    },
    { passive: false }
  );

  messages.addEventListener(
    "touchend",
    () => {
      if (!pulling || refreshing) return;
      pulling = false;
      if (distance >= THRESHOLD) refresh();
      else reset();
    },
    { passive: true }
  );

  messages.addEventListener(
    "touchcancel",
    () => {
      if (!pulling || refreshing) return;
      reset();
    },
    { passive: true }
  );
}

function showTyping() {
  const list = $("chat-messages");
  if (!list || $("chat-typing")) return;
  const empty = list.querySelector(".msg-empty");
  if (empty) empty.remove();
  const el = document.createElement("div");
  el.id = "chat-typing";
  el.className = "msg msg-assistant";
  const b = document.createElement("div");
  b.className = "bubble typing-bubble";
  b.textContent = "Ассистент печатает…";
  el.appendChild(b);
  list.appendChild(el);
  scrollChat();
}

function hideTyping() {
  const el = $("chat-typing");
  if (el) el.remove();
}

function setComposerDisabled(disabled) {
  const input = $("chat-input");
  const send = $("send-btn");
  const attach = $("attach-btn");
  if (input) input.disabled = disabled;
  if (send) send.disabled = disabled;
  if (attach) attach.disabled = disabled;
}

function renderAttachment() {
  const row = $("attachment-row");
  if (!row) return;
  row.innerHTML = "";
  const att = state.attachment;
  if (!att) {
    row.classList.add("hidden");
    return;
  }
  row.classList.remove("hidden");

  const chip = document.createElement("div");
  chip.className = "attachment-chip";

  const iconEl = document.createElement("span");
  iconEl.className = "attachment-icon";
  const iconName = att.kind === "image" ? "image" : att.kind === "audio" ? "mic" : "paperclip";
  iconEl.innerHTML = iconSvg(iconName);
  const label = document.createElement("span");
  label.className = "attachment-name";
  label.textContent = att.name || "файл";

  const remove = document.createElement("button");
  remove.type = "button";
  remove.className = "attachment-remove";
  remove.setAttribute("aria-label", "Убрать вложение");
  remove.innerHTML = iconSvg("x");
  remove.addEventListener("click", () => {
    state.attachment = null;
    renderAttachment();
  });

  chip.appendChild(iconEl);
  chip.appendChild(label);
  chip.appendChild(remove);
  row.appendChild(chip);
}

async function onFileSelected(event) {
  const input = event.target;
  const file = input.files && input.files[0];
  input.value = "";
  if (!file) return;

  const maxMb = (state.me && state.me.limits && state.me.limits.max_upload_mb) || 20;
  if (file.size > maxMb * 1024 * 1024) {
    toast("Файл больше " + maxMb + " МБ", "error");
    return;
  }

  try {
    const dataUrl = await readFileAsDataURL(file);
    const comma = dataUrl.indexOf(",");
    const base64 = comma >= 0 ? dataUrl.slice(comma + 1) : "";
    let kind = "document";
    if (file.type.indexOf("image/") === 0) kind = "image";
    else if (file.type.indexOf("audio/") === 0) kind = "audio";

    state.attachment = {
      kind: kind,
      dataUrl: dataUrl,
      base64: base64,
      name: file.name || (kind === "audio" ? "audio" : "file"),
      mime: file.type || (kind === "audio" ? "audio/ogg" : "application/octet-stream"),
    };
    renderAttachment();
  } catch (err) {
    toast("Не удалось прочитать файл", "error");
  }
}

async function handleChatResult(data) {
  if (data && data.chat_id) state.currentChatId = data.chat_id;
  if (data && data.ok) {
    appendMsg({
      role: "assistant",
      text: data.reply || "",
      html: data.reply_html || "",
      images: data.images || [],
      files: data.files || [],
    });

    for (const r of data.created_reminders || []) {
      appendSystem(
        "Напоминание создано: " + (r.text || "") +
        (r.due_at ? " — " + fmtDate(r.due_at) : "") +
        (r.recurrence ? " (" + recurrenceLabel(r.recurrence) + ")" : ""),
        false,
        "bell"
      );
    }
    for (const t of data.created_tasks || []) {
      appendSystem("Задача создана: " + (t.title || ""), false, "check-circle");
    }
    for (const e of data.errors || []) {
      if (e) appendSystem(e, true, "warning");
    }

    const hasTasks = (data.created_tasks || []).length > 0;
    const hasReminders = (data.created_reminders || []).length > 0;
    const refreshes = [
      loadMe().catch(() => {}),
      loadChats().catch(() => {}),
    ];
    if (hasTasks) refreshes.push(loadTasks().catch(() => {}));
    if (hasReminders) refreshes.push(loadReminders().catch(() => {}));
    await Promise.all(refreshes);
  } else {
    appendSystem((data && data.error) || "Не удалось получить ответ", true, "warning");
  }
}

async function sendChat() {
  if (state.sending || state.blocked) return;
  const input = $("chat-input");
  if (!input) return;

  let text = input.value.trim();
  const att = state.attachment;
  if (!text && !att) return;

  if (!state.currentChatId) {
    try {
      await loadChats();
    } catch (err) {
      handleLoadError(err);
      return;
    }
  }

  const payload = { text: text };
  if (state.currentChatId) payload.chat_id = state.currentChatId;
  const userImages = [];
  let userText = text;

  if (att) {
    if (att.kind === "image") {
      payload.images = [att.dataUrl];
      userImages.push(att.dataUrl);
      if (!text) {
        text = "Опиши, что на изображении.";
        payload.text = text;
        userText = text;
      }
    } else if (att.kind === "audio") {
      payload.audio_base64 = att.base64;
      payload.audio_mime = att.mime || "audio/ogg";
      if (!userText) userText = "Голосовое сообщение";
    } else {
      payload.document_base64 = att.base64;
      payload.document_name = att.name;
      payload.document_mime = att.mime || "application/octet-stream";
      if (!userText) userText = att.name || "Файл";
    }
  }

  state.sending = true;
  haptic("light");
  setComposerDisabled(true);
  appendMsg({ role: "user", text: userText, images: userImages });
  input.value = "";
  input.style.height = "";
  state.attachment = null;
  renderAttachment();
  showTyping();

  try {
    const data = await api("/chat", { method: "POST", json: payload });
    hideTyping();
    await handleChatResult(data);
  } catch (err) {
    hideTyping();
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    if (err instanceof ApiError && err.status === 404) {
      state.currentChatId = null;
      await loadChats().catch(() => {});
      await loadHistory().catch(() => {});
    }
    appendSystem((err && err.message) || "Ошибка отправки", true, "warning");
  } finally {
    state.sending = false;
    setComposerDisabled(false);
    if (!state.blocked) input.focus();
  }
}

function setGenMode(mode) {
  const videoEnabled = !!(state.me && state.me.features && state.me.features.video);
  if (mode === "video" && !videoEnabled) mode = "image";
  state.genMode = mode;
  const imageTab = $("gen-tab-image");
  const videoTab = $("gen-tab-video");
  const imagePanel = $("gen-panel-image");
  const videoPanel = $("gen-panel-video");
  if (imageTab) {
    imageTab.classList.toggle("active", mode === "image");
    imageTab.setAttribute("aria-selected", mode === "image" ? "true" : "false");
  }
  if (videoTab) {
    videoTab.classList.toggle("active", mode === "video");
    videoTab.setAttribute("aria-selected", mode === "video" ? "true" : "false");
  }
  if (imagePanel) imagePanel.classList.toggle("hidden", mode !== "image");
  if (videoPanel) videoPanel.classList.toggle("hidden", mode !== "video");
}

function openGenModal(mode) {
  setGenMode(mode || "image");
  const imagePrompt = $("image-prompt");
  const imageStatus = $("image-status");
  if (imagePrompt) imagePrompt.value = "";
  if (imageStatus) imageStatus.textContent = "";
  const videoPrompt = $("video-prompt");
  const videoImage = $("video-image");
  const videoStatus = $("video-status");
  if (videoPrompt) videoPrompt.value = "";
  if (videoImage) videoImage.value = "";
  if (videoStatus) videoStatus.textContent = "";
  renderVideoDurations(true);
  $("gen-modal").classList.remove("hidden");
  const tg = state.tg;
  if (tg && tg.BackButton && typeof tg.BackButton.show === "function") {
    try {
      tg.BackButton.show();
    } catch (err) {
      /* ignore */
    }
  }
  haptic("light");
}

function hideGenModal() {
  const modal = $("gen-modal");
  if (modal) modal.classList.add("hidden");
  const tg = state.tg;
  if (tg && tg.BackButton && typeof tg.BackButton.hide === "function") {
    try {
      tg.BackButton.hide();
    } catch (err) {
      /* ignore */
    }
  }
}

function closeGenModal() {
  if (state.generatingImage || state.generatingVideo) return;
  hideGenModal();
}

async function generateImage() {
  if (state.generatingImage) return;
  const promptEl = $("image-prompt");
  const status = $("image-status");
  const btn = $("image-generate");
  if (!promptEl || !status || !btn) return;

  const prompt = promptEl.value.trim();
  if (!prompt) {
    status.textContent = "Опишите, что должно быть на картинке.";
    promptEl.focus();
    return;
  }

  state.generatingImage = true;
  btn.disabled = true;
  status.textContent = "Генерация картинки… Это может занять до пары минут.";
  haptic("light");

  const fullPrompt = "Сгенерируй картинку: " + prompt;
  try {
    switchTab("chat");
    appendMsg({ role: "user", text: fullPrompt });
    showTyping();
    const payload = { text: fullPrompt };
    if (state.currentChatId) payload.chat_id = state.currentChatId;
    const data = await api("/chat", { method: "POST", json: payload });
    hideTyping();
    await handleChatResult(data);
    if (data && data.ok) {
      hideGenModal();
      const hasImage =
        (data.images || []).length > 0 ||
        (data.files || []).some((f) => f && f.is_image);
      if (hasImage) {
        haptic("success");
        toast("Картинка готова");
      } else {
        toast("Картинка не пришла — попробуйте ещё раз", "error");
      }
    } else {
      status.textContent = (data && data.error) || "Не удалось сгенерировать картинку";
    }
  } catch (err) {
    hideTyping();
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    const msg = (err && err.message) || "Ошибка генерации картинки";
    status.textContent = msg;
    appendSystem(msg, true, "warning");
  } finally {
    state.generatingImage = false;
    btn.disabled = false;
  }
}

async function generateVideo() {
  if (state.generatingVideo) return;
  const prompt = $("video-prompt").value.trim();
  const fileInput = $("video-image");
  const file = fileInput.files && fileInput.files[0];
  if (!prompt && !file) {
    $("video-status").textContent = "Опишите видео или прикрепите изображение.";
    return;
  }

  const status = $("video-status");
  const btn = $("video-generate");
  const durationEl = $("video-duration");
  const duration = durationEl ? parseInt(durationEl.value, 10) : NaN;
  state.generatingVideo = true;
  btn.disabled = true;
  status.textContent = Number.isFinite(duration)
    ? "Генерация видео (" + duration + " с)… Это может занять несколько минут."
    : "Генерация видео… Это может занять несколько минут.";

  try {
    let image = null;
    if (file) {
      const maxMb = (state.me && state.me.limits && state.me.limits.max_upload_mb) || 20;
      if (file.size > maxMb * 1024 * 1024) {
        throw new Error("Файл больше " + maxMb + " МБ");
      }
      image = await readFileAsDataURL(file);
    }

    const payload = { prompt: prompt, image: image };
    if (state.currentChatId) payload.chat_id = state.currentChatId;
    if (Number.isFinite(duration)) payload.duration = duration;
    const data = await api("/video", { method: "POST", json: payload });

    if (data && data.ok && data.video) {
      if (data.chat_id) state.currentChatId = data.chat_id;
      const mime = data.mime || "video/mp4";
      const src = data.video.indexOf("data:") === 0
        ? data.video
        : "data:" + mime + ";base64," + data.video;
      if (!isSafeDataUrl(src, ["data:video/"])) {
        throw new Error("Некорректный формат видео");
      }
      appendMsg({
        role: "assistant",
        text: prompt ? prompt : "Видео",
        video: src,
      });
      hideGenModal();
      loadChats().catch(() => {});
      haptic("success");
      toast("Видео готово");
    } else {
      const msg = (data && data.error) || "Не удалось сгенерировать видео";
      status.textContent = msg;
      appendSystem(msg, true, "warning");
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    const msg = (err && err.message) || "Ошибка генерации видео";
    status.textContent = msg;
    appendSystem(msg, true, "warning");
  } finally {
    state.generatingVideo = false;
    btn.disabled = false;
  }
}

async function loadTasks() {
  const view = state.taskView || "all";
  const data = await api("/tasks?view=" + encodeURIComponent(view));
  state.tasks = (data && data.tasks) || [];
  state.goals = (data && data.goals) || [];
  renderTasks();
}

function renderTaskSummary() {
  const el = $("tasks-summary");
  if (!el) return;
  const count = state.tasks.length;
  let text = "";
  if (state.taskView === "goals") {
    if (state.goals.length) text = "Целей: " + state.goals.length;
  } else if (state.taskView === "today") {
    if (count) text = "Задач на сегодня: " + count;
  } else if (state.taskView === "week") {
    if (count) text = "Задач на неделю: " + count;
  } else if (state.taskView === "done") {
    if (count) text = "Выполненных задач: " + count;
  } else if (count) {
    text = "Активных задач: " + count;
  }
  el.textContent = text;
  el.classList.toggle("hidden", !text);
}

function renderTasks() {
  const goalsEl = $("goals-list");
  const listEl = $("tasks-list");
  if (!goalsEl || !listEl) return;
  goalsEl.innerHTML = "";
  listEl.innerHTML = "";
  renderTaskSummary();

  if (state.taskView === "goals" && state.goals.length) {
    for (const g of state.goals) {
      const total = Number(g.total) || 0;
      const done = Number(g.done) || 0;
      const active = Number(g.active) || 0;
      const pct = total > 0 ? Math.min(100, Math.round((done / total) * 100)) : 0;

      const card = document.createElement("div");
      card.className = "card goal-card";
      card.innerHTML =
        '<div class="goal-head">' +
          '<div class="goal-name">' + esc(g.goal || "Без цели") + "</div>" +
          '<div class="goal-count">' + done + "/" + total + (total ? " · " + pct + "%" : "") + "</div>" +
        "</div>" +
        '<div class="goal-bar" role="progressbar" aria-valuemin="0" aria-valuemax="' + total + '" aria-valuenow="' + done + '" aria-label="Прогресс цели"><div style="width:' + pct + '%"></div></div>' +
        '<div class="task-meta"><span class="task-meta-item">' + iconSvg("check-circle") + " Выполнено: " + done +
          '</span><span class="task-meta-item">' + iconSvg("repeat") + " В работе: " + active + "</span></div>";
      goalsEl.appendChild(card);
    }
  }

  if (!state.tasks.length) {
    if (!(state.taskView === "goals" && state.goals.length)) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = state.taskView === "goals"
        ? "Целей пока нет. Создайте задачу с целью через чат."
        : state.taskView === "done"
          ? "Выполненных задач пока нет."
          : "Задач нет. Создайте первую задачу через чат.";
      listEl.appendChild(empty);
    }
    return;
  }

  for (const t of state.tasks) {
    listEl.appendChild(renderTaskCard(t));
  }
}

function renderTaskCard(task) {
  const card = document.createElement("div");
  card.className = "task-card";

  const pm = priorityMeta(task.priority);
  const done = task.status === "done" || task.status === "completed";
  const overdue = isTaskOverdue(task);

  const meta = [];
  if (task.goal) {
    meta.push('<span class="task-meta-item">' + iconSvg("target") + " " + esc(task.goal) + "</span>");
  }
  if (task.due_at) {
    meta.push(
      '<span class="task-meta-item' + (overdue ? " overdue" : "") + '">' +
        iconSvg(overdue ? "warning" : "calendar") + " " +
        (overdue ? "Просрочено · " : "") + esc(fmtDate(task.due_at)) +
      "</span>"
    );
  }
  if (done) {
    const completedLabel = task.completed_at
      ? iconSvg("check-circle") + " Завершено · " + esc(fmtDate(task.completed_at))
      : iconSvg("check-circle") + " Готово";
    meta.push('<span class="task-meta-item">' + completedLabel + "</span>");
  }

  const actions = [];
  if (!done) {
    actions.push(
      '<button class="task-action complete" type="button" data-action="complete" data-id="' + esc(task.id) + '" aria-label="Отметить задачу выполненной">' + iconSvg("check-circle") + ' <span>Выполнить</span></button>'
    );
    actions.push(
      '<button class="task-action" type="button" data-action="edit" data-id="' + esc(task.id) + '" aria-label="Изменить задачу">' + iconSvg("pencil") + ' <span>Изменить</span></button>'
    );
  }
  actions.push(
    '<button class="task-action danger icon-only" type="button" data-action="delete" data-id="' + esc(task.id) + '" aria-label="Удалить задачу" title="Удалить">' + iconSvg("trash") + '</button>'
  );

  card.innerHTML =
    '<div class="task-head">' +
      '<div class="task-title' + (done ? " done" : "") + '">' + esc(task.title || "Без названия") + "</div>" +
      '<span class="badge priority-' + esc(task.priority || "medium") + '">' + esc(pm.label) + "</span>" +
    "</div>" +
    (meta.length ? '<div class="task-meta">' + meta.join("") + "</div>" : "") +
    '<div class="task-actions">' + actions.join("") + "</div>";
  return card;
}

async function onTasksListClick(event) {
  const btn = event.target.closest("button[data-action]");
  if (!btn) return;
  const action = btn.getAttribute("data-action");
  const id = btn.getAttribute("data-id");
  if (!id || !action) return;

  if (action === "edit") {
    const task = state.tasks.find((t) => String(t.id) === String(id));
    if (task) openTaskEditModal(task);
    return;
  }

  const card = btn.closest(".task-card");
  const buttons = card
    ? Array.from(card.querySelectorAll("button[data-action]"))
    : [btn];
  const setBusy = (busy) => {
    buttons.forEach((b) => { b.disabled = busy; });
    if (card) card.classList.toggle("is-busy", busy);
  };

  setBusy(true);
  try {
    if (action === "complete") {
      await api("/tasks/" + encodeURIComponent(id) + "/complete", { method: "POST" });
      toast("Задача выполнена");
      haptic("success");
    } else if (action === "delete") {
      const titleEl = card ? card.querySelector(".task-title") : null;
      const title = titleEl ? titleEl.textContent.trim() : "";
      const ok = await confirmDialog(title ? "Удалить задачу «" + title + "»?" : "Удалить задачу?");
      if (!ok) {
        setBusy(false);
        return;
      }
      await api("/tasks/" + encodeURIComponent(id), { method: "DELETE" });
      toast("Задача удалена");
      haptic("warning");
    }
    await loadTasks();
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Ошибка", "error");
    setBusy(false);
  }
}

function openTaskEditModal(task) {
  if (!task) return;
  state.taskEditingId = task.id;
  const titleInput = $("task-edit-title-input");
  const dueInput = $("task-edit-due");
  const prioritySelect = $("task-edit-priority");
  if (titleInput) titleInput.value = task.title || "";
  if (dueInput) dueInput.value = toLocalInputValue(task.due_at);
  if (prioritySelect) prioritySelect.value = task.priority || "medium";
  const modal = $("task-edit-modal");
  if (modal) modal.classList.remove("hidden");
  const tg = state.tg;
  if (tg && tg.BackButton && typeof tg.BackButton.show === "function") {
    try {
      tg.BackButton.show();
    } catch (err) {
      /* ignore */
    }
  }
  haptic("light");
}

function closeTaskEditModal() {
  state.taskEditingId = null;
  const modal = $("task-edit-modal");
  if (modal) modal.classList.add("hidden");
  const tg = state.tg;
  if (tg && tg.BackButton && typeof tg.BackButton.hide === "function") {
    try {
      tg.BackButton.hide();
    } catch (err) {
      /* ignore */
    }
  }
}

async function onTaskEditSubmit(event) {
  event.preventDefault();
  const taskId = state.taskEditingId;
  if (!taskId) return;
  const titleEl = $("task-edit-title-input");
  const dueEl = $("task-edit-due");
  const priorityEl = $("task-edit-priority");
  const btn = event.target.querySelector('button[type="submit"]');
  const title = titleEl ? titleEl.value.trim() : "";
  if (!title) {
    toast("Введите название задачи", "error");
    if (titleEl) titleEl.focus();
    return;
  }
  const originalText = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Сохраняю…";
  }
  try {
    await api("/tasks/" + encodeURIComponent(taskId), {
      method: "PATCH",
      json: {
        title: title,
        priority: priorityEl ? priorityEl.value : "medium",
        due_at_local: dueEl ? dueEl.value : "",
      },
    });
    toast("Задача обновлена");
    haptic("success");
    closeTaskEditModal();
    await loadTasks();
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось сохранить задачу", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }
}


function recurrenceLabel(rule) {
  if (!rule) return "";
  const labels = {
    daily: "каждый день",
    weekdays: "по будням",
    weekly: "каждую неделю",
    monthly: "каждый месяц",
    yearly: "каждый год",
  };
  if (labels[rule]) return labels[rule];
  const m = /^every:(\d+)([dw])$/.exec(rule);
  if (m) {
    const n = parseInt(m[1], 10);
    if (m[2] === "d") {
      if (n === 2) return "через день";
      if (n === 1) return "каждый день";
      return "каждые " + n + " дн.";
    }
    return n === 1 ? "каждую неделю" : "каждые " + n + " нед.";
  }
  return rule;
}

async function loadReminders() {
  const data = await api("/reminders");
  state.reminders = (data && data.reminders) || [];
  renderReminders();
}

function renderReminders() {
  const list = $("reminders-list");
  if (!list) return;
  list.innerHTML = "";

  const pending = state.reminders.filter((r) => !r.status || r.status === "pending");
  if (!pending.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Напоминаний нет. Добавьте первое напоминание через чат.";
    list.appendChild(empty);
    return;
  }

  for (const r of pending) {
    const card = document.createElement("div");
    card.className = "task-card reminder-card";
    const repeatMeta = r.recurrence
      ? '<span class="task-meta-item">' + iconSvg("repeat") + " " + esc(recurrenceLabel(r.recurrence)) + "</span>"
      : "";
    card.innerHTML =
      '<div class="task-head">' +
        '<div class="task-title">' + esc(r.text || "") + "</div>" +
        '<button class="icon-btn" type="button" data-action="cancel" data-id="' + esc(r.id) + '" aria-label="Отменить">' + iconSvg("x") + '</button>' +
      "</div>" +
      '<div class="task-meta"><span class="task-meta-item">' + iconSvg("clock") + " " + esc(fmtDate(r.due_at)) + "</span>" + repeatMeta + "</div>";
    list.appendChild(card);
  }
}

async function onRemindersListClick(event) {
  const btn = event.target.closest("button[data-action='cancel']");
  if (!btn) return;
  const id = btn.getAttribute("data-id");
  if (!id) return;

  btn.disabled = true;
  try {
    await api("/reminders/" + encodeURIComponent(id), { method: "DELETE" });
    await loadReminders();
    haptic("success");
    toast("Напоминание отменено");
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Ошибка", "error");
    btn.disabled = false;
  }
}


function knowledgeKindLabel(kind) {
  return kind === "document" ? "Документ" : "Заметка";
}

function updateKnowledgeScopeHint() {
  const el = $("kb-scope-hint");
  if (!el) return;
  if (state.knowledgeCategory) {
    el.textContent =
      "Поиск и вопрос учитывают категорию «" +
      knowledgeCategoryLabel(state.knowledgeCategory) +
      "».";
    el.classList.remove("hidden");
  } else {
    el.textContent = "";
    el.classList.add("hidden");
  }
}

function updateKnowledgeCount(count) {
  const el = $("kb-count");
  if (!el) return;
  if (!count) {
    el.textContent = "";
    return;
  }
  el.textContent =
    count + " " + pluralRu(count, "материал", "материала", "материалов");
}

function renderKnowledgeLoading() {
  const list = $("kb-list");
  if (!list) return;
  list.innerHTML = "";
  const loading = document.createElement("div");
  loading.className = "kb-loading";
  loading.innerHTML =
    '<span class="kb-spinner" aria-hidden="true"></span> Загружаю материалы…';
  list.appendChild(loading);
}

function renderKnowledgeFilters() {
  const container = $("kb-filters");
  if (!container) return;
  container.innerHTML = "";
  const categories = state.knowledgeCategories || [];
  if (!categories.length) {
    container.classList.add("hidden");
    return;
  }
  container.classList.remove("hidden");
  const all = document.createElement("button");
  all.type = "button";
  all.className = "chip" + (state.knowledgeCategory ? "" : " active");
  all.setAttribute("data-category", "");
  all.setAttribute("aria-pressed", state.knowledgeCategory ? "false" : "true");
  all.textContent = "Все";
  container.appendChild(all);
  for (const c of categories) {
    const chip = document.createElement("button");
    chip.type = "button";
    const active = state.knowledgeCategory === c.id;
    chip.className = "chip" + (active ? " active" : "");
    chip.setAttribute("data-category", c.id);
    chip.setAttribute("aria-pressed", active ? "true" : "false");
    chip.textContent = c.name;
    container.appendChild(chip);
  }
}

async function loadKnowledge() {
  if (!state.knowledgeLoaded) renderKnowledgeLoading();
  const qs = state.knowledgeCategory
    ? "?category_id=" + encodeURIComponent(state.knowledgeCategory)
    : "";
  try {
    const data = await api("/knowledge" + qs);
    state.knowledge = (data && data.items) || [];
    state.knowledgeCategories = (data && data.categories) || [];
    if (
      state.knowledgeCategory &&
      !state.knowledgeCategories.some((c) => c.id === state.knowledgeCategory)
    ) {
      state.knowledgeCategory = "";
    }
    state.knowledgeLoaded = true;
    state.knowledgeContent = {};
    renderKnowledgeFilters();
    buildKnowledgeCategoryOptions();
    renderKnowledge();
    updateKnowledgeScopeHint();
  } catch (err) {
    if (
      state.knowledgeCategory &&
      err instanceof ApiError &&
      err.status === 400
    ) {
      // The selected category was removed elsewhere: fall back to all items.
      state.knowledgeCategory = "";
      return loadKnowledge();
    }
    if (!state.knowledgeLoaded) {
      const list = $("kb-list");
      if (list) {
        list.innerHTML = "";
        const empty = document.createElement("div");
        empty.className = "empty-state";
        empty.textContent = "Не удалось загрузить материалы.";
        const retry = document.createElement("button");
        retry.type = "button";
        retry.className = "btn";
        retry.setAttribute("data-action", "retry-load");
        retry.textContent = "Повторить";
        empty.appendChild(retry);
        list.appendChild(empty);
      }
    }
    throw err;
  }
}

function createKnowledgeEmptyState() {
  const empty = document.createElement("div");
  empty.className = "empty-state";
  if (state.knowledgeCategory) {
    empty.textContent =
      "В категории «" +
      knowledgeCategoryLabel(state.knowledgeCategory) +
      "» пока нет материалов.";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "btn";
    btn.setAttribute("data-action", "reset-filter");
    btn.textContent = "Показать все материалы";
    empty.appendChild(btn);
  } else {
    empty.textContent =
      "База знаний пуста. Добавьте заметку или загрузите документ.";
  }
  return empty;
}

function renderKnowledge() {
  const list = $("kb-list");
  if (!list) return;
  list.innerHTML = "";
  updateKnowledgeCount(state.knowledge.length);
  if (!state.knowledge.length) {
    list.appendChild(createKnowledgeEmptyState());
    return;
  }
  for (const item of state.knowledge) {
    list.appendChild(renderKnowledgeCard(item));
  }
}

function renderKnowledgeCard(item) {
  const card = document.createElement("div");
  card.className = "kb-card";
  card.setAttribute("data-id", item.id);

  const head = document.createElement("div");
  head.className = "kb-head";
  const iconEl = document.createElement("span");
  iconEl.className = "kb-icon";
  iconEl.innerHTML = iconSvg(item.kind === "document" ? "file-text" : "pencil");
  const title = document.createElement("div");
  title.className = "kb-title";
  title.textContent = item.title || "Без названия";
  const badge = document.createElement("span");
  badge.className = "badge kb-badge";
  const categoryLabel = knowledgeItemCategoryLabel(item);
  badge.textContent = categoryLabel;
  head.append(iconEl, title);
  if (categoryLabel) head.appendChild(badge);
  card.appendChild(head);

  if (item.preview) {
    const preview = document.createElement("div");
    preview.className = "kb-preview";
    preview.textContent = item.preview;
    card.appendChild(preview);
  }

  const meta = document.createElement("div");
  meta.className = "task-meta";
  const parts = [knowledgeKindLabel(item.kind)];
  if (item.filename) parts.push(item.filename);
  if (item.size_bytes) parts.push(formatBytes(item.size_bytes));
  parts.push(fmtDate(item.updated_at || item.created_at));
  meta.textContent = parts.join(" · ");
  card.appendChild(meta);

  const actions = document.createElement("div");
  actions.className = "task-actions";

  const read = document.createElement("button");
  read.type = "button";
  read.className = "task-action";
  read.setAttribute("data-action", "toggle");
  read.setAttribute("data-id", item.id);
  read.setAttribute("aria-expanded", "false");
  read.innerHTML = iconSvg("book") + "<span>Читать</span>";
  actions.appendChild(read);

  if (item.kind !== "document") {
    const edit = document.createElement("button");
    edit.type = "button";
    edit.className = "task-action";
    edit.setAttribute("data-action", "edit");
    edit.setAttribute("data-id", item.id);
    edit.innerHTML = iconSvg("pencil") + "<span>Изменить</span>";
    actions.appendChild(edit);
  }

  const del = document.createElement("button");
  del.type = "button";
  del.className = "task-action danger";
  del.setAttribute("data-action", "delete");
  del.setAttribute("data-id", item.id);
  del.innerHTML = iconSvg("trash") + "<span>Удалить</span>";
  actions.appendChild(del);

  card.appendChild(actions);
  return card;
}

function updateKnowledgeSearchClear() {
  const input = $("kb-query-input");
  const clear = $("kb-query-clear");
  if (!input || !clear) return;
  clear.classList.toggle("hidden", !input.value.trim());
}

function clearKnowledgeSearchResults() {
  state.knowledgeSearch = [];
  state.knowledgeSearchQuery = "";
  renderKnowledgeSearch();
}

function clearKnowledgeSearch() {
  clearKnowledgeSearchResults();
  clearKnowledgeAnswer();
  const input = $("kb-query-input");
  if (input) input.value = "";
  updateKnowledgeSearchClear();
}

function renderKnowledgeSearch() {
  const list = $("kb-search-results");
  const meta = $("kb-search-meta");
  if (!list) return;
  list.innerHTML = "";
  const q = state.knowledgeSearchQuery || "";
  if (!q) {
    if (meta) {
      meta.textContent = "";
      meta.classList.add("hidden");
    }
    return;
  }
  if (!state.knowledgeSearch.length) {
    if (meta) {
      meta.textContent = "Ничего не найдено по запросу «" + q + "»";
      meta.classList.remove("hidden");
    }
    const empty = document.createElement("div");
    empty.className = "kb-empty-inline";
    empty.textContent = "Попробуйте изменить запрос или выбрать другую категорию.";
    list.appendChild(empty);
    return;
  }
  if (meta) {
    meta.textContent = "Найдено: " + state.knowledgeSearch.length;
    meta.classList.remove("hidden");
  }
  for (const hit of state.knowledgeSearch) {
    const item = hit.item || {};
    const card = document.createElement("div");
    card.className = "kb-card kb-search-card";
    card.setAttribute("data-id", item.id || "");

    const head = document.createElement("div");
    head.className = "kb-head";
    const iconEl = document.createElement("span");
    iconEl.className = "kb-icon";
    iconEl.innerHTML = iconSvg(item.kind === "document" ? "file-text" : "pencil");
    const title = document.createElement("div");
    title.className = "kb-title";
    title.textContent = item.title || "Без названия";
    head.append(iconEl, title);
    card.appendChild(head);

    const snippet = document.createElement("div");
    snippet.className = "kb-preview";
    snippet.textContent = hit.snippet || "";
    card.appendChild(snippet);

    const metaEl = document.createElement("div");
    metaEl.className = "task-meta";
    const categoryLabel = knowledgeItemCategoryLabel(item);
    metaEl.textContent = [
      categoryLabel,
      fmtDate(item.updated_at || item.created_at),
    ]
      .filter(Boolean)
      .join(" · ");
    card.appendChild(metaEl);

    if (item.id) {
      const actions = document.createElement("div");
      actions.className = "task-actions";
      const read = document.createElement("button");
      read.type = "button";
      read.className = "task-action";
      read.setAttribute("data-action", "toggle");
      read.setAttribute("data-id", item.id);
      read.setAttribute("aria-expanded", "false");
      read.innerHTML = iconSvg("book") + "<span>Читать</span>";
      actions.appendChild(read);
      card.appendChild(actions);
    }
    list.appendChild(card);
  }
}

async function knowledgeQuery(query, mode) {
  const q = String(query || "").trim();
  const isAsk = mode === "ask";
  const input = $("kb-query-input");
  const searchBtn = $("kb-search-submit");
  const askBtn = $("kb-ask-submit");
  const btn = isAsk ? askBtn : searchBtn;
  if (!q) {
    toast(isAsk ? "Введите вопрос" : "Введите запрос", "error");
    if (input) input.focus();
    return;
  }
  const originalText = btn ? btn.textContent : "";
  if (searchBtn) searchBtn.disabled = true;
  if (askBtn) askBtn.disabled = true;
  if (btn) btn.textContent = isAsk ? "Спрашиваю…" : "Ищу…";
  if (isAsk) {
    clearKnowledgeSearchResults();
    const answerEl = $("kb-answer");
    if (answerEl) {
      answerEl.classList.remove("hidden");
      answerEl.innerHTML = "";
      const loading = document.createElement("div");
      loading.className = "kb-loading";
      loading.innerHTML =
        '<span class="kb-spinner" aria-hidden="true"></span> Ищу ответ в ваших материалах…';
      answerEl.appendChild(loading);
    }
  } else {
    clearKnowledgeAnswer();
    state.knowledgeSearchQuery = q;
    const meta = $("kb-search-meta");
    const results = $("kb-search-results");
    if (meta) {
      meta.textContent = "Ищу…";
      meta.classList.remove("hidden");
    }
    if (results) {
      results.innerHTML = "";
      const loading = document.createElement("div");
      loading.className = "kb-loading";
      loading.innerHTML =
        '<span class="kb-spinner" aria-hidden="true"></span> Ищу по материалам…';
      results.appendChild(loading);
    }
  }
  try {
    if (isAsk) {
      const body = { question: q };
      if (state.knowledgeCategory) body.category_id = state.knowledgeCategory;
      const data = await api("/knowledge/ask", { method: "POST", json: body });
      renderKnowledgeAnswer(data);
    } else {
      const params = new URLSearchParams({ q: q, limit: "10" });
      if (state.knowledgeCategory) params.set("category_id", state.knowledgeCategory);
      const data = await api("/knowledge/search?" + params.toString());
      state.knowledgeSearch = (data && data.results) || [];
      renderKnowledgeSearch();
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    if (isAsk) {
      renderKnowledgeAnswer({
        ok: false,
        error: (err && err.message) || "Не удалось получить ответ",
      });
    } else {
      state.knowledgeSearch = [];
      renderKnowledgeSearch();
      const meta = $("kb-search-meta");
      if (meta) {
        meta.textContent = (err && err.message) || "Ошибка поиска";
        meta.classList.remove("hidden");
      }
      toast((err && err.message) || "Ошибка поиска", "error");
    }
  } finally {
    if (searchBtn) searchBtn.disabled = false;
    if (askBtn) askBtn.disabled = false;
    if (btn) btn.textContent = originalText;
  }
}

function clearKnowledgeAnswer() {
  const el = $("kb-answer");
  if (!el) return;
  el.innerHTML = "";
  el.classList.add("hidden");
}

function renderKnowledgeAnswer(data) {
  const el = $("kb-answer");
  if (!el) return;
  el.innerHTML = "";
  el.classList.remove("hidden");

  const head = document.createElement("div");
  head.className = "kb-answer-head";
  const label = document.createElement("span");
  label.className = "kb-answer-label";
  const ok = !!(data && data.ok);
  label.innerHTML = iconSvg(ok ? "lightbulb" : "warning") + "<span>" + (ok ? "Ответ" : "Ошибка") + "</span>";
  const clear = document.createElement("button");
  clear.type = "button";
  clear.className = "kb-answer-clear";
  clear.setAttribute("data-action", "clear-answer");
  clear.setAttribute("aria-label", "Скрыть ответ");
  clear.innerHTML = iconSvg("x");
  head.append(label, clear);
  el.appendChild(head);

  if (!data || !data.ok) {
    const err = document.createElement("div");
    err.className = "kb-answer-error";
    err.textContent = (data && data.error) || "Не удалось получить ответ.";
    el.appendChild(err);
    return;
  }
  const text = document.createElement("div");
  text.className = "kb-answer-text";
  if (data.answer_html) {
    text.innerHTML = data.answer_html;
    wireExternalLinks(text);
  } else {
    text.textContent = data.answer || "";
  }
  el.appendChild(text);
  const sources = data.sources || [];
  if (sources.length) {
    const label = document.createElement("div");
    label.className = "muted small";
    label.textContent = "Источники:";
    el.appendChild(label);
    const list = document.createElement("div");
    list.className = "kb-sources";
    for (const s of sources) {
      const chip = document.createElement("button");
      chip.type = "button";
      chip.className = "kb-source";
      chip.setAttribute("data-action", "open-item");
      chip.setAttribute("data-id", s.id || "");
      if (s.snippet) chip.title = s.snippet;
      chip.innerHTML = iconSvg("file-text") + "<span>" + esc(s.title || "Материал") + "</span>";
      list.appendChild(chip);
    }
    el.appendChild(list);
  }
}

async function toggleKnowledgeContent(btn) {
  const card = btn.closest(".kb-card");
  const id = btn.getAttribute("data-id");
  if (!card || !id) return;
  const existing = card.querySelector(".kb-full");
  if (existing) {
    existing.remove();
    card.classList.remove("expanded");
    btn.innerHTML = iconSvg("book") + "<span>Читать</span>";
    btn.setAttribute("aria-expanded", "false");
    return;
  }
  const original = btn.innerHTML;
  let loaded = false;
  btn.disabled = true;
  btn.textContent = "Загружаю…";
  try {
    let content = state.knowledgeContent[id];
    if (content == null) {
      const data = await api("/knowledge/" + encodeURIComponent(id));
      content = (data && data.item && data.item.content) || "";
      state.knowledgeContent[id] = content;
    }
    const full = document.createElement("div");
    full.className = "kb-full";
    full.textContent = content || "Текст материала недоступен.";
    const actions = card.querySelector(".task-actions");
    if (actions) card.insertBefore(full, actions);
    else card.appendChild(full);
    card.classList.add("expanded");
    btn.innerHTML = iconSvg("chevron-up") + "<span>Свернуть</span>";
    btn.setAttribute("aria-expanded", "true");
    loaded = true;
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось загрузить материал", "error");
  } finally {
    btn.disabled = false;
    if (!loaded) btn.innerHTML = original;
  }
}

function findKnowledgeCard(id) {
  const cards = document.querySelectorAll("#kb-list .kb-card");
  for (const c of cards) {
    if (c.getAttribute("data-id") === id) return c;
  }
  return null;
}

async function openKnowledgeItem(id) {
  if (!id) return;
  let card = findKnowledgeCard(id);
  if (!card) {
    try {
      await loadKnowledge();
    } catch (err) {
      handleLoadError(err);
      return;
    }
    card = findKnowledgeCard(id);
  }
  if (!card) {
    toast("Материал не найден в текущем списке", "error");
    return;
  }
  card.scrollIntoView({ behavior: "smooth", block: "center" });
  const btn = card.querySelector('button[data-action="toggle"]');
  if (btn && btn.getAttribute("aria-expanded") !== "true") {
    await toggleKnowledgeContent(btn);
  }
}

async function refreshKnowledgeViews() {
  try {
    await loadKnowledge();
  } catch (err) {
    handleLoadError(err);
    return;
  }
  if (state.knowledgeSearchQuery) {
    await knowledgeQuery(state.knowledgeSearchQuery, "search");
  }
}

async function onKnowledgeListClick(event) {
  const btn = event.target.closest("button[data-action]");
  if (!btn) return;
  const action = btn.getAttribute("data-action");
  const id = btn.getAttribute("data-id");

  if (action === "toggle") {
    await toggleKnowledgeContent(btn);
    return;
  }
  if (action === "reset-filter") {
    const allChip = document.querySelector('#kb-filters .chip[data-category=""]');
    if (allChip) allChip.click();
    return;
  }
  if (action === "add-note") {
    openKnowledgeAddModal("note");
    return;
  }
  if (action === "retry-load") {
    loadKnowledge().catch(handleLoadError);
    return;
  }
  if (action === "edit") {
    if (!id) return;
    btn.disabled = true;
    try {
      const data = await api("/knowledge/" + encodeURIComponent(id));
      const item = data && data.item;
      if (!item) throw new Error("Материал не найден");
      openKnowledgeAddModal("note", item);
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
      toast((err && err.message) || "Не удалось открыть заметку", "error");
    } finally {
      btn.disabled = false;
    }
    return;
  }
  if (action === "delete") {
    if (!id) return;
    const card = btn.closest(".kb-card");
    const titleEl = card ? card.querySelector(".kb-title") : null;
    const title = titleEl ? titleEl.textContent.trim() : "";
    const ok = await confirmDialog(
      title
        ? "Удалить «" + title + "» из базы знаний?"
        : "Удалить материал из базы знаний?"
    );
    if (!ok) return;
    btn.disabled = true;
    try {
      await api("/knowledge/" + encodeURIComponent(id), { method: "DELETE" });
      delete state.knowledgeContent[id];
      toast("Материал удалён");
      haptic("success");
      await refreshKnowledgeViews();
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
      toast((err && err.message) || "Не удалось удалить материал", "error");
      btn.disabled = false;
    }
  }
}

function renderKnowledgeFileInfo() {
  const input = $("kb-file-input");
  const info = $("kb-file-info");
  if (!info) return;
  const file = input && input.files && input.files[0];
  if (!file) {
    info.textContent = "";
    info.classList.add("hidden");
    info.classList.remove("error");
    return;
  }
  const maxMb = Number(
    (state.me && state.me.limits && state.me.limits.max_upload_mb) || 20
  );
  const tooBig = file.size > maxMb * 1024 * 1024;
  info.innerHTML = iconSvg("paperclip") + "<span></span>";
  info.lastElementChild.textContent =
    file.name +
    " · " +
    formatBytes(file.size) +
    (tooBig ? " — больше " + maxMb + " МБ" : "");
  info.classList.remove("hidden");
  info.classList.toggle("error", tooBig);
}

function updateKnowledgeNoteCounter() {
  const contentEl = $("kb-note-content");
  const counter = $("kb-note-counter");
  if (!contentEl || !counter) return;
  const len = contentEl.value.length;
  counter.textContent =
    len + " " + pluralRu(len, "символ", "символа", "символов");
}

function setKnowledgeAddMode(mode) {
  state.knowledgeAddMode = mode === "doc" ? "doc" : "note";
  const isNote = state.knowledgeAddMode === "note";
  const noteTab = $("kb-add-tab-note");
  const docTab = $("kb-add-tab-doc");
  const notePanel = $("kb-add-panel-note");
  const docPanel = $("kb-add-panel-doc");
  if (noteTab) {
    noteTab.classList.toggle("active", isNote);
    noteTab.setAttribute("aria-selected", isNote ? "true" : "false");
  }
  if (docTab) {
    docTab.classList.toggle("active", !isNote);
    docTab.setAttribute("aria-selected", !isNote ? "true" : "false");
  }
  if (notePanel) notePanel.classList.toggle("hidden", !isNote);
  if (docPanel) docPanel.classList.toggle("hidden", isNote);
}

function openKnowledgeAddModal(mode, item) {
  const editing = Boolean(item && item.id);
  state.knowledgeEditingId = editing ? item.id : null;
  setKnowledgeAddMode(editing ? "note" : mode || "note");

  const titleEl = $("kb-add-title");
  const tabs = $("kb-add-tabs");
  const noteTitle = $("kb-note-title");
  const noteContent = $("kb-note-content");
  const noteCategory = $("kb-note-category");
  const uploadCategory = $("kb-upload-category");
  const fileInput = $("kb-file-input");
  const uploadStatus = $("kb-upload-status");
  const noteForm = $("kb-note-form");
  const noteSubmit = noteForm
    ? noteForm.querySelector('button[type="submit"]')
    : null;

  if (titleEl) {
    titleEl.textContent = editing ? "Редактировать заметку" : "Добавить в базу";
  }
  buildKnowledgeCategoryOptions();
  if (tabs) tabs.classList.toggle("hidden", editing);
  if (noteTitle) noteTitle.value = editing ? item.title || "" : "";
  if (noteContent) noteContent.value = editing ? item.content || "" : "";
  if (noteCategory) {
    noteCategory.value = editing
      ? item.category_id || ""
      : state.knowledgeCategory || "";
  }
  if (uploadCategory) {
    uploadCategory.value = state.knowledgeCategory || "";
  }
  if (noteSubmit) {
    noteSubmit.textContent = editing
      ? "Сохранить изменения"
      : "Сохранить заметку";
  }
  if (fileInput) fileInput.value = "";
  if (uploadStatus) uploadStatus.textContent = "";
  renderKnowledgeFileInfo();
  updateKnowledgeNoteCounter();

  const modal = $("kb-add-modal");
  if (modal) modal.classList.remove("hidden");
  const tg = state.tg;
  if (tg && tg.BackButton && typeof tg.BackButton.show === "function") {
    try {
      tg.BackButton.show();
    } catch (err) {
      /* ignore */
    }
  }
  haptic("light");
  if (!editing && state.knowledgeAddMode === "note" && noteTitle) {
    setTimeout(() => noteTitle.focus(), 120);
  }
}

function closeKnowledgeAddModal() {
  if (state.knowledgeUploading) return;
  const modal = $("kb-add-modal");
  if (modal) modal.classList.add("hidden");
  state.knowledgeEditingId = null;
  const tg = state.tg;
  if (tg && tg.BackButton && typeof tg.BackButton.hide === "function") {
    try {
      tg.BackButton.hide();
    } catch (err) {
      /* ignore */
    }
  }
}

async function onKnowledgeNoteSubmit(event) {
  event.preventDefault();
  const titleEl = $("kb-note-title");
  const contentEl = $("kb-note-content");
  const categoryEl = $("kb-note-category");
  const btn = event.target.querySelector('button[type="submit"]');
  const content = contentEl ? contentEl.value.trim() : "";
  if (!content) {
    toast("Введите текст заметки", "error");
    if (contentEl) contentEl.focus();
    return;
  }
  const editingId = state.knowledgeEditingId;
  const originalText = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Сохраняю…";
  }
  try {
    const payload = {
      title: titleEl ? titleEl.value.trim() : "",
      content: content,
      category_id: (categoryEl && categoryEl.value) || null,
    };
    if (editingId) {
      await api("/knowledge/" + encodeURIComponent(editingId), {
        method: "PATCH",
        json: payload,
      });
      toast("Заметка обновлена");
    } else {
      await api("/knowledge/notes", { method: "POST", json: payload });
      toast("Заметка сохранена");
    }
    haptic("success");
    closeKnowledgeAddModal();
    await refreshKnowledgeViews();
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast(
      (err && err.message) ||
        (editingId
          ? "Не удалось обновить заметку"
          : "Не удалось сохранить заметку"),
      "error"
    );
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }
}

async function onKnowledgeUploadSubmit(event) {
  event.preventDefault();
  const input = $("kb-file-input");
  const status = $("kb-upload-status");
  const categoryEl = $("kb-upload-category");
  const btn = event.target.querySelector('button[type="submit"]');
  const file = input && input.files && input.files[0];
  if (!file) {
    toast("Выберите файл", "error");
    return;
  }
  const maxMb = Number(
    (state.me && state.me.limits && state.me.limits.max_upload_mb) || 20
  );
  if (file.size > maxMb * 1024 * 1024) {
    toast("Файл больше " + maxMb + " МБ", "error");
    return;
  }
  const originalText = btn ? btn.textContent : "";
  state.knowledgeUploading = true;
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Загружаю…";
  }
  if (status) {
    status.innerHTML =
      '<span class="kb-spinner" aria-hidden="true"></span> Загружаю и обрабатываю…';
  }
  try {
    const dataUrl = await readFileAsDataURL(file);
    const comma = dataUrl.indexOf(",");
    const base64 = comma >= 0 ? dataUrl.slice(comma + 1) : dataUrl;
    const data = await api("/knowledge/documents", {
      method: "POST",
      json: {
        filename: file.name,
        mime_type: file.type || "application/octet-stream",
        data_base64: base64,
        category_id: (categoryEl && categoryEl.value) || null,
      },
    });
    if (status) status.textContent = "";
    if (input) input.value = "";
    renderKnowledgeFileInfo();
    toast(
      data && data.truncated
        ? "Документ загружен (текст обрезан)"
        : "Документ добавлен в базу знаний"
    );
    haptic("success");
    state.knowledgeUploading = false;
    closeKnowledgeAddModal();
    await refreshKnowledgeViews();
  } catch (err) {
    if (status) status.textContent = "";
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось загрузить документ", "error");
  } finally {
    state.knowledgeUploading = false;
    if (btn) {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }
}

async function onKnowledgeQuerySubmit(event) {
  event.preventDefault();
  const submitter = event.submitter || document.activeElement;
  const action = submitter && submitter.getAttribute("data-kb-action");
  const input = $("kb-query-input");
  const query = input ? input.value : "";
  await knowledgeQuery(query, action === "ask" ? "ask" : "search");
}

function buildKnowledgeCategoryOptions() {
  for (const id of ["kb-note-category", "kb-upload-category"]) {
    const sel = $(id);
    if (!sel) continue;
    const previous = sel.value;
    sel.innerHTML = "";
    const none = document.createElement("option");
    none.value = "";
    none.textContent = "Без категории";
    sel.appendChild(none);
    for (const c of state.knowledgeCategories) {
      const opt = document.createElement("option");
      opt.value = c.id;
      opt.textContent = c.name;
      sel.appendChild(opt);
    }
    if (previous && state.knowledgeCategories.some((c) => c.id === previous)) {
      sel.value = previous;
    } else {
      sel.value = "";
    }
  }
}

function renderKnowledgeCategoriesList() {
  const list = $("kb-categories-list");
  if (!list) return;
  list.innerHTML = "";
  if (!state.knowledgeCategories.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Категорий пока нет. Создайте первую категорию.";
    list.appendChild(empty);
    return;
  }
  for (const c of state.knowledgeCategories) {
    const editing = state.knowledgeCategoryEditingId === c.id;
    const row = document.createElement("div");
    row.className = "kb-category-row" + (editing ? " editing" : "");
    row.setAttribute("data-id", c.id);

    if (!editing) {
      const view = document.createElement("div");
      view.className = "kb-category-view";
      const name = document.createElement("span");
      name.className = "kb-category-name";
      name.textContent = c.name;
      const edit = document.createElement("button");
      edit.type = "button";
      edit.className = "task-action icon-only";
      edit.setAttribute("data-action", "edit-category");
      edit.setAttribute("data-id", c.id);
      edit.setAttribute("aria-label", "Редактировать категорию");
      edit.innerHTML = iconSvg("pencil");
      view.append(name, edit);
      row.appendChild(view);
      list.appendChild(row);
      continue;
    }

    const input = document.createElement("input");
    input.type = "text";
    input.maxLength = KNOWLEDGE_CATEGORY_NAME_MAX;
    input.value = c.name;
    input.className = "kb-category-input";
    input.setAttribute("aria-label", "Название категории");

    const actions = document.createElement("div");
    actions.className = "task-actions";

    const save = document.createElement("button");
    save.type = "button";
    save.className = "task-action";
    save.setAttribute("data-action", "rename-category");
    save.setAttribute("data-id", c.id);
    save.innerHTML = iconSvg("check") + "<span>Сохранить</span>";
    actions.appendChild(save);

    const del = document.createElement("button");
    del.type = "button";
    del.className = "task-action danger";
    del.setAttribute("data-action", "delete-category");
    del.setAttribute("data-id", c.id);
    del.innerHTML = iconSvg("trash") + "<span>Удалить</span>";
    actions.appendChild(del);

    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        save.click();
      }
    });

    row.append(input, actions);
    list.appendChild(row);
  }
}

async function refreshKnowledgeCategories() {
  const data = await api("/knowledge/categories");
  state.knowledgeCategories = (data && data.categories) || [];
  if (
    state.knowledgeCategory &&
    !state.knowledgeCategories.some((c) => c.id === state.knowledgeCategory)
  ) {
    state.knowledgeCategory = "";
  }
  renderKnowledgeFilters();
  buildKnowledgeCategoryOptions();
  renderKnowledgeCategoriesList();
  updateKnowledgeScopeHint();
}

function updateKnowledgeCategoryCounter() {
  const input = $("kb-category-name");
  const counter = $("kb-category-counter");
  if (!input || !counter) return;
  counter.textContent = input.value.length + "/" + KNOWLEDGE_CATEGORY_NAME_MAX;
}

function openKnowledgeCategoriesModal() {
  state.knowledgeCategoryEditingId = null;
  renderKnowledgeCategoriesList();
  const input = $("kb-category-name");
  if (input) input.value = "";
  updateKnowledgeCategoryCounter();
  const modal = $("kb-categories-modal");
  if (modal) modal.classList.remove("hidden");
  haptic("light");
}

function closeKnowledgeCategoriesModal() {
  state.knowledgeCategoryEditingId = null;
  const modal = $("kb-categories-modal");
  if (modal) modal.classList.add("hidden");
}

async function onKnowledgeCategorySubmit(event) {
  event.preventDefault();
  const input = $("kb-category-name");
  const btn = event.target.querySelector('button[type="submit"]');
  const name = input ? input.value.trim() : "";
  if (!name) {
    toast("Введите название категории", "error");
    if (input) input.focus();
    return;
  }
  if (name.length > KNOWLEDGE_CATEGORY_NAME_MAX) {
    toast(
      "Название категории не длиннее " + KNOWLEDGE_CATEGORY_NAME_MAX + " символов",
      "error"
    );
    if (input) input.focus();
    return;
  }
  const originalText = btn ? btn.textContent : "";
  if (btn) {
    btn.disabled = true;
    btn.textContent = "Создаю…";
  }
  try {
    await api("/knowledge/categories", { method: "POST", json: { name } });
    if (input) input.value = "";
    updateKnowledgeCategoryCounter();
    toast("Категория создана");
    haptic("success");
    await refreshKnowledgeCategories();
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Не удалось создать категорию", "error");
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = originalText;
    }
  }
}

async function onKnowledgeCategoriesListClick(event) {
  const btn = event.target.closest("button[data-action]");
  if (!btn) return;
  const action = btn.getAttribute("data-action");
  const id = btn.getAttribute("data-id");
  if (!id) return;
  const row = btn.closest(".kb-category-row");
  const input = row ? row.querySelector(".kb-category-input") : null;

  if (action === "edit-category") {
    state.knowledgeCategoryEditingId = id;
    renderKnowledgeCategoriesList();
    haptic("light");
    const editInput = document.querySelector(
      '#kb-categories-list .kb-category-row[data-id="' + id + '"] .kb-category-input'
    );
    if (editInput) {
      editInput.focus();
      editInput.select();
    }
    return;
  }

  if (action === "rename-category") {
    const name = input ? input.value.trim() : "";
    if (!name) {
      toast("Введите название категории", "error");
      if (input) input.focus();
      return;
    }
    if (name.length > KNOWLEDGE_CATEGORY_NAME_MAX) {
      toast(
        "Название категории не длиннее " + KNOWLEDGE_CATEGORY_NAME_MAX + " символов",
        "error"
      );
      if (input) input.focus();
      return;
    }
    btn.disabled = true;
    try {
      await api("/knowledge/categories/" + encodeURIComponent(id), {
        method: "PATCH",
        json: { name },
      });
      state.knowledgeCategoryEditingId = null;
      toast("Категория переименована");
      haptic("success");
      await refreshKnowledgeCategories();
      await refreshKnowledgeViews();
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
      toast((err && err.message) || "Не удалось переименовать категорию", "error");
    } finally {
      btn.disabled = false;
    }
    return;
  }

  if (action === "delete-category") {
    const name = input ? input.value.trim() : "";
    const ok = await confirmDialog(
      name
        ? "Удалить категорию «" + name + "»? Материалы останутся без категории."
        : "Удалить категорию? Материалы останутся без категории."
    );
    if (!ok) return;
    btn.disabled = true;
    try {
      await api("/knowledge/categories/" + encodeURIComponent(id), {
        method: "DELETE",
      });
      if (state.knowledgeCategory === id) state.knowledgeCategory = "";
      state.knowledgeCategoryEditingId = null;
      toast("Категория удалена");
      haptic("success");
      await refreshKnowledgeCategories();
      await refreshKnowledgeViews();
    } catch (err) {
      if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
      toast((err && err.message) || "Не удалось удалить категорию", "error");
      btn.disabled = false;
    }
  }
}

function renderSubscription() {
  const me = state.me;
  if (!me) return;

  const subEl = $("subscription-card");
  const usageEl = $("usage-card");
  const plansEl = $("plans-list");
  const supportEl = $("support-card");
  if (!subEl || !usageEl || !plansEl || !supportEl) return;

  const currency =
    (me.subscription && me.subscription.plan && me.subscription.plan.currency) || "EUR";

  if (me.subscription && me.subscription.plan) {
    const sub = me.subscription;
    const plan = sub.plan;
    subEl.innerHTML =
      '<div class="card">' +
        "<h3>Текущая подписка</h3>" +
        '<div class="sub-plan">' + esc(plan.name || plan.code || "Тариф") + "</div>" +
        '<div class="task-meta">' +
          "<span>" + iconSvg("euro") + " " + esc(fmtPrice(plan.price_cents, plan.currency || currency)) + "</span>" +
          "<span>" + iconSvg("calendar") + " до " + esc(fmtDate(sub.expires_at)) + "</span>" +
          "<span>Статус: " + esc(sub.status || "—") + "</span>" +
        "</div>" +
      "</div>";
  } else {
    subEl.innerHTML =
      '<div class="card"><h3>Подписка</h3><div class="muted">Нет активной подписки</div></div>';
  }

  const u = me.usage || {};
  const monthLimit = Number(u.requests_limit) || 0;
  const monthUsed = Number(u.requests_this_month) || 0;
  const dayLimit = Number(u.daily_limit) || 0;
  const dayUsed = Number(u.requests_today) || 0;
  const monthPct = monthLimit > 0 ? Math.min(100, Math.round((monthUsed / monthLimit) * 100)) : 0;
  const dayPct = dayLimit > 0 ? Math.min(100, Math.round((dayUsed / dayLimit) * 100)) : 0;
  const cost = ((Number(u.cost_cents) || 0) / 100).toFixed(2);

  usageEl.innerHTML =
    '<div class="card">' +
      "<h3>Использование</h3>" +
      '<div class="usage-row"><span>Запросов за месяц</span><span>' + monthUsed + " / " + monthLimit + "</span></div>" +
      '<div class="progress"><div style="width:' + monthPct + '%"></div></div>' +
      '<div class="usage-row"><span>Запросов сегодня</span><span>' + dayUsed + " / " + dayLimit + "</span></div>" +
      '<div class="progress"><div style="width:' + dayPct + '%"></div></div>' +
      '<div class="task-meta">' +
        "<span>Токены: " + (Number(u.input_tokens) || 0) + " вх. / " + (Number(u.output_tokens) || 0) + " вых.</span>" +
        "<span>Стоимость AI: " + esc(cost) + " " + esc(currency) + "</span>" +
      "</div>" +
    "</div>";

  plansEl.innerHTML = "";
  const plans = me.plans || [];
  if (!plans.length) {
    const empty = document.createElement("div");
    empty.className = "empty-state";
    empty.textContent = "Тарифы недоступны";
    plansEl.appendChild(empty);
  } else {
    for (const p of plans) {
      const card = document.createElement("div");
      card.className = "card plan-card";
      card.innerHTML =
        '<div class="plan-head">' +
          '<div class="plan-name">' + esc(p.name || p.code) + "</div>" +
          '<div class="plan-price">' + esc(fmtPrice(p.price_cents, p.currency || currency)) + "</div>" +
        "</div>" +
        '<div class="task-meta">' +
          "<span>" + iconSvg("mail") + " " + (Number(p.requests_per_month) || 0) + " запросов/мес</span>" +
          "<span>" + iconSvg("calendar-days") + " " + (Number(p.daily_request_limit) || 0) + " в день</span>" +
        "</div>" +
        '<button class="btn primary plan-btn" type="button" data-plan="' + esc(p.code) + '">Оформить</button>';
      plansEl.appendChild(card);
    }
  }

  const email = me.support_email || "";
  supportEl.innerHTML =
    '<div class="card">' +
      "<h3>Поддержка</h3>" +
      (email
        ? '<div class="muted">Вопросы и помощь: <a class="link" href="mailto:' + esc(email) + '">' + esc(email) + "</a></div>"
        : '<div class="muted">Контакт поддержки не указан</div>') +
    "</div>";
}

async function onPlansClick(event) {
  const btn = event.target.closest("button[data-plan]");
  if (!btn) return;
  const code = btn.getAttribute("data-plan");
  if (!code) return;

  haptic("light");
  btn.disabled = true;
  try {
    const data = await api("/subscription/checkout", {
      method: "POST",
      json: { plan_code: code },
    });
    if (data && data.ok && data.checkout_url) {
      const url = data.checkout_url;
      if (!isSafeUrl(url)) {
        toast("Некорректная ссылка на оплату", "error");
        return;
      }
      if (state.tg && typeof state.tg.openLink === "function") {
        state.tg.openLink(url);
      } else {
        window.open(url, "_blank", "noopener");
      }
      toast("Открыта страница оплаты");
    } else {
      toast((data && data.error) || "Не удалось создать платёж", "error");
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Ошибка", "error");
  } finally {
    btn.disabled = false;
  }
}

function buildHourOptions() {
  const sel = $("set-digest-hour");
  if (!sel || sel.options.length) return;
  for (let h = 0; h < 24; h++) {
    const opt = document.createElement("option");
    opt.value = String(h);
    opt.textContent = (h < 10 ? "0" : "") + h + ":00";
    sel.appendChild(opt);
  }
}

const FALLBACK_TIMEZONES = [
  "UTC",
  "Europe/Kaliningrad", "Europe/Moscow", "Europe/Samara",
  "Asia/Yekaterinburg", "Asia/Omsk", "Asia/Novosibirsk",
  "Asia/Krasnoyarsk", "Asia/Irkutsk", "Asia/Yakutsk",
  "Asia/Vladivostok", "Asia/Magadan", "Asia/Kamchatka",
  "Europe/London", "Europe/Berlin", "Europe/Paris", "Europe/Madrid",
  "Europe/Rome", "Europe/Warsaw", "Europe/Kyiv", "Europe/Minsk",
  "Europe/Istanbul", "Europe/Helsinki", "Europe/Stockholm",
  "Asia/Almaty", "Asia/Tashkent", "Asia/Bishkek", "Asia/Yerevan",
  "Asia/Tbilisi", "Asia/Baku", "Asia/Dubai", "Asia/Tehran",
  "Asia/Karachi", "Asia/Kolkata", "Asia/Dhaka", "Asia/Bangkok",
  "Asia/Singapore", "Asia/Shanghai", "Asia/Hong_Kong", "Asia/Seoul",
  "Asia/Tokyo", "Asia/Jakarta", "Asia/Manila",
  "Africa/Cairo", "Africa/Casablanca", "Africa/Lagos",
  "Africa/Nairobi", "Africa/Johannesburg",
  "America/New_York", "America/Chicago", "America/Denver",
  "America/Los_Angeles", "America/Anchorage", "Pacific/Honolulu",
  "America/Toronto", "America/Vancouver", "America/Mexico_City",
  "America/Bogota", "America/Lima", "America/Santiago",
  "America/Sao_Paulo", "America/Argentina/Buenos_Aires",
  "Australia/Sydney", "Australia/Melbourne", "Australia/Brisbane",
  "Australia/Perth", "Australia/Adelaide", "Pacific/Auckland",
  "Pacific/Fiji",
];

function buildTimezoneOptions(currentValue) {
  const sel = $("set-timezone");
  if (!sel) return;
  const catalog = state.me && Array.isArray(state.me.timezones)
    ? state.me.timezones
    : [];

  let groups = [];
  if (catalog.length) {
    const byKey = new Map();
    catalog.forEach((item) => {
      if (!item || !item.value) return;
      const key = item.group || "other";
      let group = byKey.get(key);
      if (!group) {
        group = {
          key: key,
          label: item.group_label || "Другие",
          items: [],
        };
        byKey.set(key, group);
        groups.push(group);
      }
      group.items.push(item);
    });
  } else {
    let names = FALLBACK_TIMEZONES;
    try {
      if (typeof Intl !== "undefined" && typeof Intl.supportedValuesOf === "function") {
        const supported = Intl.supportedValuesOf("timeZone");
        if (supported && supported.length) names = supported;
      }
    } catch (err) {
      /* use static fallback */
    }
    groups = [{
      key: "all",
      label: "Часовые пояса",
      items: names.map((name) => ({ value: name, label: name, offset: "" })),
    }];
  }

  const selected = currentValue || "UTC";
  const hasSelected = groups.some((group) =>
    group.items.some((item) => item.value === selected)
  );
  if (!hasSelected) {
    let other = groups.find((group) => group.key === "other");
    if (!other) {
      other = { key: "other", label: "Другие", items: [] };
      groups.push(other);
    }
    other.items.push({ value: selected, label: selected, offset: "" });
  }

  sel.innerHTML = "";
  groups.forEach((group) => {
    const optgroup = document.createElement("optgroup");
    optgroup.label = group.label;
    group.items.forEach((item) => {
      const opt = document.createElement("option");
      opt.value = item.value;
      const parts = [];
      if (item.label && item.label !== item.value) parts.push(item.label);
      if (item.offset) parts.push(item.offset);
      opt.textContent = parts.length ? parts.join(" — ") : item.value;
      optgroup.appendChild(opt);
    });
    sel.appendChild(optgroup);
  });
}

function renderSettings() {
  const u = state.me && state.me.user;
  if (!u) return;

  const lang = $("set-language");
  if (lang) lang.value = u.language_code === "en" ? "en" : "ru";

  const tz = $("set-timezone");
  if (tz) {
    buildTimezoneOptions(u.timezone || "UTC");
    tz.value = u.timezone || "UTC";
  }

  const digestEnabled = $("set-digest-enabled");
  if (digestEnabled) digestEnabled.checked = !!u.digest_enabled;

  const freq = $("set-digest-frequency");
  if (freq) freq.value = u.digest_frequency === "weekly" ? "weekly" : "daily";

  let hour = 9;
  if (u.digest_hour !== null && u.digest_hour !== undefined && Number.isFinite(Number(u.digest_hour))) {
    hour = Number(u.digest_hour);
  }
  const hourSel = $("set-digest-hour");
  if (hourSel) hourSel.value = String(Math.max(0, Math.min(23, hour)));

  const instr = $("set-instructions");
  if (instr) instr.value = u.personal_instructions || "";

  state.settingsDirty = false;
}

async function onSettingsSubmit(event) {
  event.preventDefault();
  const btn = event.submitter || event.target.querySelector('button[type="submit"]');
  if (btn) btn.disabled = true;

  const body = {
    language_code: $("set-language").value,
    timezone: $("set-timezone").value.trim() || "UTC",
    digest_enabled: $("set-digest-enabled").checked,
    digest_frequency: $("set-digest-frequency").value,
    digest_hour: parseInt($("set-digest-hour").value, 10) || 0,
    personal_instructions: $("set-instructions").value,
  };

  try {
    const data = await api("/settings", { method: "PATCH", json: body });
    if (data && data.ok) {
      if (state.me && data.user) state.me.user = data.user;
      renderSettings();
      toast("Настройки сохранены");
    } else {
      toast((data && data.error) || "Не удалось сохранить", "error");
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Ошибка", "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function onClearHistory() {
  const ok = await confirmDialog("Очистить всю историю чата?");
  if (!ok) return;

  const btn = $("clear-history");
  if (btn) btn.disabled = true;
  try {
    const data = await api("/history/clear", { method: "POST" });
    if (data && data.ok) {
      state.history = [];
      state.chats = [];
      state.currentChatId = null;
      renderHistory();
      await loadChats().catch(() => {});
      toast("История очищена");
    } else {
      toast((data && data.error) || "Не удалось очистить историю", "error");
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Ошибка", "error");
  } finally {
    if (btn) btn.disabled = false;
  }
}

async function onDeleteAccount() {
  const ok = await confirmDialog("Удалить аккаунт и все данные? Это действие необратимо.");
  if (!ok) return;

  const btn = $("delete-account");
  if (btn) btn.disabled = true;
  try {
    const data = await api("/account", { method: "DELETE" });
    if (data && data.ok) {
      showBlocked("Аккаунт удалён. Спасибо за использование ClawSaaS!");
      if (state.tg && typeof state.tg.close === "function") {
        setTimeout(() => {
          try {
            state.tg.close();
          } catch (err) {
            /* ignore */
          }
        }, 1200);
      }
    } else {
      toast((data && data.error) || "Не удалось удалить аккаунт", "error");
      if (btn) btn.disabled = false;
    }
  } catch (err) {
    if (err instanceof ApiError && (err.status === 401 || err.status === 403)) return;
    toast((err && err.message) || "Ошибка", "error");
    if (btn) btn.disabled = false;
  }
}

function openChatForAdd() {
  switchTab("chat");
  const input = $("chat-input");
  if (input) setTimeout(() => input.focus(), 100);
}

function blurActiveInput() {
  const active = document.activeElement;
  if (!active) return;
  const tag = active.tagName;
  if (tag !== "INPUT" && tag !== "TEXTAREA" && !active.isContentEditable) return;
  active.blur();
}

function initHideKeyboardOnOutsideTap() {
  const section = $("tab-chat");
  if (!section) return;
  const TAP_SLOP = 10;
  let tracking = false;
  let startX = 0;
  let startY = 0;

  section.addEventListener("pointerdown", (event) => {
    const target = event.target;
    if (!(target instanceof Element)) {
      tracking = false;
      return;
    }
    // Тапы по composer'у и кнопке прикрепления файла не скрывают клавиатуру.
    if (target.closest("#chat-form, #attach-btn, #file-input")) {
      tracking = false;
      return;
    }
    tracking = true;
    startX = event.clientX;
    startY = event.clientY;
  });

  section.addEventListener("pointerup", (event) => {
    if (!tracking) return;
    tracking = false;
    if (Math.abs(event.clientX - startX) > TAP_SLOP) return;
    if (Math.abs(event.clientY - startY) > TAP_SLOP) return;
    blurActiveInput();
  });

  section.addEventListener("pointercancel", () => {
    tracking = false;
  });
}

function switchTab(tab) {
  if (state.activeTab === "chat" && tab !== "chat") blurActiveInput();
  state.activeTab = tab;
  document.querySelectorAll(".tab-btn").forEach((b) => {
    const active = b.getAttribute("data-tab") === tab;
    b.classList.toggle("active", active);
    if (active) b.setAttribute("aria-current", "page");
    else b.removeAttribute("aria-current");
  });
  document.querySelectorAll(".section").forEach((s) => {
    s.classList.toggle("active", s.id === "tab-" + tab);
  });

  if (tab === "chat") scrollChat();
  if (tab === "tasks") loadTasks().catch(handleLoadError);
  if (tab === "reminders") loadReminders().catch(handleLoadError);
  if (tab === "knowledge") loadKnowledge().catch(handleLoadError);
  if (tab === "settings") {
    loadMe().catch(handleLoadError);
    if (!state.settingsDirty) renderSettings();
  }
}

function bindEvents() {
  const tabbar = $("tabbar");
  if (tabbar) {
    tabbar.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-tab]");
      if (!btn) return;
      const tab = btn.getAttribute("data-tab");
      if (tab !== state.activeTab) haptic("light");
      switchTab(tab);
    });
  }

  const chatForm = $("chat-form");
  if (chatForm) {
    chatForm.addEventListener("submit", (event) => {
      event.preventDefault();
      sendChat();
    });
  }
  const chatsOpen = $("chats-open");
  if (chatsOpen) chatsOpen.addEventListener("click", openChatsModal);
  const chatsClose = $("chats-close");
  if (chatsClose) chatsClose.addEventListener("click", closeChatsModal);
  const chatNew = $("chat-new");
  if (chatNew) chatNew.addEventListener("click", createChat);
  const chatsModal = $("chats-modal");
  if (chatsModal) {
    chatsModal.addEventListener("click", (event) => {
      if (event.target === chatsModal) closeChatsModal();
    });
  }
  const renameForm = $("chat-rename-form");
  if (renameForm) renameForm.addEventListener("submit", submitRenameChat);
  const renameClose = $("chat-rename-close");
  if (renameClose) renameClose.addEventListener("click", closeRenameChatModal);
  const renameModal = $("chat-rename-modal");
  if (renameModal) {
    renameModal.addEventListener("click", (event) => {
      if (event.target === renameModal) closeRenameChatModal();
    });
  }
  initHideKeyboardOnOutsideTap();

  const chatInput = $("chat-input");
  if (chatInput) {
    chatInput.addEventListener("input", (event) => autoGrow(event.target));
    chatInput.addEventListener("focus", () => {
      setTimeout(scrollChat, 150);
    });
    chatInput.addEventListener("keydown", (event) => {
      if (event.key === "Enter" && !event.shiftKey && !event.isComposing) {
        event.preventDefault();
        sendChat();
      }
    });
  }
  const attachBtn = $("attach-btn");
  if (attachBtn) {
    attachBtn.addEventListener("click", () => {
      const fi = $("file-input");
      if (fi) fi.click();
    });
  }
  const fileInput = $("file-input");
  if (fileInput) fileInput.addEventListener("change", onFileSelected);

  initPullToRefresh();

  const genOpen = $("gen-open");
  if (genOpen) genOpen.addEventListener("click", () => openGenModal("image"));
  const genClose = $("gen-close");
  if (genClose) genClose.addEventListener("click", closeGenModal);
  const genTabImage = $("gen-tab-image");
  if (genTabImage) genTabImage.addEventListener("click", () => setGenMode("image"));
  const genTabVideo = $("gen-tab-video");
  if (genTabVideo) genTabVideo.addEventListener("click", () => setGenMode("video"));
  const imageGenerate = $("image-generate");
  if (imageGenerate) imageGenerate.addEventListener("click", generateImage);
  const videoGenerate = $("video-generate");
  if (videoGenerate) videoGenerate.addEventListener("click", generateVideo);
  const genModal = $("gen-modal");
  if (genModal) {
    genModal.addEventListener("click", (event) => {
      if (event.target === genModal) closeGenModal();
    });
  }
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    const taskEditModal = $("task-edit-modal");
    if (taskEditModal && !taskEditModal.classList.contains("hidden")) {
      closeTaskEditModal();
      return;
    }
    const kbCategoriesModal = $("kb-categories-modal");
    if (kbCategoriesModal && !kbCategoriesModal.classList.contains("hidden")) {
      closeKnowledgeCategoriesModal();
      return;
    }
    const kbAddModal = $("kb-add-modal");
    if (kbAddModal && !kbAddModal.classList.contains("hidden")) {
      closeKnowledgeAddModal();
      return;
    }
    const renameModal = $("chat-rename-modal");
    if (renameModal && !renameModal.classList.contains("hidden")) {
      closeRenameChatModal();
      return;
    }
    const chatsModal = $("chats-modal");
    if (chatsModal && !chatsModal.classList.contains("hidden")) {
      closeChatsModal();
      return;
    }
    const modal = $("gen-modal");
    if (modal && !modal.classList.contains("hidden")) closeGenModal();
  });

  const taskFilters = $("task-filters");
  if (taskFilters) {
    taskFilters.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-view]");
      if (!btn) return;
      state.taskView = btn.getAttribute("data-view") || "all";
      haptic("light");
      document.querySelectorAll("#task-filters .chip").forEach((c) => {
        const active = c === btn;
        c.classList.toggle("active", active);
        c.setAttribute("aria-pressed", active ? "true" : "false");
      });
      loadTasks().catch(handleLoadError);
    });
  }
  const taskAddChat = $("task-add-chat");
  if (taskAddChat) taskAddChat.addEventListener("click", openChatForAdd);
  const tasksList = $("tasks-list");
  if (tasksList) tasksList.addEventListener("click", onTasksListClick);
  const taskEditForm = $("task-edit-form");
  if (taskEditForm) taskEditForm.addEventListener("submit", onTaskEditSubmit);
  const taskEditClose = $("task-edit-close");
  if (taskEditClose) taskEditClose.addEventListener("click", closeTaskEditModal);
  const taskEditModal = $("task-edit-modal");
  if (taskEditModal) {
    taskEditModal.addEventListener("click", (event) => {
      if (event.target === taskEditModal) closeTaskEditModal();
    });
  }

  const reminderAddChat = $("reminder-add-chat");
  if (reminderAddChat) reminderAddChat.addEventListener("click", openChatForAdd);
  const remindersList = $("reminders-list");
  if (remindersList) remindersList.addEventListener("click", onRemindersListClick);

  const kbFilters = $("kb-filters");
  if (kbFilters) {
    kbFilters.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-category]");
      if (!btn) return;
      state.knowledgeCategory = btn.getAttribute("data-category") || "";
      haptic("light");
      document.querySelectorAll("#kb-filters .chip").forEach((c) => {
        const active = c === btn;
        c.classList.toggle("active", active);
        c.setAttribute("aria-pressed", active ? "true" : "false");
      });
      updateKnowledgeScopeHint();
      clearKnowledgeAnswer();
      loadKnowledge().catch(handleLoadError);
      if (state.knowledgeSearchQuery) {
        knowledgeQuery(state.knowledgeSearchQuery, "search");
      }
    });
  }
  const kbList = $("kb-list");
  if (kbList) kbList.addEventListener("click", onKnowledgeListClick);
  const kbSearchResults = $("kb-search-results");
  if (kbSearchResults) {
    kbSearchResults.addEventListener("click", onKnowledgeListClick);
  }
  const kbNoteForm = $("kb-note-form");
  if (kbNoteForm) kbNoteForm.addEventListener("submit", onKnowledgeNoteSubmit);
  const kbUploadForm = $("kb-upload-form");
  if (kbUploadForm) kbUploadForm.addEventListener("submit", onKnowledgeUploadSubmit);
  const kbQueryForm = $("kb-query-form");
  if (kbQueryForm) kbQueryForm.addEventListener("submit", onKnowledgeQuerySubmit);
  const kbQueryInput = $("kb-query-input");
  if (kbQueryInput) {
    const onQueryInput = () => {
      updateKnowledgeSearchClear();
      if (!kbQueryInput.value.trim() && state.knowledgeSearchQuery) {
        clearKnowledgeSearchResults();
      }
    };
    kbQueryInput.addEventListener("input", onQueryInput);
    kbQueryInput.addEventListener("search", onQueryInput);
  }
  const kbQueryClear = $("kb-query-clear");
  if (kbQueryClear) {
    kbQueryClear.addEventListener("click", () => {
      clearKnowledgeSearch();
      if (kbQueryInput) kbQueryInput.focus();
      haptic("light");
    });
  }
  const kbAnswer = $("kb-answer");
  if (kbAnswer) {
    kbAnswer.addEventListener("click", (event) => {
      const btn = event.target.closest("button[data-action]");
      if (!btn) return;
      const action = btn.getAttribute("data-action");
      if (action === "clear-answer") {
        clearKnowledgeAnswer();
        return;
      }
      if (action === "open-item") {
        openKnowledgeItem(btn.getAttribute("data-id"));
      }
    });
  }
  const kbAddOpen = $("kb-add-open");
  if (kbAddOpen) {
    kbAddOpen.addEventListener("click", () => openKnowledgeAddModal("note"));
  }
  const kbCategoriesOpen = $("kb-categories-open");
  if (kbCategoriesOpen) {
    kbCategoriesOpen.addEventListener("click", openKnowledgeCategoriesModal);
  }
  const kbCategoriesClose = $("kb-categories-close");
  if (kbCategoriesClose) {
    kbCategoriesClose.addEventListener("click", closeKnowledgeCategoriesModal);
  }
  const kbCategoriesModal = $("kb-categories-modal");
  if (kbCategoriesModal) {
    kbCategoriesModal.addEventListener("click", (event) => {
      if (event.target === kbCategoriesModal) closeKnowledgeCategoriesModal();
    });
  }
  const kbCategoryForm = $("kb-category-form");
  if (kbCategoryForm) {
    kbCategoryForm.addEventListener("submit", onKnowledgeCategorySubmit);
  }
  const kbCategoryName = $("kb-category-name");
  if (kbCategoryName) {
    kbCategoryName.addEventListener("input", updateKnowledgeCategoryCounter);
  }
  const kbCategoriesList = $("kb-categories-list");
  if (kbCategoriesList) {
    kbCategoriesList.addEventListener("click", onKnowledgeCategoriesListClick);
  }
  const kbAddClose = $("kb-add-close");
  if (kbAddClose) kbAddClose.addEventListener("click", closeKnowledgeAddModal);
  const kbAddModal = $("kb-add-modal");
  if (kbAddModal) {
    kbAddModal.addEventListener("click", (event) => {
      if (event.target === kbAddModal) closeKnowledgeAddModal();
    });
  }
  const kbAddTabNote = $("kb-add-tab-note");
  if (kbAddTabNote) {
    kbAddTabNote.addEventListener("click", () => setKnowledgeAddMode("note"));
  }
  const kbAddTabDoc = $("kb-add-tab-doc");
  if (kbAddTabDoc) {
    kbAddTabDoc.addEventListener("click", () => setKnowledgeAddMode("doc"));
  }
  const kbFileInput = $("kb-file-input");
  if (kbFileInput) kbFileInput.addEventListener("change", renderKnowledgeFileInfo);
  const kbNoteContent = $("kb-note-content");
  if (kbNoteContent) {
    kbNoteContent.addEventListener("input", updateKnowledgeNoteCounter);
  }

  const plansList = $("plans-list");
  if (plansList) plansList.addEventListener("click", onPlansClick);

  const settingsForm = $("settings-form");
  if (settingsForm) {
    settingsForm.addEventListener("submit", onSettingsSubmit);
    settingsForm.addEventListener("input", () => {
      state.settingsDirty = true;
    });
    settingsForm.addEventListener("change", () => {
      state.settingsDirty = true;
    });
  }
  const clearBtn = $("clear-history");
  if (clearBtn) clearBtn.addEventListener("click", onClearHistory);
  const deleteBtn = $("delete-account");
  if (deleteBtn) deleteBtn.addEventListener("click", onDeleteAccount);
}

async function bootstrap() {
  try {
    await loadMe();
  } catch (err) {
    handleLoadError(err);
    return;
  }
  renderSettings();
  await loadChats().catch(handleLoadError);
  await Promise.all([
    loadHistory().catch(handleLoadError),
    loadTasks().catch(handleLoadError),
    loadReminders().catch(handleLoadError),
    loadKnowledge().catch(handleLoadError),
  ]);
}

function applySafeArea(tg) {
  if (!tg) return;
  const root = document.documentElement;
  const safe = tg.safeAreaInset || {};
  const content = tg.contentSafeAreaInset || {};
  const set = (name, value) => {
    if (typeof value === "number" && Number.isFinite(value)) {
      root.style.setProperty(name, `${Math.max(0, value)}px`);
    }
  };
  set("--tg-safe-area-inset-top", safe.top);
  set("--tg-safe-area-inset-bottom", safe.bottom);
  set("--tg-safe-area-inset-left", safe.left);
  set("--tg-safe-area-inset-right", safe.right);
  set("--tg-content-safe-area-inset-top", content.top);
  set("--tg-content-safe-area-inset-bottom", content.bottom);
  set("--tg-content-safe-area-inset-left", content.left);
  set("--tg-content-safe-area-inset-right", content.right);
}

function applyFullscreenState(tg) {
  const fullscreen = Boolean(tg && tg.isFullscreen);
  document.documentElement.classList.toggle("tg-fullscreen", fullscreen);
  applySafeArea(tg);
}

function applyTheme(tg) {
  if (!tg) return;
  const tp = tg.themeParams || {};
  try {
    document.documentElement.style.colorScheme = tg.colorScheme === "dark" ? "dark" : "light";
    if (tp.bg_color && typeof tg.setBackgroundColor === "function") {
      tg.setBackgroundColor(tp.bg_color);
    }
    const header = tp.secondary_bg_color || tp.bg_color;
    if (header && typeof tg.setHeaderColor === "function") {
      tg.setHeaderColor(header);
    }
    const bottomBar = tp.bottom_bar_bg_color || tp.secondary_bg_color;
    if (bottomBar && typeof tg.setBottomBarColor === "function") {
      tg.setBottomBarColor(bottomBar);
    }
  } catch (err) {
    /* ignore Telegram API errors */
  }
}

function init() {
  const tg = window.Telegram && window.Telegram.WebApp;
  if (!tg || !tg.initData) {
    showBlocked("Откройте приложение через Telegram");
    return;
  }

  state.tg = tg;
  try {
    tg.ready();
    tg.expand();
    if (typeof tg.requestFullscreen === "function" && !tg.isFullscreen) {
      try {
        tg.requestFullscreen();
      } catch (err) {
        /* ignore Telegram API errors */
      }
    }
    if (typeof tg.disableVerticalSwipes === "function") tg.disableVerticalSwipes();
    applySafeArea(tg);
    applyTheme(tg);
    if (typeof tg.onEvent === "function") {
      tg.onEvent("themeChanged", () => applyTheme(tg));
      tg.onEvent("viewportChanged", () => {
        if (state.activeTab === "chat") setTimeout(scrollChat, 60);
      });
      tg.onEvent("fullscreenChanged", () => {
        applyFullscreenState(tg);
        applyTheme(tg);
        if (state.activeTab === "chat") setTimeout(scrollChat, 60);
      });
      tg.onEvent("fullscreenFailed", () => {
        applyFullscreenState(tg);
        try {
          tg.expand();
        } catch (err) {
          /* ignore Telegram API errors */
        }
      });
      tg.onEvent("safeAreaChanged", () => applySafeArea(tg));
      tg.onEvent("contentSafeAreaChanged", () => applySafeArea(tg));
    }
    if (tg.BackButton && typeof tg.BackButton.onClick === "function") {
      tg.BackButton.onClick(() => {
        const taskEditModal = $("task-edit-modal");
        if (taskEditModal && !taskEditModal.classList.contains("hidden")) {
          closeTaskEditModal();
          return;
        }
        const kbCategoriesModal = $("kb-categories-modal");
        if (kbCategoriesModal && !kbCategoriesModal.classList.contains("hidden")) {
          closeKnowledgeCategoriesModal();
          return;
        }
        const kbAddModal = $("kb-add-modal");
        if (kbAddModal && !kbAddModal.classList.contains("hidden")) {
          closeKnowledgeAddModal();
          return;
        }
        const modal = $("gen-modal");
        if (modal && !modal.classList.contains("hidden")) closeGenModal();
      });
    }
  } catch (err) {
    /* ignore Telegram API errors */
  }

  const app = $("app");
  if (app) app.classList.remove("hidden");

  buildHourOptions();
  buildKnowledgeCategoryOptions();
  bindEvents();
  bootstrap();
}

if (document.readyState === "loading") {
  document.addEventListener("DOMContentLoaded", init);
} else {
  init();
}
