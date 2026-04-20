"""Build a self-contained HTML visualiser for a Prosperity log.

Accepts either:
  - a submission .log (JSON with submissionId / activitiesLog / logs / tradeHistory), or
  - a prosperity4bt backtester .log (three text sections: Sandbox / Activities / Trade History).

Usage:
    python3 make_visualiser.py <log> [-o visualiser.html]
"""

from __future__ import annotations

import argparse
import json
import re
from pathlib import Path


OSMIUM_ANCHOR = 10_000.0
OSMIUM_ANCHOR_WEIGHT = 0.1


def load_log(path: Path) -> dict:
    """Return a dict with keys: submissionId, activitiesLog, logs, tradeHistory.

    Auto-detects submission-JSON vs backtester-text format.
    """
    text = path.read_text()
    s = text.lstrip()
    if s.startswith("{"):
        return json.loads(text)

    # backtester three-section text format
    act_hdr = "Activities log:\n"
    trd_hdr = "Trade History:\n"
    i_act = text.index(act_hdr)
    i_trd = text.index(trd_hdr)

    sandbox_text = text[:i_act].split("\n", 1)[1] if text.startswith("Sandbox logs:\n") else text[:i_act]
    activities_text = text[i_act + len(act_hdr):i_trd].strip()
    trades_text = text[i_trd + len(trd_hdr):].strip()

    # Sandbox logs: pretty-printed JSON objects back-to-back
    decoder = json.JSONDecoder()
    logs = []
    cursor = sandbox_text.lstrip()
    while cursor:
        obj, idx = decoder.raw_decode(cursor)
        logs.append(obj)
        cursor = cursor[idx:].lstrip()

    # Trade History: array with trailing commas (invalid JSON) — strip them
    trades_clean = re.sub(r",(\s*[}\]])", r"\1", trades_text)
    trade_history = json.loads(trades_clean) if trades_clean else []

    return {
        "submissionId": f"backtester:{path.name}",
        "activitiesLog": activities_text,
        "logs": logs,
        "tradeHistory": trade_history,
    }


def compute_day_ranges(csv_text: str) -> list[dict]:
    """Return [{day: int, ts_lo: int, ts_hi: int}, ...] sorted by ts_lo."""
    lines = csv_text.strip().split("\n")[1:]
    bounds: dict[int, tuple[int, int]] = {}
    for line in lines:
        parts = line.split(";", 3)
        if len(parts) < 2:
            continue
        day = int(parts[0])
        ts = int(parts[1])
        lo, hi = bounds.get(day, (ts, ts))
        bounds[day] = (min(lo, ts), max(hi, ts))
    return [{"day": d, "ts_lo": lo, "ts_hi": hi}
            for d, (lo, hi) in sorted(bounds.items(), key=lambda kv: kv[1][0])]


def parse_activities_log(csv_text: str):
    header, *rows = csv_text.strip().split("\n")
    cols = header.split(";")
    idx = {c: i for i, c in enumerate(cols)}
    out: dict[str, dict[str, list]] = {}
    for row in rows:
        parts = row.split(";")
        product = parts[idx["product"]]
        rec = out.setdefault(product, {"ts": [], "mid": [], "bid1": [], "ask1": [], "pnl": []})

        def _num(i):
            v = parts[i]
            return float(v) if v != "" else None

        bid1 = _num(idx["bid_price_1"])
        ask1 = _num(idx["ask_price_1"])
        mid = _num(idx["mid_price"])
        # server writes mid=0 when the book is empty on both sides — treat as missing
        if mid == 0.0 and bid1 is None and ask1 is None:
            mid = None
        rec["ts"].append(int(parts[idx["timestamp"]]))
        rec["mid"].append(mid)
        rec["bid1"].append(bid1)
        rec["ask1"].append(ask1)
        rec["pnl"].append(_num(idx["profit_and_loss"]))
    return out


