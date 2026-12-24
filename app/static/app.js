"use strict";

const $ = (sel) => document.querySelector(sel);

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (res.status === 401) {               // session expired / logged out elsewhere
    location.href = "/login?next=" + encodeURIComponent(location.pathname);
    return { ok: false, body: {} };
  }
  let body = {};
  try { body = await res.json(); } catch (_) {}
  return { ok: res.ok, body };
}

function money(n) {
  const v = Number(n || 0);
  return (v >= 0 ? "+" : "") + v.toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
function pnlClass(n) { return Number(n || 0) >= 0 ? "pos" : "neg"; }
// Signed rupee amount for headline figures, e.g. +₹1,240.50 / −₹300.00
function rupees(n) {
  const v = Number(n || 0);
  return (v < 0 ? "−₹" : "+₹") + Math.abs(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
}
// Every time on the page is shown in IST, 24-hour, whatever the browser's zone.
function fmtIST(ts, opts = {}) {
  return new Date(ts * 1000).toLocaleString("en-IN", Object.assign(
    { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false }, opts));
}

// ---- populate dropdowns from server meta ----
async function loadMeta() {
  const { body } = await api("/api/meta");
  const fill = (id, arr) => {
    const el = $(id);
    el.innerHTML = arr.map((v) => `<option value="${v}">${v}</option>`).join("");
  };
  fill("#exchangeSel", body.exchanges || []);
  fill("#productSel", body.products || []);
  fill("#orderTypeSel", body.order_types || []);
}

// ---- add setup ----
$("#setupForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const payload = {};
  for (const [k, v] of fd.entries()) payload[k] = v;
  ["entry_price", "stoploss", "target", "trailing_sl_points", "target_profit", "max_loss"].forEach((k) => payload[k] = parseFloat(payload[k] || 0));
  payload.quantity = parseInt(payload.quantity || 0, 10);

  const { ok, body } = await api("/api/setups", { method: "POST", body: JSON.stringify(payload) });
  const msg = $("#formMsg");
  msg.textContent = body.message || (ok ? "Added." : "Error");
  msg.className = "form-msg " + (ok ? "ok" : "err");
  if (ok) e.target.reset();
  refresh();
});

// ---- add strategy (calendar straddle) ----
$("#stratForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const fd = new FormData(e.target);
  const payload = {};
  for (const [k, v] of fd.entries()) payload[k] = v;
  payload.kind = payload.kind || "calendar_straddle";
  ["lots", "lot_size"].forEach((k) => payload[k] = parseInt(payload[k] || 0, 10));
  ["target_profit", "max_loss"].forEach((k) => payload[k] = parseFloat(payload[k] || 0));
  const msg = $("#stratMsg");
  if (payload.kind === "short_straddle") {
    delete payload.far_call; delete payload.far_put;
    if (!payload.near_call || !payload.near_put) {
      msg.textContent = "Pick a strike and an expiry first."; msg.className = "form-msg err"; return;
    }
  } else if (!payload.near_call || !payload.near_put || !payload.far_call || !payload.far_put) {
    msg.textContent = "Pick a strike and both expiries first."; msg.className = "form-msg err"; return;
  }
  const { ok, body } = await api("/api/strategies", { method: "POST", body: JSON.stringify(payload) });
  msg.textContent = body.message || (ok ? "Added." : "Error");
  msg.className = "form-msg " + (ok ? "ok" : "err");
  if (ok) {
    const kind = $("#stratKind").value;
    e.target.reset(); $("#stratKind").value = kind;
    loadUnderlyings();
  }
  refresh();
});

$("#stratKind").addEventListener("change", buildLegs);
["max_loss", "square_off_time"].forEach((n) =>
  $("#stratForm")[n].addEventListener("input", buildLegs));

// ---- option-chain driven strike / expiry dropdowns ----
let optChain = null;   // {underlying, exchange, expiries, chain:{exp:[{strike,ce,pe}]}, synthetic}

async function loadUnderlyings() {
  const exch = $("#stratExchange").value;
  const { ok, body } = await api(`/api/underlyings?exchange=${encodeURIComponent(exch)}`);
  let groups = (ok && (body.groups || []).length) ? body.groups
    : [{ label: "Underlyings", items: ["NIFTY", "BANKNIFTY", "FINNIFTY"] }];
  const sel = $("#stratUnderlying"), cur = sel.value;
  if (!groups.some((g) => g.items.length)) {
    sel.innerHTML = `<option value="" disabled selected>No live contracts on ${esc(exch)} right now</option>`;
    optChain = null;
    ["#stratStrike", "#stratNearExp", "#stratFarExp"].forEach((id) => $(id).innerHTML = "");
    buildLegs();
    return;
  }
  sel.innerHTML = groups.map((g) =>
    `<optgroup label="${esc(g.label)} (${g.items.length})">` +
    g.items.map((uName) => `<option>${esc(uName)}</option>`).join("") +
    `</optgroup>`).join("");
  const all = groups.flatMap((g) => g.items);
  sel.value = all.includes(cur) ? cur : (all[0] || "");
  await loadChain();
}

async function loadChain() {
  const exch = $("#stratExchange").value, und = $("#stratUnderlying").value;
  if (!und) return;
  const { ok, body } = await api(`/api/option_chain?underlying=${encodeURIComponent(und)}&exchange=${encodeURIComponent(exch)}`);
  if (!ok) return;
  optChain = body;
  const exps = body.expiries || [];
  const strikes = exps.length ? (body.chain[exps[0]] || []).map((r) => r.strike) : [];
  const ss = $("#stratStrike"), curK = ss.value;
  ss.innerHTML = strikes.map((k) => `<option value="${k}">${k}</option>`).join("");
  if (strikes.length) ss.value = strikes.map(String).includes(curK) ? curK : String(strikes[Math.floor(strikes.length / 2)]);
  const expOpts = exps.map((e) => `<option value="${e}">${e}</option>`).join("");
  const nearSel = $("#stratNearExp"), farSel = $("#stratFarExp");
  nearSel.innerHTML = expOpts; farSel.innerHTML = expOpts;
  if (exps.length) { nearSel.value = exps[0]; farSel.value = exps[exps.length > 1 ? 1 : 0]; }
  await loadSpot(und, exch);
  snapAtm();
}

// ---- live spot price (Kite) -> nearest (ATM) strike ----
let spotPrice = 0;
async function loadSpot(und, exch) {
  const hint = $("#spotHint");
  spotPrice = 0;
  const { ok, body } = await api(`/api/spot?underlying=${encodeURIComponent(und)}&exchange=${encodeURIComponent(exch)}`);
  if (ok && body.price) {
    spotPrice = Number(body.price);
    hint.textContent = `● ATM @ ${spotPrice.toLocaleString("en-IN")}`;
    hint.className = "spot-hint live";
    hint.title = `Live price from Kite (${body.symbol || und}). The nearest strike is selected.`;
  } else {
    hint.textContent = "(no live price)";
    hint.className = "spot-hint manual";
    hint.title = "Live prices need the Kite Connect data subscription (₹500/month). Until then the strike starts at the middle of the list.";
  }
}

function snapAtm() {
  const ss = $("#stratStrike"), spot = spotPrice;
  const opts = [...ss.options];
  let atm = null;
  if (spot > 0 && opts.length) {
    atm = opts.reduce((best, o) =>
      Math.abs(Number(o.value) - spot) < Math.abs(Number(best.value) - spot) ? o : best);
  }
  opts.forEach((o) => {
    o.textContent = Number(o.value).toLocaleString("en-IN", { maximumFractionDigits: 4 }) + (o === atm ? "  · ATM" : "");
  });
  if (atm) ss.value = atm.value;
  buildLegs();
}

function legFor(expiry, strike, type) {
  if (!optChain || !optChain.chain[expiry]) return "";
  const row = optChain.chain[expiry].find((r) => Number(r.strike) === Number(strike));
  return row ? (type === "CE" ? row.ce : row.pe) : "";
}

function buildLegs() {
  const isShort = $("#stratKind").value === "short_straddle";
  $("#stratFarWrap").style.display = isShort ? "none" : "";
  $("#stratNearLbl").textContent = isShort ? "Expiry (SELL)" : "Near expiry (SELL)";
  const k = $("#stratStrike").value, ne = $("#stratNearExp").value, fe = $("#stratFarExp").value;
  const nc = legFor(ne, k, "CE"), np = legFor(ne, k, "PE");
  const fc = isShort ? "" : legFor(fe, k, "CE"), fp = isShort ? "" : legFor(fe, k, "PE");
  const f = $("#stratForm");
  f.near_call.value = nc; f.near_put.value = np; f.far_call.value = fc; f.far_put.value = fp;
  let warn = !isShort && ne && fe && ne === fe
    ? `<div class="legs-warn">Near and far expiry are the same. A calendar needs two different expiries.</div>` : "";

  // lot size comes from the contract itself (it can differ between expiries)
  const lots = (optChain && optChain.lots) || {};
  const nearLot = Number(lots[ne] || 0), farLot = Number(lots[fe] || 0);
  const lotInput = f.lot_size, hint = $("#lotHint");
  if (nearLot > 0) {
    lotInput.value = nearLot;
    lotInput.readOnly = true;
    hint.textContent = optChain.synthetic ? "(exchange lot)" : "(from the contract)";
    hint.className = "spot-hint live";
  } else {
    lotInput.readOnly = false;
    hint.textContent = "(enter the contract's lot size)";
    hint.className = "spot-hint manual";
  }
  f.dataset.farLot = (!isShort && farLot > 0) ? farLot : "";
  if (!isShort && nearLot && farLot && nearLot !== farLot) {
    warn += `<div class="legs-warn">This expiry trades in lots of ${nearLot} but the later one in lots of ${farLot}, so the bought and sold legs won't be the same size. Pick expiries with the same lot size for a balanced calendar.</div>`;
  }
  if (isShort && !(Number(f.max_loss.value) > 0) && !f.square_off_time.value)
    warn += `<div class="legs-warn">A short straddle has unlimited risk on a big move. Set a stop loss and/or a square-off time.</div>`;
  const live = lastState && lastState.live_prices;
  const note = optChain && optChain.synthetic
    ? `<div class="note" style="margin:6px 0 0">Simulated contracts. Log in to Kite to use your real Zerodha contracts.</div>`
    : `<div class="note" style="margin:6px 0 0">${live ? "Real Zerodha contracts with live prices." : "Real Zerodha contracts. Prices are simulated until live market data is available."}</div>`;
  const rowFor = (action, sym) => {
    const c = parseOptionSymbol(sym || "");
    const strike = c.strike ? Number(c.strike).toLocaleString("en-IN") : "—";
    const typeTag = c.type ? `<span class="tag ${c.type === "CE" ? "ce" : "pe"}">${c.type}</span>` : "—";
    return `<tr>
      <td><span class="tag ${action === "SELL" ? "sell" : "buy"}">${action}</span></td>
      <td class="sym">${esc(c.name || sym || "—")}</td>
      <td>${esc(c.expiry || "—")}</td>
      <td class="num">${strike}</td>
      <td class="ctr">${typeTag}</td></tr>`;
  };
  const table = `<table class="leg-mini"><colgroup>
      <col style="width:14%"><col style="width:26%"><col style="width:22%"><col style="width:20%"><col style="width:18%">
    </colgroup><thead><tr>
      <th>Side</th><th>Name</th><th>Expiry</th><th class="num">Strike</th><th class="ctr">Type</th>
    </tr></thead><tbody>
      ${rowFor("SELL", nc)}${rowFor("SELL", np)}${isShort ? "" : rowFor("BUY", fc) + rowFor("BUY", fp)}
    </tbody></table>`;
  $("#stratLegsPreview").innerHTML = warn + table + note;
  updateStratMargin();
}

["#stratStrike", "#stratNearExp", "#stratFarExp"].forEach((s) => $(s).addEventListener("change", buildLegs));
$("#stratExchange").addEventListener("change", loadUnderlyings);
$("#stratUnderlying").addEventListener("change", loadChain);
loadUnderlyings();

// ---- in-app popup: ask({title, html, ok, danger}) -> Promise<boolean>; notice(title, text) ----
function ask({ title, html = "", ok = "OK", cancel = "Cancel", danger = false, alertOnly = false }) {
  const d = $("#askDialog");
  $("#askTitle").textContent = title;
  $("#askBody").innerHTML = html;
  $("#askOk").textContent = ok;
  $("#askOk").className = "btn " + (danger ? "danger" : "primary");
  $("#askCancel").hidden = alertOnly;
  $("#askCancel").textContent = cancel;
  return new Promise((resolve) => {
    d.returnValue = "cancel";
    d.addEventListener("close", () => resolve(d.returnValue === "ok"), { once: true });
    d.showModal();
    (danger || alertOnly ? $("#askOk") : $("#askCancel")).focus();
  });
}
const notice = (title, text) => ask({ title, html: `<p>${esc(text)}</p>`, alertOnly: true });
function modeNote(liveText, paperText) {
  return lastState && lastState.mode === "live"
    ? `<p class="ask-note live">${liveText}</p>` : `<p class="ask-note">${paperText}</p>`;
}

