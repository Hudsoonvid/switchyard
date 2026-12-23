/* Switchyard dashboard. Plain JS, no build step. */
"use strict";

const $ = (s, el = document) => el.querySelector(s);
const $$ = (s, el = document) => [...el.querySelectorAll(s)];
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const money = (v) => "$" + (Number(v || 0) < 1 ? Number(v || 0).toFixed(4) : Number(v || 0).toFixed(2));
const num = (v) => Number(v || 0).toLocaleString();
const ago = (ts) => { if (!ts) return "never"; const s = Date.now() / 1000 - ts; if (s < 60) return Math.round(s) + "s ago"; if (s < 3600) return Math.round(s / 60) + "m ago"; if (s < 86400) return Math.round(s / 3600) + "h ago"; return Math.round(s / 86400) + "d ago"; };
const PALETTE = ["#7cc8ff", "#ff7ac6", "#3ddc97", "#ffc857", "#b46cff", "#ff9f5a", "#5ef2ff", "#ff5c7a", "#a3e635"];

const S = { providers: [], accounts: [], me: null, timer: null };

async function api(path, opts = {}) {
  const res = await fetch(path, {
    method: opts.method || (opts.body ? "POST" : "GET"),
    headers: opts.body ? { "Content-Type": "application/json" } : {},
    body: opts.body ? JSON.stringify(opts.body) : undefined,
    credentials: "same-origin",
  });
  if (res.status === 401 && !path.startsWith("/api/login")) { showLogin(); throw new Error("Log in first"); }
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || data.error?.message || res.statusText);
  return data;
}

function toast(msg, kind = "") {
  const t = document.createElement("div");
  t.className = "toast " + kind;
  t.textContent = msg;
  $("#toasts").appendChild(t);
  setTimeout(() => t.remove(), 4200);
}

function modal(html, onMount) {
  $("#modal-card").innerHTML = html;
  $("#modal").classList.remove("hidden");
  onMount && onMount($("#modal-card"));
}
function closeModal() { $("#modal").classList.add("hidden"); }
$("#modal").addEventListener("click", (e) => { if (e.target.id === "modal") closeModal(); });
document.addEventListener("keydown", (e) => { if (e.key === "Escape") closeModal(); });

function copyBtn(text) { return `<button class="btn small ghost copy" data-copy="${esc(text)}">copy</button>`; }
document.addEventListener("click", (e) => {
  const b = e.target.closest("[data-copy]");
  if (b) { navigator.clipboard.writeText(b.dataset.copy); b.textContent = "copied"; setTimeout(() => (b.textContent = "copy"), 1200); }
});

/* ------------------------------------------------------------------ auth */
function showLogin() { $("#shell").classList.add("hidden"); $("#login").classList.remove("hidden"); }
$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try { await api("/api/login", { body: { password: $("#password").value } }); boot(); }
  catch (err) { $("#login-error").textContent = err.message; }
});
$("#logout").addEventListener("click", async () => { await api("/api/logout", { body: {} }); showLogin(); });

async function boot() {
  try { S.me = await api("/api/me"); } catch { return; }
  $("#login").classList.add("hidden");
  $("#shell").classList.remove("hidden");
  S.providers = await api("/api/providers");
  if (S.me.first_run) {
    $("#banner").innerHTML = `<div class="note warn" style="margin-bottom:18px">First run: your password and default router key are in <code>data/FIRST_RUN.txt</code>. Save them somewhere safe, then change the password in Settings (that also deletes the file).</div>`;
  }
  route();
  health();
  setInterval(health, 15000);
  checkUpdate();
  setInterval(checkUpdate, 1800000);
}

async function checkUpdate() {
  const u = await api("/api/update").catch(() => ({}));
  if (S.updating) return;
  $("#update").innerHTML = !u.version ? "" : u.can_install
    ? `<button class="btn small primary" id="do-update" style="width:100%;margin-bottom:10px">Update to v${esc(u.version)}</button>`
    : `<a class="small" href="${esc(u.url)}" target="_blank" rel="noopener" style="display:block;margin-bottom:10px">v${esc(u.version)} is out</a>`;
  const b = $("#do-update");
  if (b) b.onclick = () => installUpdate(u.version, b);
}
async function installUpdate(version, b) {
  if (!confirm(`Update to v${version} and restart Switchyard? Anything using it right now gets cut off.`)) return;
  S.updating = true; b.disabled = true; b.textContent = "Updating…";
  try {
    await api("/api/update", { body: {} });
    for (let i = 0; i < 60; i++) {
      await new Promise((r) => setTimeout(r, 1000));
      const h = await fetch("/health").then((r) => r.json()).catch(() => null);
      if (h && h.version === version) return location.reload();
    }
    throw new Error("Switchyard did not come back. Start it again.");
  } catch (e) { S.updating = false; b.disabled = false; b.textContent = "Try the update again"; toast(e.message, "bad"); }
}

async function health() {
  api("/api/plan-warnings").then((w) => {
    let el = $("#plan-warn");
    if (!el) { el = document.createElement("div"); el.id = "plan-warn"; $("#banner").after(el); }
    el.innerHTML = w.map((t) => `<div class="note warn" style="margin-bottom:12px">${esc(t)} Pick another account under <a href="#accounts">Accounts</a> when you want to switch.</div>`).join("");
  }).catch(() => {});
  try {
    const h = await fetch("/health").then((r) => r.json());
    $("#health").innerHTML = `<span class="dot" style="background:var(--good)"></span> v${esc(h.version)} · ${h.accounts} account${h.accounts === 1 ? "" : "s"}` +
      (h.cooling_down.length ? `<br><span class="warn">cooling down: ${esc(h.cooling_down.join(", "))}</span>` : "");
  } catch { $("#health").innerHTML = `<span class="dot" style="background:var(--bad)"></span> offline`; }
}

/* ---------------------------------------------------------------- router */
const VIEWS = { overview, accounts, keys, playground, routeView, logs, apps, settings };
window.addEventListener("hashchange", route);
function route() {
  clearInterval(S.timer);
  const [name, query] = (location.hash.slice(1) || "overview").split("?");
  const params = new URLSearchParams(query || "");
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.view === name));
  const fn = VIEWS[name === "route" ? "routeView" : name] || overview;
  $("#view").innerHTML = `<div class="empty">loading…</div>`;
  fn(params).catch((e) => ($("#view").innerHTML = `<div class="card bad">${esc(e.message)}</div>`));
}