def parse_lambda_logs(logs: list[dict]):
    """Extract per-tick strategy state (EMA, FV, position)."""
    per: dict[str, dict[str, list]] = {}

    for entry in logs:
        ll = json.loads(entry["lambdaLog"])
        state_arr, _orders_arr, _conversions, trader_data_str, _stdout = ll
        ts, _td_prefix, _listings, _depths, _own_trades, _mkt_trades, positions, _obs = state_arr

        try:
            td = json.loads(trader_data_str) if trader_data_str else {}
        except Exception:
            td = {}

        ema = td.get("ema", {}) or {}
        root_base = td.get("root_base")

        for product in ("ASH_COATED_OSMIUM", "INTARIAN_PEPPER_ROOT"):
            rec = per.setdefault(product, {"ts": [], "ema": [], "fv": [], "position": []})
            rec["ts"].append(ts)
            rec["position"].append(positions.get(product, 0))

            if product == "ASH_COATED_OSMIUM":
                e = ema.get(product)
                rec["ema"].append(e)
                rec["fv"].append(
                    (1 - OSMIUM_ANCHOR_WEIGHT) * e + OSMIUM_ANCHOR_WEIGHT * OSMIUM_ANCHOR
                    if e is not None
                    else None
                )
            else:
                rec["ema"].append(None)
                rec["fv"].append(root_base + ts / 1000.0 if root_base is not None else None)

    return per


def parse_trade_history(trade_history: list[dict]):
    """Split trades into our buys, our sells, and bot-to-bot visible trades."""
    out: dict[str, dict[str, list]] = {}
    for t in trade_history:
        symbol = t["symbol"]
        rec = out.setdefault(
            symbol,
            {
                "buy_ts": [], "buy_px": [], "buy_qty": [],
                "sell_ts": [], "sell_px": [], "sell_qty": [],
                "bot_ts": [], "bot_px": [], "bot_qty": [],
            },
        )
        ts, px, qty = t["timestamp"], t["price"], t["quantity"]
        if t["buyer"] == "SUBMISSION":
            rec["buy_ts"].append(ts); rec["buy_px"].append(px); rec["buy_qty"].append(qty)
        elif t["seller"] == "SUBMISSION":
            rec["sell_ts"].append(ts); rec["sell_px"].append(px); rec["sell_qty"].append(qty)
        else:
            rec["bot_ts"].append(ts); rec["bot_px"].append(px); rec["bot_qty"].append(qty)
    return out