function squareOffHTML(st) {
  const px = (v) => Number(v || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 4 });
  const markPx = (l) => Number(l.last_price || 0);
  const legPnl = (l) => {
    const e = Number(l.entry_price || 0), p = markPx(l), q = Number(l.quantity || 0) * Number(l.multiplier || 1);
    return !e || !p ? null : l.action === "SELL" ? (e - p) * q : (p - e) * q;
  };
  const rows = (st.legs || []).filter((l) => l.entry_price && !l.exit_price).map((l) => {
    const c = parseOptionSymbol(l.tradingsymbol), pn = legPnl(l);
    const what = c.strike ? `${c.name} ${c.expiry} ${Number(c.strike).toLocaleString("en-IN")} ${c.type}` : l.tradingsymbol;
    const qty = Number(l.multiplier) > 1 ? `${l.quantity} lot${l.quantity > 1 ? "s" : ""}` : l.quantity;
    return `<tr><td>${l.action === "SELL" ? "Buy back" : "Sell"} ${qty} ${esc(what)}</td>
      <td class="num">${markPx(l) ? px(markPx(l)) : "…"}</td>
      <td class="num ${pnlClass(pn)}">${pn == null ? "—" : money(pn)}</td></tr>`;
  }).join("");
  return `<p>Every open leg is closed at the market price.</p>
    ${rows ? `<table class="ask-legs">${rows}</table>` : ""}
    <p>Profit / loss now: <b class="${pnlClass(st.pnl)}">${money(st.pnl)}</b></p>
    ${modeNote("Live mode: this places real orders on Zerodha.", "Paper mode: no real orders are placed.")}`;
}

$("#stratBody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.dataset.id, act = btn.dataset.act, st = findStrategy(id);
  const nm = esc(st ? st.name : "this strategy");
  if (act === "edit") { editStrategy(id); return; }
  if (act === "delete") {
    if (!await ask({ title: `Delete ${st ? st.name : "this strategy"}?`, html: `<p>${nm} is removed. It hasn't traded, so nothing is bought or sold.</p>`, ok: "Delete", danger: true })) return;
    const { ok, body } = await api(`/api/strategies/${id}`, { method: "DELETE" });
    if (!ok && body.message) notice("Couldn't delete", body.message);
  } else if (act === "close") {
    if (!await ask({ title: `Square off ${st ? st.name : "this strategy"}?`, html: st ? squareOffHTML(st) : "", ok: "Square off now", danger: true })) return;
    await api(`/api/strategies/${id}/close`, { method: "POST" });
  }
  refresh();
});

// ---- controls ----
const control = (action) => async () => { await api(`/api/control/${action}`, { method: "POST" }); refresh(); };
$("#btnStart").onclick = control("start");
$("#btnPause").onclick = control("pause");
$("#btnReset").onclick = control("reset-kill");
$("#btnKill").onclick = async () => {
  if (!await ask({ title: "Stop everything?", ok: "Stop and close all", danger: true,
    html: `<p>The agent stops, waiting trades are cancelled, and every open position is closed at the market price.</p>`
      + modeNote("Live mode: this places real orders on Zerodha.", "Paper mode: no real orders are placed.") })) return;
  await api("/api/control/kill", { method: "POST" });
  refresh();
};

// ---- row actions (event delegation) ----
$("#setupsBody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.dataset.id;
  const act = btn.dataset.act;
  if (act === "delete") {
    const s = ((lastState && lastState.setups) || []).find((x) => x.id === id);
    if (!await ask({ title: `Delete ${s ? s.name || s.tradingsymbol : "this trade"}?`, html: "<p>The trade is removed from the list.</p>", ok: "Delete", danger: true })) return;
    await api(`/api/setups/${id}`, { method: "DELETE" });
  } else if (act === "close") {
    const s = ((lastState && lastState.setups) || []).find((x) => x.id === id);
    const pl = s && s.pnl != null ? `<p>Profit / loss now: <b class="${pnlClass(s.pnl)}">${money(s.pnl)}</b></p>` : "";
    if (!await ask({ title: `Close ${s ? s.name || s.tradingsymbol : "this position"}?`, ok: "Close now", danger: true,
      html: `<p>${s ? `${s.direction === "SHORT" ? "Buy back" : "Sell"} ${s.quantity} ${esc(s.tradingsymbol)}` : "The position is closed"} at the market price.</p>${pl}`
        + modeNote("Live mode: this places a real order on Zerodha.", "Paper mode: no real order is placed.") })) return;
    await api(`/api/setups/${id}/close`, { method: "POST" });
  } else if (act === "toggle") {
    await api(`/api/setups/${id}`, { method: "PUT", body: JSON.stringify({ enabled: btn.dataset.enabled === "false" }) });
  }
  refresh();
});

function renderDataBadge(state) {
  const el = $("#dataBadge");
  if (!el) return;
  const inst = state.live_instruments, px = state.live_prices;
  const contracts = inst ? "real contracts" : "sim contracts";
  const prices = px ? "live prices" : "sim prices";
  el.textContent = inst && px ? "Live Zerodha prices" : inst ? "Real contracts, simulated prices" : "Simulated market";
  el.className = "data-badge " + (inst && px ? "full" : inst ? "part" : "sim");
  el.title = `Instruments: ${inst ? "Zerodha master" : "synthetic"} | Prices: ${px ? "live feed" : "simulated"}`;
}

function renderMarket(state) {
  renderDataBadge(state);
  const badge = $("#marketBadge"), banner = $("#marketBanner");
  if (!badge) return;
  const m = state.market || {};
  const exs = Object.values(m);
  if (!state.enforce_market_hours || !exs.length) {
    badge.textContent = "24/7 sim"; badge.className = "market-badge open";
    if (banner) banner.hidden = true;
    return;
  }
  const open = exs.filter((e) => e.open), closed = exs.filter((e) => !e.open);
  const anyOpen = open.length > 0;
  badge.textContent = anyOpen ? "Market open" : "Market closed";
  badge.className = "market-badge " + (anyOpen ? "open" : "closed");
  badge.title = exs.map((e) => `${e.exchange}: ${e.open ? "open" : "closed"} (${e.hours})`).join("  |  ");
  if (banner) {
    if (anyOpen && !closed.length) { banner.hidden = true; }
    else {
      const now = exs[0] ? exs[0].now_ist : "";
      const list = (anyOpen ? closed : exs).map((e) => `${e.exchange} ${e.hours}`).join(", ");
      banner.hidden = false;
      banner.innerHTML = anyOpen
        ? `Some markets are closed, so the agent won't act on ${esc(list)} until they open.`
        : `Market closed. The agent holds any open positions and won't enter or exit until the session opens (${esc(list)}).`;
    }
  }
}

// ---- Kite login expired: ask once each time it expires (the banner stays) ----
let loginPrompted = false;
async function promptKiteLogin(state) {
  if (!state.kite_login_expired) { loginPrompted = false; return; }
  if (loginPrompted || document.querySelector("dialog[open]")) return;
  loginPrompted = true;
  const live = state.mode === "live";
  const go = await ask({
    title: "Log in to Kite again",
    ok: "Log in to Kite", cancel: "Later",
    html: `<p>Your Kite login has expired. Zerodha ends every login at about 6:00 IST each morning.</p>
      <p>Until you log in, prices, margins and the account page can't load${live ? ", orders will fail" : ""}, and the agent won't start any new trade. Open trades keep their exit rules.</p>`,
  });
  if (go) location.href = "/kite/login";
}

// ---- render ----
let lastState = null;
function render(state) {
  lastState = state;
  $("#loginBanner").hidden = !state.kite_login_expired;
  promptKiteLogin(state);
  $("#modeBadge").textContent = state.mode === "live" ? "Live: real orders" : "Paper: no real orders";
  $("#modeBadge").className = "mode " + state.mode;

  renderMarket(state);

  const phase = state.killed ? "killed" : (state.running ? "running" : "paused");
  $("#statusVal").textContent = { killed: "Stopped by kill switch", running: "Running", paused: "Paused" }[phase];
  $("#agentState").className = "agent-state " + phase;
  $("#btnStart").disabled = state.running || state.killed;
  $("#btnPause").disabled = !state.running;
  $("#btnKill").disabled = state.killed;
  $("#btnReset").hidden = !state.killed;

  const setText = (id, v) => { const el = $(id); el.textContent = money(v); el.className = "value pnl " + pnlClass(v); };
  setText("#realisedVal", state.realised_pnl);
  setText("#openVal", state.open_pnl);
  const setRupees = (id, v) => { const el = $(id); el.textContent = rupees(v); el.className = "pnl " + pnlClass(v); };
  setRupees("#totalVal", state.total_pnl);
  setRupees("#deskTotal", state.total_pnl);
  $("#posVal").textContent = `${state.open_positions} of ${state.max_open_positions}`;
  $("#posVal").className = "value";

  $("#killHint").textContent = state.killed
    ? `The kill switch is on, so the agent won't trade today (daily loss limit ₹${Number(state.daily_max_loss).toLocaleString("en-IN")}). Reset it, then press Start to resume.`
    : "";

  renderOverview(state);
  renderBaskets(state);

  const rows = (state.setups || []).map((s) => {
    const enabled = s.enabled !== false;
    const closeBtn = s.status === "ENTERED"
      ? `<button class="btn small amber" data-act="close" data-id="${s.id}">Close now</button>` : "";
    const delBtn = s.status === "ENTERED"
      ? "" : `<button class="btn small grey" data-act="delete" data-id="${s.id}">Delete</button>`;
    const toggleBtn = `<button class="btn small ${enabled ? "blue" : "grey"}" data-act="toggle" data-id="${s.id}" data-enabled="${enabled}" title="${enabled ? "Armed: the agent will act on this trade. Click to disarm." : "Disarmed: the agent ignores this trade. Click to arm."}">${enabled ? "Armed" : "Disarmed"}</button>`;
    const side = s.direction === "SHORT" ? `<span class="tag sell">Sell</span>` : `<span class="tag buy">Buy</span>`;
    return `<tr>
      <td>${esc(s.name)}${setupRules(s)}</td>
      <td class="sym">${esc(s.exchange)}:${esc(s.tradingsymbol)}</td>
      <td>${side}</td>
      <td class="num">${s.entry_condition === "ANY" ? `<span class="muted">market</span>` : s.entry_price}${s.status === "ENTERED" ? ` <small class="muted">filled ${s.avg_entry_price}</small>` : ""}</td>
      <td class="num">${s.last_price || "—"}</td>
      <td class="num">${s.stoploss || "—"}</td>
      <td class="num">${s.target || "—"}</td>
      <td class="num">${s.quantity}</td>
      <td>${s.busy ? `<span class="badge busy">Placing order…</span>` : `<span class="badge ${s.status}">${statusLabel(s.status)}</span>`}${!s.busy && s.message && /incomplete|not filled|failed/i.test(s.message) ? `<div class="notice bad">${esc(s.message)}</div>` : ""}${s.exit_reason ? ` <small class="muted">${reasonLabel(s.exit_reason)}</small>` : ""}${s.native_exits ? ` <small class="muted" title="Stop-loss and target are resting on the exchange">on exchange</small>` : ""}${openedTag(s)}${s.message && /Close it in Kite/.test(s.message) ? `<div class="notice bad">${esc(s.message)}</div>` : ""}</td>
      <td class="num pnl ${pnlClass(s.pnl)}">${money(s.pnl)}</td>
      <td>${toggleBtn} ${closeBtn} ${delBtn}</td>
    </tr>`;
  }).join("");
  $("#setupsBody").innerHTML = rows || `<tr><td colspan="11" class="empty">No single trades yet. Use <b>New trade</b> to add one.</td></tr>`;

  // strategies table
  const srows = (state.strategies || []).map((st) => {
    const num = (v) => Number(v || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 });
    const px = (v) => Number(v || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    // closed legs are valued at their exit price; open legs at the live price
    const closed = st.status === "CLOSED";
    const markPx = (l) => Number((closed && l.exit_price > 0 ? l.exit_price : l.last_price) || 0);
    const legPnl = (l) => {
      // currency/commodity quantities are in lots: each lot is worth `multiplier` per point
      const e = Number(l.entry_price || 0), p = markPx(l), q = Number(l.quantity || 0) * Number(l.multiplier || 1);
      if (!e || !p) return null;
      return l.action === "SELL" ? (e - p) * q : (p - e) * q;
    };
    const legRows = (st.legs || []).map((l) => {
      const pn = legPnl(l);
      const ent = l.entry_price ? px(l.entry_price) : "—";
      const ltp = markPx(l) ? px(markPx(l)) : "…";
      const pnl = pn == null ? `<span class="muted">—</span>` : `<span class="${pnlClass(pn)}">${money(pn)}</span>`;
      const c = parseOptionSymbol(l.tradingsymbol);
      const strike = c.strike ? Number(c.strike).toLocaleString("en-IN") : "—";
      const typeTag = c.type ? `<span class="tag ${c.type === "CE" ? "ce" : "pe"}">${c.type}</span>` : "—";
      return `<tr>
        <td><span class="tag ${l.action === "SELL" ? "sell" : "buy"}">${l.action === "SELL" ? "SELL" : "BUY"}</span></td>
        <td class="sym" title="${esc(l.tradingsymbol)}">${esc(c.name || l.tradingsymbol)}</td>
        <td>${esc(c.expiry || "—")}</td>
        <td class="num">${strike}</td>
        <td class="ctr">${typeTag}</td>
        <td class="num"${Number(l.multiplier) > 1 ? ` title="Each lot moves ₹${Number(l.multiplier).toLocaleString("en-IN")} per 1-point price change"` : ""}>${l.quantity == null ? "—" : Number(l.multiplier) > 1 ? `${l.quantity} lot${l.quantity > 1 ? "s" : ""}` : l.quantity}</td>
        <td class="num">${ent}</td>
        <td class="num">${ltp}</td>
        <td class="num">${pnl}</td>
      </tr>`;
    }).join("");
    const plTitle = "Profit or loss on this leg alone, before charges. SELL: (Entry − LTP) × Qty, BUY: (LTP − Entry) × Qty";
    const legs = st.kind === "stock_basket"
      ? `<table class="leg-mini"><colgroup>
          <col style="width:12%"><col style="width:26%"><col style="width:12%"><col style="width:16%"><col style="width:16%"><col style="width:18%">
        </colgroup><thead><tr>
          <th>Side</th><th>Stock</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">${closed ? "Exit" : "Price"}</th><th class="num" title="${plTitle}">Profit / Loss</th>
        </tr></thead><tbody>${(st.legs || []).map((l) => {
          const pn = legPnl(l);
          return `<tr>
            <td><span class="tag ${l.action === "SELL" ? "sell" : "buy"}">${l.action}</span></td>
            <td class="sym">${esc(l.tradingsymbol)} <span class="muted">${esc(l.exchange)}</span></td>
            <td class="num">${l.quantity}</td>
            <td class="num">${l.entry_price ? px(l.entry_price) : "—"}</td>
            <td class="num">${markPx(l) ? px(markPx(l)) : "…"}</td>
            <td class="num">${pn == null ? `<span class="muted">—</span>` : `<span class="${pnlClass(pn)}">${money(pn)}</span>`}</td></tr>`;
        }).join("")}</tbody></table>`
      : `<table class="leg-mini"><colgroup>
        <col style="width:9%"><col style="width:14%"><col style="width:15%"><col style="width:11%">
        <col style="width:8%"><col style="width:7%"><col style="width:11%"><col style="width:11%"><col style="width:14%">
      </colgroup><thead><tr>
        <th>Side</th><th>Name</th><th>Expiry</th><th class="num">Strike</th><th class="ctr">Type</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">${closed ? "Exit" : "LTP"}</th><th class="num" title="${plTitle}">Profit / Loss</th>
      </tr></thead><tbody>${legRows}</tbody></table>`;
    const exits = [];
    if (st.entry_time) exits.push(`<span class="muted">Enters at ${esc(st.entry_time)}</span>`);
    if (st.target_profit) exits.push(`<span class="pos">Take profit at +₹${num(st.target_profit)}</span>`);
    if (st.max_loss) exits.push(`<span class="neg">Stop at −₹${num(st.max_loss)}</span>`);
    if (st.square_off_time) exits.push(`<span class="muted">Squares off at ${esc(st.square_off_time)}</span>`);
    if (st.square_off_date) exits.push(`<span class="muted">Squares off on ${esc(st.square_off_date)}</span>`);
    const exitCell = exits.length ? exits.map((x) => `<li>${x}</li>`).join("") : `<li class="muted">Only when you close it</li>`;
    const closeBtn = st.status === "ENTERED"
      ? `<button class="btn small amber" data-act="close" data-id="${st.id}">Square off now</button>` : "";
    const delBtn = st.status === "ENTERED" || st.busy
      ? "" : `<button class="btn small grey" data-act="delete" data-id="${st.id}">Delete</button>`;
    // editable only while nothing has traded: waiting, and no order in flight
    const editBtn = st.status === "PENDING" && !st.busy
      ? `<button class="btn small blue" data-act="edit" data-id="${st.id}">Edit</button>` : "";
    const cost = st.entry_cost ? (st.entry_cost >= 0 ? `Paid ${money(st.entry_cost).replace("+", "₹")}` : `Received ${money(-st.entry_cost).replace("+", "₹")}`) : "—";
    return `<tr class="st-row">
      <td class="st-main">
        <b class="st-name">${esc(st.name)}</b>
        <div class="muted">${esc(kindLabel(st.kind))}</div>
        <div class="st-status">${st.busy
          ? `<span class="badge busy">Placing orders…</span>`
          : `<span class="badge ${st.status}">${statusLabel(st.status)}</span>${st.exit_reason ? ` <span class="muted">${reasonLabel(st.exit_reason)}</span>` : ""}`}${openedTag(st)}</div>${st.message && /Close them in Kite/.test(st.message) ? `<div class="notice bad">${esc(st.message)}</div>` : ""}
        ${!st.busy && st.message ? `<div class="notice ${st.status === "ERROR" || /incomplete|NOT|restarted/.test(st.message) ? "bad" : ""}">${esc(st.message)}</div>` : ""}
        <ul class="st-rules">${exitCell}</ul>
      </td>
      <td class="legs-cell">${legs}</td>
      <td class="num st-money">
        <b class="pnl ${pnlClass(st.pnl)}">${money(st.pnl)}</b>
        <div class="muted">${cost}</div>
      </td>
      <td class="st-actions">${editBtn}${closeBtn}${delBtn}</td>
    </tr>`;
  }).join("");
  $("#stratBody").innerHTML = srows || `<tr><td colspan="4" class="empty">No strategies yet. Use <b>New strategy</b> to set one up.</td></tr>`;

  const ev = (state.events || []).map((e) => {
    const t = fmtIST(e.ts, { second: "2-digit" });
    return `<div class="evt"><small>${t}</small><span class="k">${esc(eventLabel(e.kind))}</span><span>${esc(e.msg)}</span></div>`;
  }).join("");
  $("#events").innerHTML = ev || `<div class="evt muted">Nothing has happened yet. Activity appears here once the agent starts.</div>`;
}

