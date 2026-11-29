"use strict";

const SOURCES = { funds: "Hedge funds", congress: "Congress", insiders: "Insiders", overlap: "Overlap", backtest: "Track record", watchlist: "Watchlist" };
const STALE_HOURS = 50; // a daily job that missed two runs

// ---------------------------------------------------------------- helpers
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const safeUrl = (u) => (/^https:\/\//.test(u || "") ? esc(u) : "#");
function money(v, digits = 1) {
  if (v == null || isNaN(v)) return "—";
  const a = Math.abs(v), s = v < 0 ? "−" : "";
  if (a >= 1e9) return `${s}$${(a / 1e9).toFixed(digits)}B`;
  if (a >= 1e6) return `${s}$${(a / 1e6).toFixed(digits)}M`;
  if (a >= 1e3) return `${s}$${(a / 1e3).toFixed(0)}K`;
  return `${s}$${a.toFixed(0)}`;
}
const signedMoney = (v) => (v > 0 ? "+" : "") + money(v);
function pct(v, { sign = true, digits = 1 } = {}) {
  if (v == null || isNaN(v)) return "—";
  const s = v > 0 && sign ? "+" : v < 0 ? "−" : "";
  return `${s}${Math.abs(v).toFixed(digits)}%`;
}
const tone = (v) => (v > 0 ? "up" : v < 0 ? "down" : "");
function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso.length <= 10 ? iso + "T12:00:00Z" : iso);
  return d.toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric" });
}
function ago(iso) {
  if (!iso) return "never";
  const h = (Date.now() - new Date(iso).getTime()) / 36e5;
  if (h < 1) return "just now";
  if (h < 36) return `${Math.round(h)}h ago`;
  return `${Math.round(h / 24)}d ago`;
}
function quarter(iso) {
  if (!iso) return "—";
  const [y, m] = iso.split("-").map(Number);
  return `Q${Math.ceil(m / 3)} ${y}`;
}
const num = (v) => (v == null ? "—" : Number(v).toLocaleString(undefined, { maximumFractionDigits: 0 }));
const tipAttr = (html) => `data-tip="${esc(html)}" tabindex="0"`;

async function load(name) {
  try {
    const r = await fetch(`data/${name}.json?v=${Date.now()}`, { cache: "no-store" });
    if (!r.ok) throw new Error(r.status);
    return await r.json();
  } catch (e) {
    console.warn("could not load", name, e);
    return null;
  }
}

// ---------------------------------------------------------------- status
function renderStatus(status) {
  const row = document.getElementById("status");
  const table = document.getElementById("status-table");
  const src = (status && status.sources) || {};
  const badges = [], rows = [];
  for (const [key, label] of Object.entries(SOURCES)) {
    const s = src[key] || {};
    const ageH = s.last_success ? (Date.now() - new Date(s.last_success)) / 36e5 : Infinity;
    let cls = "ok", icon = "✓", word = `updated ${ago(s.last_success)}`;
    if (!s.last_success) { cls = "bad"; icon = "✕"; word = "no data yet"; }
    else if (s.ok === false) { cls = "bad"; icon = "!"; word = `last run failed · data from ${ago(s.last_success)}`; }
    else if (ageH > STALE_HOURS) { cls = "warn"; icon = "!"; word = `stale · ${ago(s.last_success)}`; }
    else if ((s.warnings || []).length) { cls = "warn"; icon = "!"; word = `updated ${ago(s.last_success)} · with warnings`; }
    badges.push(`<span class="badge ${cls}" title="${esc(s.error || (s.warnings || []).join("; ") || "")}"><span class="dot" aria-hidden="true">${icon}</span>${esc(label)} · ${esc(word)}</span>`);
    const issues = [s.error, ...(s.warnings || []), ...(s.notes || [])].filter(Boolean).map(esc).join("<br>") || "—";
    rows.push(`<tr><td>${esc(label)}</td><td>${cls === "ok" ? "OK" : cls === "warn" ? "Warning" : "Problem"}</td><td class="nowrap">${s.last_success ? esc(new Date(s.last_success).toLocaleString()) : "—"}</td><td class="nowrap">${s.last_attempt ? esc(new Date(s.last_attempt).toLocaleString()) : "—"}</td><td class="num">${s.seconds ?? "—"}s</td><td>${issues}</td></tr>`);
  }
  row.innerHTML = badges.join("");
  table.innerHTML = `<thead><tr><th>Source</th><th>State</th><th>Last success</th><th>Last attempt</th><th class="num">Run time</th><th>Notes</th></tr></thead><tbody>${rows.join("")}</tbody>`;
  if (status && status.generated_at) document.getElementById("gen").textContent = `Last run: ${new Date(status.generated_at).toLocaleString()}.`;
}