def build_product_payload(activities: dict, strategy: dict, trades: dict, product: str):
    a = activities.get(product, {})
    s = strategy.get(product, {})
    t = trades.get(product, {})
    return {
        "product": product,
        "ts": a.get("ts", []),
        "mid": a.get("mid", []),
        "bid1": a.get("bid1", []),
        "ask1": a.get("ask1", []),
        "pnl": a.get("pnl", []),
        "strat_ts": s.get("ts", []),
        "ema": s.get("ema", []),
        "fv": s.get("fv", []),
        "position": s.get("position", []),
        "buy_ts": t.get("buy_ts", []), "buy_px": t.get("buy_px", []), "buy_qty": t.get("buy_qty", []),
        "sell_ts": t.get("sell_ts", []), "sell_px": t.get("sell_px", []), "sell_qty": t.get("sell_qty", []),
        "bot_ts": t.get("bot_ts", []), "bot_px": t.get("bot_px", []), "bot_qty": t.get("bot_qty", []),
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Prosperity visualiser — __SOURCE_NAME__</title>
<script src="https://cdn.plot.ly/plotly-2.35.2.min.js"></script>
<style>
  :root {
    --bg: #0e1117; --panel: #161b22; --panel2: #1c222b; --border: #30363d;
    --text: #e6edf3; --dim: #8b949e; --accent: #2f81f7;
  }
  * { box-sizing: border-box; }
  body { font-family: -apple-system, "Segoe UI", Roboto, sans-serif; margin: 0;
         background: var(--bg); color: var(--text); }

  .topbar { display: flex; align-items: center; gap: 16px; padding: 10px 18px;
            border-bottom: 1px solid var(--border); background: var(--panel); }
  .topbar h1 { font-size: 15px; margin: 0; font-weight: 600; white-space: nowrap; }
  .topbar .meta { color: var(--dim); font-size: 12px; white-space: nowrap; overflow: hidden;
                  text-overflow: ellipsis; flex: 1; }
  .topbar .pnl { display: flex; gap: 14px; font-size: 12px; white-space: nowrap; }
  .topbar .pnl .k { color: var(--dim); }
  .topbar .pnl .v { color: var(--text); font-weight: 600; }
  .topbar .pnl .total .v { color: #2ea043; }

  .tabs { display: flex; gap: 0; border-bottom: 1px solid var(--border); background: var(--panel); }
  .tab { padding: 8px 18px; cursor: pointer; color: var(--dim);
         border-bottom: 2px solid transparent; user-select: none; font-size: 13px; }
  .tab.active { color: var(--text); border-bottom-color: var(--accent); }

  .toolbar { padding: 8px 16px; background: var(--panel); border-bottom: 1px solid var(--border);
             display: flex; flex-wrap: wrap; gap: 6px 14px; font-size: 12px; align-items: center; }
  .toolbar .sep { width: 1px; height: 20px; background: var(--border); margin: 0 4px; }
  .toolbar .grp { color: var(--dim); font-weight: 600; }
  .toolbar input[type=number] { background: var(--bg); color: var(--text);
      border: 1px solid var(--border); padding: 3px 6px; border-radius: 4px;
      width: 90px; font-size: 12px; font-family: ui-monospace, Menlo, monospace; }
  .toolbar input[type=number]:focus { outline: none; border-color: var(--accent); }
  .toolbar button { font-size: 12px; padding: 3px 8px; border-radius: 4px; background: var(--panel2);
                    color: var(--text); border: 1px solid var(--border); cursor: pointer;
                    font-family: ui-monospace, Menlo, monospace; }
  .toolbar button:hover { background: var(--border); }
  .toolbar button.primary { background: var(--accent); border-color: var(--accent); }
  .toolbar button.primary:hover { background: #1f6feb; }
  .toolbar .range-label { color: var(--dim); font-family: ui-monospace, Menlo, monospace; }
  .toolbar .range-label b { color: var(--text); }

  .toggles { padding: 6px 16px; background: var(--panel2); border-bottom: 1px solid var(--border);
             display: flex; flex-wrap: wrap; gap: 5px 10px; font-size: 12px; align-items: center; }
  .toggles .grp { color: var(--dim); font-weight: 600; font-size: 11px;
                  text-transform: uppercase; letter-spacing: .05em; }
  .toggles label { display: inline-flex; align-items: center; gap: 4px; cursor: pointer;
                   padding: 2px 6px; border-radius: 4px; border: 1px solid transparent;
                   user-select: none; }
  .toggles label:hover { background: rgba(255,255,255,.04); }
  .toggles label.off { opacity: 0.35; }
  .toggles label input { display: none; }
  .toggles label .sw { display: inline-block; width: 10px; height: 10px; border-radius: 2px; }

  .panel { display: none; }
  .panel.active { display: block; }
  .chart { height: calc(100vh - 142px); }

  .hint { color: var(--dim); font-size: 11px; }
</style>
</head>
<body>
<div class="topbar">
  <h1>Prosperity visualiser</h1>
  <span class="meta">__SOURCE_NAME__ · __SUBMISSION_ID__</span>
  <span class="pnl">
    <span><span class="k">osmium</span> <span class="v" id="pnl-osmium">…</span></span>
    <span><span class="k">root</span> <span class="v" id="pnl-root">…</span></span>
    <span class="total"><span class="k">total</span> <span class="v" id="pnl-total">…</span></span>
  </span>
</div>

<div class="tabs">
  <div class="tab active" data-target="tab-osmium">ASH_COATED_OSMIUM</div>
  <div class="tab" data-target="tab-root">INTARIAN_PEPPER_ROOT</div>
</div>

<div class="toolbar">
  <span class="grp">Range</span>
  <input type="number" id="ts-from" placeholder="from" step="1000">
  <span class="hint">→</span>
  <input type="number" id="ts-to" placeholder="to" step="1000">
  <button id="apply-range" class="primary">Apply</button>
  <span class="sep"></span>
  <span id="quick-buttons"></span>
  <button id="reset-range">Full</button>
  <span class="sep"></span>
  <span class="range-label">viewing: <b id="range-display">full</b></span>
  <span class="hint">· drag on chart to zoom · double-click to reset</span>
</div>

<div class="toggles" id="toggles"></div>

<div id="tab-osmium" class="panel active"><div id="chart-osmium" class="chart"></div></div>
<div id="tab-root"   class="panel"       ><div id="chart-root"   class="chart"></div></div>

<script>
const DATA = __DATA_JSON__;

const COLORS = {
  mid:  '#58a6ff', bid:  '#3fb950', ask:  '#f85149',
  ema:  '#e3b341', fv:   '#d29922',
  buy:  '#3fb950', sell: '#f85149', bot:  '#8b949e',
  pos:  '#bc8cff', pnl:  '#2ea043',
};

const TRACE_ORDER = ['mid','best bid','best ask','fair value','EMA (α=0.15)',
                     'our buys','our sells','bot trades','position','cum PnL'];

function last(arr) {
  for (let i = arr.length - 1; i >= 0; i--) if (arr[i] !== null && arr[i] !== undefined) return arr[i];
  return null;
}
function fmtPnl(v) { return v === null ? '—' : v.toLocaleString(undefined, { maximumFractionDigits: 0 }); }
function fmtTs(v)  { if (v === null || v === undefined) return '—';
                     return Math.round(v).toLocaleString(); }

function buildTraces(p, showEma) {
  const traces = [
    { name: 'mid',      x: p.ts, y: p.mid,  type: 'scattergl', mode: 'lines',
      line: { color: COLORS.mid, width: 1.5 } },
    { name: 'best bid', x: p.ts, y: p.bid1, type: 'scattergl', mode: 'lines',
      line: { color: COLORS.bid, width: 1, dash: 'dot' }, opacity: 0.55 },
    { name: 'best ask', x: p.ts, y: p.ask1, type: 'scattergl', mode: 'lines',
      line: { color: COLORS.ask, width: 1, dash: 'dot' }, opacity: 0.55 },
    { name: 'fair value', x: p.strat_ts, y: p.fv, type: 'scattergl', mode: 'lines',
      line: { color: COLORS.fv, width: 2 } },
  ];
  if (showEma) {
    traces.push({ name: 'EMA (α=0.15)', x: p.strat_ts, y: p.ema, type: 'scattergl', mode: 'lines',
      line: { color: COLORS.ema, width: 1.5, dash: 'dash' } });
  } else {
    traces.push({ name: 'EMA (α=0.15)', x: [], y: [], type: 'scattergl', mode: 'lines',
      line: { color: COLORS.ema, width: 1.5, dash: 'dash' }, visible: 'legendonly' });
  }
  traces.push(
    { name: 'our buys',  x: p.buy_ts,  y: p.buy_px,  customdata: p.buy_qty,
      type: 'scattergl', mode: 'markers',
      marker: { color: COLORS.buy, symbol: 'triangle-up', size: 9, line: { color: '#0e1117', width: 0.6 } },
      hovertemplate: 'ts %{x}<br>BUY %{y} × %{customdata}<extra></extra>' },
    { name: 'our sells', x: p.sell_ts, y: p.sell_px, customdata: p.sell_qty,
      type: 'scattergl', mode: 'markers',
      marker: { color: COLORS.sell, symbol: 'triangle-down', size: 9, line: { color: '#0e1117', width: 0.6 } },
      hovertemplate: 'ts %{x}<br>SELL %{y} × %{customdata}<extra></extra>' },
    { name: 'bot trades', x: p.bot_ts, y: p.bot_px, customdata: p.bot_qty,
      type: 'scattergl', mode: 'markers',
      marker: { color: COLORS.bot, symbol: 'circle-open', size: 7, line: { width: 1.2 } },
      hovertemplate: 'ts %{x}<br>bot %{y} × %{customdata}<extra></extra>' },
    { name: 'position',  x: p.strat_ts, y: p.position, type: 'scattergl', mode: 'lines',
      line: { color: COLORS.pos, width: 1.5 }, xaxis: 'x2', yaxis: 'y2' },
    { name: 'cum PnL',   x: p.ts, y: p.pnl, type: 'scattergl', mode: 'lines',
      line: { color: COLORS.pnl, width: 2 }, xaxis: 'x2', yaxis: 'y3' },
  );
  return traces;
}

function buildLayout() {
  return {
    paper_bgcolor: '#0e1117', plot_bgcolor: '#0e1117',
    font: { color: '#e6edf3' },
    margin: { t: 16, l: 60, r: 60, b: 40 },
    hovermode: 'x unified',
    showlegend: false,
    dragmode: 'zoom',
    xaxis:  { anchor: 'y',  gridcolor: '#30363d', zerolinecolor: '#30363d', domain: [0,1] },
    xaxis2: { anchor: 'y2', gridcolor: '#30363d', zerolinecolor: '#30363d', domain: [0,1],
              matches: 'x', title: 'timestamp' },
    yaxis:  { title: 'price',    gridcolor: '#30363d', zerolinecolor: '#30363d', domain: [0.42, 1] },
    yaxis2: { title: 'position', gridcolor: '#30363d', zerolinecolor: '#30363d', domain: [0, 0.38] },
    yaxis3: { title: 'cum PnL', overlaying: 'y2', side: 'right', showgrid: false, zeroline: false },
  };
}

// ── Build both charts ─────────────────────────────────────────────────────
const tracesOsm  = buildTraces(DATA.ASH_COATED_OSMIUM,    true);
const tracesRoot = buildTraces(DATA.INTARIAN_PEPPER_ROOT, false);
Plotly.newPlot('chart-osmium', tracesOsm,  buildLayout(), { responsive: true, displaylogo: false });
Plotly.newPlot('chart-root',   tracesRoot, buildLayout(), { responsive: true, displaylogo: false });

// ── Trace toggles (shared: apply to both charts at once) ──────────────────
const togglesEl = document.getElementById('toggles');

function nameToIdx(traces, name) { return traces.findIndex(t => t.name === name); }

function setTraceVisible(name, visible) {
  const v = visible ? true : 'legendonly';
  const io = nameToIdx(tracesOsm, name);
  const ir = nameToIdx(tracesRoot, name);
  if (io >= 0) Plotly.restyle('chart-osmium', { visible: v }, [io]);
  if (ir >= 0) Plotly.restyle('chart-root',   { visible: v }, [ir]);
}

function addToggle(name) {
  const t = tracesOsm[nameToIdx(tracesOsm, name)] || tracesRoot[nameToIdx(tracesRoot, name)];
  const color = (t?.line?.color) || (t?.marker?.color) || '#8b949e';
  const label = document.createElement('label');
  label.dataset.name = name;
  label.innerHTML = `<input type=checkbox checked><span class=sw style="background:${color}"></span><span>${name}</span>`;
  label.querySelector('input').addEventListener('change', (e) => {
    setTraceVisible(name, e.target.checked);
    label.classList.toggle('off', !e.target.checked);
  });
  togglesEl.append(label);
}

function addGroupLabel(txt) {
  const s = document.createElement('span'); s.className = 'grp'; s.textContent = txt;
  togglesEl.append(s);
}
function addSep() {
  const s = document.createElement('span'); s.className = 'sep';
  s.style.cssText = 'width:1px;height:16px;background:var(--border);margin:0 4px;';
  togglesEl.append(s);
}

addGroupLabel('Price');
['mid','best bid','best ask','fair value','EMA (α=0.15)'].forEach(addToggle);
addSep();
addGroupLabel('Fills');
['our buys','our sells','bot trades'].forEach(addToggle);
addSep();
addGroupLabel('Lower');
['position','cum PnL'].forEach(addToggle);
addSep();
const allBtn = document.createElement('button');  allBtn.textContent = 'All';
const noneBtn = document.createElement('button'); noneBtn.textContent = 'None';
allBtn.style.cssText = noneBtn.style.cssText = 'font-size:11px;padding:2px 8px;border-radius:4px;background:#21262d;color:var(--text);border:1px solid var(--border);cursor:pointer;';
allBtn.addEventListener('click', () => togglesEl.querySelectorAll('input[type=checkbox]').forEach(cb => { if (!cb.checked) { cb.checked = true; cb.dispatchEvent(new Event('change')); } }));
noneBtn.addEventListener('click', () => togglesEl.querySelectorAll('input[type=checkbox]').forEach(cb => { if (cb.checked) { cb.checked = false; cb.dispatchEvent(new Event('change')); } }));
togglesEl.append(allBtn, noneBtn);

// ── Time-range controls ───────────────────────────────────────────────────
const fromInput = document.getElementById('ts-from');
const toInput   = document.getElementById('ts-to');
const rangeDisplay = document.getElementById('range-display');
let currentRange = null;   // null = full (autorange)
let syncing = false;       // prevent relayout-loop between charts

function applyRange(lo, hi) {
  if (lo === null || hi === null) return resetRange();
  lo = Math.max(0, Math.min(lo, hi));
  hi = Math.max(lo, hi);
  currentRange = [lo, hi];
  syncing = true;
  const upd = { 'xaxis.range': [lo, hi] };
  Plotly.relayout('chart-osmium', upd);
  Plotly.relayout('chart-root',   upd);
  syncing = false;
  reflectRange();
}
function resetRange() {
  currentRange = null;
  syncing = true;
  const upd = { 'xaxis.autorange': true };
  Plotly.relayout('chart-osmium', upd);
  Plotly.relayout('chart-root',   upd);
  syncing = false;
  reflectRange();
}
function reflectRange() {
  if (currentRange === null) {
    fromInput.value = ''; toInput.value = '';
    rangeDisplay.innerHTML = '<b>full</b>';
  } else {
    fromInput.value = Math.round(currentRange[0]);
    toInput.value   = Math.round(currentRange[1]);
    rangeDisplay.innerHTML = `<b>${fmtTs(currentRange[0])}</b> → <b>${fmtTs(currentRange[1])}</b>  (${fmtTs(currentRange[1] - currentRange[0])} ticks)`;
  }
}

document.getElementById('apply-range').addEventListener('click', () => {
  const lo = fromInput.value === '' ? null : Number(fromInput.value);
  const hi = toInput.value   === '' ? null : Number(toInput.value);
  applyRange(lo, hi);
});
[fromInput, toInput].forEach(el => el.addEventListener('keydown', e => { if (e.key === 'Enter') document.getElementById('apply-range').click(); }));

document.getElementById('reset-range').addEventListener('click', resetRange);

// Build quick-range buttons from day boundaries + equal segments.
(function buildQuickButtons() {
  const host = document.getElementById('quick-buttons');
  const days = DATA.day_ranges || [];
  const tsMax = DATA.ts_max || 1000000;
  const tsMin = DATA.ts_min || 0;

  function fmt(n) {
    if (n >= 1000000) return (n / 1000000).toFixed(n % 1000000 === 0 ? 0 : 1) + 'M';
    if (n >= 1000)    return Math.round(n / 1000) + 'k';
    return String(n);
  }
  function btn(label, lo, hi) {
    const b = document.createElement('button');
    b.textContent = label;
    b.addEventListener('click', () => applyRange(lo, hi));
    host.appendChild(b);
  }
  if (days.length > 1) {
    days.forEach(d => btn('day ' + d.day, d.ts_lo, d.ts_hi));
  } else {
    const span = tsMax - tsMin;
    const step = Math.max(1, Math.round(span / 4 / 1000) * 1000);  // quarters, rounded to 1k
    for (let i = 0; i < 4; i++) {
      const lo = tsMin + i * step;
      const hi = (i === 3) ? tsMax : tsMin + (i + 1) * step;
      btn(fmt(lo) + '–' + fmt(hi), lo, hi);
    }
  }
})();

// When the user drags on a chart, reflect the new range and mirror to the other chart.
function onRelayout(sourceId, otherId) {
  return (ev) => {
    if (syncing) return;
    if (ev['xaxis.autorange']) {
      currentRange = null;
      syncing = true; Plotly.relayout(otherId, { 'xaxis.autorange': true }); syncing = false;
      reflectRange();
    } else if ('xaxis.range[0]' in ev && 'xaxis.range[1]' in ev) {
      currentRange = [ev['xaxis.range[0]'], ev['xaxis.range[1]']];
      syncing = true; Plotly.relayout(otherId, { 'xaxis.range': currentRange }); syncing = false;
      reflectRange();
    } else if (ev['xaxis.range']) {
      currentRange = ev['xaxis.range'].slice();
      reflectRange();
    }
  };
}
document.getElementById('chart-osmium').on('plotly_relayout', onRelayout('chart-osmium','chart-root'));
document.getElementById('chart-root'  ).on('plotly_relayout', onRelayout('chart-root','chart-osmium'));

// ── Tab switcher ──────────────────────────────────────────────────────────
for (const tab of document.querySelectorAll('.tab')) {
  tab.addEventListener('click', () => {
    document.querySelectorAll('.tab').forEach(t => t.classList.remove('active'));
    document.querySelectorAll('.panel').forEach(p => p.classList.remove('active'));
    tab.classList.add('active');
    document.getElementById(tab.dataset.target).classList.add('active');
    window.dispatchEvent(new Event('resize'));
  });
}

// ── PnL header ────────────────────────────────────────────────────────────
document.getElementById('pnl-osmium').textContent = fmtPnl(last(DATA.ASH_COATED_OSMIUM.pnl));
document.getElementById('pnl-root').textContent   = fmtPnl(last(DATA.INTARIAN_PEPPER_ROOT.pnl));
const total = (last(DATA.ASH_COATED_OSMIUM.pnl) || 0) + (last(DATA.INTARIAN_PEPPER_ROOT.pnl) || 0);
document.getElementById('pnl-total').textContent = fmtPnl(total);

reflectRange();
</script>
</body>
</html>
"""


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("log", help="Prosperity submission .log file (JSON)")
    ap.add_argument("-o", "--out", default=None, help="output HTML path (default: <log>.html)")
    args = ap.parse_args()

    log_path = Path(args.log)
    out_path = Path(args.out) if args.out else log_path.with_suffix(".html")

    data = load_log(log_path)

    activities = parse_activities_log(data["activitiesLog"])
    strategy = parse_lambda_logs(data["logs"])
    trades = parse_trade_history(data.get("tradeHistory", []))
    day_ranges = compute_day_ranges(data["activitiesLog"])
    ts_min = day_ranges[0]["ts_lo"] if day_ranges else 0
    ts_max = day_ranges[-1]["ts_hi"] if day_ranges else 1_000_000

    payload = {
        "ASH_COATED_OSMIUM": build_product_payload(activities, strategy, trades, "ASH_COATED_OSMIUM"),
        "INTARIAN_PEPPER_ROOT": build_product_payload(activities, strategy, trades, "INTARIAN_PEPPER_ROOT"),
        "day_ranges": day_ranges,
        "ts_min": ts_min,
        "ts_max": ts_max,
    }

    data_json = json.dumps(payload, separators=(",", ":"), default=lambda v: None if v != v else v)

    html = (HTML_TEMPLATE
            .replace("__SOURCE_NAME__", log_path.name)
            .replace("__SUBMISSION_ID__", data.get("submissionId", ""))
            .replace("__DATA_JSON__", data_json))
    out_path.write_text(html)
    size_mb = out_path.stat().st_size / 1e6
    n_bot_osm = len(payload["ASH_COATED_OSMIUM"]["bot_ts"])
    n_bot_root = len(payload["INTARIAN_PEPPER_ROOT"]["bot_ts"])
    print(f"wrote {out_path} ({size_mb:.2f} MB) · bot trades: osm={n_bot_osm} root={n_bot_root}")


if __name__ == "__main__":
    main()