// rules of a single trade in plain words (time and rupee limits)
function setupRules(s) {
  const r = [];
  if (s.entry_time) r.push(`enters at ${s.entry_time}`);
  if (s.target_profit) r.push(`take profit +₹${Number(s.target_profit).toLocaleString("en-IN")}`);
  if (s.max_loss) r.push(`stop at −₹${Number(s.max_loss).toLocaleString("en-IN")}`);
  if (s.square_off_time) r.push(`squares off at ${s.square_off_time}`);
  return r.length ? `<div class="muted">${r.join(", ")}</div>` : "";
}

// ---- plain-language labels ----
function kindLabel(k) {
  return { calendar_straddle: "Calendar straddle", short_straddle: "Short straddle", stock_basket: "Stock basket", custom: "Custom basket" }[k] || k;
}
function statusLabel(s) {
  return { PENDING: "Waiting", ENTERED: "Open", CLOSED: "Closed", CANCELLED: "Cancelled", ERROR: "Error" }[s] || s;
}
function reasonLabel(r) {
  return { TARGET: "hit take-profit", MAXLOSS: "hit stop loss", STOPLOSS: "hit stop-loss", SL: "hit stop-loss",
    SQUAREOFF: "squared off on schedule", MANUAL: "closed by you", KILL: "kill switch", EXPIRED: "didn't enter in time" }[r] || String(r).toLowerCase();
}
function eventLabel(k) {
  return { START: "Started", PAUSE: "Paused", ENTRY: "Entered", EXIT: "Exited", RISK: "Risk", INFO: "Info",
    ERROR: "Error", ORDER: "Order", KILL: "Kill switch" }[k] || k;
}

function esc(s) { return String(s == null ? "" : s).replace(/[&<>"]/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;" }[c])); }

// Split an option tradingsymbol into {name, expiry, strike, type}. Handles the
// real Zerodha formats: monthly NAME+YY+MMM+STRIKE+CE/PE (e.g. NIFTY26DEC25800CE)
// and weekly NAME+YY+M+DD+STRIKE+CE/PE where M is 1-9/O/N/D for the month
// (e.g. NIFTY26D2225800CE = 22 Dec '26). Falls back to the raw symbol if the
// shape is unrecognised.
const _MCODE = { "1": "JAN", "2": "FEB", "3": "MAR", "4": "APR", "5": "MAY", "6": "JUN",
  "7": "JUL", "8": "AUG", "9": "SEP", "O": "OCT", "N": "NOV", "D": "DEC" };
function parseOptionSymbol(sym) {
  const s = String(sym || "").toUpperCase();
  let m = s.match(/^([A-Z]+)(\d{2})([A-Z]{3})(\d+(?:\.\d+)?)(CE|PE)$/);           // monthly: YY MMM
  if (m) return { name: m[1], expiry: `${m[3]} '${m[2]}`, strike: m[4], type: m[5] };
  m = s.match(/^([A-Z]+)(\d{2})([1-9OND])(\d{2})(\d+(?:\.\d+)?)(CE|PE)$/);        // weekly: YY M DD
  if (m) return { name: m[1], expiry: `${m[4]} ${_MCODE[m[3]]} '${m[2]}`, strike: m[5], type: m[6] };
  return { name: s, expiry: "", strike: "", type: "" };
}

