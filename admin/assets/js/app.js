/* ClawSaaS Admin Panel */
"use strict";

const API = "/api/admin";
let csrfToken = null;

// ---------------------------------------------------------------------
// API helper
// ---------------------------------------------------------------------

async function api(path, options = {}) {
  const headers = Object.assign({}, options.headers);
  if (options.method && options.method !== "GET") {
    headers["Content-Type"] = "application/json";
    headers["X-CSRF-Token"] = csrfToken || "";
  }
  const res = await fetch(API + path, Object.assign({}, options, { headers, credentials: "same-origin" }));
  if (res.status === 401) {
    showLogin();
    throw new Error("Сессия истекла. Войдите заново.");
  }
  if (!res.ok) {
    let detail = res.statusText;
    try {
      const body = await res.json();
      if (body.detail) detail = body.detail;
    } catch (e) { /* ignore */ }
    throw new Error(detail);
  }
  return res.json();
}

function fmtMoney(cents) {
  return (cents / 100).toFixed(2) + " €";
}

function fmtDate(iso) {
  if (!iso) return "—";
  // Backend timestamps are UTC. Add "Z" when the offset is missing so the
  // browser converts them to the viewer's local time instead of treating
  // them as already-local.
  const hasTz = /(?:Z|[+-]\d{2}:?\d{2})$/.test(iso);
  return new Date(hasTz ? iso : iso + "Z").toLocaleString("ru-RU");
}

function esc(value) {
  const div = document.createElement("div");
  div.textContent = value == null ? "" : String(value);
  return div.innerHTML;
}

// ---------------------------------------------------------------------
// Views
// ---------------------------------------------------------------------

function showLogin() {
  document.getElementById("app-view").classList.add("hidden");
  document.getElementById("login-view").classList.remove("hidden");
  csrfToken = null;
}

function showApp(username) {
  document.getElementById("login-view").classList.add("hidden");
  document.getElementById("app-view").classList.remove("hidden");
  document.getElementById("admin-name").textContent = username;
  loadDashboard();
}

// ---------------------------------------------------------------------
// Login / logout
// ---------------------------------------------------------------------

document.getElementById("login-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const errorEl = document.getElementById("login-error");
  errorEl.classList.add("hidden");
  try {
    const data = await api("/login", {
      method: "POST",
      body: JSON.stringify({
        username: document.getElementById("login-username").value,
        password: document.getElementById("login-password").value,
      }),
    });
    csrfToken = data.csrf_token;
    showApp(data.username);
  } catch (err) {
    errorEl.textContent = err.message;
    errorEl.classList.remove("hidden");
  }
});

document.getElementById("logout-btn").addEventListener("click", async () => {
  try {
    await api("/logout", { method: "POST" });
  } catch (e) { /* ignore */ }
  showLogin();
});

// ---------------------------------------------------------------------
// Tabs
// ---------------------------------------------------------------------

const tabLoaders = {
  dashboard: loadDashboard,
  users: () => loadUsers(),
  subscriptions: loadSubscriptions,
  payments: loadPayments,
  reminders: loadReminders,
  system: loadSystem,
  settings: loadSettings,
};

document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    document.querySelectorAll(".tab").forEach((t) => t.classList.add("hidden"));
    const tab = btn.dataset.tab;
    document.getElementById("tab-" + tab).classList.remove("hidden");
    tabLoaders[tab]();
  });
});

// ---------------------------------------------------------------------
// Dashboard
// ---------------------------------------------------------------------

async function loadDashboard() {
  const data = await api("/dashboard");
  const cards = [
    ["Всего пользователей", data.total_users],
    ["Активные подписки", data.active_subscriptions],
    ["MRR", fmtMoney(data.mrr_cents)],
    ["Доход (месяц)", fmtMoney(data.revenue_month_cents)],
    ["Доход (всего)", fmtMoney(data.revenue_total_cents)],
    ["Запросов (месяц)", data.requests_month],
    ["Затраты AI (месяц)", fmtMoney(data.ai_cost_month_cents)],
    ["Маржа (месяц)", fmtMoney(data.margin_month_cents)],
  ];
  document.getElementById("dashboard-cards").innerHTML = cards
    .map(
      ([label, value]) =>
        `<div class="card"><div class="label">${esc(label)}</div><div class="value">${esc(value)}</div></div>`
    )
    .join("");
}

// ---------------------------------------------------------------------
// Users
// ---------------------------------------------------------------------