/* -------------------------------------------------------------- overview */
async function overview() {
  const [u, accs] = await Promise.all([api("/api/usage?days=30"), api("/api/accounts")]);
  const t = u.totals;
  const v = $("#view");
  if (!accs.length && !t.requests) {
    v.innerHTML = `<div class="head"><div><h1>Welcome to the yard</h1><p class="muted">Connect your first account and everything lights up.</p></div></div>
      <div class="card empty"><div class="big">🚂</div><p>No accounts yet.</p><a class="btn primary" href="#accounts">Connect an account</a></div>`;
    return;
  }
  v.innerHTML = `
    <div class="head"><div><h1>Overview</h1><p class="muted">Last 30 days across everything you connected</p></div>
      <a class="btn" href="#playground">Try a prompt</a></div>
    <div class="grid g5">
      ${stat("Requests", num(t.requests), "#7cc8ff")}
      ${stat("Spend", money(t.cost), "#ff7ac6")}
      ${stat("Tokens", num(t.prompt_tokens + t.completion_tokens), "#3ddc97")}
      ${stat("Avg latency", Math.round(t.avg_latency) + " ms", "#ffc857")}
      ${stat("Saved by fallback", num(t.saved_by_fallback), "#b46cff")}
    </div>
    <div class="grid g2" style="margin-top:16px">
      <div class="card"><h3>Daily spend by account</h3><canvas id="c-daily" height="220"></canvas><div class="legend" id="lg-daily"></div></div>
      <div class="card"><h3>Who's paying</h3><canvas id="c-donut" height="220"></canvas><div class="legend" id="lg-donut"></div></div>
    </div>
    <div class="grid g2" style="margin-top:16px">
      <div class="card"><h3>Top models</h3>${tableHTML(u.by_model, [["model", "Model"], ["requests", "Req", num], ["tokens", "Tokens", num], ["cost", "Cost", money]])}</div>
      <div class="card"><h3>Auto router decisions</h3>${u.auto.length ? tableHTML(u.auto, [["reason", "Decision"], ["n", "Count", num]]) : `<p class="muted">Send <code>model: "auto"</code> and the router's choices show up here.</p>`}
        <h3 style="margin-top:18px">By router key</h3>${tableHTML(u.by_key, [["name", "Key"], ["requests", "Req", num], ["cost", "Cost", money]])}</div>
    </div>`;
  drawDaily(u.daily);
  drawDonut(u.by_account);
}

function stat(label, value, glow) { return `<div class="card stat" style="--glow:${glow}33"><div class="l">${label}</div><div class="v">${value}</div></div>`; }
function tableHTML(rows, cols) {
  if (!rows || !rows.length) return `<p class="muted">Nothing yet.</p>`;
  return `<div class="scroll"><table><tr>${cols.map((c) => `<th>${c[1]}</th>`).join("")}</tr>${rows.map((r) => `<tr>${cols.map((c) => `<td>${esc(c[2] ? c[2](r[c[0]]) : r[c[0]])}</td>`).join("")}</tr>`).join("")}</table></div>`;
}

function canvasCtx(id) {
  const c = $(id); if (!c) return null;
  const dpr = window.devicePixelRatio || 1;
  const w = c.clientWidth, h = c.height;
  c.width = w * dpr; c.height = h * dpr; c.style.height = h + "px";
  const ctx = c.getContext("2d"); ctx.scale(dpr, dpr);
  return { ctx, w, h };
}

function drawDaily(rows) {
  const k = canvasCtx("#c-daily"); if (!k) return;
  const { ctx, w, h } = k;
  const days = [...new Set(rows.map((r) => r.day))];
  const labels = [...new Set(rows.map((r) => r.label || "failed"))];
  const color = (l) => PALETTE[labels.indexOf(l) % PALETTE.length];
  const totals = days.map((d) => rows.filter((r) => r.day === d).reduce((s, r) => s + (r.cost || 0), 0));
  const max = Math.max(...totals, 0.0001);
  const bw = Math.max(4, (w - 40) / Math.max(days.length, 1) - 4);
  ctx.strokeStyle = "#ffffff12"; ctx.fillStyle = "#8b96aa"; ctx.font = "11px system-ui";
  for (let i = 0; i <= 4; i++) { const y = 10 + (h - 40) * (i / 4); ctx.beginPath(); ctx.moveTo(36, y); ctx.lineTo(w, y); ctx.stroke(); ctx.fillText(money(max * (1 - i / 4)).replace("$0.", "."), 0, y + 4); }
  days.forEach((d, i) => {
    let y = h - 30;
    const x = 40 + i * (bw + 4);
    rows.filter((r) => r.day === d).forEach((r) => {
      const bh = ((r.cost || 0) / max) * (h - 40);
      ctx.fillStyle = color(r.label || "failed");
      roundRect(ctx, x, y - bh, bw, Math.max(bh, 1), 3); y -= bh;
    });
    if (days.length < 16 || i % 3 === 0) { ctx.fillStyle = "#8b96aa"; ctx.fillText(d.slice(5), x, h - 12); }
  });
  $("#lg-daily").innerHTML = labels.map((l) => `<span><span class="dot" style="background:${color(l)}"></span> ${esc(l)}</span>`).join("");
}

function drawDonut(rows) {
  const k = canvasCtx("#c-donut"); if (!k) return;
  const { ctx, w, h } = k;
  const total = rows.reduce((s, r) => s + (r.cost || 0), 0) || rows.reduce((s, r) => s + r.requests, 0) || 1;
  const useCost = rows.some((r) => r.cost > 0);
  const cx = w / 2, cy = h / 2, R = Math.min(w, h) / 2 - 8;
  let a = -Math.PI / 2;
  rows.forEach((r, i) => {
    const part = (useCost ? r.cost || 0 : r.requests) / total;
    ctx.beginPath(); ctx.moveTo(cx, cy); ctx.arc(cx, cy, R, a, a + part * Math.PI * 2); ctx.closePath();
    ctx.fillStyle = PALETTE[i % PALETTE.length]; ctx.fill(); a += part * Math.PI * 2;
  });
  ctx.beginPath(); ctx.arc(cx, cy, R * 0.62, 0, Math.PI * 2); ctx.fillStyle = "#141a25"; ctx.fill();
  ctx.fillStyle = "#e8ecf3"; ctx.font = "bold 18px system-ui"; ctx.textAlign = "center";
  ctx.fillText(useCost ? money(total) : num(total) + " req", cx, cy + 6);
  $("#lg-donut").innerHTML = rows.map((r, i) => `<span><span class="dot" style="background:${PALETTE[i % PALETTE.length]}"></span> ${esc(r.label)} · ${useCost ? money(r.cost) : num(r.requests)}</span>`).join("");
}
function roundRect(ctx, x, y, w, h, r) { ctx.beginPath(); ctx.roundRect ? ctx.roundRect(x, y, w, h, r) : ctx.rect(x, y, w, h); ctx.fill(); }

/* -------------------------------------------------------------- accounts */
async function accounts(params) {
  const si = await api("/api/signins");
  S.accounts = await api("/api/accounts");
  const now = Date.now() / 1000;
  const v = $("#view");
  v.innerHTML = `
    <div class="head"><div><h1>Accounts</h1><p class="muted">Every account you connect becomes part of one endpoint. Business, personal, whatever.</p></div>
      <button class="btn primary" id="add">＋ Connect an account</button></div>
    <div class="grid g3" id="acct-grid">
      ${S.accounts.map((a) => acctCard(a, now)).join("") || `<div class="card empty" style="grid-column:1/-1"><div class="big">🔌</div><p>No accounts yet. Hit <b>Connect an account</b>.</p></div>`}
    </div>
    <div class="head" style="margin-top:30px"><div><h2>Claude and ChatGPT plans</h2><p class="muted">Sign in to as many of your own accounts as you like. You choose which one to use each time you start; Switchyard never swaps accounts when one hits its limit.</p></div></div>
    ${si.signins.length > 1 ? `<div class="card" style="margin-bottom:16px"><b>Swap accounts without losing your place</b><p class="muted small">Close your session, run this in the same folder, and pick an account. It gets the conversation so far. No new sign-in needed.</p><pre style="white-space:pre-wrap;word-break:break-all;padding-right:76px">${esc(shellPath(si.switcher))}${copyBtn(shellPath(si.switcher))}</pre></div>` : ""}
    <div class="grid g3">${si.signins.map(signinCard).join("")}</div>
    <div class="row" style="margin-top:12px">${si.clis.map((c) => `<button class="signin" style="background:${c.color}" data-signin="${c.id}">Sign in with ${esc(c.name)} →</button>`).join("")}</div>
    <h2 style="margin-top:30px">Connect something</h2>
    <div class="tiles">${S.providers.map(providerTile).join("")}</div>`;
  $("#add").onclick = () => window.scrollTo({ top: document.body.scrollHeight, behavior: "smooth" });
  $$(".tile").forEach((t) => (t.onclick = () => connectModal(t.dataset.p)));
  $$("[data-signin]").forEach((b) => (b.onclick = () => signinModal(si.clis.find((c) => c.id === b.dataset.signin), si.signins)));
  $$("[data-again]").forEach((b) => (b.onclick = () => { const x = si.signins.find((s) => s.id === +b.dataset.again); startSignin(x.cli, x.label); }));
  $$("[data-signout]").forEach((b) => (b.onclick = async () => {
    const x = si.signins.find((s) => s.id === +b.dataset.signout);
    if (!confirm(`Sign out of ${x.name} (${x.label})? This also deletes that profile's settings and session history.`)) return;
    try { await api(`/api/signins/${x.id}`, { method: "DELETE" }); accounts(new URLSearchParams()); } catch (e) { toast(e.message, "bad"); }
  }));
  $$("[data-act]").forEach((b) => (b.onclick = () => acctAction(b.dataset.act, +b.dataset.id)));
  if (params.get("connected")) { toast("Account connected 🎉 discovering models…", "good"); history.replaceState(null, "", "#accounts"); setTimeout(() => accounts(new URLSearchParams()), 2500); }
}