// ---------------------------------------------------------------- funds
function fundCard(f) {
  const maxW = Math.max(...f.top_holdings.map((h) => h.weight), 1);
  const bars = f.top_holdings.map((h) => {
    const name = h.ticker ? `<b>${esc(h.ticker)}</b> ${esc(h.issuer)}` : `<b>${esc(h.issuer)}</b>`;
    const opt = h.put_call ? ` (${esc(h.put_call)})` : "";
    const chg = h.change === "Unchanged" ? "No change" : h.change === "New" ? "New position" : `${esc(h.change)} ${pct(h.share_change_pct)} shares`;
    const tip = `<b>${esc(h.ticker || h.issuer)}${opt}</b>${money(h.value)} · ${h.weight.toFixed(1)}% of portfolio<br>${num(h.shares)} shares<br>${chg} vs prior quarter`;
    return `<li class="hit" ${tipAttr(tip)}><span class="lbl">${name}${opt}</span><span class="track"><span class="fill" style="width:${(h.weight / maxW) * 100}%"></span></span><span class="val">${h.weight.toFixed(1)}%</span></li>`;
  }).join("");
  const moves = f.moves.slice(0, 8).map((m) => {
    const who = m.ticker ? `<span class="tick">${esc(m.ticker)}</span>` : `<span class="tick">${esc(m.issuer)}</span>`;
    const opt = m.put_call ? ` <span class="muted">${esc(m.put_call)}</span>` : "";
    const chg = m.action === "New" ? "new" : m.action === "Sold out" ? "all" : pct(m.share_change_pct, { digits: 0 });
    return `<tr><td>${esc(m.action)}</td><td>${who}${opt}</td><td class="num">${chg}</td><td class="num ${tone(m.est_value_change)}">${signedMoney(m.est_value_change)}</td></tr>`;
  }).join("");
  const c = f.counts;
  return `<article class="card">
    <div class="card-head"><span class="rank">${f.rank}</span><div>
      <h3>${esc(f.manager)}</h3>
      <p class="muted">${esc(f.firm)} · ${quarter(f.period)} holdings · filed ${fmtDate(f.filed)}</p>
      ${f.stale ? `<span class="flag">⚠ No new 13F in over 6 months</span>` : ""}
      ${f.fetch_error ? `<span class="flag">⚠ Showing last good copy</span>` : ""}
    </div></div>
    <div class="kpis">
      <div><b>${money(f.total_value)}</b><span>reported value</span></div>
      <div><b>${f.positions}</b><span>positions</span></div>
      <div><b>${c.new + c.added + c.reduced + c.sold_out}</b><span>changes vs ${quarter(f.prev_period)}</span></div>
    </div>
    <p class="counts"><span><b>${c.new}</b> new</span><span><b>${c.added}</b> added</span><span><b>${c.reduced}</b> cut</span><span><b>${c.sold_out}</b> sold out</span></p>
    <h4>Top holdings (% of portfolio)</h4>
    <ul class="bars">${bars}</ul>
    <h4>Biggest moves vs ${quarter(f.prev_period)}</h4>
    ${moves ? `<table class="data mini"><thead><tr><th>Action</th><th>Stock</th><th class="num">Shares</th><th class="num">Est. $</th></tr></thead><tbody>${moves}</tbody></table>` : `<p class="muted small">No prior quarter to compare.</p>`}
    <p class="note">${esc(f.note)} <a href="${safeUrl(f.edgar_url)}" target="_blank" rel="noopener">SEC filings ↗</a></p>
  </article>`;
}

function renderFunds(d) {
  const el = document.getElementById("funds");
  if (!d) { el.innerHTML = `<p class="muted">Hedge-fund data is not available yet.</p>`; return; }
  const periods = [...new Set(d.funds.map((f) => f.period))].sort().reverse();
  document.getElementById("funds-lede").textContent =
    `10 renowned managers' disclosed US stock portfolios (SEC Form 13F), latest quarter ${quarter(periods[0])}. 13Fs arrive up to 45 days after quarter end, so this shows positioning, not live trades.`;
  el.innerHTML = d.funds.map(fundCard).join("");
}