async function loadUsers() {
  const q = document.getElementById("users-search").value.trim();
  const errorEl = document.getElementById("users-error");
  errorEl.classList.add("hidden");
  try {
    const data = await api("/users" + (q ? "?q=" + encodeURIComponent(q) : ""));
    const tbody = document.querySelector("#users-table tbody");
    tbody.innerHTML = data.users
      .map((u) => {
        const sub = u.subscription;
        const subText = sub
          ? `${esc(sub.plan_name)} (${esc(sub.status)})`
          : "—";
        const statusBadge = u.is_blocked
          ? '<span class="badge err">заблокирован</span>'
          : '<span class="badge ok">активен</span>';
        const action = u.is_blocked
          ? `<button class="btn" data-action="unblock" data-id="${esc(u.id)}">Разблокировать</button>`
          : `<button class="btn danger" data-action="block" data-id="${esc(u.id)}">Блокировать</button>`;
        return `<tr>
          <td>${esc(u.telegram_id)}</td>
          <td>${esc(u.username || "—")}</td>
          <td>${esc(fmtDate(u.created_at))}</td>
          <td>${subText}</td>
          <td>${esc(u.requests_this_month)}</td>
          <td>${statusBadge}</td>
          <td>${action}</td>
        </tr>`;
      })
      .join("");

    tbody.querySelectorAll("button[data-action]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const action = btn.dataset.action;
        try {
          await api(`/users/${btn.dataset.id}/${action}`, { method: "POST" });
          loadUsers();
        } catch (err) {
          errorEl.textContent = err.message;
          errorEl.classList.remove("hidden");
        }
      });
    });
  } catch (err) {
    errorEl.textContent = err.message;
    errorEl.classList.remove("hidden");
  }
}

document.getElementById("users-search-btn").addEventListener("click", () => loadUsers());
document.getElementById("users-search").addEventListener("keydown", (e) => {
  if (e.key === "Enter") loadUsers();
});

// ---------------------------------------------------------------------
// Subscriptions
// ---------------------------------------------------------------------

async function loadSubscriptions() {
  const status = document.getElementById("subs-filter").value;
  const data = await api("/subscriptions?status=" + encodeURIComponent(status));
  const tbody = document.querySelector("#subs-table tbody");
  tbody.innerHTML = data.subscriptions
    .map(
      (s) => `<tr>
        <td>${esc(s.telegram_id)}</td>
        <td>${esc(s.plan_name)}</td>
        <td>${esc(s.status)}</td>
        <td>${esc(s.provider)}</td>
        <td>${esc(fmtDate(s.started_at))}</td>
        <td>${esc(fmtDate(s.expires_at))}</td>
      </tr>`
    )
    .join("");
}

document.getElementById("subs-filter").addEventListener("change", loadSubscriptions);

// ---------------------------------------------------------------------
// Payments
// ---------------------------------------------------------------------

async function loadPayments() {
  const data = await api("/payments");
  const tbody = document.querySelector("#payments-table tbody");
  tbody.innerHTML = data.payments
    .map(
      (p) => `<tr>
        <td>${esc(p.user_id.slice(0, 8))}…</td>
        <td>${esc(p.provider)}</td>
        <td>${esc(fmtMoney(p.amount_cents))}</td>
        <td>${esc(p.currency)}</td>
        <td>${esc(p.status)}</td>
        <td>${esc(fmtDate(p.created_at))}</td>
      </tr>`
    )
    .join("");
}

// ---------------------------------------------------------------------
// Reminders
// ---------------------------------------------------------------------

async function loadReminders() {
  const status = document.getElementById("reminders-filter").value;
  const data = await api(
    "/reminders" + (status ? "?status=" + encodeURIComponent(status) : "")
  );
  const tbody = document.querySelector("#reminders-table tbody");
  tbody.innerHTML = data.reminders
    .map(
      (r) => `<tr>
        <td>${esc(r.telegram_id == null ? "—" : r.telegram_id)}</td>
        <td>${esc(r.text)}</td>
        <td>${esc(fmtDate(r.due_at))}</td>
        <td>${esc(r.recurrence || "—")}</td>
        <td>${esc(r.status)}</td>
        <td>${esc(fmtDate(r.sent_at))}</td>
      </tr>`
    )
    .join("");
}

document
  .getElementById("reminders-filter")
  .addEventListener("change", loadReminders);

// ---------------------------------------------------------------------
// System
// ---------------------------------------------------------------------