function acctCard(a, now) {
  const cooling = a.cooldown_until > now;
  const status = !a.enabled ? `<span class="chip">off</span>` : cooling ? `<span class="chip cool">cooling down ${Math.ceil(a.cooldown_until - now)}s</span>` : a.last_error ? `<span class="chip err">error</span>` : `<span class="chip on">ready</span>`;
  const pct = a.monthly_budget ? Math.min(100, (a.month_spend / a.monthly_budget) * 100) : 0;
  const exp = a.token_expires_at ? `<span class="chip" title="access token refreshes automatically">token ${a.token_expires_at > now ? "fresh" : "refreshes on next use"}</span>` : "";
  return `<div class="card acct">
    <div class="stripe" style="background:${a.color}"></div>
    <div class="top"><div><div class="name">${esc(a.label)}</div><div class="muted small">${esc(a.provider_name)}${a.meta.identity ? " · " + esc(a.meta.identity) : ""}</div></div>${status}</div>
    <div class="meta"><span class="chip">${esc(a.auth_label)}</span>${a.secret_hint ? `<span class="chip mono">${esc(a.secret_hint)}</span>` : ""}${exp}
      ${a.tags.map((t) => `<span class="chip tag">#${esc(t)}</span>`).join("")}<span class="chip">prio ${a.priority}</span></div>
    <div class="nums"><div><b>${num(a.month_requests)}</b><span>requests</span></div><div><b>${money(a.month_spend)}</b><span>this month</span></div><div><b>${a.latency_ms ? a.latency_ms + "ms" : "–"}</b><span>latency</span></div></div>
    ${a.monthly_budget ? `<div class="small muted" style="margin-bottom:4px">budget ${money(a.month_spend)} / ${money(a.monthly_budget)}</div><div class="bar"><i style="width:${pct}%;background-position:${pct}% 0"></i></div>` : `<div class="small muted">no monthly budget · ${num(a.models)} models</div>`}
    ${a.last_error ? `<div class="note" style="margin-top:10px;font-size:11.5px">${esc(a.last_error)}</div>` : ""}
    <div class="actions">
      <button class="btn small" data-act="test" data-id="${a.id}" title="Lists models. Free, spends nothing.">Test</button>
      <button class="btn small" data-act="edit" data-id="${a.id}">Edit</button>
      <button class="btn small" data-act="models" data-id="${a.id}">Models</button>
      <button class="btn small" data-act="toggle" data-id="${a.id}">${a.enabled ? "Disable" : "Enable"}</button>
      ${cooling ? `<button class="btn small" data-act="uncool" data-id="${a.id}">Clear cooldown</button>` : ""}
      <button class="btn small danger" data-act="remove" data-id="${a.id}">Remove</button>
    </div></div>`;
}

// PowerShell needs & in front of a quoted path
const shellPath = (p) => /[\s()&']/.test(p) ? (p.endsWith(".cmd") ? `& "${p}"` : `"${p}"`) : p;
function signinCard(s) {
  const status = s.signed_in ? `<span class="chip on">signed in</span>` : `<span class="chip err">signed out</span>`;
  const cmd = shellPath(s.launcher);
  return `<div class="card acct">
    <div class="stripe" style="background:${s.color}"></div>
    <div class="top"><div><div class="name">${esc(s.label)}</div><div class="muted small">${esc(s.name)}${s.identity ? " · " + esc(s.identity) : ""}</div></div>${status}</div>
    <div class="nums"><div><b>${num(s.month_requests)}</b><span>requests</span></div><div><b>${num(s.month_tokens)}</b><span>tokens</span></div><div><b>${ago(s.last_used_at)}</b><span>last used</span></div></div>
    ${s.usage.map((w) => `<div class="small ${s.near_limit && w.percent >= 95 ? "warn" : "muted"}" style="margin:6px 0 4px">${esc(w.name)} limit: ${Math.round(w.percent)}% used</div><div class="bar"><i style="width:${Math.min(100, w.percent)}%"></i></div>`).join("")}
    ${s.problem ? `<div class="note">${esc(s.problem)}</div>` : ""}
    <div class="small muted">Start ${esc(s.client)} on this account:</div><pre style="white-space:pre-wrap;word-break:break-all;padding-right:76px">${esc(cmd)}${copyBtn(cmd)}</pre>
    <div class="actions"><button class="btn small" data-again="${s.id}">Sign in again</button>
      <button class="btn small danger" data-signout="${s.id}">Sign out</button></div></div>`;
}

function signinModal(c, existing) {
  if (!c.installed) {
    return modal(`<h2>Install ${esc(c.client)} first</h2><p class="muted">${esc(c.client)} does the signing in, and it isn't installed on the machine running Switchyard. Run this there, restart Switchyard, then come back:</p><pre>${esc(c.install)}${copyBtn(c.install)}</pre><button class="btn" onclick="closeModal()">Close</button>`);
  }
  const taken = existing.filter((s) => s.cli === c.id).map((s) => s.label);
  const label = ["personal", "work"].find((l) => !taken.includes(l)) || `account-${taken.length + 1}`;
  modal(`<h2>Sign in with ${esc(c.name)}</h2><form class="form" id="sif"><label>Name this account<input name="label" value="${label}" required maxlength="32" pattern="[A-Za-z0-9][A-Za-z0-9_\\-]*" title="letters, numbers, - and _"></label>
    <button class="signin" style="background:${c.color}">Sign in with ${esc(c.name)} →</button></form>`, (card) => {
    $("#sif", card).onsubmit = (e) => {
      e.preventDefault();
      const name = formData(e.target).label.trim().toLowerCase();
      if (taken.includes(name)) return toast(`You already have a ${c.name} account called ${name}`, "bad");
      startSignin(c.id, name);
    };
  });
}