let editLinkDone = false;
async function refresh() {
  try {
    const { body } = await api("/api/state");
    render(body);
    // "#edit/<id>" opens the editor for that strategy once state has loaded
    const m = !editLinkDone && location.hash.match(/^#edit\/([0-9a-f]+)$/i);
    if (m) { editLinkDone = true; editStrategy(m[1]); }
    // charts follow the most relevant item until you pick one yourself:
    // an open one first, then one waiting to enter, then the newest
    const rank = (x) => ({ ENTERED: 0, PENDING: 1 }[x.status] ?? 2);
    const best = (arr) => [...arr].sort((a, b) => rank(a) - rank(b))[0];
    const setups = body.setups || [], strats = body.strategies || [];
    syncSelector("#chartSetupSel", "Pick a trade",
      setups.map((s) => [s.id, `${s.name || s.tradingsymbol} (${s.tradingsymbol})`]), best(setups)?.id);
    syncSelector("#chartStratSel", "Pick a strategy",
      strats.map((s) => [s.id, `${s.name}`]), best(strats)?.id);
  } catch (_) {}
}

function syncSelector(sel_id, placeholder, items, fallbackId) {
  const sel = $(sel_id);
  if (!sel) return;
  const want = items.map((i) => i.join("|")).join(",");
  if (sel.dataset.sig === want) return;        // unchanged -> keep current selection
  sel.dataset.sig = want;
  const cur = sel.value;
  sel.innerHTML = `<option value="">${placeholder}</option>` +
    items.map(([id, label]) => `<option value="${id}">${esc(label)}</option>`).join("");
  if (items.some(([id]) => id === cur)) sel.value = cur;
  else if (!sel.dataset.userPicked && fallbackId) {   // nothing chosen yet: show the best match
    sel.value = fallbackId;
    sel.dispatchEvent(new Event("change"));
  }
}
["#chartSetupSel", "#chartStratSel"].forEach((id) =>
  $(id).addEventListener("change", (e) => { if (e.isTrusted) e.target.dataset.userPicked = "1"; }));

// ============================= CHARTS ================================= //
const C = { gain: "#43b88f", loss: "#e8634f", brass: "#d9a93a", info: "#6fa8dc",
  dim: "#939caa", rule: "#323a48", panel: "#232a35", raise: "#2c3441" };
if (window.Chart) {
  Chart.defaults.font.family = '"Red Hat Text", "Segoe UI", system-ui, sans-serif';
  Chart.defaults.color = C.dim;
  // Empty charts: show the last 30 minutes (not 1970) and say why it's blank.
  Chart.register({
    id: "emptyState",
    beforeUpdate(chart) {
      const has = chart.data.datasets.some((d) => (d.data || []).length);
      const x = chart.options.scales && chart.options.scales.x;
      if (!x) return;
      if (has) { delete x.min; delete x.max; }
      else { const now = Date.now() / 1000; x.min = now - 1800; x.max = now; }
    },
    afterDraw(chart) {
      if (chart.data.datasets.some((d) => (d.data || []).length)) return;
      const { ctx, chartArea: a } = chart;
      ctx.save();
      ctx.fillStyle = C.dim;
      ctx.font = '13px "Red Hat Text", system-ui, sans-serif';
      ctx.textAlign = "center";
      ctx.fillText(chart.canvas.dataset.empty || "No data yet", (a.left + a.right) / 2, (a.top + a.bottom) / 2);
      ctx.restore();
    },
  });
}
const timeTicks = {
  type: "linear",
  ticks: { color: C.dim, maxTicksLimit: 6,
    callback: (v) => fmtIST(v) },
  grid: { color: C.rule },
};
const yAxis = { ticks: { color: C.dim }, grid: { color: C.rule } };

let equityChart, stratPnlChart, stratLegChart;   // Chart.js (line)
let priceLC, candleSeries, priceLines = [], priceChartId = null;   // lightweight-charts (candles)
const LEG_COLORS = ["#e8634f", "#d9a93a", "#43b88f", "#6fa8dc", "#b48ad8", "#5cc6c0"];

// autoSize: the chart tracks its container's size, so charts created on a
// hidden page draw correctly when that page is opened.
function lcOptions() {
  return {
    autoSize: true,
    layout: { background: { color: C.panel }, textColor: C.dim, fontSize: 11,
      fontFamily: '"Red Hat Text", "Segoe UI", system-ui, sans-serif' },
    grid: { vertLines: { color: C.rule }, horzLines: { color: C.rule } },
    timeScale: { timeVisible: true, secondsVisible: true, borderColor: C.rule,
      tickMarkFormatter: (t) => fmtIST(t) },          // axis labels in IST
    localization: { timeFormatter: (t) => fmtIST(t, { second: "2-digit" }) + " IST" },
    rightPriceScale: { borderColor: C.rule },
    crosshair: { mode: 0 },
  };
}

function initCharts() {
  if (window.Chart) {
    equityChart = new Chart($("#equityChart"), {
      type: "line",
      data: { datasets: [{ label: "Total P&L", data: [], borderColor: C.gain, backgroundColor: "rgba(67,184,143,.12)", borderWidth: 2, pointRadius: 0, fill: true, tension: 0.25 }] },
      options: { animation: false, responsive: true, maintainAspectRatio: false, parsing: false,
        plugins: { legend: { display: false } }, scales: { x: timeTicks, y: yAxis } },
    });
    stratPnlChart = new Chart($("#stratPnlChart"), {
      type: "line", data: { datasets: [] },
      options: { animation: false, responsive: true, maintainAspectRatio: false, parsing: false,
        plugins: { legend: { display: false } }, scales: { x: timeTicks, y: yAxis } },
    });
    stratLegChart = new Chart($("#stratLegChart"), {
      type: "line", data: { datasets: [] },
      options: { animation: false, responsive: true, maintainAspectRatio: false, parsing: false,
        plugins: { legend: { display: false } }, scales: { x: timeTicks, y: yAxis } },
    });
  }
  if (window.LightweightCharts) {
    priceLC = LightweightCharts.createChart($("#priceChart"), lcOptions());
    candleSeries = priceLC.addCandlestickSeries({
      upColor: C.gain, downColor: C.loss, borderVisible: false,
      wickUpColor: C.gain, wickDownColor: C.loss,
    });
  }
}

$("#chartSetupSel").addEventListener("change", () => { priceChartId = null; updatePriceChart(); });
$("#chartLevelsSel").addEventListener("change", () => { priceChartId = null; updatePriceChart(); });
$("#chartStratSel").addEventListener("change", () => { updateStratPnl(); updateLegCandles(); });

async function updateEquity() {
  if (!equityChart) return;
  const { body } = await api("/api/equity");
  equityChart.data.datasets[0].data = (body.series || []).map((p) => ({ x: p.ts, y: p.total }));
  const last = (body.series || [])[body.series.length - 1];
  const up = !last || last.total >= 0;
  equityChart.data.datasets[0].borderColor = up ? C.gain : C.loss;
  equityChart.data.datasets[0].backgroundColor = up ? "rgba(46,204,113,.12)" : "rgba(231,76,60,.12)";
  equityChart.update("none");
}

async function updatePriceChart() {
  if (!candleSeries) return;
  const id = $("#chartSetupSel").value;
  const frame = $("#priceChart");
  if (!id) {
    candleSeries.setData([]); candleSeries.setMarkers([]); clearPriceLines();
    frame.dataset.empty = $("#chartSetupSel").options.length > 1 ? "Pick a trade to see its price chart." : "Add a single trade to see its price chart.";
    return;
  }
  const { ok, body } = await api(`/api/chart/${id}`);
  if (!ok) return;
  const candles = (body.candles || []).map((c) => ({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close }));
  candleSeries.setData(candles);
  if (candles.length) delete frame.dataset.empty;
  else frame.dataset.empty = "Price history builds while the market is open.";

  // horizontal levels (recreate when the setup OR the levels filter changes)
  if (priceChartId !== id) {
    clearPriceLines();
    const pick = ($("#chartLevelsSel") || {}).value || "all";
    const show = (k) => pick === "all" || pick.split(",").includes(k);
    const addLine = (price, color, title) => price && priceLines.push(candleSeries.createPriceLine({
      price, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title }));
    if (show("entry")) addLine(body.entry_price, C.dim, "entry");
    if (show("sl")) addLine(body.stoploss, C.loss, "SL");
    if (show("target")) addLine(body.target, C.gain, "target");
    priceChartId = id;
  }

  const iv = body.interval || 5;
  const markers = (body.marks || []).map((m) => m.kind === "ENTRY"
    ? { time: Math.floor(m.ts / iv) * iv, position: "belowBar", color: C.info, shape: "arrowUp", text: "Entry" }
    : { time: Math.floor(m.ts / iv) * iv, position: "aboveBar", color: C.brass, shape: "arrowDown", text: m.reason || "Exit" })
    .sort((a, b) => a.time - b.time);
  candleSeries.setMarkers(markers);
}

function clearPriceLines() {
  priceLines.forEach((pl) => { try { candleSeries.removePriceLine(pl); } catch (_) {} });
  priceLines = [];
}

async function updateStratPnl() {
  if (!stratPnlChart) return;
  const id = $("#chartStratSel").value;
  const detail = $("#stratDetail");
  if (!id) { stratPnlChart.data.datasets = []; stratPnlChart.update("none"); if (detail) detail.innerHTML = ""; renderStratLegs(null); return; }
  const { ok, body } = await api(`/api/strategy_chart/${id}`);
  if (!ok) return;
  renderStratDetail(detail, body);
  renderStratLegs(body);
  const series = (body.series || []).map((p) => ({ x: p[0], y: p[1] }));
  const marks = body.marks || [];
  if (!series.length) { stratPnlChart.data.datasets = []; stratPnlChart.update("none"); return; }
  const x0 = series[0].x, x1 = series[series.length - 1].x;
  const band = (y, color) => ({ data: [{ x: x0, y }, { x: x1, y }], borderColor: color,
    borderWidth: 1.4, borderDash: [6, 4], pointRadius: 0, fill: false });
  const ds = [
    { label: "P&L", data: series, borderColor: C.info, backgroundColor: "rgba(111,168,220,.12)", borderWidth: 2, pointRadius: 0, tension: 0.2, fill: true },
    band(0, "#5a6678"),
  ];
  if (body.target_profit) ds.push(band(body.target_profit, C.gain));
  if (body.max_loss) ds.push(band(-Math.abs(body.max_loss), C.loss));
  // entry trigger (blue dot, sits on the zero line where the basket was entered)
  ds.push({ label: "entry", type: "scatter", showLine: false, pointRadius: 6, pointStyle: "triangle",
    pointBackgroundColor: C.info, borderColor: C.panel, borderWidth: 1,
    data: marks.filter((m) => m.kind === "ENTRY").map((m) => ({ x: m.ts, y: 0 })) });
  // exit trigger (yellow dot at the realised P&L)
  ds.push({ label: "exit", type: "scatter", showLine: false, pointRadius: 6,
    pointBackgroundColor: C.brass, borderColor: C.panel, borderWidth: 1,
    data: marks.filter((m) => m.kind === "EXIT").map((m) => ({ x: m.ts, y: m.price })) });
  stratPnlChart.data.datasets = ds;
  stratPnlChart.update("none");
}

// ---- per-leg option candlestick charts (lightweight-charts) ----
let legCandles = { stratId: null, n: 0, charts: [] };

function disposeLegCandles() {
  legCandles.charts.forEach((c) => { try { c.chart.remove(); } catch (_) {} });
  legCandles.charts = [];
  const host = $("#legCandles");
  if (host) host.innerHTML = "";
}

async function updateLegCandles() {
  const host = $("#legCandles");
  if (!host || !window.LightweightCharts) return;
  const id = $("#chartStratSel").value;
  if (!id) { legCandles.stratId = null; legCandles.n = 0; disposeLegCandles(); return; }
  const { ok, body } = await api(`/api/strategy_candles/${id}`);
  if (!ok) return;
  const legs = body.legs || [];

  // (re)build the chart grid when the strategy or leg count changes
  if (legCandles.stratId !== id || legCandles.n !== legs.length) {
    disposeLegCandles();
    legCandles.stratId = id; legCandles.n = legs.length;
    legs.forEach((l) => {
      const box = document.createElement("div");
      box.className = "leg-candle";
      box.innerHTML = `<div class="leg-candle-title">
        <span class="tag ${l.action === "SELL" ? "sell" : "buy"}">${l.action}</span>
        <span class="sym">${esc(l.tradingsymbol)}</span></div>`;
      const cdiv = document.createElement("div");
      cdiv.className = "leg-candle-chart";
      box.appendChild(cdiv); host.appendChild(box);
      const opts = lcOptions();
      opts.layout.background = { color: C.raise };
      opts.layout.fontSize = 10;
      const chart = LightweightCharts.createChart(cdiv, opts);
      const series = chart.addCandlestickSeries({
        upColor: C.gain, downColor: C.loss, borderVisible: false,
        wickUpColor: C.gain, wickDownColor: C.loss,
      });
      legCandles.charts.push({ chart, series, entry: null, entryLine: null, div: cdiv });
    });
  }

  // feed candles + entry line into each leg's chart
  legs.forEach((l, i) => {
    const slot = legCandles.charts[i];
    if (!slot) return;
    slot.series.setData((l.candles || []).map((c) => ({
      time: c.time, open: c.open, high: c.high, low: c.low, close: c.close })));
    slot.div.dataset.empty = (l.candles || []).length ? "" : "1";
    if (l.entry_price && slot.entry !== l.entry_price) {
      if (slot.entryLine) { try { slot.series.removePriceLine(slot.entryLine); } catch (_) {} }
      slot.entryLine = slot.series.createPriceLine({
        price: l.entry_price, color: C.dim, lineWidth: 1, lineStyle: 2,
        axisLabelVisible: true, title: "entry" });
      slot.entry = l.entry_price;
    }
  });
}

function renderStratLegs(body) {
  if (!stratLegChart) return;
  const legend = $("#stratLegLegend");
  const legs = (body && body.leg_series) || [];
  const hasData = legs.some((l) => (l.points || []).length);
  if (!hasData) {
    stratLegChart.data.datasets = []; stratLegChart.update("none");
    if (legend) legend.innerHTML = "";
    return;
  }
  const ds = legs.map((l, i) => {
    const color = LEG_COLORS[i % LEG_COLORS.length];
    const dash = l.action === "SELL" ? [5, 3] : [];   // SELL legs dashed, BUY solid
    return {
      label: `${l.action} ${l.symbol}`,
      data: (l.points || []).map((p) => ({ x: p[0], y: p[1] })),
      borderColor: color, backgroundColor: color, borderWidth: 1.8,
      borderDash: dash, pointRadius: 0, tension: 0.2, fill: false,
    };
  });
  stratLegChart.data.datasets = ds;
  stratLegChart.update("none");
  if (legend) {
    legend.innerHTML = legs.map((l, i) => {
      const color = LEG_COLORS[i % LEG_COLORS.length];
      return `<span><i class="sw" style="background:${color};${l.action === "SELL" ? "height:0;border-top:2px dashed " + color : ""}"></i>${esc(l.action)} ${esc(l.symbol)}</span>`;
    }).join("") + `<span class="note" style="margin:0">solid = BUY · dashed = SELL</span>`;
  }
}

const detailCap = { id: null, ts: 0, html: "", loading: false };
function renderStratDetail(el, b) {
  if (!el) return;
  const money = (v) => (v == null ? "—" : (v < 0 ? "-₹" : "₹") + Math.abs(v).toLocaleString("en-IN"));
  const cls = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
  const exitMark = (b.marks || []).filter((m) => m.kind === "EXIT")[0];
  const entryMark = (b.marks || []).filter((m) => m.kind === "ENTRY")[0];
  const tfmt = (ts) => ts ? fmtIST(ts, { second: "2-digit" }) + " IST" : "—";
  const ch = b.charges || {};
  const chTotal = ch.total || 0;
  const netAfter = (b.pnl || 0) - chTotal;
  const closed = b.status === "CLOSED";
  const amt = (v) => inr(Number(v || 0));
  const cost = Number(b.entry_cost || 0);
  const stat = (label, value) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
  const figures = `<dl class="stat-row">
    ${stat("Net P&L", `<b class="${cls(b.pnl)}">${rupees(b.pnl)}</b>`)}
    ${stat(closed ? "Charges" : "Charges if closed now", `<span class="neg">${rupees(-chTotal)}</span>`)}
    ${stat("After charges", `<span class="${cls(netAfter)}">${rupees(netAfter)}</span>`)}
    ${stat(cost >= 0 ? "Paid to enter" : "Received to enter", amt(Math.abs(cost)))}
  </dl>`;
  const row = (label, value) => `<dt>${label}</dt><dd>${value}</dd>`;
  const facts = `<dl class="kv detail-kv">
    ${row("Status", `<span class="badge ${b.status}">${statusLabel(b.status)}</span>`)}
    ${row("Take profit at", b.target_profit ? `+${amt(b.target_profit)}` : "Off")}
    ${row("Stop at loss of", b.max_loss ? amt(Math.abs(b.max_loss)) : "Off")}
    ${row("Enters at", b.entry_time ? `${esc(b.entry_time)} IST` : "As soon as the agent runs")}
    ${row("Squares off at", b.square_off_time ? `${esc(b.square_off_time)} IST` : "Not scheduled")}
    ${entryMark ? row("Entered", tfmt(entryMark.ts)) : ""}
    ${exitMark ? row("Closed", `${tfmt(exitMark.ts)}, ${esc(reasonLabel(exitMark.reason))}`) : ""}
  </dl>`;
  const legRows = (b.legs || []).map((l) => {
    const markPx = closed && l.exit_price > 0 ? l.exit_price : l.last_price;
    return `<tr>
    <td>${esc(l.role)}</td>
    <td><span class="tag ${l.action === "BUY" ? "buy" : "sell"}">${l.action === "BUY" ? "Buy" : "Sell"}</span></td>
    <td class="sym">${esc(l.symbol)}</td>
    <td class="num">${l.qty}</td>
    <td class="num">${l.entry_price || "—"}</td>
    <td class="num">${markPx || "—"}</td>
    <td class="num ${cls(l.pnl)}">${rupees(l.pnl)}</td></tr>`;
  }).join("");
  const chItems = [["Brokerage", ch.brokerage], ["STT", ch.stt], ["Exchange fee", ch.exchange_txn],
    ["GST", ch.gst], ["Stamp duty", ch.stamp_duty], ["SEBI fee", ch.sebi]].filter(([, v]) => Number(v));
  const chBreak = (ch.total != null) ? `<div class="charges-break">
    <div class="charges-title">Zerodha charges for the round trip: <b>${amt(ch.total)}</b>
      <span class="muted">(${ch.orders} orders, an estimate)</span></div>
    <dl class="charges-list">${chItems.map(([k, v]) => `<div><dt>${k}</dt><dd>${amt(v)}</dd></div>`).join("")}</dl>
  </div>` : "";
  // waiting to enter: show the capital it will need (cached 30 s per strategy)
  let capBox = "";
  if (b.status === "PENDING" && (b.legs || []).length) {
    const sid = $("#chartStratSel").value;
    const fresh = detailCap.id === sid && Date.now() - detailCap.ts < 30000;
    capBox = `<div class="capital detail-cap" id="detailCapital">${fresh ? detailCap.html : `<p class="muted">Checking the margin needed…</p>`}</div>`;
    if (!fresh && !detailCap.loading) {
      detailCap.loading = true;
      const legs = b.legs.map((l) => ({ symbol: String(l.symbol).split(":").pop(), action: l.action, qty: l.qty }));
      const exchange = String(b.legs[0].symbol).split(":")[0] || "NFO";
      api("/api/margin", { method: "POST", body: JSON.stringify({ exchange, product: b.legs[0].product || "NRML", legs }) })
        .then(({ body }) => {
          Object.assign(detailCap, { id: sid, ts: Date.now(), html: capitalHTML(body), loading: false });
          const box = $("#detailCapital"); if (box) box.innerHTML = detailCap.html;
        }).catch(() => { detailCap.loading = false; });
    }
  }
  el.innerHTML = `
    ${capBox}
    <div class="detail-top">${figures}${facts}</div>
    ${legRows ? `<table class="leg-table"><thead><tr>
      <th>Leg</th><th>Side</th><th>Contract</th><th class="num">Qty</th><th class="num">Entry</th>
      <th class="num">${closed ? "Exit" : "LTP"}</th><th class="num">P&amp;L</th>
      </tr></thead><tbody>${legRows}</tbody></table>` : ""}
    ${chBreak}`;
}

async function updateTrades() {
  const { ok, body } = await api("/api/trades");
  if (!ok) return;
  const trades = body.trades || [], s = body.stats || {};
  const stats = $("#tradeStats");
  if (stats) {
    const stat = (label, value) => `<div><dt>${label}</dt><dd>${value}</dd></div>`;
    stats.innerHTML = trades.length
      ? `<dl class="stat-row">`
        + stat("Net after charges", `<b class="${pnlClass(s.net_pnl)}">${money(s.net_pnl)}</b>`)
        + stat("Before charges", `<span class="${pnlClass(s.gross_pnl)}">${money(s.gross_pnl)}</span>`)
        + stat("Charges paid", `<span class="neg">${money(-(s.total_charges || 0))}</span>`)
        + stat("Trades", `${s.count}`)
        + stat("Win rate", `${s.win_rate}% <span class="muted">(${s.wins} won, ${s.losses} lost)</span>`)
        + `</dl>`
      : "";
  }
  const tfmt = (ts) => ts ? fmtIST(ts, { day: "numeric", month: "short" }) : "—";
  const px = (v) => (v == null ? "—" : Number(v).toLocaleString("en-IN", { maximumFractionDigits: 2 }));
  const rows = trades.map((t) => `<tr>
    <td>${tfmt(t.exit_time)}</td>
    <td>${esc(t.name)}</td>
    <td class="sym">${esc(t.symbol)}</td>
    <td><span class="tag ${t.side === "LONG" || t.side === "BUY" ? "buy" : t.side === "SHORT" ? "sell" : "basket"}">${esc({ LONG: "Buy", BUY: "Buy", SHORT: "Sell", SELL: "Sell", BASKET: "Basket" }[t.side] || t.side)}</span></td>
    <td class="num">${t.qty}</td>
    <td class="num">${px(t.entry_price)}</td>
    <td class="num">${px(t.exit_price)}</td>
    <td>${esc(reasonLabel(t.reason))}</td>
    <td class="num pnl ${pnlClass(t.pnl)}">${money(t.pnl)}</td>
    <td class="num neg">${t.charges != null ? money(-t.charges) : "—"}</td>
    <td class="num pnl ${pnlClass(t.net_pnl != null ? t.net_pnl : t.pnl)}">${money(t.net_pnl != null ? t.net_pnl : t.pnl)}</td></tr>`).join("");
  const tb = document.querySelector("#tradesTable tbody");
  if (tb) tb.innerHTML = rows || `<tr><td colspan="11" class="empty">No trades yet.</td></tr>`;
}

async function refreshCharts() {
  await updateEquity();
  await updatePriceChart();
  await updateStratPnl();
  await updateLegCandles();
  await updateTrades();
}

// ======================== CAPITAL (MARGIN) NEEDED ===================== //
// Asks Zerodha (read-only) how much margin a trade needs, with the hedge
// benefit, and compares it with the funds available.
function capitalHTML(m) {
  if (!m || !m.ok) return `<p class="muted">${esc((m && m.message) || "Margin needed: not available.")}</p>`;
  const hedge = m.before_hedge > m.required + 1
    ? ` <span class="muted">(${inr(m.before_hedge)} without the hedge benefit)</span>` : "";
  const avail = m.available == null ? "—" : inr(m.available);
  let verdict = "";
  if (m.shortfall > 0) verdict = `<p class="cap-bad">Short by <b>${inr(m.shortfall)}</b>. Add funds in Zerodha or trade fewer lots; otherwise the agent won't enter in live mode.</p>`;
  else if (m.available != null) verdict = `<p class="cap-ok">You have enough funds for this trade.</p>`;
  const lev = m.trade_value && m.trade_value > m.required + 0.5;
  const levNote = lev
    ? `<p class="muted cap-lev">The shares are worth ${inr(m.trade_value)}, but for intraday (MIS) Zerodha blocks only ${inr(m.required)} as margin`
      + ` (about ${Math.max(1, Math.round(m.trade_value / m.required))}× leverage). The position is still the full ${inr(m.trade_value)}, so profit and loss move on that amount.`
      + ` Choose Delivery (CNC) to pay the full value.</p>` : "";
  return `<dl class="cap-figures">
      ${m.trade_value ? `<div><dt>Trade value</dt><dd>${inr(m.trade_value)}</dd></div>` : ""}
      <div><dt>${lev ? "Margin needed" : "Capital needed"}</dt><dd><b>${inr(m.required)}</b>${hedge}</dd></div>
      <div><dt>Available to trade</dt><dd>${avail}</dd></div>
      ${m.charges ? `<div><dt>Zerodha charges to enter</dt><dd>${inr(m.charges)}</dd></div>` : ""}
    </dl>${levNote}${verdict}`;
}
const marginTimers = {};
function requestMargin(targetId, payload) {   // debounced: one request after the user stops changing things
  clearTimeout(marginTimers[targetId]);
  const el = $("#" + targetId);
  if (!payload.legs.length || payload.legs.some((l) => !l.symbol || !(l.qty > 0))) { el.innerHTML = ""; return; }
  el.innerHTML = `<p class="muted">Checking the margin needed…</p>`;
  marginTimers[targetId] = setTimeout(async () => {
    const { body } = await api("/api/margin", { method: "POST", body: JSON.stringify(payload) });
    el.innerHTML = capitalHTML(body);
  }, 600);
}
function updateStratMargin() {
  const f = $("#stratForm"), isShort = $("#stratKind").value === "short_straddle";
  const nLots = parseInt(f.lots.value, 10) || 0;
  const qty = nLots * (parseInt(f.lot_size.value, 10) || 0);
  const farQty = f.dataset.farLot ? nLots * Number(f.dataset.farLot) : qty;   // far expiry may differ
  const legs = isShort
    ? [{ symbol: f.near_call.value, action: "SELL", qty }, { symbol: f.near_put.value, action: "SELL", qty }]
    : [{ symbol: f.far_call.value, action: "BUY", qty: farQty }, { symbol: f.far_put.value, action: "BUY", qty: farQty },
       { symbol: f.near_call.value, action: "SELL", qty }, { symbol: f.near_put.value, action: "SELL", qty }];
  requestMargin("stratCapital", { exchange: $("#stratExchange").value, product: f.product.value, legs });
}
function updateSetupMargin() {
  const f = $("#setupForm");
  requestMargin("setupCapital", {
    exchange: f.exchange.value, product: f.product.value,
    legs: [{ symbol: f.tradingsymbol.value.trim(), action: f.direction.value === "SHORT" ? "SELL" : "BUY",
             qty: parseInt(f.quantity.value, 10) || 0 }],
  });
}
["lots", "lot_size", "product"].forEach((n) => $("#stratForm")[n].addEventListener("input", updateStratMargin));
["exchange", "tradingsymbol", "direction", "quantity", "product"].forEach((n) =>
  $("#setupForm")[n].addEventListener("input", updateSetupMargin));

// New trade form: show the contract's lot size under Quantity
let lotTimer = null;
function updateSetupLot() {
  clearTimeout(lotTimer);
  const f = $("#setupForm"), hint = $("#qtyHint"), sym = f.tradingsymbol.value.trim();
  if (!sym) { hint.textContent = ""; f.quantity.step = 1; return; }
  lotTimer = setTimeout(async () => {
    const { body } = await api(`/api/instrument?exchange=${encodeURIComponent(f.exchange.value)}&symbol=${encodeURIComponent(sym)}`);
    const lot = Number(body.lot_size || 0);
    if (body.ok && lot > 1) {
      hint.textContent = `(lots of ${lot})`; hint.className = "spot-hint live";
      f.quantity.step = lot; f.quantity.min = lot;
      if (!f.quantity.value) { f.quantity.value = lot; updateSetupMargin(); }
    } else {
      hint.textContent = ""; f.quantity.step = 1; f.quantity.min = 1;
    }
  }, 500);
}
["exchange", "tradingsymbol"].forEach((n) => $("#setupForm")[n].addEventListener("input", updateSetupLot));

// ============================== WATCHLIST ============================== //
let watchRows = [];
async function loadWatchlist() {
  const { ok, body } = await api("/api/watchlist");
  if (!ok) return;
  watchRows = body.items || [];
  const count = $("#navWatchCount");
  count.textContent = watchRows.length || "";
  count.className = "count" + (watchRows.some((r) => r.open) ? " live" : "");
  if (currentView() !== "watchlist") return;
  const px = (v) => v == null ? "—" : Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  $("#watchBody").innerHTML = watchRows.length ? watchRows.map((r) => {
    const chg = r.change == null ? `<span class="muted">—</span>`
      : `<span class="${pnlClass(r.change)}">${r.change >= 0 ? "+" : "−"}${px(Math.abs(r.change))} (${r.change_pct >= 0 ? "+" : "−"}${Math.abs(r.change_pct).toFixed(2)}%)</span>`;
    const trades = [];
    if (r.open) trades.push(`<span class="badge ENTERED">${r.open} open</span> <span class="${pnlClass(r.open_pnl)}">${rupees(r.open_pnl)}</span>`);
    if (r.waiting) trades.push(`<span class="badge PENDING">${r.waiting} waiting</span>`);
    return `<tr>
      <td><b class="w-sym">${esc(r.symbol)}</b> <span class="muted">${esc(r.exchange)}</span><div class="muted w-name">${esc(r.name || "")}</div></td>
      <td class="num w-px">${px(r.ltp)}</td>
      <td class="num">${chg}</td>
      <td>${trades.join(" ") || `<span class="muted">None</span>`}</td>
      <td class="w-actions">
        <button class="btn small amber" data-watch="trade" data-ex="${esc(r.exchange)}" data-sym="${esc(r.symbol)}">Trade</button>
        <button class="btn small grey" data-watch="remove" data-ex="${esc(r.exchange)}" data-sym="${esc(r.symbol)}" aria-label="Remove ${esc(r.symbol)}">Remove</button>
      </td></tr>`;
  }).join("") : `<tr><td colspan="5" class="empty">Your watchlist is empty. Search for a stock above to add it.</td></tr>`;
  // keep the open trade form's "now" price fresh
  const f = $("#watchTradeForm"), cur = watchRows.find((r) => r.symbol === f.tradingsymbol.value && r.exchange === f.exchange.value);
  if (cur && $("#watchTrade").open) $("#watchTradePrice").textContent = cur.ltp ? `Now ₹${px(cur.ltp)}` : "";
}
setInterval(() => { if (currentView() === "watchlist") loadWatchlist(); }, 2000);

// search Zerodha's list of listed shares and add one
let searchTimer = null, searchItems = [], searchIdx = -1;
function closeResults() {
  $("#watchResults").hidden = true; $("#watchSearch").setAttribute("aria-expanded", "false"); searchIdx = -1;
}
function paintResults() {
  const ul = $("#watchResults");
  ul.innerHTML = searchItems.map((r, i) => `<li role="option" data-i="${i}" class="${i === searchIdx ? "on" : ""}"
      aria-selected="${i === searchIdx}"><b>${esc(r.symbol)}</b> <span class="muted">${esc(r.name)}</span></li>`).join("");
  ul.hidden = !searchItems.length;
  $("#watchSearch").setAttribute("aria-expanded", String(!ul.hidden));
}
$("#watchSearch").addEventListener("input", (e) => {
  clearTimeout(searchTimer);
  const q = e.target.value.trim();
  if (!q) { searchItems = []; closeResults(); return; }
  searchTimer = setTimeout(async () => {
    const { body } = await api(`/api/stocks/search?exchange=${$("#watchExch").value}&q=${encodeURIComponent(q)}`);
    searchItems = body.results || []; searchIdx = searchItems.length ? 0 : -1;
    if (!searchItems.length && body.message) { $("#watchMsg").textContent = body.message; $("#watchMsg").className = "form-msg err"; }
    paintResults();
  }, 250);
});
$("#watchSearch").addEventListener("keydown", (e) => {
  if ($("#watchResults").hidden) return;
  if (e.key === "ArrowDown") { searchIdx = Math.min(searchItems.length - 1, searchIdx + 1); paintResults(); e.preventDefault(); }
  else if (e.key === "ArrowUp") { searchIdx = Math.max(0, searchIdx - 1); paintResults(); e.preventDefault(); }
  else if (e.key === "Enter" && searchIdx >= 0) { addWatch(searchItems[searchIdx]); e.preventDefault(); }
  else if (e.key === "Escape") closeResults();
});
$("#watchResults").addEventListener("mousedown", (e) => {
  const li = e.target.closest("li[data-i]");
  if (li) { e.preventDefault(); addWatch(searchItems[Number(li.dataset.i)]); }
});
$("#watchSearch").addEventListener("blur", () => setTimeout(closeResults, 150));
async function addWatch(item) {
  const msg = $("#watchMsg");
  const { ok, body } = await api("/api/watchlist", { method: "POST", body: JSON.stringify({ exchange: item.exchange, symbol: item.symbol }) });
  msg.textContent = body.message || (ok ? "Added." : "Couldn't add that stock.");
  msg.className = "form-msg " + (ok ? "ok" : "err");
  $("#watchSearch").value = ""; searchItems = []; closeResults();
  loadWatchlist();
}

// row buttons: Trade / Remove
$("#watchBody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-watch]");
  if (!btn) return;
  const ex = btn.dataset.ex, sym = btn.dataset.sym;
  if (btn.dataset.watch === "remove") {
    if (!await ask({ title: `Remove ${sym}?`, html: "<p>It leaves your watchlist. Its trades are not affected.</p>", ok: "Remove" })) return;
    await api(`/api/watchlist/${encodeURIComponent(ex)}/${encodeURIComponent(sym)}`, { method: "DELETE" });
    loadWatchlist();
    return;
  }
  openWatchTrade(ex, sym);
});

