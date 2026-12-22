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
  ["entry_price", "stoploss", "target", "trailing_sl_points"].forEach((k) => payload[k] = parseFloat(payload[k] || 0));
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
    ? `<div class="legs-warn">Near and far expiry are the same — a calendar needs two different expiries.</div>` : "";
  if (isShort && !(Number(f.max_loss.value) > 0) && !f.square_off_time.value)
    warn += `<div class="legs-warn">Short straddle has unlimited risk on a big move — set a Max loss and/or Square-off time.</div>`;
  const note = optChain && optChain.synthetic
    ? `<div class="note" style="margin:6px 0 0">Paper mode: strikes are simulated. In live mode these are your real Zerodha contracts.</div>`
    : `<div class="note" style="margin:6px 0 0">Real Zerodha contracts · prices simulated (until a Kite Connect data subscription is active).</div>`;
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
}

["#stratStrike", "#stratNearExp", "#stratFarExp"].forEach((s) => $(s).addEventListener("change", buildLegs));
$("#stratExchange").addEventListener("change", loadUnderlyings);
$("#stratUnderlying").addEventListener("change", loadChain);
loadUnderlyings();

$("#stratBody").addEventListener("click", async (e) => {
  const btn = e.target.closest("button[data-act]");
  if (!btn) return;
  const id = btn.dataset.id, act = btn.dataset.act;
  if (act === "delete") {
    if (!confirm("Delete this strategy?")) return;
    await api(`/api/strategies/${id}`, { method: "DELETE" });
  } else if (act === "close") {
    if (!confirm("Square off ALL legs of this strategy now at market?")) return;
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
  if (!confirm("KILL SWITCH: cancel all pending and close ALL open positions immediately?")) return;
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
    if (!confirm("Delete this setup?")) return;
    await api(`/api/setups/${id}`, { method: "DELETE" });
  } else if (act === "close") {
    if (!confirm("Close this position now at market?")) return;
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
  el.textContent = `${contracts} · ${prices}`;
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
  badge.textContent = anyOpen ? `● MARKET OPEN` : `● MARKET CLOSED`;
  badge.className = "market-badge " + (anyOpen ? "open" : "closed");
  badge.title = exs.map((e) => `${e.exchange}: ${e.open ? "open" : "closed"} (${e.hours})`).join("  |  ");
  if (banner) {
    if (anyOpen && !closed.length) { banner.hidden = true; }
    else {
      const now = exs[0] ? exs[0].now_ist : "";
      const list = (anyOpen ? closed : exs).map((e) => `${e.exchange} ${e.hours}`).join(", ");
      banner.hidden = false;
      banner.innerHTML = anyOpen
        ? `Some markets closed — the agent won't act on: ${esc(list)}. <span>IST ${esc(now)}</span>`
        : `Market closed — the agent is holding positions and will not enter or exit until the session opens (${esc(list)}). <span>IST ${esc(now)}</span>`;
    }
  }
}

// ---- render ----
function render(state) {
  $("#modeBadge").textContent = state.mode === "live" ? "LIVE — REAL MONEY" : "PAPER (simulated)";
  $("#modeBadge").className = "mode " + state.mode;

  renderMarket(state);

  $("#statusVal").textContent = state.killed ? "KILLED" : (state.running ? "Running" : "Paused");
  $("#statusVal").style.color = state.killed ? "var(--red)" : (state.running ? "var(--green)" : "var(--amber)");

  const setText = (id, v) => { const el = $(id); el.textContent = money(v); el.className = "value pnl " + pnlClass(v); };
  setText("#realisedVal", state.realised_pnl);
  setText("#openVal", state.open_pnl);
  setText("#totalVal", state.total_pnl);
  $("#posVal").textContent = `${state.open_positions} / ${state.max_open_positions}`;
  $("#posVal").className = "value";

  $("#killHint").textContent = state.killed
    ? `Kill-switch active (daily max loss ₹${state.daily_max_loss}). Press "Reset kill" then Start to resume.`
    : "";

  const rows = (state.setups || []).map((s) => {
    const enabled = s.enabled !== false;
    const closeBtn = s.status === "ENTERED"
      ? `<button class="btn small amber" data-act="close" data-id="${s.id}">Close</button>` : "";
    const delBtn = s.status === "ENTERED"
      ? "" : `<button class="btn small grey" data-act="delete" data-id="${s.id}">Del</button>`;
    const toggleBtn = `<button class="btn small ${enabled ? "blue" : "grey"}" data-act="toggle" data-id="${s.id}" data-enabled="${enabled}">${enabled ? "On" : "Off"}</button>`;
    return `<tr>
      <td>${esc(s.name)}</td>
      <td>${esc(s.exchange)}:${esc(s.tradingsymbol)}</td>
      <td>${s.direction}</td>
      <td>${s.entry_price}${s.status === "ENTERED" ? ` <small>@${s.avg_entry_price}</small>` : ""}</td>
      <td>${s.last_price || "—"}</td>
      <td>${s.stoploss}</td>
      <td>${s.target}</td>
      <td>${s.quantity}</td>
      <td><span class="badge ${s.status}">${s.status}</span>${s.exit_reason ? ` <small>${s.exit_reason}</small>` : ""}${s.native_exits ? ` <small title="SL & target resting on the exchange">🛡</small>` : ""}</td>
      <td class="pnl ${pnlClass(s.pnl)}">${money(s.pnl)}</td>
      <td>${toggleBtn} ${closeBtn} ${delBtn}</td>
    </tr>`;
  }).join("");
  $("#setupsBody").innerHTML = rows || `<tr><td colspan="11" style="color:var(--muted)">No setups yet. Add one above.</td></tr>`;

  // strategies table
  const srows = (state.strategies || []).map((st) => {
    const num = (v) => Number(v || 0).toLocaleString("en-IN", { maximumFractionDigits: 2 });
    const px = (v) => Number(v || 0).toLocaleString("en-IN", { minimumFractionDigits: 2, maximumFractionDigits: 2 });
    const legPnl = (l) => {
      const e = Number(l.entry_price || 0), p = Number(l.last_price || 0), q = Number(l.quantity || 0);
      if (!e || !p) return null;
      return l.action === "SELL" ? (e - p) * q : (p - e) * q;
    };
    const legRows = (st.legs || []).map((l) => {
      const pn = legPnl(l);
      const ent = l.entry_price ? px(l.entry_price) : "—";
      const ltp = l.last_price ? px(l.last_price) : "…";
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
        <td class="num">${l.quantity != null ? l.quantity : "—"}</td>
        <td class="num">${ent}</td>
        <td class="num">${ltp}</td>
        <td class="num">${pnl}</td>
      </tr>`;
    }).join("");
    const legs = `<table class="leg-mini"><colgroup>
        <col style="width:9%"><col style="width:15%"><col style="width:12%"><col style="width:11%">
        <col style="width:8%"><col style="width:8%"><col style="width:11%"><col style="width:11%"><col style="width:15%">
      </colgroup><thead><tr>
        <th>Side</th><th>Name</th><th>Expiry</th><th class="num">Strike</th><th class="ctr">Type</th><th class="num">Qty</th><th class="num">Entry</th><th class="num">LTP</th><th class="num" title="Profit or loss on this leg alone, before charges. SELL: (Entry − LTP) × Qty · BUY: (LTP − Entry) × Qty">Profit / Loss</th>
      </tr></thead><tbody>${legRows}</tbody></table>`;
    const exits = [];
    if (st.entry_time) exits.push(`<span class="muted">▶ enter ${esc(st.entry_time)} IST</span>`);
    if (st.target_profit) exits.push(`<span class="pos">▲ target +₹${num(st.target_profit)}</span>`);
    if (st.max_loss) exits.push(`<span class="neg">▼ stop −₹${num(st.max_loss)}</span>`);
    if (st.square_off_time) exits.push(`<span class="muted">⏱ square-off ${esc(st.square_off_time)} IST</span>`);
    if (st.square_off_date) exits.push(`<span class="muted">📅 square-off ${esc(st.square_off_date)}</span>`);
    const exitCell = exits.length ? exits.join("<br>") : `<span class="muted">manual only</span>`;
    const closeBtn = st.status === "ENTERED"
      ? `<button class="btn small amber" data-act="close" data-id="${st.id}">Square off</button>` : "";
    const delBtn = st.status === "ENTERED"
      ? "" : `<button class="btn small grey" data-act="delete" data-id="${st.id}">Del</button>`;
    const cost = st.entry_cost ? (st.entry_cost >= 0 ? `Dr ${money(st.entry_cost)}` : `Cr ${money(-st.entry_cost)}`) : "—";
    return `<tr>
      <td>${esc(st.name)}<div class="muted" style="font-size:10.5px">${esc(st.kind)}</div></td>
      <td class="legs-cell">${legs}</td>
      <td>${cost}</td>
      <td style="font-size:11.5px">${exitCell}</td>
      <td><span class="badge ${st.status}">${st.status}</span>${st.exit_reason ? ` <small>${st.exit_reason}</small>` : ""}</td>
      <td class="pnl ${pnlClass(st.pnl)}">${money(st.pnl)}</td>
      <td>${closeBtn} ${delBtn}</td>
    </tr>`;
  }).join("");
  $("#stratBody").innerHTML = srows || `<tr><td colspan="7" style="color:var(--muted)">No strategies yet.</td></tr>`;

  const ev = (state.events || []).map((e) => {
    const t = new Date(e.ts * 1000).toLocaleTimeString();
    return `<div class="evt"><span class="k">${e.kind}</span> <small>${t}</small> — ${esc(e.msg)}</div>`;
  }).join("");
  $("#events").innerHTML = ev || `<div class="evt">No activity yet.</div>`;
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
  let m = s.match(/^([A-Z]+)(\d{2})([A-Z]{3})(\d+)(CE|PE)$/);           // monthly: YY MMM
  if (m) return { name: m[1], expiry: `${m[3]} '${m[2]}`, strike: m[4], type: m[5] };
  m = s.match(/^([A-Z]+)(\d{2})([1-9OND])(\d{2})(\d+)(CE|PE)$/);        // weekly: YY M DD
  if (m) return { name: m[1], expiry: `${m[4]} ${_MCODE[m[3]]} '${m[2]}`, strike: m[5], type: m[6] };
  return { name: s, expiry: "", strike: "", type: "" };
}

async function refresh() {
  try {
    const { body } = await api("/api/state");
    render(body);
    syncSelector("#chartSetupSel", "— pick a setup —",
      (body.setups || []).map((s) => [s.id, `${s.name} (${s.tradingsymbol})`]));
    syncSelector("#chartStratSel", "— pick a strategy —",
      (body.strategies || []).map((s) => [s.id, `${s.name}`]));
  } catch (_) {}
}

function syncSelector(sel_id, placeholder, items) {
  const sel = $(sel_id);
  if (!sel) return;
  const want = items.map((i) => i.join("|")).join(",");
  if (sel.dataset.sig === want) return;        // unchanged -> keep current selection
  sel.dataset.sig = want;
  const cur = sel.value;
  sel.innerHTML = `<option value="">${placeholder}</option>` +
    items.map(([id, label]) => `<option value="${id}">${esc(label)}</option>`).join("");
  if (items.some(([id]) => id === cur)) sel.value = cur;
}

// ============================= CHARTS ================================= //
const timeTicks = {
  type: "linear",
  ticks: { color: "#8a96ad", maxTicksLimit: 6, callback: (v) => new Date(v * 1000).toLocaleTimeString() },
  grid: { color: "#2a3346" },
};
const yAxis = { ticks: { color: "#8a96ad" }, grid: { color: "#2a3346" } };

let equityChart, stratPnlChart, stratLegChart;   // Chart.js (line)
let priceLC, candleSeries, priceLines = [], priceChartId = null;   // lightweight-charts (candles)
const LEG_COLORS = ["#e74c3c", "#f39c12", "#2ecc71", "#4aa3ff", "#9b59b6", "#1abc9c"];

function initCharts() {
  if (window.Chart) {
    equityChart = new Chart($("#equityChart"), {
      type: "line",
      data: { datasets: [{ label: "Total P&L", data: [], borderColor: "#2ecc71", backgroundColor: "rgba(46,204,113,.12)", borderWidth: 2, pointRadius: 0, fill: true, tension: 0.25 }] },
      options: { animation: false, responsive: true, parsing: false,
        plugins: { legend: { display: false } }, scales: { x: timeTicks, y: yAxis } },
    });
    stratPnlChart = new Chart($("#stratPnlChart"), {
      type: "line", data: { datasets: [] },
      options: { animation: false, responsive: true, parsing: false,
        plugins: { legend: { display: false } }, scales: { x: timeTicks, y: yAxis } },
    });
    stratLegChart = new Chart($("#stratLegChart"), {
      type: "line", data: { datasets: [] },
      options: { animation: false, responsive: true, parsing: false,
        plugins: { legend: { display: false } }, scales: { x: timeTicks, y: yAxis } },
    });
  }
  if (window.LightweightCharts) {
    const el = $("#priceChart");
    priceLC = LightweightCharts.createChart(el, {
      width: el.clientWidth, height: 230,
      layout: { background: { color: "#1f2838" }, textColor: "#8a96ad", fontSize: 11 },
      grid: { vertLines: { color: "#2a3346" }, horzLines: { color: "#2a3346" } },
      timeScale: { timeVisible: true, secondsVisible: true, borderColor: "#2a3346" },
      rightPriceScale: { borderColor: "#2a3346" },
      crosshair: { mode: 0 },
    });
    candleSeries = priceLC.addCandlestickSeries({
      upColor: "#2ecc71", downColor: "#e74c3c", borderVisible: false,
      wickUpColor: "#2ecc71", wickDownColor: "#e74c3c",
    });
    window.addEventListener("resize", () => priceLC.applyOptions({ width: el.clientWidth }));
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
  equityChart.data.datasets[0].borderColor = up ? "#2ecc71" : "#e74c3c";
  equityChart.data.datasets[0].backgroundColor = up ? "rgba(46,204,113,.12)" : "rgba(231,76,60,.12)";
  equityChart.update("none");
}

async function updatePriceChart() {
  if (!candleSeries) return;
  const id = $("#chartSetupSel").value;
  if (!id) { candleSeries.setData([]); candleSeries.setMarkers([]); clearPriceLines(); return; }
  const { ok, body } = await api(`/api/chart/${id}`);
  if (!ok) return;
  const candles = (body.candles || []).map((c) => ({ time: c.time, open: c.open, high: c.high, low: c.low, close: c.close }));
  candleSeries.setData(candles);

  // horizontal levels (recreate when the setup OR the levels filter changes)
  if (priceChartId !== id) {
    clearPriceLines();
    const pick = ($("#chartLevelsSel") || {}).value || "all";
    const show = (k) => pick === "all" || pick.split(",").includes(k);
    const addLine = (price, color, title) => price && priceLines.push(candleSeries.createPriceLine({
      price, color, lineWidth: 1, lineStyle: 2, axisLabelVisible: true, title }));
    if (show("entry")) addLine(body.entry_price, "#8a96ad", "entry");
    if (show("sl")) addLine(body.stoploss, "#e74c3c", "SL");
    if (show("target")) addLine(body.target, "#2ecc71", "target");
    priceChartId = id;
  }

  const iv = body.interval || 5;
  const markers = (body.marks || []).map((m) => m.kind === "ENTRY"
    ? { time: Math.floor(m.ts / iv) * iv, position: "belowBar", color: "#4aa3ff", shape: "arrowUp", text: "Entry" }
    : { time: Math.floor(m.ts / iv) * iv, position: "aboveBar", color: "#f1c40f", shape: "arrowDown", text: m.reason || "Exit" })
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
    { label: "P&L", data: series, borderColor: "#4aa3ff", backgroundColor: "rgba(74,163,255,.10)", borderWidth: 2, pointRadius: 0, tension: 0.2, fill: true },
    band(0, "#5a6678"),
  ];
  if (body.target_profit) ds.push(band(body.target_profit, "#2ecc71"));
  if (body.max_loss) ds.push(band(-Math.abs(body.max_loss), "#e74c3c"));
  // entry trigger (blue dot, sits on the zero line where the basket was entered)
  ds.push({ label: "entry", type: "scatter", showLine: false, pointRadius: 6, pointStyle: "triangle",
    pointBackgroundColor: "#4aa3ff", borderColor: "#0f1420", borderWidth: 1,
    data: marks.filter((m) => m.kind === "ENTRY").map((m) => ({ x: m.ts, y: 0 })) });
  // exit trigger (yellow dot at the realised P&L)
  ds.push({ label: "exit", type: "scatter", showLine: false, pointRadius: 6,
    pointBackgroundColor: "#f1c40f", borderColor: "#0f1420", borderWidth: 1,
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
      const chart = LightweightCharts.createChart(cdiv, {
        width: cdiv.clientWidth, height: 180,
        layout: { background: { color: "#1f2838" }, textColor: "#8a96ad", fontSize: 10 },
        grid: { vertLines: { color: "#2a3346" }, horzLines: { color: "#2a3346" } },
        timeScale: { timeVisible: true, secondsVisible: true, borderColor: "#2a3346" },
        rightPriceScale: { borderColor: "#2a3346" },
        crosshair: { mode: 0 },
      });
      const series = chart.addCandlestickSeries({
        upColor: "#2ecc71", downColor: "#e74c3c", borderVisible: false,
        wickUpColor: "#2ecc71", wickDownColor: "#e74c3c",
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
    if (l.entry_price && slot.entry !== l.entry_price) {
      if (slot.entryLine) { try { slot.series.removePriceLine(slot.entryLine); } catch (_) {} }
      slot.entryLine = slot.series.createPriceLine({
        price: l.entry_price, color: "#8a96ad", lineWidth: 1, lineStyle: 2,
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
    if (legend) legend.innerHTML = body ? `<span>No leg data yet — legs are sampled while the basket is live.</span>` : "";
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

function renderStratDetail(el, b) {
  if (!el) return;
  const money = (v) => (v == null ? "—" : (v < 0 ? "-₹" : "₹") + Math.abs(v).toLocaleString("en-IN"));
  const cls = (v) => (v > 0 ? "pos" : v < 0 ? "neg" : "");
  const exitMark = (b.marks || []).filter((m) => m.kind === "EXIT")[0];
  const entryMark = (b.marks || []).filter((m) => m.kind === "ENTRY")[0];
  const tfmt = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString() : "—";
  const ch = b.charges || {};
  const chTotal = ch.total || 0;
  const netAfter = (b.pnl || 0) - chTotal;
  const tiles = [
    ["Status", b.status],
    ["Net P&L", `<span class="${cls(b.pnl)}">${money(b.pnl)}</span>`],
    ["Charges (est)", `<span class="neg">${money(-chTotal)}</span>`],
    ["Net after charges", `<span class="${cls(netAfter)}">${money(netAfter)}</span>`],
    ["Entry debit", money(b.entry_cost)],
    ["Target", b.target_profit ? money(b.target_profit) : "—"],
    ["Max loss", b.max_loss ? money(-Math.abs(b.max_loss)) : "—"],
    ["Entry time", b.entry_time ? `${esc(b.entry_time)} IST` : "—"],
    ["Square-off", b.square_off_time ? `${esc(b.square_off_time)} IST` : "—"],
    ["Entered at", tfmt(entryMark && entryMark.ts)],
    ["Exit", exitMark ? `${exitMark.reason || "—"} @ ${tfmt(exitMark.ts)}` : "—"],
  ];
  const legRows = (b.legs || []).map((l) => `<tr>
    <td>${l.role}</td>
    <td><span class="tag ${l.action === "BUY" ? "buy" : "sell"}">${l.action}</span></td>
    <td class="sym">${l.symbol}</td>
    <td class="num">${l.qty}</td>
    <td class="num">${l.entry_price || "—"}</td>
    <td class="num">${l.last_price || "—"}</td>
    <td class="num ${cls(l.pnl)}">${money(l.pnl)}</td></tr>`).join("");
  const chBreak = (ch.total != null) ? `<div class="charges-break">
    <b>Charges (est. round trip): ${money(ch.total)}</b> —
    brokerage ${money(ch.brokerage)} · STT ${money(ch.stt)} · exch ${money(ch.exchange_txn)} ·
    GST ${money(ch.gst)} · stamp ${money(ch.stamp_duty)} · SEBI ${money(ch.sebi)}
    <span class="muted">(${ch.orders} orders; estimate — verify on zerodha.com/charges)</span>
  </div>` : "";
  el.innerHTML = `
    <div class="strat-tiles">${tiles.map(([k, v]) => `<div class="tile"><span>${k}</span><b>${v}</b></div>`).join("")}</div>
    ${legRows ? `<table class="leg-table"><thead><tr>
      <th>Leg</th><th>Side</th><th>Symbol</th><th>Qty</th><th>Entry</th><th>LTP</th><th>P&amp;L</th>
      </tr></thead><tbody>${legRows}</tbody></table>` : ""}
    ${chBreak}`;
}

async function updateTrades() {
  const { ok, body } = await api("/api/trades");
  if (!ok) return;
  const trades = body.trades || [], s = body.stats || {};
  const stats = $("#tradeStats");
  if (stats) {
    stats.innerHTML = trades.length
      ? `gross <b class="${pnlClass(s.gross_pnl)}">${money(s.gross_pnl)}</b> · `
        + `charges <span class="neg">${money(-(s.total_charges || 0))}</span> · `
        + `net <b class="${pnlClass(s.net_pnl)}">${money(s.net_pnl)}</b> · `
        + `${s.count} trades · ${s.win_rate}% win (${s.wins}W / ${s.losses}L)`
      : "";
  }
  const tfmt = (ts) => ts ? new Date(ts * 1000).toLocaleTimeString() : "—";
  const px = (v) => (v == null ? "—" : Number(v).toLocaleString("en-IN", { maximumFractionDigits: 2 }));
  const rows = trades.map((t) => `<tr>
    <td>${tfmt(t.exit_time)}</td>
    <td>${esc(t.name)}</td>
    <td class="sym">${esc(t.symbol)}</td>
    <td><span class="tag ${t.side === "LONG" || t.side === "BUY" ? "buy" : t.side === "SHORT" ? "sell" : "basket"}">${esc(t.side)}</span></td>
    <td class="num">${t.qty}</td>
    <td class="num">${px(t.entry_price)}</td>
    <td class="num">${px(t.exit_price)}</td>
    <td>${esc(t.reason)}</td>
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

window.addEventListener("resize", () => {
  legCandles.charts.forEach((c) => { try { c.chart.applyOptions({ width: c.div.clientWidth }); } catch (_) {} });
});

initCharts();
loadMeta();
refresh();
refreshCharts();
setInterval(refresh, 1000);
setInterval(refreshCharts, 2000);