async function startSignin(cli, label) {
  let id;
  try { ({ id } = await api("/api/signins", { body: { cli, label } })); } catch (e) { return toast(e.message, "bad"); }
  modal(`<h2>Finish signing in: ${esc(label)}</h2><p class="muted">A sign-in page should have opened in your browser.</p>
    <div class="note warn">Adding a second account? Your browser is probably still signed in to the first one. Close that page, then copy this link into a private window.</div>
    <div id="si-link"><p class="muted">Waiting for the link…</p></div>
    ${cli === "claude" ? `<form class="form" id="si-code" style="margin-top:12px"><label>Got a code instead of "you're signed in"? Paste it here<input name="code" autocomplete="off" required></label><button class="btn">Submit code</button></form>` : `<p class="small muted">Open the link on the computer running Switchyard.</p>`}
    <button class="btn ghost" id="si-cancel" style="margin-top:12px">Cancel</button>`, (card) => {
    const link = $("#si-link", card);
    const open = () => link.isConnected && !$("#modal").classList.contains("hidden");
    const cancel = () => api(`/api/signins/${id}/login`, { method: "DELETE" }).catch(() => {});
    const refresh = () => { if (location.hash.startsWith("#accounts")) accounts(new URLSearchParams()); };
    let shown = "";
    $("#si-cancel", card).onclick = closeModal;
    const cf = $("#si-code", card);
    cf && (cf.onsubmit = async (e) => { e.preventDefault(); try { await api(`/api/signins/${id}/code`, { body: formData(cf) }); toast("Code sent, checking…"); } catch (err) { toast(err.message, "bad"); } });
    const poll = async () => {
      if (!open()) { await cancel(); return refresh(); }
      let r;
      try { r = await api(`/api/signins/${id}/login`); } catch { return setTimeout(poll, 2000); }
      if (r.state === "done") { if (open()) closeModal(); toast(`Signed in: ${label}`, "good"); return refresh(); }
      if (r.state === "failed") { link.innerHTML = `<div class="note bad">${esc(r.error)}</div>`; return refresh(); }
      if (r.url && r.url !== shown) { shown = r.url; link.innerHTML = `<pre>${esc(r.url)}${copyBtn(r.url)}</pre>`; }
      setTimeout(poll, 1000);
    };
    poll();
  });
}

function providerTile(p) {
  const badge = p.sign_in ? `<span class="chip on si">sign in</span>` : `<span class="chip si">key</span>`;
  return `<div class="tile" data-p="${p.id}" style="--tc:${p.color}"><span class="dot" style="background:${p.color}"></span> ${badge}<b>${esc(p.name)}</b><div class="muted small">${esc(p.sign_in_note.split(".")[0])}.</div></div>`;
}