function openWatchTrade(ex, sym) {
  const f = $("#watchTradeForm"), row = watchRows.find((r) => r.symbol === sym && r.exchange === ex) || {};
  f.exchange.value = ex; f.tradingsymbol.value = sym;
  $("#watchTradeTitle").textContent = `Trade ${sym}`;
  $("#watchTradePrice").textContent = row.ltp ? `Now ₹${Number(row.ltp).toLocaleString("en-IN", { minimumFractionDigits: 2 })}` : "";
  if (row.ltp) f.entry_price.value = Number(row.ltp).toFixed(2);
  $("#watchTradeMsg").textContent = "";
  $("#watchTrade").open = true;
  syncWatchTrade();
  $("#watchTrade").scrollIntoView({ behavior: "smooth", block: "start" });
  f.quantity.focus({ preventScroll: true });
}
$("#watchTradeCancel").addEventListener("click", () => { $("#watchTrade").open = false; });

// plain-language summary of what the agent will do, plus the capital check
function syncWatchTrade() {
  const f = $("#watchTradeForm");
  const cond = f.entry_condition.value;
  $("#watchTriggerWrap").hidden = cond === "ANY";
  const sym = f.tradingsymbol.value, qty = parseInt(f.quantity.value, 10) || 0;
  const buy = f.direction.value === "LONG";
  const when = [];
  if (f.entry_time.value) when.push(`at ${f.entry_time.value}`);
  if (cond === "ABOVE") when.push(`once the price rises to ₹${f.entry_price.value || "?"}`);
  if (cond === "BELOW") when.push(`once the price falls to ₹${f.entry_price.value || "?"}`);
  const exits = [];
  if (Number(f.target_profit.value) > 0) exits.push(`profit reaches ₹${Number(f.target_profit.value).toLocaleString("en-IN")}`);
  if (Number(f.max_loss.value) > 0) exits.push(`loss reaches ₹${Number(f.max_loss.value).toLocaleString("en-IN")}`);
  if (Number(f.target.value) > 0) exits.push(`the price reaches ₹${f.target.value}`);
  if (Number(f.stoploss.value) > 0) exits.push(`the price ${buy ? "falls" : "rises"} to ₹${f.stoploss.value}`);
  if (f.square_off_time.value) exits.push(`it's ${f.square_off_time.value}`);
  const product = f.product.value === "MIS" ? "intraday" : "for delivery";
  $("#watchTradeSummary").innerHTML = sym && qty
    ? `The agent will <b>${buy ? "buy" : "sell"} ${qty} ${esc(sym)}</b> ${product} ${when.length ? when.join(" and ") : "as soon as it is running"}, `
      + (exits.length ? `and close it when ${exits.join(", or when ")}, whichever comes first.` : `<span class="neg">but no exit is set yet. Add a take profit, a stop loss or a square-off time.</span>`)
    : "";
  requestMargin("watchCapital", { exchange: f.exchange.value, product: f.product.value,
    legs: [{ symbol: sym, action: buy ? "BUY" : "SELL", qty }] });
}
$("#watchTradeForm").addEventListener("input", syncWatchTrade);