// ---------------------------------------------------------------- congress
function divBar(v, max) {
  const w = Math.min(Math.abs(v) / max, 1) * 50;
  return `<span class="div-track"><span class="${v >= 0 ? "pos" : "neg"}" style="width:${w}%"></span></span>`;
}
const seat = (x) => (x.chamber === "Senate" ? `Sen. ${esc(x.state_dst || "")}` : esc(x.state_dst));
const docLabel = (x) => (x.chamber === "Senate" ? "Report ↗" : "PDF ↗");
function tradeType(t) {
  const buy = t.type === "Purchase";
  const sell = (t.type || "").startsWith("Sale");
  return `<span class="${buy ? "up" : sell ? "down" : ""}">${buy ? "Buy" : sell ? (t.type === "Sale (partial)" ? "Sell (part)" : "Sell") : esc(t.type)}</span>`;
}
function tradeAsset(t) {
  return `${t.ticker ? `<span class="tick">${esc(t.ticker)}</span>` : ""}<span class="asset" title="${esc(t.asset)}">${esc(t.asset)}</span>`;
}
function renderCongress(d) {
  const board = document.getElementById("congress-board");
  const latest = document.getElementById("congress-latest");
  if (!d) { board.innerHTML = `<tr><td class="muted">Congress data is not available yet.</td></tr>`; return; }
  const m = d.method;
  document.getElementById("congress-lede").textContent =
    `Stock trades by members of the House and Senate from STOCK Act disclosures (filed up to 45 days after the trade). ${d.qualified_members ?? "—"} members had enough stock purchases to be ranked.`;
  document.getElementById("congress-method").textContent =
    `Ranked by money-weighted return of disclosed stock purchases minus the S&P 500 (SPY) over the same period. Purchases from the last ${m.window_days} days, at least ${m.min_hold_days} days old, held up to ${m.max_hold_days} days; minimum ${m.min_scored} purchases. Estimates only: amounts are disclosed as ranges.${d.leaderboard_stale ? " ⚠ Prices were unavailable today; showing the previous ranking." : ""}`;
  const max = Math.max(...d.leaderboard.map((b) => Math.abs(b.excess_return_pct)), 1);
  const rows = d.leaderboard.map((b, i) => {
    const tip = `<b>${esc(b.member)}</b>Purchases returned ${pct(b.avg_return_pct)} on average (money-weighted), ${pct(b.excess_return_pct)} vs the S&P 500.<br>${b.win_rate_pct}% of ${b.scored_trades} scored buys beat the S&P 500.`;
    const detail = b.recent_trades.map((t) => `<tr><td class="nowrap">${fmtDate(t.tx_date)}</td><td>${tradeType(t)}</td><td>${tradeAsset(t)}</td><td class="nowrap">${esc(t.amount_text)}</td><td>${esc(t.owner)}</td><td class="nowrap">${fmtDate(t.filed)}</td><td class="nowrap"><a href="${safeUrl(t.url)}" target="_blank" rel="noopener">${docLabel(b)}</a></td></tr>`).join("");
    return `<tr>
      <td class="num">${b.rank}</td>
      <td><b>${esc(b.member)}</b></td>
      <td class="nowrap"><span class="party">${esc(b.party || "–")}</span> ${seat(b)}</td>
      <td class="hit" ${tipAttr(tip)}><span class="div-cell">${divBar(b.excess_return_pct, max)}<span class="num ${tone(b.excess_return_pct)}">${pct(b.excess_return_pct)}</span></span></td>
      <td class="num">${pct(b.avg_return_pct)}</td>
      <td class="num">${b.win_rate_pct}%</td>
      <td class="num">${b.scored_trades}</td>
      <td class="num">${b.total_trades}</td>
      <td class="num">${money(b.est_volume)}</td>
      <td class="nowrap">${fmtDate(b.last_trade)}</td>
      <td><button class="expander" aria-expanded="false" aria-controls="cd-${i}">Trades</button></td>
    </tr>
    <tr class="detail" id="cd-${i}" hidden><td colspan="11"><table class="data mini"><thead><tr><th>Traded</th><th>Type</th><th>Asset</th><th>Amount</th><th>Owner</th><th>Filed</th><th></th></tr></thead><tbody>${detail}</tbody></table></td></tr>`;
  }).join("");
  board.innerHTML = `<thead><tr><th class="num">#</th><th>Member</th><th>Party · Seat</th><th class="num">Beat S&amp;P 500 by</th><th class="num">Avg return</th><th class="num">Buys beating S&amp;P</th><th class="num">Scored buys</th><th class="num">Trades (12 mo)</th><th class="num">Est. volume</th><th>Last trade</th><th></th></tr></thead><tbody>${rows || `<tr><td colspan="11" class="muted">No member has enough scored trades yet.</td></tr>`}</tbody>`;
  board.querySelectorAll(".expander").forEach((btn) => btn.addEventListener("click", () => {
    const row = document.getElementById(btn.getAttribute("aria-controls"));
    const open = btn.getAttribute("aria-expanded") === "true";
    btn.setAttribute("aria-expanded", String(!open));
    row.hidden = open;
  }));

  const drawLatest = (f) => {
    const list = d.latest_trades.filter((t) => f === "all" || (t.type || "").startsWith(f)).slice(0, 50);
    latest.innerHTML = `<thead><tr><th>Filed</th><th>Member</th><th>Type</th><th>Asset</th><th>Amount</th><th>Traded</th><th></th></tr></thead><tbody>${list.map((t) => `<tr><td class="nowrap">${fmtDate(t.filed)}</td><td class="nowrap"><b>${esc(t.member)}</b> <span class="muted">${esc(t.party || "–")} · ${seat(t)}</span></td><td>${tradeType(t)}</td><td>${tradeAsset(t)}</td><td class="nowrap">${esc(t.amount_text)}</td><td class="nowrap">${fmtDate(t.tx_date)}</td><td class="nowrap"><a href="${safeUrl(t.url)}" target="_blank" rel="noopener">${docLabel(t)}</a></td></tr>`).join("")}</tbody>`;
  };
  segmented("congress-filter", drawLatest);
  drawLatest("all");
}

// ---------------------------------------------------------------- insiders
function renderInsiders(d) {
  const top = document.getElementById("insiders-top");
  const clus = document.getElementById("insiders-clusters");
  if (!d) { top.innerHTML = `<tr><td class="muted">Insider data is not available yet.</td></tr>`; return; }
  const cov = d.coverage || {};
  const partial = (cov.days || 0) < d.window_days;
  document.getElementById("insiders-lede").textContent =
    `The largest open-market purchases by company insiders (SEC Form 4, filed within 2 business days). Insiders buy with their own money, so large or clustered purchases are watched closely. ${d.purchases_in_window} qualifying purchases in the last ${d.window_days} days.`;
  document.getElementById("insiders-method").textContent =
    `Purchases dated in the last ${d.window_days} days, combined per person and company, pre-planned 10b5-1 trades excluded. "Since buy" = latest price vs their average purchase price.` +
    (partial ? ` ⚠ Data covers ${fmtDate(cov.from)} – ${fmtDate(cov.to)} so far; the full ${d.window_days}-day window is still being filled.` : "");
  const draw = (f) => {
    const list = f === "exec" ? d.top_exec : d.top_all;
    top.innerHTML = `<thead><tr><th class="num">#</th><th>Insider</th><th>Role</th><th>Company</th><th class="num">Bought</th><th class="num">Avg price</th><th class="num">Since buy</th><th>Dates</th><th></th></tr></thead><tbody>${list.map((g, i) => `<tr>
      <td class="num">${i + 1}</td>
      <td><b>${esc(g.display_name || g.owner)}</b>${g.co_filers ? ` <span class="muted small">+${g.co_filers} co-filer${g.co_filers > 1 ? "s" : ""}</span>` : ""}</td>
      <td>${esc(g.role)}</td>
      <td>${g.ticker ? `<span class="tick">${esc(g.ticker)}</span>` : ""}<span class="asset">${esc(g.issuer)}</span></td>
      <td class="num">${money(g.value)}</td>
      <td class="num">$${g.avg_price != null ? g.avg_price.toFixed(2) : "—"}</td>
      <td class="num ${tone(g.return_pct)}">${g.return_check ? `<span class="muted" title="Price moved more than 300%: likely a stock split or unusual security. Check the filing.">check ⚠</span>` : pct(g.return_pct)}</td>
      <td class="nowrap">${g.first_date === g.last_date ? fmtDate(g.last_date) : `${fmtDate(g.first_date)} – ${fmtDate(g.last_date)}`}</td>
      <td class="nowrap"><a href="${safeUrl(g.url)}" target="_blank" rel="noopener">Form 4 ↗</a></td></tr>`).join("") || `<tr><td colspan="9" class="muted">No qualifying purchases yet.</td></tr>`}</tbody>`;
  };
  segmented("insider-filter", draw);
  draw("exec");
  clus.innerHTML = `<thead><tr><th>Company</th><th class="num">Insiders</th><th class="num">Total bought</th><th>Last buy</th><th>Who</th></tr></thead><tbody>${(d.clusters || []).map((c) => `<tr><td>${c.ticker ? `<span class="tick">${esc(c.ticker)}</span>` : ""}<span class="asset">${esc(c.issuer)}</span></td><td class="num">${c.insiders}</td><td class="num">${money(c.value)}</td><td class="nowrap">${fmtDate(c.last_date)}</td><td class="small">${c.names.map(esc).join("; ")}</td></tr>`).join("") || `<tr><td colspan="5" class="muted">No cluster buys in this window.</td></tr>`}</tbody>`;
}