async function acctAction(act, id) {
  const a = S.accounts.find((x) => x.id === id);
  try {
    if (act === "test") {
      toast("Testing " + a.label + " (listing models, free)…");
      const r = await api(`/api/accounts/${id}/models`, { body: {} });
      r.ok ? toast(`${a.label}: OK · ${r.models} models · ${r.ms}ms`, "good") : toast(`${a.label}: ${r.error}`, "bad");
    } else if (act === "toggle") await api(`/api/accounts/${id}`, { method: "PATCH", body: { enabled: a.enabled ? 0 : 1 } });
    else if (act === "uncool") await api(`/api/accounts/${id}`, { method: "PATCH", body: { clear_cooldown: true } });
    else if (act === "remove") { if (!confirm(`Remove ${a.label}? Its stored key/token is deleted from Switchyard (not from the provider).`)) return; await api(`/api/accounts/${id}`, { method: "DELETE" }); }
    else if (act === "models") { const m = await api(`/api/accounts/${id}/models`); modal(`<h2>${esc(a.label)} · ${m.length} models</h2><div class="scroll"><pre>${esc(m.join("\n") || "none discovered yet, hit Test")}</pre></div><button class="btn" onclick="closeModal()">Close</button>`); return; }
    else if (act === "edit") return editModal(a);
    accounts(new URLSearchParams());
  } catch (e) { toast(e.message, "bad"); }
}

function commonFields(a = {}) {
  return `<div class="row"><label>Label<input name="label" value="${esc(a.label || "")}" placeholder="personal, business, work…"></label>
    <label>Tags<input name="tags" value="${esc((a.tags || []).join(", "))}" placeholder="personal"></label></div>
    <div class="row"><label>Priority (lower = first)<input name="priority" type="number" value="${a.priority ?? 10}"></label>
    <label>Monthly budget USD<input name="monthly_budget" type="number" step="0.01" value="${a.monthly_budget ?? ""}" placeholder="none"></label></div>`;
}
function formData(form) { const o = {}; new FormData(form).forEach((v, k) => (o[k] = v)); return o; }

function connectModal(pid) {
  const p = S.providers.find((x) => x.id === pid);
  const keyForm = `<form class="form" id="keyform">
      ${p.auth_methods.includes("api_key") ? `<label>API key<input name="api_key" type="password" autocomplete="off" placeholder="paste key" ${p.auth_methods.includes("none") ? "" : "required"}></label>` : ""}
      ${p.base_url_editable ? `<label>Base URL<input name="base_url" value="${esc(p.base_url)}" placeholder="https://host/v1" required></label>` : ""}
      ${commonFields({ label: p.id })}
      ${p.key_url ? `<p class="small muted">Get a key: <a href="${esc(p.key_url)}" target="_blank" rel="noopener">${esc(p.key_url)}</a></p>` : ""}
      <button class="btn primary wide">Add ${esc(p.name)}</button></form>`;
  let signin = "";
  if (p.sign_in && !p.sign_in_ready) {
    signin = `<div class="note warn">One-time setup: ${p.id === "google" ? "create an OAuth client in Google Cloud" : "create a free OAuth app on Hugging Face"}, then paste its ID here. Register this redirect URI:<pre>${esc(p.redirect_uri)}${copyBtn(p.redirect_uri)}</pre>See README → “Sign in with ${esc(p.name)}”.</div>
      <form class="form" id="clientform" style="margin-top:12px"><label>Client ID<input name="client_id" required></label>
      <label>Client secret ${p.id === "huggingface" ? "(optional, leave empty for a public app)" : ""}<input name="client_secret" type="password"></label>
      <button class="btn wide">Save sign-in setup</button></form>`;
  } else if (p.sign_in) {
    signin = `<form class="form" id="signform">${commonFields({ label: "personal", tags: ["personal"] })}
      ${p.id === "google" ? `<label>Google Cloud project ID<input name="project_id" required placeholder="my-gemini-project"></label>` : ""}
      <button class="signin" style="background:${p.color}">Sign in with ${esc(p.name)} →</button>
      ${p.id === "openrouter" ? `<label class="row" style="display:flex"><input type="checkbox" name="headless" style="width:auto"> Server has no browser access to localhost (copy/paste a code instead)</label>` : ""}
      </form>`;
  }
  modal(`<h2><span class="dot" style="background:${p.color}"></span> Connect ${esc(p.name)}</h2>
    <p class="muted small">${esc(p.sign_in_note)}</p>
    ${signin}${p.sign_in ? `<details style="margin-top:14px"><summary class="muted">…or paste an API key instead</summary><div style="margin-top:12px">${keyForm}</div></details>` : keyForm}
    <p class="small muted" style="margin-top:14px">Heads up: if this is a work/business account, check your company's rules about using it for personal stuff. Use tags + tag-limited router keys to keep them apart.</p>`, (card) => {
    const kf = $("#keyform", card);
    kf && (kf.onsubmit = async (e) => { e.preventDefault(); try { await api("/api/accounts", { body: { provider: p.id, ...formData(kf) } }); closeModal(); toast("Added. Discovering models…", "good"); setTimeout(() => accounts(new URLSearchParams()), 1500); } catch (err) { toast(err.message, "bad"); } });
    const cf = $("#clientform", card);
    cf && (cf.onsubmit = async (e) => { e.preventDefault(); try { await api(`/api/oauth-clients/${p.id}`, { body: formData(cf) }); S.providers = await api("/api/providers"); connectModal(p.id); } catch (err) { toast(err.message, "bad"); } });
    const sf = $("#signform", card);
    sf && (sf.onsubmit = async (e) => {
      e.preventDefault();
      const d = formData(sf); d.headless = !!d.headless;
      try {
        const r = await api(`/api/oauth/${p.id}/start`, { body: d });
        if (r.headless) {
          window.open(r.auth_url, "_blank", "noopener");
          modal(`<h2>Paste the code</h2><p class="muted">Sign in on the tab that just opened (or open the link on any device), approve, then paste the code OpenRouter shows you.</p><pre>${esc(r.auth_url)}${copyBtn(r.auth_url)}</pre>
            <form class="form" id="codeform"><input name="code" placeholder="code" required><button class="btn primary wide">Finish</button></form>`, (c2) => {
            $("#codeform", c2).onsubmit = async (ev) => { ev.preventDefault(); try { await api("/api/oauth/complete", { body: { state: r.state, code: formData(ev.target).code } }); closeModal(); location.hash = "accounts?connected=1"; } catch (err) { toast(err.message, "bad"); } };
          });
        } else location.href = r.auth_url;
      } catch (err) { toast(err.message, "bad"); }
    });
  });
}