$("#watchTradeForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, msg = $("#watchTradeMsg");
  const fd = new FormData(f), p = {};
  for (const [k, v] of fd.entries()) p[k] = v;
  if (p.entry_condition === "ANY") p.entry_price = 0;
  p.name = `${p.tradingsymbol} ${p.product === "MIS" ? "intraday" : "delivery"}`;
  p.order_type = "MARKET";
  p.source = "watchlist";
  const { ok, body } = await api("/api/setups", { method: "POST", body: JSON.stringify(p) });
  if (!ok) { msg.textContent = body.message || "The trade wasn't added."; msg.className = "form-msg err"; return; }
  msg.textContent = "Trade added. It runs when you press Start, and shows under Single trades.";
  msg.className = "form-msg ok";
  refresh(); loadWatchlist();
  setTimeout(() => { $("#watchTrade").open = false; }, 2500);
});

// ============================ STOCK BASKETS ============================ //
// A basket = several watchlist stocks traded together as one strategy.
function basketRowHTML(sel) {
  const choices = watchRows.map((r) => [r.exchange, r.symbol]);
  if (sel && !choices.some(([e, s]) => `${e}:${s}` === sel)) choices.unshift(sel.split(":"));
  const opts = choices.map(([ex, sym]) => {
    const key = `${ex}:${sym}`;
    return `<option value="${esc(key)}"${key === sel ? " selected" : ""}>${esc(sym)} (${esc(ex)})</option>`;
  }).join("");
  return `<tr>
    <td><select class="b-stock" aria-label="Stock">${opts}</select></td>
    <td><select class="b-side" aria-label="Buy or sell"><option value="BUY">Buy</option><option value="SELL">Sell (short)</option></select></td>
    <td class="num"><input class="b-qty" type="number" min="1" step="1" value="1" aria-label="Quantity" /></td>
    <td class="num b-px">—</td>
    <td class="num b-val">—</td>
    <td><button type="button" class="btn small grey b-del" aria-label="Remove this stock">Remove</button></td></tr>`;
}
function basketLegs() {
  return [...$("#basketRows").querySelectorAll("tr")].map((tr) => {
    const [exchange, symbol] = tr.querySelector(".b-stock").value.split(":");
    return { tr, exchange, symbol, side: tr.querySelector(".b-side").value,
             qty: parseInt(tr.querySelector(".b-qty").value, 10) || 0 };
  });
}
function addBasketRow() {
  const used = new Set(basketLegs().map((l) => `${l.exchange}:${l.symbol}`));
  const next = watchRows.find((r) => !used.has(`${r.exchange}:${r.symbol}`));
  if (!next) { $("#basketMsg").textContent = "Every watchlist stock is already in this basket. Add more stocks to your watchlist first."; $("#basketMsg").className = "form-msg err"; return; }
  $("#basketRows").insertAdjacentHTML("beforeend", basketRowHTML(`${next.exchange}:${next.symbol}`));
  syncBasket();
}
$("#basketAddRow").addEventListener("click", addBasketRow);
$("#basketRows").addEventListener("click", (e) => {
  if (e.target.closest(".b-del")) { e.target.closest("tr").remove(); syncBasket(); }
});
$("#basketForm").addEventListener("input", syncBasket);
$("#basketComposer").addEventListener("toggle", () => {
  if (!$("#basketComposer").open) { if ($("#basketForm").dataset.editId) resetBasketEditor(); return; }
  if (!watchRows.length) {
    $("#basketMsg").textContent = "Add stocks to your watchlist first, then build a basket from them.";
    $("#basketMsg").className = "form-msg err";
    return;
  }
  if (!$("#basketRows").children.length) { addBasketRow(); if (watchRows.length > 1) addBasketRow(); }
  syncBasket();
});

function syncBasket() {
  const f = $("#basketForm"), legs = basketLegs();
  const px2 = (v) => Number(v).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
  let total = 0;
  legs.forEach((l) => {
    const row = watchRows.find((r) => r.exchange === l.exchange && r.symbol === l.symbol) || {};
    l.tr.querySelector(".b-px").textContent = row.ltp ? px2(row.ltp) : "—";
    const val = row.ltp ? row.ltp * l.qty : 0;
    total += val;
    l.tr.querySelector(".b-val").textContent = val ? px2(val) : "—";
  });
  const dupes = legs.length !== new Set(legs.map((l) => `${l.exchange}:${l.symbol}`)).size;
  const what = legs.map((l) => `${l.side === "BUY" ? "buy" : "sell"} ${l.qty} ${l.symbol}`).join(", ");
  const exits = [];
  if (Number(f.target_profit.value) > 0) exits.push(`the basket's profit reaches ₹${Number(f.target_profit.value).toLocaleString("en-IN")}`);
  if (Number(f.max_loss.value) > 0) exits.push(`its loss reaches ₹${Number(f.max_loss.value).toLocaleString("en-IN")}`);
  if (f.square_off_time.value) exits.push(`it's ${f.square_off_time.value}`);
  let text = "";
  if (dupes) text = `<span class="neg">The same stock appears twice. Each stock can be in a basket only once.</span>`;
  else if (legs.length) {
    text = `The agent will <b>${esc(what)}</b> ${f.product.value === "MIS" ? "intraday" : "for delivery"} `
      + `${f.entry_time.value ? `at ${f.entry_time.value}` : "as soon as it is running"}, all together`
      + (total ? ` (about ₹${px2(total)} of stock)` : "") + ", "
      + (exits.length ? `and close every stock when ${exits.join(", or when ")}, whichever comes first.`
        : `<span class="neg">but no exit is set yet. Add a take profit, a stop loss or a square-off time.</span>`);
  }
  $("#basketSummary").innerHTML = text;
  requestMargin("basketCapital", { exchange: legs[0] ? legs[0].exchange : "NSE", product: f.product.value,
    legs: legs.map((l) => ({ symbol: l.symbol, exchange: l.exchange, action: l.side, qty: l.qty })) });
}

$("#basketForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, msg = $("#basketMsg"), legs = basketLegs();
  const payload = {
    kind: "stock_basket", name: f.name.value, product: f.product.value,
    entry_time: f.entry_time.value, square_off_time: f.square_off_time.value,
    target_profit: parseFloat(f.target_profit.value || 0), max_loss: parseFloat(f.max_loss.value || 0),
    stocks: legs.map((l) => ({ exchange: l.exchange, symbol: l.symbol, side: l.side, qty: l.qty })),
  };
  const editId = f.dataset.editId;
  const { ok, body } = editId
    ? await api(`/api/strategies/${editId}`, { method: "PUT", body: JSON.stringify(payload) })
    : await api("/api/strategies", { method: "POST", body: JSON.stringify(payload) });
  if (!ok) { msg.textContent = body.message || (editId ? "Changes weren't saved." : "The basket wasn't added."); msg.className = "form-msg err"; return; }
  msg.textContent = editId ? "Changes saved." : "Basket added. It runs when you press Start, and shows under Strategies.";
  msg.className = "form-msg ok";
  resetBasketEditor();
  refresh();
  setTimeout(() => { $("#basketComposer").open = false; msg.textContent = ""; }, 2500);
});

// ---- editing a strategy that hasn't traded yet ----
function findStrategy(id) { return ((lastState && lastState.strategies) || []).find((s) => s.id === id); }