// ---------------------------------------------------------------- overlap
const GROUP_WORDS = { fund: ["hedge fund", "hedge funds"], congress: ["member of Congress", "members of Congress"], insider: ["insider", "insiders"] };
const GROUP_SHORT = { fund: "Fund", congress: "Congress", insider: "Insider" };
function groupChips(groups, markCross = true) {
  const order = ["fund", "congress", "insider"];
  const chips = order.filter((g) => groups[g]).map((g) => `<span class="chip">${groups[g]} ${GROUP_WORDS[g][groups[g] > 1 ? 1 : 0]}</span>`);
  if (markCross && Object.keys(groups).length >= 2) chips.unshift(`<span class="chip x" title="People from different groups made the same move">Cross-group</span>`);
  return `<span class="chips">${chips.join("")}</span>`;
}
const dirLabel = (d) => (d === "buy" ? `<span class="dir up">▲ Buying</span>` : `<span class="dir down">▼ Selling</span>`);
const company = (o) => `<span class="tick">${esc(o.ticker)}</span><span class="asset" title="${esc(o.company)}">${esc(o.company)}</span>`;
const range = (a, b) => (a === b ? fmtDate(a) : `${fmtDate(a)} – ${fmtDate(b)}`);
function peopleTable(people, withDir) {
  return `<div class="table-scroll"><table class="data mini people"><thead><tr><th>Group</th><th>Person</th><th>Role / seat</th>${withDir ? "<th>Move</th>" : ""}<th>Dates</th><th>What they did</th><th class="num">Est. $</th><th></th></tr></thead><tbody>${people.map((p) => `<tr>
    <td class="p-g">${GROUP_SHORT[p.g] || esc(p.g)}</td><td class="p-who"><b>${esc(p.who)}</b></td><td class="small p-sub">${esc(p.sub)}</td>
    ${withDir ? `<td class="p-dir">${dirLabel(p.dir)}</td>` : ""}
    <td class="nowrap p-dates">${range(p.start, p.end)}${p.g === "fund" ? ` <span class="muted small">(quarter)</span>` : ""}</td>
    <td class="small p-what">${esc(p.detail)}</td><td class="num p-val">${money(p.value)}</td>
    <td class="nowrap p-link">${p.url ? `<a href="${safeUrl(p.url)}" target="_blank" rel="noopener">Source ↗</a>` : ""}</td></tr>`).join("")}</tbody></table></div>`;
}
function wireExpanders(table) {
  table.querySelectorAll(".expander").forEach((btn) => btn.addEventListener("click", () => {
    const row = document.getElementById(btn.getAttribute("aria-controls"));
    const open = btn.getAttribute("aria-expanded") === "true";
    btn.setAttribute("aria-expanded", String(!open));
    row.hidden = open;
  }));
}
function renderOverlap(d) {
  const same = document.getElementById("overlap-same");
  const conf = document.getElementById("overlap-conflicts");
  if (!d) { same.innerHTML = `<tr><td class="muted">Overlap data is not available yet.</td></tr>`; return; }
  const cov = d.coverage || {};
  const qEnd = cov.fund_quarter;
  document.getElementById("overlap-lede").textContent =
    `Companies that several tracked people bought, or sold, around the same time, across hedge funds, Congress and company insiders. ` +
    (qEnd ? `Hedge-fund moves are dated to their whole quarter (${quarter(qEnd)}). ` : "") +
    (cov.insiders_from ? `Insider history starts ${fmtDate(cov.insiders_from)}.` : "");
  document.getElementById("overlap-method").textContent =
    `Listed when ${d.rules.min_actors}+ people made the same move, or ${d.rules.min_groups}+ people from different groups did. Cross-group overlaps rank first. Insider sales count only if $100K+ and not pre-scheduled; fund adds/trims only if ±10% or more.`;
  let win = "90", dirF = "all";
  const draw = () => {
    const w = d.windows[win];
    if (!w) return;
    const items = w.same.filter((o) => dirF === "all" || (dirF === "top" ? o.top : o.dir === dirF));
    same.innerHTML = `<thead><tr><th class="num">#</th><th>Company</th><th>Move</th><th class="num">People</th><th>Who</th><th>Dates</th><th class="num">Est. $</th><th></th></tr></thead><tbody>${items.map((o, i) => `<tr>
      <td class="num c-rank">${i + 1}</td><td class="c-co">${company(o)}</td><td class="c-dir">${dirLabel(o.dir)}</td><td class="num c-n" data-unit="people">${o.actors}</td>
      <td class="c-who">${o.top ? `<span class="chips"><span class="chip topc" title="${esc(d.rules.top_combo || "")}: the combination that held up best in the 2-year backtest">★ Top combo</span></span>` : ""}${groupChips(o.groups)}</td><td class="nowrap c-dates">${range(o.start, o.end)}</td><td class="num c-val">${money(o.value)}</td>
      <td class="c-btn"><button class="expander" aria-expanded="false" aria-controls="ovs-${i}">People</button></td></tr>
      <tr class="detail" id="ovs-${i}" hidden><td colspan="8">${peopleTable(o.people, false)}</td></tr>`).join("") ||
      `<tr><td colspan="8" class="muted">${dirF === "top" ? "No top-combo matches in this window right now." : "No overlaps in this window."}</td></tr>`}</tbody>`;
    wireExpanders(same);
    conf.innerHTML = `<thead><tr><th>Company</th><th>Buying</th><th>Selling</th><th>Dates</th><th class="num">Est. $ bought / sold</th><th></th></tr></thead><tbody>${w.conflicts.map((c, i) => `<tr>
      <td class="c-co">${company(c)}</td>
      <td class="c-buy"><span class="up dir">▲ ${c.buyers} buying</span> ${groupChips(c.buy_groups, false)}</td>
      <td class="c-sell"><span class="down dir">▼ ${c.sellers} selling</span> ${groupChips(c.sell_groups, false)}</td>
      <td class="nowrap c-dates">${range(c.start, c.end)}</td><td class="num c-val">${money(c.buy_value)} / ${money(c.sell_value)}</td>
      <td class="c-btn"><button class="expander" aria-expanded="false" aria-controls="ovc-${i}">People</button></td></tr>
      <tr class="detail" id="ovc-${i}" hidden><td colspan="6">${peopleTable(c.people, true)}</td></tr>`).join("") ||
      `<tr><td colspan="6" class="muted">No conflicts in this window.</td></tr>`}</tbody>`;
    wireExpanders(conf);
  };
  segmented("ov-window", (f) => { win = f; draw(); });
  segmented("ov-dir", (f) => { dirF = f; draw(); });
  draw();
}