function editModal(a) {
  const p = S.providers.find((x) => x.id === a.provider);
  modal(`<h2>Edit ${esc(a.label)}</h2><form class="form" id="ef">${commonFields(a)}
      <label>Weight (for weighted strategy)<input name="weight" type="number" value="${a.weight}"></label>
      ${a.auth_type === "api_key" ? `<label>Replace API key<input name="api_key" type="password" placeholder="leave empty to keep"></label>` : ""}
      ${p.base_url_editable ? `<label>Base URL<input name="base_url" value="${esc(a.meta.base_url || "")}"></label>` : ""}
      ${a.provider === "google" ? `<label>Google Cloud project ID<input name="project_id" value="${esc(a.meta.project_id || "")}"></label>` : ""}
      <div class="row"><button class="btn primary">Save</button><button type="button" class="btn ghost" onclick="closeModal()">Cancel</button></div></form>`, (card) => {
    $("#ef", card).onsubmit = async (e) => {
      e.preventDefault();
      const d = formData(e.target); if (!d.api_key) delete d.api_key;
      try { await api(`/api/accounts/${a.id}`, { method: "PATCH", body: d }); closeModal(); accounts(new URLSearchParams()); } catch (err) { toast(err.message, "bad"); }
    };
  });
}

/* ------------------------------------------------------------------ keys */
async function keys() {
  const ks = await api("/api/keys");
  $("#view").innerHTML = `<div class="head"><div><h1>Router keys</h1><p class="muted">Your apps use these <code>sy-…</code> keys to call Switchyard. Your real provider keys never leave this machine.</p></div>
    <button class="btn primary" id="newkey">＋ New key</button></div>
    <div class="card">${tableHTML(ks.map((k) => ({ ...k, state: k.revoked ? "revoked" : "active", tags: k.allowed_tags || "any account", models: k.allowed_models || "any model", last: ago(k.last_used_at), budget: k.monthly_budget ? money(k.month_spend) + " / " + money(k.monthly_budget) : money(k.month_spend) })), [["name", "Name"], ["key_hint", "Key"], ["tags", "Accounts"], ["models", "Models"], ["budget", "This month"], ["last", "Last used"], ["state", "State"]])}
    <div class="row" style="margin-top:12px">${ks.filter((k) => !k.revoked).map((k) => `<button class="btn small danger" data-revoke="${k.id}">Revoke ${esc(k.name)}</button>`).join("")}</div></div>
    <div class="note" style="margin-top:16px">Tip: make one key per device or app. A key limited to tag <code>personal</code> can never touch your business account, which keeps work and personal usage cleanly apart.</div>`;
  $$("[data-revoke]").forEach((b) => (b.onclick = async () => { if (confirm("Revoke this key? Apps using it stop working.")) { await api(`/api/keys/${b.dataset.revoke}`, { method: "DELETE" }); keys(); } }));
  $("#newkey").onclick = () => modal(`<h2>New router key</h2><form class="form" id="kf">
      <label>Name<input name="name" placeholder="gaming pc, phone, cursor…" required></label>
      <label>Only use accounts tagged (comma list, empty = all)<input name="allowed_tags" placeholder="personal"></label>
      <label>Only allow models (globs, empty = all)<input name="allowed_models" placeholder="openai/*, auto*"></label>
      <div class="row"><label>Monthly budget USD<input name="monthly_budget" type="number" step="0.01"></label><label>Requests per minute<input name="rpm_limit" type="number"></label></div>
      <button class="btn primary wide">Create</button></form>`, (card) => {
    $("#kf", card).onsubmit = async (e) => {
      e.preventDefault();
      const r = await api("/api/keys", { body: formData(e.target) });
      modal(`<h2>Your new key</h2><p class="muted">Shown once. Copy it now.</p><div class="key-reveal">${esc(r.key)}</div><div class="row" style="margin-top:14px"><button class="btn primary" data-copy="${esc(r.key)}">copy</button><button class="btn ghost" onclick="closeModal();keys()">Done</button></div>`);
    };
  });
}

/* ------------------------------------------------------------ playground */
async function playground() {
  const models = await api("/api/models");
  $("#view").innerHTML = `<div class="head"><div><h1>Playground</h1><p class="muted">Real requests through the router. They use your account credit.</p></div></div>
    <div class="grid" style="grid-template-columns:minmax(0,1fr) 300px">
      <div class="card"><div class="chat" id="chat"><div class="empty"><div class="big">✦</div>Say something. Try <code>auto</code> and watch which account answers.</div></div>
        <form id="pf" class="row" style="margin-top:12px"><textarea id="msg" placeholder="Message…" style="min-height:60px"></textarea><button class="btn primary">Send</button></form></div>
      <div class="card form"><label>Model<input id="pm" list="models" value="auto"><datalist id="models">${models.map((m) => `<option value="${esc(m.id)}">`).join("")}</datalist></label>
        <label>System prompt<textarea id="sys" style="min-height:80px" placeholder="optional"></textarea></label>
        <label class="row" style="display:flex"><input type="checkbox" id="stream" checked style="width:auto"> Stream</label>
        <button class="btn ghost" id="clear">Clear chat</button>
        <p class="small muted">Model ideas: <code>auto</code>, <code>auto:smart</code>, <code>claude</code>, <code>@personal/auto</code>, <code>#business/openai/gpt-5</code></p></div></div>`;
  const history = [];
  const chat = $("#chat");
  $("#clear").onclick = () => { history.length = 0; chat.innerHTML = ""; };
  $("#msg").addEventListener("keydown", (e) => { if (e.key === "Enter" && !e.shiftKey) { e.preventDefault(); $("#pf").requestSubmit(); } });
  $("#pf").onsubmit = async (e) => {
    e.preventDefault();
    const text = $("#msg").value.trim(); if (!text) return;
    if (!history.length) chat.innerHTML = "";
    $("#msg").value = "";
    history.push({ role: "user", content: text });
    chat.insertAdjacentHTML("beforeend", `<div class="msg user">${esc(text)}</div>`);
    const out = document.createElement("div"); out.className = "msg assistant"; out.textContent = "…"; chat.appendChild(out);
    const msgs = ($("#sys").value.trim() ? [{ role: "system", content: $("#sys").value.trim() }] : []).concat(history);
    const stream = $("#stream").checked;
    const t0 = performance.now();
    try {
      const res = await fetch("/api/playground", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ model: $("#pm").value, messages: msgs, stream }) });
      const routeInfo = () => `<span class="route">→ ${esc(res.headers.get("x-switchyard-account"))} · ${esc(res.headers.get("x-switchyard-provider"))}/${esc(res.headers.get("x-switchyard-model"))} · ${esc(res.headers.get("x-switchyard-route"))} · ${res.headers.get("x-switchyard-attempts")} attempt(s) · ${Math.round(performance.now() - t0)}ms</span>`;
      if (!res.ok) { const err = await res.json(); out.innerHTML = `<span class="bad">${esc(err.error?.message || res.statusText)}</span>` + (err.error?.attempts ? `<pre>${esc(JSON.stringify(err.error.attempts, null, 2))}</pre>` : ""); history.pop(); return; }
      let full = "";
      if (stream) {
        const reader = res.body.getReader(); const dec = new TextDecoder(); let buf = "";
        out.textContent = "";
        for (;;) {
          const { value, done } = await reader.read(); if (done) break;
          buf += dec.decode(value, { stream: true });
          const lines = buf.split("\n"); buf = lines.pop();
          for (const line of lines) {
            if (!line.startsWith("data:") || line.includes("[DONE]")) continue;
            try { const o = JSON.parse(line.slice(5)); for (const c of o.choices || []) full += c.delta?.content || ""; } catch {}
          }
          out.textContent = full; chat.scrollTop = chat.scrollHeight;
        }
      } else { const d = await res.json(); full = d.choices?.[0]?.message?.content || JSON.stringify(d.choices?.[0]?.message); }
      out.innerHTML = esc(full) + routeInfo();
      history.push({ role: "assistant", content: full });
    } catch (err) { out.innerHTML = `<span class="bad">${esc(err.message)}</span>`; }
    chat.scrollTop = chat.scrollHeight;
  };
}