async function editStrategy(id) {
  const st = findStrategy(id);
  if (!st) return;
  if (st.status !== "PENDING" || st.busy) { notice("Can't edit", "This strategy has already started trading, so it can't be edited."); return; }
  if (st.kind === "stock_basket") {
    if (currentView() !== "watchlist") location.hash = "#watchlist";
    await loadWatchlist();
    openBasketEditor(st);
    return;
  }
  // option strategy: size and rules (contracts stay the same)
  const f = $("#editForm"), d = $("#editDialog");
  f.dataset.id = id;
  f.name.value = st.name || "";
  f.lots.value = (st.legs[0] && st.legs[0].lots) || 1;
  f.target_profit.value = st.target_profit || 0;
  f.max_loss.value = st.max_loss || 0;
  f.entry_time.value = st.entry_time || "";
  f.square_off_time.value = st.square_off_time || "";
  f.square_off_date.value = st.square_off_date || "";
  const lot = (st.legs[0] && st.legs[0].lot_size) || 1;
  $("#editTitle").textContent = `Edit ${st.name}`;
  $("#editNote").textContent = `Contracts stay the same (${(st.legs || []).map((l) => l.tradingsymbol).join(", ")}). `
    + `One lot is ${lot} per leg. To change the strike or expiry, delete this strategy and add a new one.`;
  $("#editMsg").textContent = "";
  d.showModal();
  f.lots.focus();
}
$("#editCancel").addEventListener("click", () => $("#editDialog").close());
$("#editForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target, msg = $("#editMsg");
  const body = { name: f.name.value, lots: parseInt(f.lots.value, 10) || 0,
    target_profit: parseFloat(f.target_profit.value || 0), max_loss: parseFloat(f.max_loss.value || 0),
    entry_time: f.entry_time.value, square_off_time: f.square_off_time.value, square_off_date: f.square_off_date.value };
  const { ok, body: r } = await api(`/api/strategies/${f.dataset.id}`, { method: "PUT", body: JSON.stringify(body) });
  if (!ok) { msg.textContent = r.message || "Changes weren't saved."; msg.className = "form-msg err"; return; }
  $("#editDialog").close();
  refresh();
});

// stock basket: reuse the builder, filled with the basket's stocks and rules
function openBasketEditor(st) {
  const f = $("#basketForm");
  f.dataset.editId = st.id;
  $("#basketTitle").textContent = `Edit ${st.name}`;
  $("#basketSubmit").textContent = "Save changes";
  $("#basketCancelEdit").hidden = false;
  f.name.value = st.name || "";
  f.product.value = (st.legs[0] && st.legs[0].product) || "MIS";
  f.entry_time.value = st.entry_time || "";
  f.target_profit.value = st.target_profit || 0;
  f.max_loss.value = st.max_loss || 0;
  f.square_off_time.value = st.square_off_time || "";
  $("#basketRows").innerHTML = (st.legs || []).map((l) => basketRowHTML(`${l.exchange}:${l.tradingsymbol}`)).join("");
  [...$("#basketRows").querySelectorAll("tr")].forEach((tr, i) => {
    tr.querySelector(".b-side").value = st.legs[i].action;
    tr.querySelector(".b-qty").value = st.legs[i].quantity;
  });
  $("#basketMsg").textContent = "";
  $("#basketComposer").open = true;
  syncBasket();
  $("#basketComposer").scrollIntoView({ behavior: "smooth", block: "start" });
}
function resetBasketEditor() {
  const f = $("#basketForm");
  delete f.dataset.editId;
  $("#basketTitle").textContent = "New basket";
  $("#basketSubmit").textContent = "Add basket";
  $("#basketCancelEdit").hidden = true;
  f.reset(); $("#basketRows").innerHTML = "";
}
$("#basketCancelEdit").addEventListener("click", () => { resetBasketEditor(); $("#basketComposer").open = false; });
$("#basketList").addEventListener("click", (e) => {
  const btn = e.target.closest("button[data-basket-edit]");
  if (btn) editStrategy(btn.dataset.basketEdit);
});

// list of stock baskets on the watchlist page
function renderBaskets(state) {
  const el = $("#basketList");
  if (!el) return;
  const baskets = (state.strategies || []).filter((s) => s.kind === "stock_basket");
  el.innerHTML = baskets.length ? baskets.map((b) => {
    const legs = (b.legs || []).map((l) => `${l.action === "BUY" ? "Buy" : "Sell"} ${l.quantity} ${l.tradingsymbol}`).join(", ");
    const open = b.status === "ENTERED";
    const edit = b.status === "PENDING" && !b.busy
      ? ` <button type="button" class="btn small blue" data-basket-edit="${b.id}">Edit</button>` : "";
    return `<li><span class="r-name">${esc(b.name)} <span class="badge ${b.busy ? "busy" : b.status}">${b.busy ? "Placing orders…" : statusLabel(b.status)}</span>${edit}</span>
      <span class="r-pnl ${open || b.status === "CLOSED" ? pnlClass(b.pnl) : "muted"}">${open || b.status === "CLOSED" ? money(b.pnl) : "—"}</span>
      <span class="r-meta">${esc(legs)}</span></li>`;
  }).join("") : `<li class="empty-note">No baskets yet. Press New basket to group stocks from your watchlist.</li>`;
}

// ======================= SEARCHABLE SYMBOL PICKER ======================= //
// Reusable type-ahead: debounced search, arrow keys / Enter / Esc, mouse pick.
function attachSearch({ input, list, search, row, pick }) {
  let timer = null, items = [], idx = -1, picking = false;
  const close = () => { list.hidden = true; input.setAttribute("aria-expanded", "false"); idx = -1; };
  const paint = () => {
    list.innerHTML = items.map((it, i) => `<li role="option" data-i="${i}" class="${i === idx ? "on" : ""}" aria-selected="${i === idx}">${row(it)}</li>`).join("");
    list.hidden = !items.length;
    input.setAttribute("aria-expanded", String(!list.hidden));
  };
  const choose = (it) => { picking = true; pick(it); picking = false; items = []; close(); };
  input.addEventListener("input", () => {
    if (picking) return;
    clearTimeout(timer);
    const q = input.value.trim();
    if (q.length < 2) { items = []; close(); return; }
    timer = setTimeout(async () => { items = await search(q); idx = items.length ? 0 : -1; paint(); }, 250);
  });
  input.addEventListener("keydown", (e) => {
    if (list.hidden) return;
    if (e.key === "ArrowDown") { idx = Math.min(items.length - 1, idx + 1); paint(); e.preventDefault(); }
    else if (e.key === "ArrowUp") { idx = Math.max(0, idx - 1); paint(); e.preventDefault(); }
    else if (e.key === "Enter" && idx >= 0) { choose(items[idx]); e.preventDefault(); }
    else if (e.key === "Escape") close();
  });
  list.addEventListener("mousedown", (e) => {
    const li = e.target.closest("li[data-i]");
    if (li) { e.preventDefault(); choose(items[Number(li.dataset.i)]); }
  });
  input.addEventListener("blur", () => setTimeout(close, 150));
  return { close };
}

// New trade form: trading symbol is searched in the chosen exchange and picked from the list
(() => {
  const f = $("#setupForm"), picked = $("#symPicked");
  attachSearch({
    input: $("#symSearch"), list: $("#symResults"),
    search: async (q) => {
      const { body } = await api(`/api/instruments/search?exchange=${encodeURIComponent(f.exchange.value)}&q=${encodeURIComponent(q)}`);
      if (!(body.results || []).length) {
        picked.textContent = body.message || `No match on ${f.exchange.value}. Check the exchange, or try fewer words.`;
        picked.className = "sym-picked muted";
      }
      return body.results || [];
    },
    row: (it) => `<b>${esc(it.symbol)}</b> <span class="muted">${esc(it.label)}${it.lot > 1 ? `, lot ${it.lot}` : ""}</span>`,
    pick: (it) => {
      f.tradingsymbol.value = it.symbol;
      picked.textContent = `${it.kind}: ${it.label}${it.lot > 1 ? `, trades in lots of ${it.lot}` : ""}`;
      picked.className = "sym-picked ok";
      if (it.lot > 1 && !(Number(f.quantity.value) > 0)) f.quantity.value = it.lot;
      updateSetupLot(); updateSetupMargin();
    },
  });
  // a different exchange means different contracts: start the search again
  f.exchange.addEventListener("change", () => {
    f.tradingsymbol.value = ""; picked.textContent = ""; $("#symResults").hidden = true;
  });
  $("#symSearch").addEventListener("input", () => { if (picked.classList.contains("ok")) { picked.textContent = ""; picked.className = "sym-picked"; } });
})();

