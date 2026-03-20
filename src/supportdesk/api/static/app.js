"use strict";
const $ = (id) => document.getElementById(id);
let customers = [];
let threadId = null;
let waiting = null; // poll timer while a refund waits for review

async function api(path, options = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...options });
  const body = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(body.detail || res.statusText);
  return body;
}

function add(role, text, extra = "") {
  const div = document.createElement("div");
  div.className = `msg ${role} ${extra}`;
  div.textContent = text;
  $("log").appendChild(div);
  $("log").scrollTop = $("log").scrollHeight;
}

function showTrace(r) {
  const tags = [`<span class="tag status-${r.status}">${r.status.replace("_", " ")}</span>`];
  r.tool_calls.forEach((t) => tags.push(`<span class="tag">tool: ${t}</span>`));
  r.guard_events.forEach((g) => tags.push(`<span class="tag guard">guardrail: ${g}</span>`));
  tags.push(`<span class="tag">model calls: ${r.llm_calls}</span>`, `<span class="tag">${Math.round(r.latency_ms)} ms</span>`);
  $("trace").innerHTML = tags.join("");
}

function currentCustomer() { return $("customer").value; }

function renderOrders() {
  const c = customers.find((x) => x.id === currentCustomer());
  $("orders").textContent = c ? "Orders: " + c.orders.map((o) => `${o.id} (${o.status}, ${o.items})`).join(" · ") : "";
}

function newThread() {
  threadId = null;
  clearInterval(waiting);
  $("log").innerHTML = "";
  add("assistant", "Hello! I can help with your orders, returns and refunds. What can I do for you?");
  renderOrders();
}

async function send(text) {
  if (!text.trim()) return;
  add("customer", text);
  $("input").value = "";
  $("form").querySelector("button").disabled = true;
  try {
    const r = await api("/api/chat", { method: "POST", body: JSON.stringify({ customer_id: currentCustomer(), thread_id: threadId, message: text }) });
    threadId = r.thread_id;
    add(r.status === "pending_approval" ? "system" : "assistant", r.reply, r.status === "blocked" ? "blocked" : "");
    showTrace(r);
    if (r.status === "pending_approval") watchThread();
    loadApprovals();
  } catch (e) {
    add("system", e.message);
  } finally {
    $("form").querySelector("button").disabled = false;
  }
}

function watchThread() {
  clearInterval(waiting);
  waiting = setInterval(async () => {
    const t = await api(`/api/threads/${threadId}?customer_id=${currentCustomer()}`);
    const last = t.messages[t.messages.length - 1];
    if (last && last.role === "assistant") {
      clearInterval(waiting);
      add("assistant", last.text);
    }
  }, 3000);
}

async function loadApprovals() {
  const rows = await api("/api/approvals").catch(() => []);
  $("approvals").innerHTML = rows.length ? "" : '<p class="hint">Nothing to review.</p>';
  rows.forEach((r) => {
    const div = document.createElement("div");
    div.className = "approval";
    div.innerHTML = `<strong>${r.amount}</strong> for order ${r.order_id} (${r.sku}) · ${r.customer}<div class="hint"></div>
      <div class="actions"><button data-ok="1">Approve</button><button class="bad" data-ok="0">Reject</button></div>`;
    div.querySelector(".hint").textContent = `Reason: ${r.reason}`;
    div.querySelectorAll("button").forEach((b) => b.addEventListener("click", async () => {
      div.querySelectorAll("button").forEach((x) => (x.disabled = true));
      const res = await api(`/api/approvals/${r.refund_id}`, { method: "POST", body: JSON.stringify({ approved: b.dataset.ok === "1", reviewer: "demo reviewer" }) });
      showTrace(res);
      loadApprovals();
    }));
    $("approvals").appendChild(div);
  });
}

async function init() {
  const health = await api("/api/health");
  $("model").textContent = `model: ${health.model} · ${health.llm_calls_today}/${health.daily_llm_call_budget} calls today`;
  customers = await api("/api/customers");
  $("customer").innerHTML = customers.map((c) => `<option value="${c.id}">${c.name} (${c.id})</option>`).join("");
  $("customer").addEventListener("change", newThread);
  $("new-thread").addEventListener("click", newThread);
  $("form").addEventListener("submit", (e) => { e.preventDefault(); send($("input").value); });
  document.querySelectorAll(".chip").forEach((c) => c.addEventListener("click", () => send(c.textContent)));
  newThread();
  loadApprovals();
  setInterval(loadApprovals, 8000);
}
init();