/* ------------------------------------------------------- route explainer */
async function routeView() {
  $("#view").innerHTML = `<div class="head"><div><h1>Route explainer</h1><p class="muted">See exactly where a request would go and what it falls back to. Free: nothing is sent to any provider.</p></div></div>
    <div class="card form"><div class="row"><label>Model<input id="rm" value="auto"></label><button class="btn primary" id="go" style="align-self:end">Explain</button></div>
    <label>Prompt<textarea id="rp">write a python script that renames my screenshots by date</textarea></label></div>
    <div id="rout" style="margin-top:16px"></div>`;
  const go = async () => {
    const r = await api(`/api/route?model=${encodeURIComponent($("#rm").value)}&prompt=${encodeURIComponent($("#rp").value)}`);
    if (r.error) { $("#rout").innerHTML = `<div class="card bad">${esc(r.error)}</div>`; return; }
    $("#rout").innerHTML = `<div class="card"><h2>${esc(r.reason)}</h2>${r.attempts.map((a, i) => `<div class="attempt"><div class="n">${i + 1}</div><div><b>${esc(a.account)}</b> · ${esc(a.provider)}/${esc(a.model)}<div class="muted small">${i ? "fallback · " : "first choice · "}${esc(a.why)}</div></div></div>`).join("")}
      ${r.skipped.length ? `<h3 style="margin-top:14px">Skipped</h3>${r.skipped.map((s) => `<div class="note">${esc(s)}</div>`).join("")}` : ""}</div>`;
  };
  $("#go").onclick = () => go().catch((e) => toast(e.message, "bad"));
  go().catch(() => {});
}

/* ------------------------------------------------------------------ logs */
async function logs() {
  const load = async () => {
    const rows = await api("/api/requests?limit=200");
    $("#view").innerHTML = `<div class="head"><div><h1>Request log</h1><p class="muted">Live, refreshes every 5s. Prompts are not stored unless you set SWITCHYARD_LOG_PROMPTS=1.</p></div></div>
      <div class="card scroll" style="max-height:75vh"><table><tr><th>When</th><th>Asked for</th><th>Served by</th><th>Tokens</th><th>Cost</th><th>Latency</th><th>Tries</th><th>Status</th></tr>
      ${rows.map((r) => `<tr><td>${ago(r.ts)}</td><td>${esc(r.requested_model)}<div class="muted small">${esc(r.route_reason || "")}</div></td>
        <td>${r.account_label ? `<b>${esc(r.account_label)}</b><div class="muted small">${esc(r.provider)}/${esc(r.model)}</div>` : "–"}</td>
        <td>${num(r.prompt_tokens)} → ${num(r.completion_tokens)}${r.stream ? ' <span class="chip">stream</span>' : ""}</td>
        <td>${money(r.cost_usd)}${r.cost_exact ? "" : ' <span class="muted small">est</span>'}</td><td>${r.latency_ms ?? "–"}ms${r.ttft_ms ? `<div class="muted small">ttft ${r.ttft_ms}ms</div>` : ""}</td>
        <td>${r.attempts}</td><td>${r.status === 200 ? '<span class="chip on">200</span>' : `<span class="chip err" title="${esc(r.error || "")}">${r.status}</span>`}</td></tr>`).join("") || `<tr><td colspan="8" class="empty">No requests yet.</td></tr>`}</table></div>`;
  };
  await load();
  S.timer = setInterval(() => load().catch(() => {}), 5000);
}