// ============================ NAVIGATION ============================== //
const VIEWS = ["overview", "watchlist", "strategies", "trades", "history", "activity", "account"];
function currentView() {
  const v = location.hash.slice(1).split("/")[0];
  return VIEWS.includes(v) ? v : "overview";
}
function showView() {
  const v = currentView();
  // "#strategies/new" or "#trades/new" opens that page with its form showing
  if (location.hash.endsWith("/new")) {
    const panel = $(v === "trades" ? "#setupComposer" : "#stratComposer");
    if (panel) { panel.open = true; composersPrimed = true; }
  }
  VIEWS.forEach((n) => { $("#view-" + n).hidden = n !== v; });
  document.querySelectorAll("#nav a").forEach((a) => {
    if (a.dataset.view === v) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
  });
  document.title = `${$("#view-" + v).dataset.title} | Trading Agent`;
  if (v === "account") loadAccount();
  if (v === "watchlist") {
    // "#watchlist/trade/NSE/INFY" opens the trade form for that stock
    const m = location.hash.match(/^#watchlist\/trade\/([A-Z]+)\/([A-Z0-9&\-]+)$/i);
    loadWatchlist().then(() => {
      if (m) openWatchTrade(m[1].toUpperCase(), m[2].toUpperCase());
      if (location.hash === "#watchlist/new-basket") $("#basketComposer").open = true;
    });
  }
  window.scrollTo(0, 0);
}
window.addEventListener("hashchange", showView);

// "New strategy" / "New trade" buttons open and close their form
document.querySelectorAll("[data-toggle]").forEach((btn) => {
  const panel = document.getElementById(btn.dataset.toggle);
  const label = btn.textContent;
  const sync = () => { btn.textContent = panel.open ? "Hide form" : label; btn.setAttribute("aria-expanded", panel.open); };
  btn.addEventListener("click", () => {
    panel.open = !panel.open; sync();
    if (panel.open) {
      panel.scrollIntoView({ behavior: "smooth", block: "start" });
      const first = panel.querySelector("select, input:not([type=hidden])");
      if (first) first.focus({ preventScroll: true });
    }
  });
  panel.addEventListener("toggle", sync);
});

// ============================== OVERVIEW =============================== //
const ACTIVE = new Set(["PENDING", "ENTERED"]);
let composersPrimed = false;

function istNow() {   // minutes since midnight IST, from the browser clock
  const d = new Date();
  return ((d.getUTCHours() * 60 + d.getUTCMinutes() + d.getUTCSeconds() / 60 + 330) % 1440);
}
function hhmmToMin(t) { const [h, m] = String(t || "").split(":").map(Number); return h * 60 + (m || 0); }
function minToHHMM(m) { m = Math.floor(m); return `${String(Math.floor(m / 60)).padStart(2, "0")}:${String(m % 60).padStart(2, "0")}`; }

function renderOverview(state) {
  const strats = state.strategies || [], setups = state.setups || [];

  // sidebar counts: things still waiting or open; brass when something is open
  const count = (id, items) => {
    const el = $(id), act = items.filter((x) => ACTIVE.has(x.status));
    el.textContent = act.length || "";
    el.className = "count" + (act.some((x) => x.status === "ENTERED") ? " live" : "");
    el.title = act.length ? `${act.length} waiting or open` : "";
  };
  count("#navStratCount", strats);
  count("#navSetupCount", setups);

  // open the "new" forms on first load when there is nothing yet
  if (!composersPrimed) {
    composersPrimed = true;
    if (!strats.length) $("#stratComposer").open = true;
    if (!setups.length) $("#setupComposer").open = true;
  }

  // running now
  const now = istNow();
  const nextFor = (st) => {
    if (st.status === "PENDING" && st.entry_time && hhmmToMin(st.entry_time) > now) return `enters at ${st.entry_time}`;
    if (st.status === "PENDING") return "waiting for its entry";
    if (st.square_off_time) return `squares off at ${st.square_off_time}`;
    return "open";
  };
  const items = [
    ...strats.filter((s) => ACTIVE.has(s.status)).map((s) => ({
      name: s.name, meta: `${kindLabel(s.kind)}, ${nextFor(s)}`, pnl: s.pnl, open: s.status === "ENTERED" })),
    ...setups.filter((s) => ACTIVE.has(s.status)).map((s) => ({
      name: s.name || s.tradingsymbol,
      meta: `${s.direction === "SHORT" ? "Sell" : "Buy"} ${s.tradingsymbol}, ${s.status === "ENTERED" ? "open" : `waits for ${s.entry_price}`}`,
      pnl: s.pnl, open: s.status === "ENTERED" })),
  ];
  $("#ovRunning").innerHTML = items.length
    ? items.map((i) => `<li><span class="r-name">${esc(i.name)}</span>
        <span class="r-pnl ${i.open ? pnlClass(i.pnl) : "muted"}">${i.open ? money(i.pnl) : "—"}</span>
        <span class="r-meta">${esc(i.meta)}</span></li>`).join("")
    : `<li class="empty-note">Nothing is waiting or open. Set up an <a href="#strategies/new">option strategy</a> or a <a href="#trades/new">single trade</a>.</li>`;

  // latest activity
  const ev = (state.events || []).slice(0, 6);
  $("#ovActivity").innerHTML = ev.length
    ? ev.map((e) => `<li><time>${fmtIST(e.ts)}</time>
        <span class="k">${esc(eventLabel(e.kind))}</span><span>${esc(e.msg)}</span></li>`).join("")
    : `<li class="empty-note">No activity yet. Press Start and the agent's actions will show here.</li>`;

  renderRail(strats);
}

// The trading day as a rail: 09:15 to 15:30 IST, with "now" and every
// scheduled entry (triangle) and square-off (square) of active strategies.
const SESSION = { open: 9 * 60 + 15, close: 15 * 60 + 30 };
function renderRail(strats) {
  const rail = $("#sessionRail");
  if (!rail) return;
  const span = SESSION.close - SESSION.open;
  const now = istNow();
  const pct = (m) => Math.min(100, Math.max(0, ((m - SESSION.open) / span) * 100));
  const ticks = [SESSION.open, 600, 660, 720, 780, 840, 900, SESSION.close];

  let html = `<div class="rail-track"></div><div class="rail-done" style="width:${pct(now)}%"></div>`;
  html += ticks.map((m) => `<span class="rail-tick${m === SESSION.open || m === SESSION.close ? " edge" : ""}" style="left:${pct(m)}%">${minToHHMM(m)}</span>`).join("");

  const evs = [];
  strats.forEach((s) => {
    const live = ACTIVE.has(s.status);
    if (!live && s.status !== "CLOSED") return;
    if (s.entry_time) evs.push({ m: hhmmToMin(s.entry_time), kind: "entry",
      done: s.status !== "PENDING" || hhmmToMin(s.entry_time) <= now, text: `${s.name}: enters at ${s.entry_time}` });
    if (s.square_off_time) evs.push({ m: hhmmToMin(s.square_off_time), kind: "exit",
      done: !live || hhmmToMin(s.square_off_time) <= now, text: `${s.name}: squares off at ${s.square_off_time}` });
  });
  html += evs.map((e) => {
    const outside = e.m < SESSION.open || e.m > SESSION.close ? " (outside the equity session)" : "";
    return `<span class="rail-ev ${e.kind}${e.done ? " done" : ""}" tabindex="0" style="left:${pct(e.m)}%"
      aria-label="${esc(e.text + outside)}"><i></i><span class="tip">${esc(e.text + outside)}</span></span>`;
  }).join("");

  if (now >= SESSION.open - 30 && now <= SESSION.close + 30) {
    html += `<div class="rail-now" style="left:${pct(now)}%"><span>${minToHHMM(now)}</span></div>`;
  }
  rail.innerHTML = html;

  const upcoming = evs.filter((e) => !e.done && e.m > now).sort((a, b) => a.m - b.m)[0];
  let note;
  if (now < SESSION.open) note = `Equity market opens at 09:15, in ${fmtDur(SESSION.open - now)}.`;
  else if (now > SESSION.close) note = "Equity session is over for today.";
  else note = `${fmtDur(SESSION.close - now)} left in the session.`;
  if (upcoming) note += ` Next: ${upcoming.text.replace(":", ",")}.`;
  $("#railNote").textContent = note;
}
function fmtDur(min) {
  const h = Math.floor(min / 60), m = Math.round(min % 60);
  return h ? `${h} h ${m} min` : `${m} min`;
}

// IST clock in the top bar
function tickClock() {
  $("#clockIST").textContent = new Date().toLocaleTimeString("en-IN",
    { timeZone: "Asia/Kolkata", hour: "2-digit", minute: "2-digit", hour12: false }) + " IST";
}

// =============================== ACCOUNT =============================== //
const inr = (v) => {
  const n = Number(v || 0);
  return (n < 0 ? "−₹" : "₹") + Math.abs(n).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
};
async function loadAccount(force = false) {
  const el = $("#acctBody");
  if (!el.dataset.loaded) el.innerHTML = `<div class="block muted">Loading your account…</div>`;
  const { ok, body } = await api("/api/account" + (force ? "?refresh=1" : ""));
  if (!ok) {
    el.innerHTML = `<div class="block">Account details didn't load. Check your connection, then press Refresh.</div>`;
    return;
  }
  el.dataset.loaded = "1";
  el.innerHTML = renderAccount(body);
}
$("#acctRefresh").addEventListener("click", () => loadAccount(true));
setInterval(() => { if (currentView() === "account") loadAccount(); }, 30000);

function renderAccount(b) {
  const k = b.kite || {}, p = b.profile, f = b.funds || {}, a = b.agent || {};
  const chips = (arr) => `<div class="chips">${(arr || []).map((x) => `<span>${esc(x)}</span>`).join("") || "—"}</div>`;
  const row = (label, value) => `<dt>${label}</dt><dd>${value}</dd>`;
  let html = "";

  if (!k.connected) {
    html += `<div class="acct-alert"><p>${esc(k.error || "Not connected to Kite.")}
      ${k.keys_set ? "Log in to see your profile and funds." : "Add your Kite API key and secret to connect."}</p>
      ${k.keys_set ? `<a class="btn primary" href="/kite/login">Log in to Kite</a>` : ""}</div>`;
  }

  if (p) {
    const initials = (p.name || p.user_id || "?").split(/\s+/).map((w) => w[0]).slice(0, 2).join("").toUpperCase();
    html += `<div class="block">
      <h2>Profile</h2>
      <div class="acct-id"><div class="avatar" aria-hidden="true">${esc(initials)}</div>
        <div><b>${esc(p.name)}</b><span>Client ID ${esc(p.user_id)}, ${esc(p.broker)}</span></div></div>
      <dl class="kv">
        ${row("Email", esc(p.email || "—"))}
        ${p.user_type ? row("Account type", esc(p.user_type)) : ""}
        ${row("Exchanges", chips(p.exchanges))}
        ${row("Products", chips(p.products))}
        ${row("Order types", chips(p.order_types))}
      </dl></div>`;
  }

  const segName = { equity: "Equity and F&O funds", commodity: "Commodity funds" };
  Object.entries(f).forEach(([seg, s]) => {
    const opt = (label, v) => (Number(v) ? row(label, inr(v)) : "");
    html += `<div class="block">
      <div class="funds-head"><h2>${segName[seg] || seg}</h2>${s.enabled === false ? "<span>Not enabled</span>" : ""}</div>
      <div class="muted">Available to trade</div>
      <div class="funds-net ${Number(s.net) < 0 ? "neg" : ""}">${inr(s.net)}</div>
      <dl class="kv">
        ${row("Cash", inr(s.cash))}
        ${row("Opening balance", inr(s.opening_balance))}
        ${row("Margin in use", inr(s.used))}
        ${opt("SPAN margin", s.span)}${opt("Exposure margin", s.exposure)}${opt("Option premium paid", s.option_premium)}
        ${opt("Added today", s.payin)}${opt("Collateral", s.collateral)}
        ${opt("Booked P&L today", s.m2m_realised)}${opt("Open P&L", s.m2m_unrealised)}
      </dl></div>`;
  });
  if (k.connected && !Object.keys(f).length) {
    html += `<div class="block"><h2>Funds</h2><p class="muted">${esc(b.funds_error || "Funds aren't available right now.")}</p></div>`;
  }

  const savedAt = k.token_saved_at
    ? new Date(k.token_saved_at * 1000).toLocaleString("en-IN", { timeZone: "Asia/Kolkata", day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" }) + " IST"
    : "Not yet";
  html += `<div class="block">
    <h2>Kite connection</h2>
    <dl class="kv">
      ${row("Status", k.connected ? `<span class="pos">Connected</span>` : `<span class="neg">Not connected</span>`)}
      ${row("Last Kite login", esc(savedAt))}
      ${row("Contracts", a.live_instruments ? "Real Zerodha contracts" : "Simulated")}
      ${row("Prices", a.live_prices ? `<span class="pos">Live from Zerodha</span>` : "Simulated (needs the Kite Connect plan)")}
    </dl>
    ${k.keys_set ? `<p style="margin:14px 0 0"><a class="btn quiet" href="/kite/login">Log in to Kite again</a></p>` : ""}
  </div>`;

  html += `<div class="block">
    <h2>Agent settings</h2>
    <dl class="kv">
      ${row("Trading mode", a.mode === "live" ? `<span class="neg">Live: real orders</span>` : `<span class="pos">Paper: no real orders</span>`)}
      ${row("Daily loss limit", inr(a.daily_max_loss))}
      ${row("Most open positions", esc(a.max_open_positions))}
      ${row("Largest single live order", Number(a.max_order_value) ? inr(a.max_order_value) : "No limit")}
    </dl>
    <p class="muted" style="margin:14px 0 0">These come from the host's settings and change only when it is redeployed.</p>
  </div>`;
  return html;
}

initCharts();
showView();
loadWatchlist();
tickClock();
setInterval(tickClock, 15000);
loadMeta();
refresh();
refreshCharts();
setInterval(refresh, 1000);
setInterval(refreshCharts, 2000);

// ---- times are India time: show it beside every time box, and check before saving ----
// The agent reads every time as IST. A browser in another time zone (e.g. UAE,
// 1.5 h behind) makes "11:10" easy to misread, so show both clocks and ask
// before saving an entry or square-off time that has already passed today.
function istHintText() {
  const ist = minToHHMM(istNow());
  const local = new Date().toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", hour12: false });
  return local === ist ? `India time now ${ist}` : `India time now ${ist} (your clock ${local})`;
}
function refreshIstHints() {
  document.querySelectorAll("input[name=entry_time], input[name=square_off_time]").forEach((inp) => {
    const label = inp.closest("label");
    if (!label) return;
    let hint = label.querySelector(".ist-hint");
    if (!hint) { hint = document.createElement("small"); hint.className = "ist-hint"; label.appendChild(hint); }
    hint.textContent = istHintText();
  });
}
refreshIstHints();
setInterval(refreshIstHints, 15000);

document.addEventListener("submit", async (e) => {
  const f = e.target;
  if (!(f instanceof HTMLFormElement) || f.dataset.timeOk === "1") { if (f.dataset) delete f.dataset.timeOk; return; }
  const now = istNow(), past = [];
  const et = f.querySelector("input[name=entry_time]"), sq = f.querySelector("input[name=square_off_time]");
  const dateBox = f.querySelector("input[name=square_off_date]");
  if (et && et.value && hhmmToMin(et.value) <= now) past.push(["entry", et.value]);
  if (sq && sq.value && hhmmToMin(sq.value) <= now && !(dateBox && dateBox.value)) past.push(["square-off", sq.value]);
  if (!past.length) return;
  e.preventDefault(); e.stopImmediatePropagation();
  const submitter = e.submitter;
  const ist = minToHHMM(now);
  const lines = past.map(([what, t]) => what === "entry"
    ? `<p>The entry time <b>${esc(t)} IST</b> has already passed (India time now is <b>${ist}</b>), so this trade <b>enters straight away</b> once the agent is running.</p>`
    : `<p>The square-off time <b>${esc(t)} IST</b> has already passed (India time now is <b>${ist}</b>), so it would be <b>squared off or dropped straight away</b>.</p>`).join("");
  const ok = await ask({ title: "That time has already passed in India", ok: "Save anyway", cancel: "Change the time",
    html: lines + `<p class="ask-note">All times are India time (IST). ${esc(istHintText())}.</p>` });
  if (ok) { f.dataset.timeOk = "1"; f.requestSubmit(submitter && submitter.form === f ? submitter : undefined); }
  else (past[0][0] === "entry" ? et : sq).focus();
}, true);

// Open the time picker at India time: an empty time box gets the next IST
// minute when clicked. If it's left unchanged, it is emptied again, so no
// time is set by accident.
const TIME_BOXES = "input[name=entry_time], input[name=square_off_time]";
document.addEventListener("focusin", (e) => {
  const inp = e.target;
  if (!inp.matches || !inp.matches(TIME_BOXES) || inp.value) return;
  inp.value = minToHHMM((Math.floor(istNow()) + 1) % 1440);
  inp.dataset.autofill = inp.value;
});
document.addEventListener("input", (e) => {
  if (e.target.matches && e.target.matches(TIME_BOXES)) delete e.target.dataset.autofill;
});
document.addEventListener("focusout", (e) => {
  const inp = e.target;
  if (!inp.matches || !inp.matches(TIME_BOXES) || !inp.dataset.autofill) return;
  if (inp.value === inp.dataset.autofill) inp.value = "";
  delete inp.dataset.autofill;
});


// A trade opened in the other mode: a paper trade while the agent is live is
// closed on paper (no real order); a live trade while in paper must be closed in Kite.
function openedTag(t) {
  const now = lastState && lastState.mode, was = t.opened_mode || (t.status === "ENTERED" ? "paper" : "");
  if (!now || !was || was === now || t.status !== "ENTERED") return "";
  return was === "paper"
    ? ` <span class="badge opened-paper" title="Opened in paper mode, so it is closed on paper too: no real order is sent for it.">Paper trade</span>`
    : ` <span class="badge opened-live" title="Opened in live mode: this is a real position in Zerodha.">Real position</span>`;
}