async function loadSystem() {
  const data = await api("/system");
  const statusCard = (label, info, extra) => {
    const ok = info.ok;
    return `<div class="card">
      <div class="label">${esc(label)}</div>
      <div class="value ${ok ? "ok" : "err"}">${ok ? "OK" : "ПРОБЛЕМА"}</div>
      <div class="muted">${esc(info.detail || "")}${extra ? " · " + esc(extra) : ""}</div>
    </div>`;
  };
  document.getElementById("system-cards").innerHTML =
    statusCard("OpenClaw Gateway", data.openclaw) +
    statusCard("PostgreSQL", data.postgres) +
    statusCard("Redis", data.redis) +
    statusCard(
      "Backend",
      data.backend,
      data.backend.uptime_seconds != null ? "uptime " + data.backend.uptime_seconds + "s" : ""
    );

  const errors = await api("/errors");
  const tbody = document.querySelector("#errors-table tbody");
  tbody.innerHTML = errors.errors
    .map(
      (e) => `<tr>
        <td>${esc(e.telegram_id)}</td>
        <td>${esc(fmtDate(e.created_at))}</td>
        <td>${esc(e.model || "—")}</td>
        <td>${esc(e.latency_ms == null ? "—" : e.latency_ms)}</td>
      </tr>`
    )
    .join("");
}

// ---------------------------------------------------------------------
// Settings
// ---------------------------------------------------------------------

async function loadSettings() {
  const data = await api("/settings");
  const tbody = document.querySelector("#plans-table tbody");
  tbody.innerHTML = data.plans
    .map(
      (p) => `<tr data-plan="${esc(p.id)}">
        <td>${esc(p.code)}</td>
        <td><input class="plan-price" type="number" min="0" step="1" value="${esc(p.price_cents)}" style="width:90px"></td>
        <td><input class="plan-month" type="number" min="0" step="1" value="${esc(p.requests_per_month)}" style="width:90px"></td>
        <td><input class="plan-day" type="number" min="0" step="1" value="${esc(p.daily_request_limit)}" style="width:90px"></td>
        <td>${p.is_active ? '<span class="badge ok">да</span>' : '<span class="badge err">нет</span>'}</td>
        <td><button class="btn" data-action="save-plan">Сохранить</button></td>
      </tr>`
    )
    .join("");

  tbody.querySelectorAll("button[data-action='save-plan']").forEach((btn) => {
    btn.addEventListener("click", async () => {
      const row = btn.closest("tr");
      try {
        await api(`/plans/${row.dataset.plan}`, {
          method: "POST",
          body: JSON.stringify({
            price_cents: parseInt(row.querySelector(".plan-price").value, 10),
            requests_per_month: parseInt(row.querySelector(".plan-month").value, 10),
            daily_request_limit: parseInt(row.querySelector(".plan-day").value, 10),
          }),
        });
        btn.textContent = "Сохранено ✓";
        setTimeout(() => (btn.textContent = "Сохранить"), 2000);
      } catch (err) {
        btn.textContent = "Ошибка";
      }
    });
  });

  const settings = data.settings;
  document.getElementById("set-ai-model").value = settings.ai_model || "";
  document.getElementById("set-support-email").value = settings.support_email || "";
  document.getElementById("set-service-name").value = settings.service_name || "";
  document.getElementById("set-instructions").value = settings.system_instructions || "";
  document.getElementById("set-digest-enabled").checked =
    (settings.digest_enabled || "true").toLowerCase() !== "false";
  document.getElementById("set-sub-reminder-days").value =
    settings.subscription_reminder_days || "3";
}

document.getElementById("settings-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const msg = document.getElementById("settings-msg");
  try {
    await api("/settings", {
      method: "POST",
      body: JSON.stringify({
        ai_model: document.getElementById("set-ai-model").value || null,
        support_email: document.getElementById("set-support-email").value || null,
        service_name: document.getElementById("set-service-name").value || null,
        system_instructions: document.getElementById("set-instructions").value || null,
        digest_enabled: document.getElementById("set-digest-enabled").checked,
        subscription_reminder_days: parseInt(
          document.getElementById("set-sub-reminder-days").value,
          10
        ),
      }),
    });
    msg.textContent = "Сохранено ✓";
  } catch (err) {
    msg.textContent = "Ошибка: " + err.message;
  }
});

// ---------------------------------------------------------------------
// Boot: check existing session
// ---------------------------------------------------------------------

(async () => {
  try {
    const me = await api("/me");
    csrfToken = me.csrf_token;
    showApp(me.username);
  } catch (e) {
    showLogin();
  }
})();