/* ------------------------------------------------------------------ apps */
async function apps() {
  const base = S.me.base_url + "/v1";
  const snip = (title, code) => `<div class="card"><h3>${title}</h3><pre>${esc(code)}${copyBtn(code)}</pre></div>`;
  $("#view").innerHTML = `<div class="head"><div><h1>Use in your apps</h1><p class="muted">Anything that speaks the OpenAI API works. Base URL <code>${esc(base)}</code>, key = a router key.</p></div></div>
    <div class="grid g2">
      ${snip("curl", `curl ${base}/chat/completions \\\n  -H "Authorization: Bearer sy-YOUR-ROUTER-KEY" \\\n  -H "Content-Type: application/json" \\\n  -d '{"model":"auto","messages":[{"role":"user","content":"yo"}]}' -i`)}
      ${snip("Python (openai package)", `from openai import OpenAI\n\nclient = OpenAI(base_url="${base}", api_key="sy-YOUR-ROUTER-KEY")\nr = client.chat.completions.create(\n    model="auto",  # or "claude", "@personal/openai/gpt-5", "#business/auto"\n    messages=[{"role": "user", "content": "yo"}],\n)\nprint(r.choices[0].message.content)`)}
      ${snip("JavaScript / Node", `import OpenAI from "openai";\n\nconst client = new OpenAI({ baseURL: "${base}", apiKey: "sy-YOUR-ROUTER-KEY" });\nconst r = await client.chat.completions.create({\n  model: "auto:smart",\n  messages: [{ role: "user", content: "yo" }],\n});\nconsole.log(r.choices[0].message.content);`)}
      ${snip("Environment variables (most tools read these)", `OPENAI_BASE_URL=${base}\nOPENAI_API_BASE=${base}\nOPENAI_API_KEY=sy-YOUR-ROUTER-KEY`)}
    </div>
    <div class="head" style="margin-top:24px"><div><h2>Use your own Claude or ChatGPT subscription</h2><p class="muted">The easy way: sign in under <a href="#accounts">Accounts</a>, as many accounts as you own, and use the start command shown there. Or set one up by hand below. Switchyard forwards that sign-in to the provider and never stores it. Only for your own subscription.</p></div></div>
    <div class="grid g2">
      ${snip("Claude Code: ~/.claude/settings.json, then /login", JSON.stringify({ env: { ANTHROPIC_BASE_URL: `${S.me.base_url}/anthropic`, ANTHROPIC_CUSTOM_HEADERS: "x-api-key: sy-YOUR-ROUTER-KEY" } }, null, 2))}
      ${snip("Codex: ~/.codex/config.toml, after codex login", `model_provider = "switchyard"\n\n[model_providers.switchyard]\nname = "Switchyard"\nbase_url = "${S.me.base_url}/codex"\nwire_api = "responses"\nrequires_openai_auth = true\nhttp_headers = { "x-api-key" = "sy-YOUR-ROUTER-KEY" }`)}
    </div>
    <div class="card" style="margin-top:16px"><h3>Model names cheat sheet</h3><table>
      <tr><td><code>auto</code></td><td>auto router picks fast / balanced / smart / code / vision / long per request</td></tr>
      <tr><td><code>auto:smart</code> · <code>auto:cheap</code> · <code>auto:fast</code></td><td>force a tier</td></tr>
      <tr><td><code>openai/gpt-5</code></td><td>that model on any of your OpenAI accounts, with failover between them</td></tr>
      <tr><td><code>gpt-5</code></td><td>that model anywhere you have it (direct or via OpenRouter)</td></tr>
      <tr><td><code>@personal/…</code></td><td>pin to one account by label</td></tr>
      <tr><td><code>#business/…</code></td><td>only accounts with that tag</td></tr>
      <tr><td><code>claude</code> · <code>gpt</code> · <code>gemini</code> · <code>local</code></td><td>aliases (edit in Settings)</td></tr></table>
      <p class="muted small">Every response carries <code>x-switchyard-account</code>, <code>-provider</code>, <code>-model</code>, <code>-route</code> and <code>-attempts</code> headers so you always know who paid.</p></div>`;
}

/* -------------------------------------------------------------- settings */
async function settings() {
  const s = await api("/api/settings");
  const json = (o) => esc(JSON.stringify(o, null, 2));
  $("#view").innerHTML = `<div class="head"><div><h1>Settings</h1></div></div>
    <div class="grid g2">
      <div class="card form"><h2>Picking between accounts</h2>
        ${s.strategies.map((st) => `<label class="row" style="display:flex;color:var(--text)"><input type="radio" name="strategy" value="${st}" ${st === s.strategy ? "checked" : ""} style="width:auto"> <b>${st}</b> <span class="muted">${{ priority: "lowest priority number first, the rest are backups", round_robin: "take turns", least_spend: "whoever spent least this month goes first", fastest: "lowest recent latency first", weighted: "random, weighted" }[st]}</span></label>`).join("")}
        <label>Max attempts per request<input id="maxa" type="number" value="${s.max_attempts}"></label>
        <button class="btn primary" id="save-strat">Save</button></div>
      <div class="card form"><h2>Dashboard password</h2><label>New password<input id="npw" type="password" minlength="8"></label><button class="btn" id="save-pw">Change password</button>
        <h2 style="margin-top:10px">Sign-in apps</h2>
        <p class="small muted">Hugging Face: ${s.oauth_clients.huggingface.client_id ? "<span class=good>set up</span>" : "not set up"} · Google: ${s.oauth_clients.google.client_id ? "<span class=good>set up</span>" : "not set up"}. OpenRouter needs no setup.</p>
        <p class="small muted">Change these from Accounts → the provider tile.</p></div>
    </div>
    <div class="grid g2" style="margin-top:16px">
      <div class="card form"><h2>Aliases</h2><p class="small muted">name → list of <code>provider/model</code> globs, tried in order. Built-ins: ${Object.keys(s.default_aliases).map((a) => `<code>${esc(a)}</code>`).join(" ")}</p><textarea id="aliases">${json(s.custom_aliases)}</textarea></div>
      <div class="card form"><h2>Fallbacks</h2><p class="small muted">if the first choice fails on every account, try these next</p><textarea id="fallbacks">${json(s.fallbacks)}</textarea></div>
      <div class="card form"><h2>Auto router tiers</h2><p class="small muted">override any tier (fast, cheap, balanced, smart, code, vision, long). Defaults shown below.</p><textarea id="tiers">${json(s.custom_tiers)}</textarea>
        <details><summary class="muted small">default tiers</summary><pre>${json(s.default_tiers)}</pre></details></div>
      <div class="card form"><h2>Price overrides</h2><p class="small muted">[["glob", input $/1M, output $/1M], …] used for estimates when the provider doesn't report exact cost</p><textarea id="prices">${json(s.price_overrides)}</textarea></div>
    </div>
    <button class="btn primary" id="save-json" style="margin-top:16px">Save aliases, fallbacks, tiers and prices</button>`;
  $("#save-strat").onclick = async () => { await api("/api/settings", { method: "PUT", body: { strategy: $("input[name=strategy]:checked").value, max_attempts: +$("#maxa").value } }); toast("Saved", "good"); };
  $("#save-pw").onclick = async () => { try { await api("/api/password", { body: { new: $("#npw").value } }); toast("Password changed", "good"); $("#banner").innerHTML = ""; } catch (e) { toast(e.message, "bad"); } };
  $("#save-json").onclick = async () => {
    try {
      await api("/api/settings", { method: "PUT", body: { aliases: JSON.parse($("#aliases").value || "{}"), fallbacks: JSON.parse($("#fallbacks").value || "{}"), tiers: JSON.parse($("#tiers").value || "{}"), price_overrides: JSON.parse($("#prices").value || "[]") } });
      toast("Saved", "good");
    } catch (e) { toast(e.message, "bad"); }
  };
}

window.closeModal = closeModal;
window.keys = keys;
boot().catch(showLogin);