// ---------------------------------------------------------------- track record (backtest)
const SVGNS = "http://www.w3.org/2000/svg";
function svgEl(tag, attrs, parent) {
  const e = document.createElementNS(SVGNS, tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (parent) parent.appendChild(e);
  return e;
}
function niceTicks(lo, hi, n = 5) {
  const span = hi - lo || 1, raw = span / n, mag = 10 ** Math.floor(Math.log10(raw));
  const step = [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => span / s <= n) || 10 * mag;
  const out = [], top = Math.ceil(hi / step) * step;
  for (let v = Math.floor(lo / step) * step; v <= top + step * 0.001; v += step) out.push(v);
  return out;
}
const kMoney = (v) => (Math.abs(v) >= 1000 ? `$${(v / 1000).toFixed(v % 1000 === 0 ? 0 : 1)}K` : `$${Math.round(v)}`);

function lineChart(el, dates0, series) {
  // series: [{ vals, name, short, k }] - k is the colour slot (1 blue, 2 orange, 3 aqua)
  el.innerHTML = "";
  const dates = dates0.map((d) => new Date(d + "T12:00:00Z"));
  series = series.filter((s) => s.vals && s.vals.length === dates.length);
  if (dates.length < 2 || !series.length) { el.innerHTML = `<p class="muted small">Not enough history yet.</p>`; return; }
  const W = el.clientWidth || 800, H = el.clientHeight || 300, narrow = W < 520;
  const m = { l: 52, r: narrow ? 12 : 124, t: 10, b: 26 };
  const all = series.flatMap((s) => s.vals), lo = Math.min(...all), hi = Math.max(...all);
  const ticks = niceTicks(lo * 0.98, hi * 1.02);
  const y0 = ticks[0], y1 = ticks[ticks.length - 1];
  const x = (i) => m.l + (i / (dates.length - 1)) * (W - m.l - m.r);
  const y = (v) => m.t + (1 - (v - y0) / (y1 - y0)) * (H - m.t - m.b);
  const svg = svgEl("svg", { viewBox: `0 0 ${W} ${H}`, role: "img", "aria-hidden": "true" }, el);
  ticks.forEach((t, i) => {
    svgEl("line", { x1: m.l, x2: W - m.r, y1: y(t), y2: y(t), class: i === 0 ? "base" : "grid" }, svg);
    svgEl("text", { x: m.l - 8, y: y(t) + 4, "text-anchor": "end", class: "tick" }, svg).textContent = kMoney(t);
  });
  const nx = narrow ? 3 : 6;
  for (let k = 0; k < nx; k++) {
    const i = Math.round((k / (nx - 1)) * (dates.length - 1));
    svgEl("text", { x: x(i), y: H - 6, "text-anchor": k === 0 ? "start" : k === nx - 1 ? "end" : "middle", class: "tick" }, svg)
      .textContent = dates[i].toLocaleDateString(undefined, { month: "short", year: "numeric", timeZone: "UTC" });
  }
  series.forEach((s) => svgEl("path", { d: s.vals.map((v, i) => `${i ? "L" : "M"}${x(i).toFixed(1)},${y(v).toFixed(1)}`).join(""), class: `line s${s.k}` }, svg));
  // direct end labels, nudged apart so they never collide (skipped on phones; the legend carries identity)
  if (!narrow) {
    const ends = series.map((s) => ({ s, v: s.vals[s.vals.length - 1], py: y(s.vals[s.vals.length - 1]) })).sort((a, b) => a.py - b.py);
    for (let i = 1; i < ends.length; i++) if (ends[i].py - ends[i - 1].py < 18) ends[i].py = ends[i - 1].py + 18;
    ends.forEach((e) => {
      svgEl("circle", { cx: x(dates.length - 1), cy: y(e.v), r: 4, class: `dot${e.s.k}` }, svg);
      svgEl("text", { x: W - m.r + 10, y: e.py + 4, class: "end" }, svg).textContent = `${e.s.short} ${kMoney(e.v)}`;
    });
  }
  // crosshair + one tooltip listing every series
  const cross = svgEl("line", { y1: m.t, y2: H - m.b, class: "cross", visibility: "hidden" }, svg);
  const dots = series.map((s) => svgEl("circle", { r: 4, class: `dot${s.k}`, visibility: "hidden" }, svg));
  const tip = document.getElementById("tip");
  let cur = -1;
  const show = (i, cx, cy) => {
    cur = Math.max(0, Math.min(dates.length - 1, i));
    cross.setAttribute("x1", x(cur)); cross.setAttribute("x2", x(cur)); cross.setAttribute("visibility", "visible");
    dots.forEach((d, si) => { d.setAttribute("cx", x(cur)); d.setAttribute("cy", y(series[si].vals[cur])); d.setAttribute("visibility", "visible"); });
    tip.replaceChildren();
    const head = document.createElement("div"); head.className = "muted";
    head.textContent = dates[cur].toLocaleDateString(undefined, { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
    tip.appendChild(head);
    [...series].sort((a, b) => b.vals[cur] - a.vals[cur]).forEach((s) => {
      const row = document.createElement("div"); row.className = "row";
      const key = document.createElement("span"); key.className = `key k${s.k}`;
      const val = document.createElement("b"); val.textContent = `$${Math.round(s.vals[cur]).toLocaleString()}`;
      const nm = document.createElement("span"); nm.className = "muted"; nm.textContent = s.name;
      row.append(key, val, nm); tip.appendChild(row);
    });
    tip.hidden = false;
    const r = el.getBoundingClientRect();
    const px = cx ?? r.left + x(cur), py = cy ?? r.top + m.t;
    const tw = tip.getBoundingClientRect();
    tip.style.left = Math.min(px + 14, innerWidth - tw.width - 8) + "px";
    tip.style.top = Math.min(py + 14, innerHeight - tw.height - 8) + "px";
  };
  const hide = () => { cross.setAttribute("visibility", "hidden"); dots.forEach((d) => d.setAttribute("visibility", "hidden")); tip.hidden = true; };
  const hit = svgEl("rect", { x: m.l, y: m.t, width: W - m.l - m.r, height: H - m.t - m.b, fill: "transparent" }, svg);
  hit.addEventListener("pointermove", (e) => {
    const r = el.getBoundingClientRect(), px = (e.clientX - r.left) * (W / r.width);
    show(Math.round(((px - m.l) / (W - m.l - m.r)) * (dates.length - 1)), e.clientX, e.clientY);
  });
  hit.addEventListener("pointerleave", hide);
  el.onkeydown = (e) => {
    if (e.key === "ArrowRight" || e.key === "ArrowLeft") { e.preventDefault(); show((cur < 0 ? dates.length - 1 : cur) + (e.key === "ArrowRight" ? 1 : -1)); }
    if (e.key === "Escape") hide();
  };
  el.onblur = hide;
}

function renderTrack(d) {
  const tiles = document.getElementById("bt-tiles");
  if (!d) { tiles.innerHTML = `<p class="muted">The track record is not available yet.</p>`; return; }
  const H = Object.fromEntries(d.horizons.map((h) => [h.key, h]));
  document.getElementById("bt-lede").textContent =
    `What if you had bought every time the tracked crowd agreed? ${d.counts.signals} consensus buys between ${fmtDate(d.period.from)} and ${fmtDate(d.period.to)}, ` +
    `each compared with simply holding the S&P 500 over the same days. Uses only filings public at the time. ` +
    `History recalculated weekly (last ${fmtDate(d.full_run || d.asof)}); new signals are logged daily.`;
  let h = "3m", showAll = false;
  const chartSeries = (c) => [
    { vals: c.strategy, name: "Following every consensus", short: "Consensus", k: 1 },
    { vals: c.top, name: "Top combo only", short: "Top combo", k: 3 },
    { vals: c.spy, name: "S&P 500", short: "S&P 500", k: 2 }];
  const cell = (r) => {
    if (!r) return `<td class="num muted">—</td>`;
    const txt = pct(r.ex);
    const title = `Stock ${pct(r.ret)} vs S&P 500 ${pct(r.spy)}${r.done ? "" : " (so far)"}`;
    return `<td class="num ${r.done ? tone(r.ex) : "open"}" title="${esc(title)}">${txt}</td>`;
  };
  const statRow = (label, st, strong) => st && st.n
    ? `<tr><td>${strong ? `<b>${esc(label)}</b>` : esc(label)}</td><td class="num">${st.n}</td><td class="num">${st.win_rate}%</td><td class="num ${tone(st.avg_excess)}">${pct(st.avg_excess)}</td><td class="num ${tone(st.median_excess)}">${pct(st.median_excess)}</td><td class="num">${pct(st.avg_return)}</td><td class="num">${pct(st.avg_spy)}</td></tr>`
    : `<tr><td>${esc(label)}</td><td class="num">0</td><td colspan="5" class="muted small">No completed signals yet</td></tr>`;
  const draw = () => {
    const st = d.stats[h], a = st.all, label = H[h].label;
    tiles.innerHTML = a.n ? `
      <div class="tile"><div class="v">${a.win_rate}%</div><div class="l">of consensus buys beat the S&amp;P 500 over ${esc(label)}</div></div>
      <div class="tile"><div class="v ${tone(a.avg_excess)}">${pct(a.avg_excess)}</div><div class="l">average result vs the S&amp;P 500 per buy (median ${pct(a.median_excess)})</div></div>
      <div class="tile"><div class="v">${pct(a.avg_return)}</div><div class="l">average stock return, vs ${pct(a.avg_spy)} for the S&amp;P 500</div></div>
      <div class="tile"><div class="v">${a.n}</div><div class="l">completed ${esc(label)} holds scored</div></div>
      ${st.top && st.top.n ? `<div class="tile top"><div class="v">${st.top.win_rate}%</div><div class="l">★ Top combo beat the S&amp;P 500 (${st.top.n} holds; average ${pct(st.top.avg_excess)}, median ${pct(st.top.median_excess)})</div></div>` : ""}`
      : `<div class="tile"><div class="l">No ${esc(label)} holds have finished yet.</div></div>`;
    const c = d.curve[h] || {};
    document.getElementById("bt-chart-note").textContent =
      `Equal amounts in every open consensus buy, each held ${label}; money not in a signal sits in the S&P 500 (${c.invested_pct ?? "—"}% of days had at least one open buy). No costs or taxes.`;
    if (c.dates) lineChart(document.getElementById("bt-chart"), c.dates, chartSeries(c));
    document.getElementById("bt-legend").innerHTML = `<span class="k1">Following every consensus</span>${c.top ? `<span class="k3">Top combo only (${c.top_invested_pct}% of days in a pick)</span>` : ""}<span class="k2">S&amp;P 500 (SPY)</span>`;
    document.getElementById("bt-mix").innerHTML = `<thead><tr><th>Signal type</th><th class="num">Signals</th><th class="num">Beat S&amp;P</th><th class="num">Avg vs S&amp;P</th><th class="num">Median vs S&amp;P</th><th class="num">Avg return</th><th class="num">S&amp;P avg</th></tr></thead><tbody>
      ${statRow("All consensus buys", st.all, true)}${statRow("★ Top combo: Congress + CEO/CFO/President", st.top, true)}${statRow("Cross-group (2+ groups agree)", st.cross)}${statRow("Same group (3+ people)", st.same)}
      ${st.mix.filter((x) => x.n >= 3).map((x) => statRow(`  ${x.label}`, x)).join("")}</tbody>`;
    const list = showAll ? d.signals : d.signals.slice(0, 60);
    document.getElementById("bt-sig-count").textContent = `${d.counts.priced} priced${d.counts.unpriced ? `, ${d.counts.unpriced} without price data` : ""}`;
    document.getElementById("bt-signals").innerHTML = `<thead><tr><th>Signal</th><th>Company</th><th>Who agreed</th>${d.horizons.map((x) => `<th class="num">${esc(x.label)}</th>`).join("")}</tr></thead><tbody>${list.map((s) => `<tr>
      <td class="nowrap">${fmtDate(s.date)}</td><td>${company(s)}</td>
      <td title="${esc((s.who || []).join("; "))}">${s.top ? `<span class="chip topc">★ Top combo</span> ` : ""}${groupChips(s.groups)} <span class="muted small">${s.actors} people</span></td>
      ${s.status === "ok" ? d.horizons.map((x) => cell(s.r[x.key])).join("") : `<td colspan="${d.horizons.length}" class="muted small">${s.status === "pending" ? "Buy happens next trading day" : "No price data (delisted or unlisted)"}</td>`}</tr>`).join("")}</tbody>`;
    const more = document.getElementById("bt-more");
    more.hidden = showAll || d.signals.length <= 60;
    more.onclick = () => { showAll = true; draw(); };
    const lv = d.live, ls = lv.stats[h]?.all || { n: 0 };
    document.getElementById("bt-live-note").textContent =
      `Logged since ${fmtDate(lv.started)}: ${lv.count} signal${lv.count === 1 ? "" : "s"}. Each is recorded the day it appears and never revised. ` +
      (ls.n ? `Completed ${label} holds: ${ls.n}, beat the S&P 500 ${ls.win_rate}% of the time, average ${pct(ls.avg_excess)} vs the S&P 500.` : `Results appear as each holding period ends.`) +
      ` ★ Top combo signals logged: ${lv.signals.filter((x) => x.top).length}` + (lv.stats[h]?.top?.n ? `; ${lv.stats[h].top.n} completed, ${lv.stats[h].top.win_rate}% beat the S&P 500.` : ".");
    document.getElementById("bt-live").innerHTML = lv.signals.length ? `<thead><tr><th>Signal</th><th>Company</th><th>Who agreed</th>${d.horizons.map((x) => `<th class="num">${esc(x.label)}</th>`).join("")}</tr></thead><tbody>${lv.signals.map((s) => `<tr>
      <td class="nowrap">${fmtDate(s.date)}</td><td>${company(s)}</td><td>${s.top ? `<span class="chip topc">★ Top combo</span> ` : ""}${groupChips(s.groups)} <span class="muted small">${s.actors} people</span></td>
      ${s.status === "ok" ? d.horizons.map((x) => cell(s.r[x.key])).join("") : `<td colspan="${d.horizons.length}" class="muted small">${s.status === "pending" ? "Buy happens next trading day" : "No price data"}</td>`}</tr>`).join("")}</tbody>` : "";
  };
  segmented("bt-h", (f) => { h = f; draw(); });
  draw();
  let rt; addEventListener("resize", () => { clearTimeout(rt); rt = setTimeout(() => { const c = d.curve[h]; if (c && c.dates && !document.getElementById("tab-track").hidden) lineChart(document.getElementById("bt-chart"), c.dates, chartSeries(c)); }, 150); });
  document.getElementById("t-track").addEventListener("click", () => requestAnimationFrame(() => { const c = d.curve[h]; if (c && c.dates) lineChart(document.getElementById("bt-chart"), c.dates, chartSeries(c)); }));
}

// ---------------------------------------------------------------- watchlist (forward-only)
function resultCell(r) {
  if (!r) return `<td class="num muted">—</td>`;
  const title = `Stock ${pct(r.ret)} vs S&P 500 ${pct(r.spy)}${r.done ? "" : " (so far)"}`;
  return `<td class="num ${r.done ? tone(r.ex) : "open"}" title="${esc(title)}">${pct(r.ex)}</td>`;
}
function renderWatchlist(d) {
  const table = document.getElementById("wl-table");
  if (!d) { table.innerHTML = `<tr><td class="muted">The watchlist is not available yet.</td></tr>`; return; }
  const since = d.entries.map((e) => e.since).sort()[0];
  const total = d.entries.reduce((n, e) => n + e.picks, 0);
  document.getElementById("wl-lede").textContent =
    `People and pairs chosen on ${fmtDate(since)}, scored only on what they buy from then on, against the S&P 500. ` +
    (total ? `${total} pick${total === 1 ? "" : "s"} logged so far.` : `No picks yet: the first appear as soon as a watched person or pair buys.`);
  let h = "3m";
  const draw = () => {
    table.innerHTML = `<thead><tr><th>Watching</th><th>Since</th><th class="num">Picks</th><th class="num">So far vs S&amp;P</th><th class="num">Completed</th><th class="num">Beat S&amp;P</th><th class="num">Avg vs S&amp;P</th><th class="num">Median</th><th></th></tr></thead><tbody>${d.entries.map((e, i) => {
      const st = e.stats[h] || { n: 0 }, sf = e.so_far;
      const picks = e.events.map((s) => `<tr><td class="nowrap">${fmtDate(s.date)}</td><td>${company(s)}</td><td class="small">${(s.who || []).map(esc).join("<br>")}</td>${s.status === "ok" ? d.horizons.map((x) => resultCell(s.r[x.key])).join("") : `<td colspan="${d.horizons.length}" class="muted small">${s.status === "pending" ? "Buy happens next trading day" : "No price data"}</td>`}</tr>`).join("");
      return `<tr>
        <td><b>${esc(e.label)}</b><span class="asset" style="white-space:normal;max-width:52ch">${esc(e.why || "")}</span></td>
        <td class="nowrap">${fmtDate(e.since)}</td><td class="num">${e.picks}</td>
        <td class="num ${tone(sf.avg)}">${sf.n ? `${pct(sf.avg)} <span class="muted small">(${sf.beating}/${sf.n} ahead)</span>` : "—"}</td>
        <td class="num">${st.n || 0}</td>
        <td class="num">${st.n ? st.win_rate + "%" : "—"}</td><td class="num ${tone(st.avg_excess)}">${st.n ? pct(st.avg_excess) : "—"}</td>
        <td class="num ${tone(st.median_excess)}">${st.n ? pct(st.median_excess) : "—"}</td>
        <td>${e.picks ? `<button class="expander" aria-expanded="false" aria-controls="wl-${i}">Picks</button>` : ""}</td></tr>
        ${e.picks ? `<tr class="detail" id="wl-${i}" hidden><td colspan="9"><div class="table-scroll"><table class="data mini"><thead><tr><th>Public</th><th>Company</th><th>Who</th>${d.horizons.map((x) => `<th class="num">${esc(x.label)}</th>`).join("")}</tr></thead><tbody>${picks}</tbody></table></div></td></tr>` : ""}`;
    }).join("")}</tbody>`;
    wireExpanders(table);
  };
  segmented("wl-h", (f) => { h = f; draw(); });
  draw();
}

// ---------------------------------------------------------------- UI plumbing
function segmented(id, onChange) {
  const group = document.getElementById(id);
  group.querySelectorAll("button").forEach((b) => b.addEventListener("click", () => {
    group.querySelectorAll("button").forEach((x) => x.setAttribute("aria-pressed", String(x === b)));
    onChange(b.dataset.f);
  }));
}

function setupTabs() {
  const tabs = [...document.querySelectorAll('[role="tab"]')];
  const show = (tab, push = true) => {
    tabs.forEach((t) => {
      const on = t === tab;
      t.setAttribute("aria-selected", String(on));
      document.getElementById(t.getAttribute("aria-controls")).hidden = !on;
    });
    if (push) history.replaceState(null, "", "#" + tab.id.slice(2));
  };
  tabs.forEach((t) => t.addEventListener("click", () => show(t)));
  const fromHash = () => {
    const t = tabs.find((x) => "#" + x.id.slice(2) === location.hash);
    if (t) show(t, false);
  };
  window.addEventListener("hashchange", fromHash);
  fromHash();
}

function setupTooltip() {
  const tip = document.getElementById("tip");
  const place = (x, y) => {
    const r = tip.getBoundingClientRect();
    tip.style.left = Math.min(x + 14, window.innerWidth - r.width - 8) + "px";
    tip.style.top = Math.min(y + 14, window.innerHeight - r.height - 8) + "px";
  };
  const open = (el, x, y) => { tip.innerHTML = el.dataset.tip; tip.hidden = false; place(x, y); };
  document.addEventListener("mouseover", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el) open(el, e.clientX, e.clientY); else tip.hidden = true;
  });
  document.addEventListener("mousemove", (e) => { if (!tip.hidden) place(e.clientX, e.clientY); });
  document.addEventListener("focusin", (e) => {
    const el = e.target.closest("[data-tip]");
    if (el) { const r = el.getBoundingClientRect(); open(el, r.left, r.bottom); } else tip.hidden = true;
  });
  document.addEventListener("focusout", () => { tip.hidden = true; });
  window.addEventListener("scroll", () => { tip.hidden = true; }, { passive: true });
}

(async function main() {
  setupTabs();
  setupTooltip();
  const [status, funds, congress, insiders, overlap, bt, wl] = await Promise.all(["status", "funds", "congress", "insiders", "overlap", "backtest", "watchlist"].map(load));
  renderStatus(status);
  renderOverlap(overlap);
  renderTrack(bt);
  renderWatchlist(wl);
  renderFunds(funds);
  renderCongress(congress);
  renderInsiders(insiders);
})();
