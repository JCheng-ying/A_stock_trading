#!/usr/bin/env python3
"""生成一个自包含的静态网页（index.html），把 daily_scan.py 扫描到的数据渲染成
朋友能直接打开看的网站——不需要服务器、不需要 Streamlit，纯静态 HTML+CSS+JS，
数据直接以 JSON 形式打包进页面里，配合 GitHub Pages 用。

用法：
    python daily_scan.py       # 先扫描，更新本地数据库
    python generate_site.py    # 再根据数据库最新内容生成 index.html
    git add -A && git commit -m "更新每日数据" && git push   # 推到 GitHub，Pages 自动更新

每天的完整流程见 README.md 的"每天怎么发布"一节。
"""

from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

from astock_toolkit import config, data_source as ds, db, long_cycle as lc, theme_scanner as ts

OUT_PATH = "index.html"

STATUS_LABEL = {
    "watching": "观察中",
    "buy_signal": "回调至买点区间",
    "expired": "观察期结束",
}

TEMPLATE = """<!doctype html>
<html lang="zh">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>A股底部首板看板</title>
<style>
  :root {
    --bg: #0d1117; --panel: #161b22; --border: #30363d;
    --text: #e6edf3; --dim: #8b949e; --accent: #58a6ff;
    --green: #3fb950; --yellow: #d29922; --red: #f85149;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0; background: var(--bg); color: var(--text);
    font-family: -apple-system, "PingFang SC", "Microsoft YaHei", system-ui, sans-serif;
    line-height: 1.55;
  }
  .wrap { max-width: 1100px; margin: 0 auto; padding: 32px 20px 80px; }
  h1 { font-size: 26px; margin: 0 0 6px; }
  h3 { font-size: 15px; margin: 24px 0 10px; }
  h2 { font-size: 18px; margin: 36px 0 12px; border-left: 4px solid var(--accent); padding-left: 10px; }
  .meta { color: var(--dim); font-size: 13px; margin-bottom: 24px; }
  .stat-row { display: flex; flex-wrap: wrap; gap: 12px; margin: 16px 0 28px; }
  .stat {
    background: var(--panel); border: 1px solid var(--border); border-radius: 8px;
    padding: 12px 18px; min-width: 140px;
  }
  .stat .label { font-size: 12px; color: var(--dim); }
  .stat .value { font-size: 20px; font-weight: 600; margin-top: 2px; }
  table { width: 100%; border-collapse: collapse; font-size: 13.5px; }
  th, td {
    text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border);
    white-space: nowrap;
  }
  th { color: var(--dim); font-weight: 500; position: sticky; top: 0; background: var(--panel); }
  td.note, th.note { white-space: normal; min-width: 260px; }
  tr:hover td { background: #1c2129; }
  [hidden] { display: none !important; }
  .nav {
    display: flex; gap: 4px; overflow-x: auto; white-space: nowrap; position: sticky; top: 0; z-index: 20;
    background: var(--bg); border-bottom: 1px solid var(--border); margin: 10px 0 18px; padding: 6px 0;
  }
  .nav { scrollbar-width: none; }
  .nav::-webkit-scrollbar { display: none; }
  .nav a { color: var(--dim); text-decoration: none; padding: 6px 14px; border-radius: 6px; font-size: 14px; }
  .nav a:hover { color: var(--text); }
  .nav a.active { color: var(--accent); background: var(--panel); }
  .subbar { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; margin: 4px 0 14px; }
  .subbar .btn { margin: 0 0 0 auto; }
  .subtab {
    background: none; color: var(--dim); border: 1px solid var(--border); border-radius: 999px;
    padding: 5px 14px; font-size: 13px; cursor: pointer;
  }
  .subtab.active { color: var(--accent); border-color: var(--accent); }
  .cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(290px, 1fr)); gap: 14px; }
  .card {
    display: flex; flex-direction: column; gap: 10px; text-decoration: none; color: var(--text);
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px; padding: 18px 20px;
  }
  .card:hover { border-color: var(--accent); }
  .card .title { font-size: 17px; font-weight: 600; }
  .card .desc { color: var(--dim); font-size: 13px; }
  .card .nums { display: flex; flex-wrap: wrap; gap: 8px 22px; }
  .card .num .label { font-size: 12px; color: var(--dim); }
  .card .num .value { font-size: 19px; font-weight: 600; }
  .card .foot { display: flex; justify-content: space-between; gap: 8px; font-size: 12px; color: var(--dim); margin-top: auto; }
  .card .go { color: var(--accent); white-space: nowrap; }
  .table-scroll {
    max-height: 72vh; overflow: auto; border: 1px solid var(--border); border-radius: 8px;
    background: var(--panel);
  }
  .empty { color: var(--dim); padding: 16px; font-size: 13.5px; }
  .badge {
    display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 12px;
  }
  .badge.watching { background: #1f6feb33; color: var(--accent); }
  th.sortable { cursor: pointer; user-select: none; }
  th.sortable:hover { color: var(--accent, #58a6ff); }
  .badge.stage-发酵 { background: #f8514933; color: var(--red); }
  .badge.stage-高潮 { background: #d2992233; color: #d29922; }
  .badge.stage-分歧 { background: #a371f733; color: #a371f7; }
  .badge.stage-退潮 { background: #3fb95033; color: var(--green); }
  .badge.stage-萌芽, .badge.stage-冰点, .badge.stage-混沌轮动, .badge.stage-主线上升 { background: #1f6feb33; color: var(--accent); }
  .warn-row { display: flex; flex-wrap: wrap; gap: 8px; margin: -12px 0 18px; }
  .warn-tag { background: #d2992222; color: #d29922; border: 1px solid #d2992255; border-radius: 6px; padding: 2px 10px; font-size: 12.5px; }
  .badge.lc-启动迹象 { background: #f8514933; color: var(--red); }
  .badge.lc-有苗头 { background: #d2992233; color: #d29922; }
  .badge.lc-沉寂 { background: #1f6feb33; color: var(--accent); }
  .badge.lc-已拉升, .badge.lc-近期暴涨, .badge.lc-高位未深跌, .badge.lc-无暴涨史 { background: #8b949e33; color: var(--dim); }
  .badge.buy_signal { background: #3fb95033; color: var(--green); }
  .badge.expired { background: #8b949e33; color: var(--dim); }
  select {
    background: var(--panel); color: var(--text); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 10px; font-size: 13px; margin-bottom: 10px;
  }
  .btn {
    background: var(--panel); color: var(--accent); border: 1px solid var(--border);
    border-radius: 6px; padding: 6px 14px; font-size: 13px; cursor: pointer;
    margin: 6px 0 16px;
  }
  .btn:hover { background: #1c2129; }
  /* A股习惯：涨（+）用红色，跌（-）用绿色，跟欧美惯例相反 */
  .pct-pos { color: var(--red); }
  .pct-neg { color: var(--green); }
  footer { color: var(--dim); font-size: 12px; margin-top: 48px; }
  tr.clickable { cursor: pointer; }
  .modal-overlay {
    display: none; position: fixed; inset: 0; background: #000000aa;
    z-index: 100; align-items: center; justify-content: center; padding: 20px;
  }
  .modal-overlay.open { display: flex; }
  .modal-box {
    background: var(--panel); border: 1px solid var(--border); border-radius: 10px;
    padding: 20px; max-width: 1060px; width: 100%; max-height: 90vh; overflow-y: auto;
  }
  .modal-columns { display: flex; gap: 16px; align-items: flex-start; }
  .modal-left { flex: 0 0 380px; min-width: 0; }
  .modal-right { flex: 1 1 auto; min-width: 0; }
  @media (max-width: 860px) {
    .modal-columns { flex-direction: column; }
    .modal-left { flex: none; width: 100%; }
    .modal-right { width: 100%; }
  }
  .modal-box h3 { margin: 0 0 4px; font-size: 17px; }
  .modal-box .modal-sub { color: var(--dim); font-size: 12.5px; margin-bottom: 14px; }
  .modal-close {
    float: right; background: none; border: none; color: var(--dim); font-size: 20px;
    cursor: pointer; line-height: 1;
  }
  .modal-close:hover { color: var(--text); }
  .chart-legend { display: flex; gap: 16px; font-size: 12px; color: var(--dim); margin-top: 8px; }
  .chart-legend span.dot { display: inline-block; width: 9px; height: 9px; border-radius: 2px; margin-right: 4px; }
  .chart-tabs { display: flex; gap: 8px; margin-bottom: 10px; }
  .chart-tab {
    background: var(--bg); color: var(--dim); border: 1px solid var(--border);
    border-radius: 6px; padding: 4px 12px; font-size: 12.5px; cursor: pointer;
  }
  .chart-tab.active { color: var(--accent); border-color: var(--accent); }
  .quote-panel {
    display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px;
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px;
    font-size: 12.5px;
  }
  .quote-book table { width: 100%; border-collapse: collapse; font-size: 12px; }
  .quote-book td { padding: 1px 4px; white-space: nowrap; }
  .quote-book td.lbl { color: var(--dim); }
  .quote-book td.vol { color: var(--dim); text-align: right; }
  .quote-stats { display: grid; grid-template-columns: repeat(2, 1fr); gap: 3px 10px; align-content: start; }
  .quote-stats .qs { display: flex; justify-content: space-between; gap: 6px; white-space: nowrap; }
  .quote-stats .qs .lbl { color: var(--dim); }
  .fund-panel {
    display: flex; flex-direction: column; gap: 10px; margin-bottom: 14px;
    background: var(--bg); border: 1px solid var(--border); border-radius: 8px; padding: 10px 12px;
    font-size: 12.5px;
  }
  .fund-stats { display: grid; grid-template-columns: repeat(2, 1fr); gap: 3px 10px; align-content: start; }
  .fund-stats .qs { display: flex; justify-content: space-between; gap: 6px; white-space: nowrap; }
  .fund-stats .qs .lbl { color: var(--dim); }
  .fund-trend-title { font-size: 11px; color: var(--dim); margin-bottom: 4px; }
  @media (max-width: 380px) {
    .quote-stats, .fund-stats { grid-template-columns: 1fr; }
  }
</style>
</head>
<body>
<div class="wrap">
  <h1>📈 A股底部首板看板</h1>
  <nav class="nav" id="nav">
    <a href="#home" data-page="home">首页</a>
    <a href="#pool1" data-page="pool1">🎯 底部首板</a>
    <a href="#pool2" data-page="pool2">🔍 放量突破</a>
    <a href="#theme" data-page="theme">🔥 题材短线</a>
    <a href="#backtest" data-page="backtest">🧪 历史回测</a>
  </nav>

  <section class="page" data-page="home">
    <div class="meta">点一个板块看完整内容。每个板块里的下载按钮，下载的就是当前看到的那张表。</div>
    <div class="cards" id="home-cards"></div>
  </section>

  <section class="page" data-page="pool1" hidden>
    <h2>🎯 股票池一：底部首板</h2>
    <div class="meta" id="meta"></div>
    <div class="stat-row" id="stats"></div>
    <div class="subbar"></div>
    <div class="view" data-view="buy" data-label="重点关注（回调至买点）">
      <div id="buy-table"></div>
    </div>
    <div class="view" data-view="new" data-label="本次扫描新增">
      <div class="meta" id="new-heading"></div>
      <div id="new-table"></div>
    </div>
    <div class="view" data-view="board" data-label="板块热门度">
      <div id="board-table"></div>
    </div>
    <div class="view" data-view="all" data-label="完整信号记录">
      <select id="status-filter"></select>
      <div id="all-table"></div>
    </div>
  </section>

  <section class="page" data-page="pool2" hidden>
    <h2>🔍 股票池二：地量后放量突破</h2>
    <div class="meta" id="vs-meta"></div>
    <div class="subbar"></div>
    <div class="view" data-view="list" data-label="放量突破名单">
      <div id="vs-table"></div>
    </div>
  </section>

  <section class="page" data-page="theme" hidden>
    <h2>🔥 股票池三：题材短线</h2>
    <div class="meta" id="theme-meta"></div>
    <div class="stat-row" id="theme-stats"></div>
    <div class="warn-row" id="theme-warn"></div>
    <div class="subbar"></div>
    <div class="view" data-view="stocks" data-label="今日涨停个股榜">
      <div class="meta" id="theme-stock-meta"></div>
      <div class="meta" id="theme-bt-note"></div>
      <div id="theme-stock-table"></div>
    </div>
    <div class="view" data-view="concept" data-label="概念题材热度">
      <div class="meta" id="concept-table-meta"></div>
      <div id="concept-table"></div>
    </div>
    <div class="view" data-view="industry" data-label="行业热度">
      <div class="meta" id="theme-table-meta"></div>
      <div id="theme-table"></div>
    </div>
    <div class="view" data-view="sentiment" data-label="市场情绪记录">
      <div class="meta">情绪只做“闸门”提示，不参与个股打分。</div>
      <div id="sentiment-table"></div>
    </div>
  </section>

  <section class="page" data-page="backtest" hidden>
    <h2>🧪 题材短线：历史回测与权重校准</h2>
    <div class="meta" id="bt-meta"></div>
    <p id="bt-conclusion"></p>
    <div class="stat-row" id="bt-stats"></div>
    <div class="subbar"></div>
    <div class="view" data-view="factor" data-label="各因子有没有用">
      <div class="meta" id="bt-factor-meta"></div>
      <div id="bt-factor-table"></div>
    </div>
    <div class="view" data-view="weight" data-label="权重方案对比">
      <div class="meta">只看没参与定权重的检验段。</div>
      <div id="bt-weight-table"></div>
    </div>
    <div class="view" data-view="bucket" data-label="分组统计">
      <select id="bt-dim"></select>
      <div id="bt-bucket-table"></div>
    </div>
    <div class="meta" id="bt-limits" style="margin-top:20px"></div>
  </section>

  <footer>纯决策辅助，不构成投资建议，买卖操作请自行判断。数据来源 AKShare，每日更新。</footer>
</div>

<div class="modal-overlay" id="chart-modal">
  <div class="modal-box">
    <button class="modal-close" id="chart-modal-close">✕</button>
    <h3 id="chart-title"></h3>
    <div class="modal-sub" id="chart-sub"></div>
    <div class="modal-columns">
      <div class="modal-left">
        <div id="quote-panel"></div>
        <div id="fundamentals-panel"></div>
      </div>
      <div class="modal-right">
        <div class="chart-tabs">
          <button class="chart-tab active" id="tab-daily">日K线</button>
          <button class="chart-tab" id="tab-intraday">今日分时</button>
          <button class="chart-tab" id="tab-month">月K</button>
          <button class="chart-tab" id="tab-quarter">季K</button>
          <button class="chart-tab" id="tab-year">年K</button>
        </div>
        <div id="chart-container"></div>
        <div class="chart-legend" id="chart-legend-daily">
          <span><span class="dot" style="background:var(--red)"></span>收盘价高于开盘价（阳线）</span>
          <span><span class="dot" style="background:var(--green)"></span>收盘价低于开盘价（阴线）</span>
          <span><span class="dot" style="background:var(--accent)"></span>信号触发日</span>
        </div>
        <div class="chart-legend" id="chart-legend-long" style="display:none">
          <span><span class="dot" style="background:var(--red)"></span>阳线</span>
          <span><span class="dot" style="background:var(--green)"></span>阴线</span>
          <span><span class="dot" style="background:#d29922"></span><span id="chart-ma-name"></span></span>
          <span><span class="dot" style="background:var(--accent)"></span>上一轮见顶</span>
        </div>
        <div class="chart-legend" id="chart-legend-intraday" style="display:none">
          <span><span class="dot" style="background:var(--red)"></span>现价高于昨收</span>
          <span><span class="dot" style="background:var(--green)"></span>现价低于昨收</span>
          <span><span class="dot" style="background:var(--dim)"></span>昨收参考线</span>
        </div>
      </div>
    </div>
  </div>
</div>

<script>
const DATA = __DATA_JSON__;
const STATUS_LABEL = { watching: "观察中", buy_signal: "回调至买点区间", expired: "观察期结束" };

function el(tag, attrs, children) {
  const e = document.createElement(tag);
  if (attrs) for (const k in attrs) {
    if (k === "class") e.className = attrs[k];
    else if (k === "html") e.innerHTML = attrs[k];
    else e.setAttribute(k, attrs[k]);
  }
  (children || []).forEach(c => e.appendChild(c));
  return e;
}
function text(tag, s, attrs) { return el(tag, attrs, [document.createTextNode(s == null ? "" : s)]); }

// 表格渲染 + 点表头排序：第一次点某列 = 由高到低，再点同一列 = 由低到高；点"代码"
// 这列恢复原始顺序。空值永远排在最后。onRowClick 收到的 rows 是当前排序后的数组，
// 所以弹窗里滚轮切换上/下一只，顺序跟表格眼前看到的一致。
// 列的排序值：优先用 c.sort(row)，没有就用 row[c.key]；两个都没有的列点不动。
function renderTable(container, rows, columns, onRowClick) {
  container.innerHTML = "";
  container.currentRows = rows || [];
  if (!rows || rows.length === 0) {
    container.appendChild(el("div", { class: "empty" }, [document.createTextNode("暂无数据。")]));
    return;
  }
  const sortValue = (c, row) => c.sort ? c.sort(row) : (c.key ? row[c.key] : null);
  const isSortable = c => !!(c.sort || c.key);
  let sortCol = null, sortDir = "desc";
  const scroll = el("div", { class: "table-scroll" });
  const table = el("table");
  const thead = el("thead");
  const headRow = el("tr");
  const ths = columns.map(c => {
    const attrs = {};
    if (c.cls) attrs.class = c.cls;
    const th = text("th", c.label, attrs);
    if (isSortable(c)) {
      th.classList.add("sortable");
      th.title = c.key === "code" ? "点击恢复原始顺序" : "点击排序（第一次由高到低，再点反过来）";
      th.addEventListener("click", () => {
        if (c.key === "code") { sortCol = null; }
        else if (sortCol === c) { sortDir = sortDir === "desc" ? "asc" : "desc"; }
        else { sortCol = c; sortDir = "desc"; }
        draw();
      });
    }
    headRow.appendChild(th);
    return th;
  });
  thead.appendChild(headRow);
  table.appendChild(thead);
  const tbody = el("tbody");
  table.appendChild(tbody);
  scroll.appendChild(table);
  container.appendChild(scroll);

  function draw() {
    let view = rows;
    if (sortCol) {
      const dir = sortDir === "desc" ? -1 : 1;
      const isEmpty = v => v == null || v === "" || (typeof v === "number" && isNaN(v));
      view = rows.slice().sort((a, b) => {
        const va = sortValue(sortCol, a), vb = sortValue(sortCol, b);
        if (isEmpty(va) && isEmpty(vb)) return 0;
        if (isEmpty(va)) return 1;
        if (isEmpty(vb)) return -1;
        if (typeof va === "number" && typeof vb === "number") return (va - vb) * dir;
        return String(va).localeCompare(String(vb)) * dir;
      });
    }
    ths.forEach((th, i) => {
      th.textContent = columns[i].label + (columns[i] === sortCol ? (sortDir === "desc" ? " ▼" : " ▲") : "");
    });
    container.currentRows = view;
    tbody.innerHTML = "";
    view.forEach((row, index) => {
      const tr = el("tr", onRowClick ? { class: "clickable", title: "点击查看K线图（弹窗里滚轮可切换上/下一只）" } : null);
      columns.forEach(c => {
        const val = c.render ? c.render(row) : (row[c.key] == null ? "" : row[c.key]);
        if (val instanceof Node) {
          tr.appendChild(el("td", c.cls ? { class: c.cls } : null, [val]));
        } else {
          tr.appendChild(text("td", val, c.cls ? { class: c.cls } : null));
        }
      });
      if (onRowClick) tr.addEventListener("click", () => onRowClick(row, view, index));
      tbody.appendChild(tr);
    });
  }
  draw();
}

function statusBadge(status) {
  const span = el("span", { class: "badge " + status });
  span.textContent = STATUS_LABEL[status] || status;
  return span;
}

function pctCell(v) {
  if (v == null || v === "") return "";
  const n = Number(v);
  const span = el("span", { class: n >= 0 ? "pct-pos" : "pct-neg" });
  span.textContent = (n >= 0 ? "+" : "") + n.toFixed(2) + "%";
  return span;
}

// ---------------------------------------------------------------------------
// 五档买卖盘 + 实时行情统计面板：完全复用 fetchLiveQuote 已经拿到的那份数据
// （日K线"实时快照"本来就在取这个接口），不会额外发请求。涨停/跌停价是按公开
// 的涨跌幅限制规则客户端算的（主板/中小板±10%，创业板300xxx/科创板688xxx
// ±20%），四舍五入到分——跟真实撮合的取整规则可能有个别分钱的误差，仅供参考。
// ---------------------------------------------------------------------------
function limitPctForCode(code) {
  return /^(300|301|688|689)/.test(code) ? 0.20 : 0.10;
}
function fmtNum(v, digits) {
  return (v == null || isNaN(v)) ? "－" : v.toFixed(digits == null ? 2 : digits);
}
function pctSpan(v, digits) {
  if (v == null || isNaN(v)) return text("span", "－");
  const span = el("span", { class: v >= 0 ? "pct-pos" : "pct-neg" });
  span.textContent = (v >= 0 ? "+" : "") + v.toFixed(digits == null ? 2 : digits) + "%";
  return span;
}
function renderQuotePanel(container, quote, code) {
  if (!quote) { container.innerHTML = ""; return; }
  container.innerHTML = "";
  const panel = el("div", { class: "quote-panel" });

  // 左边：五档买卖盘（卖五在最上面，买五在最下面，跟真实交易软件的排法一致）；
  // 价格按A股习惯上色：高于昨收红、低于昨收绿。
  const bookDiv = el("div", { class: "quote-book" });
  const bookTable = el("table");
  const bookBody = el("tbody");
  function priceCell(price) {
    if (price == null || isNaN(price)) return text("td", "－");
    const cls = quote.prevClose ? (price >= quote.prevClose ? "pct-pos" : "pct-neg") : "";
    return el("td", cls ? { class: cls } : null, [document.createTextNode(price.toFixed(2))]);
  }
  quote.asks.slice().reverse().forEach((lv, i) => {
    const rank = 5 - i;
    const tr = el("tr");
    tr.appendChild(text("td", "卖" + rank, { class: "lbl" }));
    tr.appendChild(priceCell(lv.price));
    tr.appendChild(text("td", lv.vol ? String(lv.vol) : "－", { class: "vol" }));
    bookBody.appendChild(tr);
  });
  quote.bids.forEach((lv, i) => {
    const tr = el("tr");
    tr.appendChild(text("td", "买" + (i + 1), { class: "lbl" }));
    tr.appendChild(priceCell(lv.price));
    tr.appendChild(text("td", lv.vol ? String(lv.vol) : "－", { class: "vol" }));
    bookBody.appendChild(tr);
  });
  bookTable.appendChild(bookBody);
  bookDiv.appendChild(bookTable);
  panel.appendChild(bookDiv);

  // 右边：统计信息网格
  const limitPct = limitPctForCode(code);
  const limitUp = quote.prevClose ? Math.round(quote.prevClose * (1 + limitPct) * 100) / 100 : null;
  const limitDown = quote.prevClose ? Math.round(quote.prevClose * (1 - limitPct) * 100) / 100 : null;
  const weiBi = (quote.totalBidVol + quote.totalAskVol) > 0
    ? (quote.totalBidVol - quote.totalAskVol) / (quote.totalBidVol + quote.totalAskVol) * 100 : null;
  const weiCha = quote.totalBidVol - quote.totalAskVol;
  const statsDiv = el("div", { class: "quote-stats" });
  function stat(label, valueNode) {
    const row = el("div", { class: "qs" });
    row.appendChild(text("span", label, { class: "lbl" }));
    row.appendChild(valueNode instanceof Node ? valueNode : text("span", valueNode));
    statsDiv.appendChild(row);
  }
  stat("现价", el("span", { class: quote.prevClose && quote.close >= quote.prevClose ? "pct-pos" : "pct-neg" }, [document.createTextNode(fmtNum(quote.close))]));
  stat("涨幅", pctSpan(quote.pctChg));
  stat("今开", text("span", fmtNum(quote.open)));
  stat("昨收", text("span", fmtNum(quote.prevClose)));
  stat("最高", text("span", fmtNum(quote.high)));
  stat("最低", text("span", fmtNum(quote.low)));
  stat("涨停", text("span", fmtNum(limitUp)));
  stat("跌停", text("span", fmtNum(limitDown)));
  stat("换手", text("span", fmtNum(quote.turnoverRate) + "%"));
  stat("总手", text("span", quote.volume ? (quote.volume / 100).toFixed(0) : "－"));
  stat("金额", text("span", quote.amountWan ? (quote.amountWan / 10000).toFixed(2) + "亿" : "－"));
  stat("委比", text("span", weiBi == null ? "－" : weiBi.toFixed(1) + "%"));
  stat("委差", text("span", weiCha == null ? "－" : String(weiCha)));
  stat("外盘", text("span", quote.waiPan ? String(quote.waiPan) : "－"));
  stat("内盘", text("span", quote.neiPan ? String(quote.neiPan) : "－"));
  stat("市盈率", text("span", fmtNum(quote.pe, 2)));
  stat("市净率", text("span", fmtNum(quote.pb, 2)));
  stat("总市值", text("span", quote.totalCapYi ? quote.totalCapYi.toFixed(2) + "亿" : "－"));
  stat("流通值", text("span", quote.floatCapYi ? quote.floatCapYi.toFixed(2) + "亿" : "－"));
  stat("总股本", text("span", quote.totalShares ? (quote.totalShares / 1e8).toFixed(2) + "亿" : "－"));
  stat("流通股", text("span", quote.floatShares ? (quote.floatShares / 1e8).toFixed(2) + "亿" : "－"));
  panel.appendChild(statsDiv);

  container.appendChild(panel);
}

// ---------------------------------------------------------------------------
// 基本面面板：净资产/净利润/毛利率/净利率/ROE/负债率 + 净利润趋势图。数据来自
// generate_site.py 打包进 DATA.fundamentals 的本地缓存（check_book_value.py
// 查财报时存下来的真实值，按季度更新，不是每次生成网页现查，更不会在浏览器里
// 发请求）。跟"日K线/今日分时"两个tab无关，一直显示。
// ---------------------------------------------------------------------------
function drawProfitTrendSVG(trend) {
  const W = 340, H = 130, padL = 34, padR = 8, padT = 10, padB = 20;
  const plotW = W - padL - padR, plotH = H - padT - padB;
  const values = trend.map((t) => t.net_profit / 1e8); // 换算成"亿元"
  const maxV = Math.max(...values, 0);
  const minV = Math.min(...values, 0);
  const range = (maxV - minV) || 1;
  const y = (v) => padT + plotH - ((v - minV) / range) * plotH;
  const zeroY = y(0);
  const n = values.length;
  const barW = Math.max((plotW / n) * 0.55, 3);
  const x = (i) => padL + ((i + 0.5) / n) * plotW;

  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block">`;
  svg += `<line x1="${padL}" y1="${zeroY}" x2="${W - padR}" y2="${zeroY}" stroke="var(--border)" stroke-width="1"/>`;
  svg += `<text x="4" y="${y(maxV) + 4}" font-size="9" fill="var(--dim)">${maxV.toFixed(0)}</text>`;
  svg += `<text x="4" y="${y(minV) + 4}" font-size="9" fill="var(--dim)">${minV.toFixed(0)}</text>`;
  values.forEach((v, i) => {
    const cx = x(i);
    const barTop = y(Math.max(v, 0));
    const barBot = y(Math.min(v, 0));
    const color = v >= 0 ? "var(--red)" : "var(--green)"; // A股：盈利红、亏损绿
    svg += `<rect x="${cx - barW / 2}" y="${barTop}" width="${barW}" height="${Math.max(barBot - barTop, 1)}" fill="${color}"/>`;
    const p = trend[i].period;
    const label = p.slice(2, 4) + "." + p.slice(4, 6);
    svg += `<text x="${cx}" y="${H - 6}" font-size="9" fill="var(--dim)" text-anchor="middle">${label}</text>`;
  });
  svg += `</svg>`;
  return svg;
}

function renderFundamentalsPanel(container, fund) {
  container.innerHTML = "";
  if (!fund) return;
  const panel = el("div", { class: "fund-panel" });

  const statsDiv = el("div", { class: "fund-stats" });
  function stat(label, value) {
    const row = el("div", { class: "qs" });
    row.appendChild(text("span", label, { class: "lbl" }));
    row.appendChild(text("span", value));
    statsDiv.appendChild(row);
  }
  stat("每股净资产", fund.book_value_per_share != null ? fund.book_value_per_share.toFixed(2) + "元" : "－");
  stat("净利润", fund.net_profit != null ? (fund.net_profit / 1e8).toFixed(2) + "亿" : "－");
  stat("毛利率", fund.gross_margin != null ? fund.gross_margin.toFixed(2) + "%" : "－");
  stat("净利率", fund.net_margin != null ? fund.net_margin.toFixed(2) + "%" : "－");
  stat("ROE", fund.roe != null ? fund.roe.toFixed(2) + "%" : "－");
  stat("负债率", fund.debt_ratio != null ? fund.debt_ratio.toFixed(2) + "%" : "－");
  panel.appendChild(statsDiv);

  const trendDiv = el("div");
  const hasTrend = fund.profit_trend && fund.profit_trend.length > 0;
  trendDiv.appendChild(text("div", "净利润趋势" + (hasTrend ? "（近" + fund.profit_trend.length + "期，亿元）" : ""), { class: "fund-trend-title" }));
  const trendHost = el("div");
  if (hasTrend) {
    trendHost.innerHTML = drawProfitTrendSVG(fund.profit_trend);
  } else {
    trendHost.appendChild(el("div", { class: "empty" }, [document.createTextNode("暂无趋势数据。")]));
  }
  trendDiv.appendChild(trendHost);
  panel.appendChild(trendDiv);

  container.appendChild(panel);
}

// ---------------------------------------------------------------------------
// K线图：点一行弹出浮层，用纯SVG手画蜡烛图（不依赖任何外部图表库），数据是
// generate_site.py 打包进 DATA.price_history 的本地历史行情缓存（扫描时早就
// 拉取过了，这里只是重新展示，不会触发任何新的网络请求）。
// ---------------------------------------------------------------------------
function drawCandlestickSVG(rows, triggerDate, opts) {
  opts = opts || {};
  // rows: [[date, open, high, low, close, volume], ...] 按日期升序
  const W = 780, H = 340, padL = 54, padR = 12, padT = 12, padB = 26;
  const volH = 60; // 底部成交量条区域高度
  const plotH = H - padT - padB - volH - 8;
  const plotW = W - padL - padR;
  const n = rows.length;
  const highs = rows.map(r => r[2]);
  const lows = rows.map(r => r[3]);
  const vols = rows.map(r => r[5] || 0);
  const maxP = Math.max(...highs);
  const minP = Math.min(...lows);
  const priceRange = (maxP - minP) || 1;
  const maxVol = Math.max(...vols) || 1;
  const barW = plotW / n;
  const bodyW = Math.max(barW * 0.62, 1);
  const x = i => padL + i * barW + barW / 2;
  const y = p => padT + plotH - ((p - minP) / priceRange) * plotH;
  const volY0 = padT + plotH + 8;
  const yVol = v => volY0 + volH - (v / maxVol) * volH;

  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;background:var(--panel)">`;

  // 价格网格线 + 左侧刻度（高/中/低三条）
  [maxP, (maxP + minP) / 2, minP].forEach(p => {
    const yy = y(p);
    svg += `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="var(--border)" stroke-width="1"/>`;
    svg += `<text x="4" y="${yy + 4}" font-size="10" fill="var(--dim)">${p.toFixed(2)}</text>`;
  });

  rows.forEach((row, i) => {
    const [date, o, h, l, c] = row;
    const vol = row[5] || 0;
    const isUp = c >= o; // A股：阳线（涨）红色，阴线（跌）绿色
    const color = isUp ? "var(--red)" : "var(--green)";
    const cx = x(i);
    svg += `<line x1="${cx}" y1="${y(h)}" x2="${cx}" y2="${y(l)}" stroke="${color}" stroke-width="1"/>`;
    const bodyTop = y(Math.max(o, c));
    const bodyBot = y(Math.min(o, c));
    const bodyH = Math.max(bodyBot - bodyTop, 1);
    svg += `<rect x="${cx - bodyW / 2}" y="${bodyTop}" width="${bodyW}" height="${bodyH}" fill="${color}"/>`;
    // 成交量条
    const vh = Math.max((vol / maxVol) * volH, 1);
    svg += `<rect x="${cx - bodyW / 2}" y="${yVol(vol)}" width="${bodyW}" height="${vh}" fill="${color}" opacity="0.55"/>`;
    if (date === triggerDate) {
      svg += `<line x1="${cx}" y1="${padT}" x2="${cx}" y2="${volY0 + volH}" stroke="var(--accent)" stroke-width="1.2" stroke-dasharray="3,3"/>`;
    }
  });

  if (opts.ma) {
    const pts = [];
    rows.forEach((row, i) => {
      if (i + 1 < opts.ma) return;
      let sum = 0;
      for (let j = i - opts.ma + 1; j <= i; j++) sum += rows[j][4];
      const v = sum / opts.ma;
      if (v >= minP && v <= maxP) pts.push(x(i) + "," + y(v));
    });
    svg += `<polyline points="${pts.join(" ")}" fill="none" stroke="#d29922" stroke-width="1.2"/>`;
  }

  // 底部日期刻度：首/中/末三个
  [0, Math.floor((n - 1) / 2), n - 1].forEach(i => {
    if (i < 0 || i >= n) return;
    svg += `<text x="${x(i)}" y="${H - 6}" font-size="10" fill="var(--dim)" text-anchor="middle">${opts.fullLabel ? rows[i][0] : rows[i][0].slice(5)}</text>`;
  });

  svg += `</svg>`;
  return svg;
}

// ---------------------------------------------------------------------------
// 实时行情：弹窗打开的那一刻，除了先显示打包进网页的历史缓存K线，还会额外去
// 腾讯的实时行情接口（qt.gtimg.cn）取一次最新价，把"今天"这根K线更新成那一刻的
// 快照——只在打开时取一次，不会持续每隔几秒自动刷新（这是有意的设计：这里要的
// 是"点开时对着当时盘面拍一张细致快照"，不是一个持续跳动的实时行情器）。这是
// 这个网站唯一会发起的外部网络请求（其余都是纯静态、打包好的数据）。
//
// 踩过的坑：一开始用的是新浪 hq.sinajs.cn，本地用 curl 带上
// `Referer: https://finance.sina.com.cn` 测试是通的，但真放到网页上全都失败——
// 因为新浪这个接口按 Referer 做了防盗链，只认自家域名发起的请求，而浏览器发起的
// 跨域请求，Referer 只会是网页自己的真实地址（比如这个GitHub Pages的域名），
// JS 没办法伪造成新浪自己的域名（这是浏览器强制的，改不了）。实测直接用 curl
// 模拟"从 GitHub Pages 域名请求"，新浪返回 403 Forbidden，而本地测试用假 Referer
// 蒙混过去看着是通的，这是本地测试没测对场景，不是网页代码本身的bug。
//
// 换成腾讯的接口后不认 Referer，而且直接带了 `access-control-allow-origin: *`
// （真正开了 CORS），所以这里改用标准的 fetch 而不是 <script> 标签硬凑。取不到
// （接口不可用、网络问题、超时、被浏览器扩展拦截）就什么都不做，只显示历史缓存
// 数据，不影响其它功能。
// ---------------------------------------------------------------------------
function marketPrefix(code) {
  if (/^(60|68|9)/.test(code)) return "sh";
  if (/^(00|30|20)/.test(code)) return "sz";
  if (/^(8|4|92)/.test(code)) return "bj";
  return "sh";
}
let _liveQuoteSeq = 0;
function fetchLiveQuote(code, cb) {
  const seq = ++_liveQuoteSeq;
  const prefixed = marketPrefix(code) + code;
  const finish = (result) => { if (seq === _liveQuoteSeq) cb(result); };
  const controller = ("AbortController" in window) ? new AbortController() : null;
  const timer = setTimeout(() => { if (controller) controller.abort(); }, 5000);
  fetch("https://qt.gtimg.cn/q=" + prefixed + "&_=" + Date.now(),
        { cache: "no-store", signal: controller ? controller.signal : undefined })
    .then(r => r.text())
    .then(raw => {
      clearTimeout(timer);
      const marker = 'v_' + prefixed + '="';
      const idx = raw.indexOf(marker);
      if (idx === -1) { finish(null); return; }
      // 股票名称那个字段是GBK编码，fetch按UTF-8解码会花掉，但我们不需要那个字段，
      // 后面用到的都是纯数字字段，"~"分隔符本身是ASCII，不受编码影响，不用管它。
      const parts = raw.slice(idx + marker.length).split("~");
      if (parts.length < 47) { finish(null); return; }
      const close = parseFloat(parts[3]);
      const ts = parts[30] || "";
      if (!(close > 0) || ts.length < 14) { finish(null); return; }
      const prevClose = parseFloat(parts[4]);
      // 买一~买五 / 卖一~卖五：价格和"手数"两两一组，下标9开始。
      const book = (startIdx) => {
        const levels = [];
        for (let i = 0; i < 5; i++) {
          const p = parseFloat(parts[startIdx + i * 2]);
          const v = parseFloat(parts[startIdx + i * 2 + 1]);
          levels.push({ price: p, vol: v });
        }
        return levels;
      };
      const bids = book(9);
      const asks = book(19);
      const totalBidVol = bids.reduce((s, l) => s + (l.vol || 0), 0);
      const totalAskVol = asks.reduce((s, l) => s + (l.vol || 0), 0);
      finish({
        open: parseFloat(parts[5]), high: parseFloat(parts[33]), low: parseFloat(parts[34]),
        close, volume: parseFloat(parts[6]) * 100, // 腾讯这里是"手"，*100换算成"股"跟历史缓存对齐
        date: ts.slice(0, 4) + "-" + ts.slice(4, 6) + "-" + ts.slice(6, 8),
        time: ts.slice(8, 10) + ":" + ts.slice(10, 12) + ":" + ts.slice(12, 14),
        prevClose,
        pctChg: parseFloat(parts[32]),
        turnoverRate: parseFloat(parts[38]),
        pe: parseFloat(parts[39]),
        pb: parseFloat(parts[46]),
        floatCapYi: parseFloat(parts[44]),
        totalCapYi: parseFloat(parts[45]),
        amountWan: parseFloat(parts[37]),
        floatShares: parseFloat(parts[72]),
        totalShares: parseFloat(parts[73]),
        waiPan: parseFloat(parts[7]), // 外盘：累计"以卖一价及以上成交"的量，主动买盘
        neiPan: parseFloat(parts[8]), // 内盘：累计"以买一价及以下成交"的量，主动卖盘
        bids, asks, totalBidVol, totalAskVol, // 这两个是当前5档挂单量，只用来算委比/委差，不是外盘/内盘
      });
    })
    .catch(() => { clearTimeout(timer); finish(null); });
}

// ---------------------------------------------------------------------------
// 今日分时：跟"日K线+实时快照"是两回事——日K线那根"今天"的蜡烛只是一个整体的
// OHLC快照，分时图给的是今天从开盘到现在，价格一分钟一分钟怎么走的完整曲线。
// 用的是腾讯的分时行情接口（web.ifzq.gtimg.cn，跟K线实时快照的 qt.gtimg.cn 是
// 同一家，同样支持标准CORS），返回的是干净的JSON（不是tilde分隔的老格式），
// 每一条是"HHMM 价格 累计成交量(股) 累计成交额"。上午9:30-11:30、下午13:00-15:00
// 中间有个午休，按分钟序号压缩掉这段空档（跟真实的分时图软件一个做法），不是
// 按时钟时间等比例画，不然中间会空出一大段。
// ---------------------------------------------------------------------------
const INTRADAY_TOTAL_MIN = 242; // 上午121分钟(9:30~11:30) + 下午121分钟(13:00~15:00)
function intradayMinuteIndex(hhmm) {
  const t = parseInt(hhmm.slice(0, 2), 10) * 60 + parseInt(hhmm.slice(2, 4), 10);
  const morningStart = 9 * 60 + 30, morningEnd = 11 * 60 + 30, afternoonStart = 13 * 60;
  return t <= morningEnd ? t - morningStart : (morningEnd - morningStart) + (t - afternoonStart);
}
let _intradaySeq = 0;
function fetchIntradayData(code, cb) {
  const seq = ++_intradaySeq;
  const finish = (result) => { if (seq === _intradaySeq) cb(result); };
  const prefixed = marketPrefix(code) + code;
  const controller = ("AbortController" in window) ? new AbortController() : null;
  const timer = setTimeout(() => { if (controller) controller.abort(); }, 6000);
  fetch("https://web.ifzq.gtimg.cn/appstock/app/minute/query?code=" + prefixed + "&_=" + Date.now(),
        { cache: "no-store", signal: controller ? controller.signal : undefined })
    .then(r => r.json())
    .then(json => {
      clearTimeout(timer);
      const entry = json && json.data && json.data[prefixed];
      const rawPoints = entry && entry.data && entry.data.data;
      const qt = entry && entry.qt && entry.qt[prefixed];
      if (!rawPoints || !rawPoints.length || !qt) { finish(null); return; }
      const prevClose = parseFloat(qt[4]);
      if (!(prevClose > 0)) { finish(null); return; }
      let prevCumVol = 0;
      const points = rawPoints.map((line) => {
        const bits = line.split(" ");
        const cumVol = parseFloat(bits[2]);
        const vol = Math.max(cumVol - prevCumVol, 0);
        prevCumVol = cumVol;
        return { time: bits[0], price: parseFloat(bits[1]), vol };
      });
      finish({ points, prevClose });
    })
    .catch(() => { clearTimeout(timer); finish(null); });
}

function drawIntradaySVG(points, prevClose) {
  const W = 780, H = 340, padL = 54, padR = 12, padT = 12, padB = 26, volH = 60;
  const plotH = H - padT - padB - volH - 8;
  const plotW = W - padL - padR;
  const n = INTRADAY_TOTAL_MIN;
  const maxDelta = Math.max(...points.map(p => Math.abs(p.price - prevClose)), prevClose * 0.005);
  const minP = prevClose - maxDelta, maxP = prevClose + maxDelta;
  const priceRange = (maxP - minP) || 1;
  const maxVol = Math.max(...points.map(p => p.vol), 1);
  const x = (i) => padL + (i / (n - 1)) * plotW;
  const y = (p) => padT + plotH - ((p - minP) / priceRange) * plotH;
  const volY0 = padT + plotH + 8;
  const isUp = points.length > 0 && points[points.length - 1].price >= prevClose;
  const color = isUp ? "var(--red)" : "var(--green)"; // A股：现价高于昨收=红，低于=绿

  let svg = `<svg viewBox="0 0 ${W} ${H}" style="width:100%;height:auto;display:block;background:var(--panel)">`;
  [maxP, prevClose, minP].forEach((p) => {
    const yy = y(p);
    svg += `<line x1="${padL}" y1="${yy}" x2="${W - padR}" y2="${yy}" stroke="var(--border)" stroke-width="1"` +
      (p === prevClose ? ' stroke-dasharray="3,3"' : "") + `/>`;
    svg += `<text x="4" y="${yy + 4}" font-size="10" fill="var(--dim)">${p.toFixed(2)}</text>`;
  });
  if (points.length) {
    const linePts = points.map((p) => x(intradayMinuteIndex(p.time)) + "," + y(p.price)).join(" ");
    svg += `<polyline points="${linePts}" fill="none" stroke="${color}" stroke-width="1.3"/>`;
    points.forEach((p) => {
      const cx = x(intradayMinuteIndex(p.time));
      const vh = p.vol > 0 ? Math.max((p.vol / maxVol) * volH, 1) : 0;
      svg += `<rect x="${cx - 0.8}" y="${volY0 + volH - vh}" width="1.6" height="${vh}" fill="${color}" opacity="0.55"/>`;
    });
  }
  [[0, "09:30"], [120, "11:30"], [121, "13:00"], [241, "15:00"]].forEach(([i, label]) => {
    svg += `<text x="${x(i)}" y="${H - 6}" font-size="10" fill="var(--dim)" text-anchor="middle">${label}</text>`;
  });
  svg += `</svg>`;
  return svg;
}

// 弹窗里滚轮切换上/下一只：_chartRows/_chartIndex 记录"当前是从哪张表格、第几行
// 点进来的"，滚轮就在这张表格的行范围内前后移动，到头绕回另一端。_chartActiveTab
// 记住切换股票时应该停留在哪个tab（比如正在看"今日分时"就切下一只也接着看分时，
// 不会每切一只都跳回日K线）。
let _chartRows = [];
let _chartIndex = -1;
let _chartActiveTab = "daily";
let _wheelNavLock = false;

function navigateChart(delta) {
  if (_chartRows.length < 2 || _wheelNavLock) return;
  _wheelNavLock = true;
  setTimeout(() => { _wheelNavLock = false; }, 220);
  let idx = _chartIndex + delta;
  if (idx < 0) idx = _chartRows.length - 1;
  if (idx >= _chartRows.length) idx = 0;
  _chartIndex = idx;
  const row = _chartRows[idx];
  openChart(row.code, row.name, row.trigger_date);
}

// 长周期K线：按需加载 long/<代码>.json（月线），季线/年线在浏览器里合并出来。
const _longCache = {};
function fetchLongKline(code, cb) {
  if (code in _longCache) { cb(_longCache[code]); return; }
  fetch("long/" + code + ".json")
    .then(r => r.ok ? r.json() : null)
    .then(j => { _longCache[code] = j ? j.m : null; cb(_longCache[code]); })
    .catch(() => cb(null));
}
function mergeBars(rows, keyOf) {
  const out = [];
  rows.forEach(r => {
    const k = keyOf(r[0]), last = out[out.length - 1];
    if (last && last[0] === k) {
      last[2] = Math.max(last[2], r[2]); last[3] = Math.min(last[3], r[3]); last[4] = r[4]; last[5] += r[5];
    } else out.push([k, r[1], r[2], r[3], r[4], r[5]]);
  });
  return out;
}
const LONG_PERIODS = {
  month: { label: "月K", key: m => m, ma: 10, maName: "10月均线", count: 120 },
  quarter: { label: "季K", key: m => m.slice(0, 4) + "Q" + Math.ceil(Number(m.slice(5, 7)) / 3), ma: 5, maName: "5季均线", count: 60 },
  year: { label: "年K", key: m => m.slice(0, 4), ma: 5, maName: "5年均线", count: 30 },
};
// 大周期：只用本月之前已经走完的月线算（跟回测同一口径）。
function cycleSummary(c) {
  if (!c) return "";
  const head = "大周期（截至" + c.through + "）：" + c.stage;
  if (!c.rounds) return head + "，过去8年没有过一年内涨150%以上的行情";
  return head + "　·　8年内大行情" + c.rounds + "轮，最近一轮 " + c.peak_month + " 见顶 +" + c.surge_pct +
    "%，最深回撤 " + c.drawdown + "%，距前高 " + c.from_peak + "%";
}
let _chartSeq = 0;
function openChart(code, name, triggerDate) {
  const chartSeq = ++_chartSeq;
  const cached = (DATA.price_history || {})[code] || [];
  const posNote = _chartRows.length > 1
    ? "　（第" + (_chartIndex + 1) + "/" + _chartRows.length + "只，滚轮切换上/下一只）"
    : "";
  document.getElementById("chart-title").textContent = code + "  " + (name || "") + posNote;
  renderFundamentalsPanel(document.getElementById("fundamentals-panel"), (DATA.fundamentals || {})[code]);
  const subEl = document.getElementById("chart-sub");
  const container = document.getElementById("chart-container");
  const tabDaily = document.getElementById("tab-daily");
  const tabIntraday = document.getElementById("tab-intraday");
  const legendDaily = document.getElementById("chart-legend-daily");
  const legendIntraday = document.getElementById("chart-legend-intraday");
  const legendLong = document.getElementById("chart-legend-long");
  const longTabs = Object.keys(LONG_PERIODS).map(k => [k, document.getElementById("tab-" + k)]);
  const markTab = (which) => {
    _chartActiveTab = which;
    tabDaily.classList.toggle("active", which === "daily");
    tabIntraday.classList.toggle("active", which === "intraday");
    longTabs.forEach(([k, b]) => b.classList.toggle("active", which === k));
    legendDaily.style.display = which === "daily" ? "" : "none";
    legendIntraday.style.display = which === "intraday" ? "" : "none";
    legendLong.style.display = which in LONG_PERIODS ? "" : "none";
  };
  const stale = (which) => chartSeq !== _chartSeq || _chartActiveTab !== which;
  // 月/季/年K只有题材短线的股票有
  const cycle = (DATA.long_cycle || {})[code];
  longTabs.forEach(([, b]) => { b.hidden = !cycle; });
  if (!cycle && _chartActiveTab in LONG_PERIODS) _chartActiveTab = "daily";

  function showLongTab(period) {
    const cfg = LONG_PERIODS[period];
    markTab(period);
    document.getElementById("chart-ma-name").textContent = cfg.maName;
    renderQuotePanel(document.getElementById("quote-panel"), null, code);
    subEl.textContent = "🔄 正在加载" + cfg.label + "…";
    container.innerHTML = "";
    fetchLongKline(code, (months) => {
      if (stale(period)) return;
      if (!months || !months.length) {
        subEl.textContent = "这只股票还没有长周期数据。";
        container.innerHTML = '<div class="empty">暂无' + cfg.label + '数据。</div>';
        return;
      }
      const note = cycleSummary(cycle);
      const draw = (bars, extra) => {
        const merged = mergeBars(bars, cfg.key).slice(-cfg.count);
        subEl.textContent = note + "　·　前复权" + extra;
        container.innerHTML = drawCandlestickSVG(merged, cycle.peak_month ? cfg.key(cycle.peak_month) : null, { ma: cfg.ma, fullLabel: true });
      };
      draw(months, "");
      // 用实时价把当月那根补到最新
      fetchLiveQuote(code, (live) => {
        if (stale(period) || !live || !(live.close > 0)) return;
        const bars = months.map(r => r.slice());
        const m = live.date.slice(0, 7), last = bars[bars.length - 1];
        if (last[0] === m) {
          last[2] = Math.max(last[2], live.high); last[3] = Math.min(last[3], live.low || live.close); last[4] = live.close;
        } else if (m > last[0]) {
          bars.push([m, live.open, live.high, live.low, live.close, live.volume]);
        }
        draw(bars, "　·　最新价 " + live.date);
      });
    });
  }
  longTabs.forEach(([k, b]) => { b.onclick = () => showLongTab(k); });
  let intradayData = null; // 缓存这次弹窗里已经取到的分时数据，来回切tab不用重新发请求

  function renderDaily(rows, liveNote) {
    const base = triggerDate
      ? "信号触发日：" + triggerDate + "（图中蓝色虚线标注）　·　最近" + rows.length + "个交易日"
      : "最近" + rows.length + "个交易日";
    subEl.textContent = base + (liveNote ? "　·　" + liveNote : "");
    container.innerHTML = rows.length
      ? drawCandlestickSVG(rows, triggerDate)
      : '<div class="empty">暂无K线数据（可能是本地历史行情缓存还没有这只股票）。</div>';
  }

  function showDailyTab() {
    markTab("daily");
    renderDaily(cached, "🔄 正在获取实时行情…");
    renderQuotePanel(document.getElementById("quote-panel"), null, code);
    // 只在打开的这一刻取一次快照，不设定时器、不自动刷新。
    fetchLiveQuote(code, (live) => {
      if (stale("daily")) return;
      if (!live || !(live.close > 0)) {
        renderDaily(cached, cached.length ? "实时行情获取失败，以下是最近一次扫描缓存的数据" : "");
        return;
      }
      const liveBar = [live.date, live.open, live.high, live.low, live.close, live.volume];
      let merged = cached;
      if (cached.length && cached[cached.length - 1][0] === live.date) {
        merged = cached.slice(0, -1).concat([liveBar]); // 今天已经有一根缓存的，用实时数据覆盖
      } else if (!cached.length || live.date >= cached[cached.length - 1][0]) {
        merged = cached.concat([liveBar]); // 缓存里还没有今天，追加一根
      }
      renderDaily(merged, "🔴 实时快照 " + live.date + " " + (live.time || ""));
      renderQuotePanel(document.getElementById("quote-panel"), live, code);
    });
  }

  function showIntradayTab() {
    markTab("intraday");
    renderQuotePanel(document.getElementById("quote-panel"), null, code); // 分时tab不显示盘口面板
    if (intradayData) {
      subEl.textContent = "今日分时　·　🔴 实时（" + intradayData.points.length + "个数据点）";
      container.innerHTML = drawIntradaySVG(intradayData.points, intradayData.prevClose);
      return;
    }
    subEl.textContent = "🔄 正在获取今日分时数据…";
    container.innerHTML = "";
    fetchIntradayData(code, (data) => {
      if (stale("intraday")) return;
      if (!data || !data.points.length) {
        subEl.textContent = "今日分时数据获取失败（可能还没开盘，或接口暂时不可用）。";
        container.innerHTML = '<div class="empty">暂无分时数据。</div>';
        return;
      }
      intradayData = data;
      subEl.textContent = "今日分时　·　🔴 实时（" + data.points.length + "个数据点）";
      container.innerHTML = drawIntradaySVG(data.points, data.prevClose);
    });
  }

  tabDaily.onclick = showDailyTab;
  tabIntraday.onclick = showIntradayTab;
  if (_chartActiveTab in LONG_PERIODS) {
    showLongTab(_chartActiveTab);
  } else if (_chartActiveTab === "intraday") {
    showIntradayTab();
  } else {
    showDailyTab();
  }
  document.getElementById("chart-modal").classList.add("open");
}
function closeChart() {
  document.getElementById("chart-modal").classList.remove("open");
}
document.getElementById("chart-modal-close").addEventListener("click", closeChart);
document.getElementById("chart-modal").addEventListener("click", (e) => {
  if (e.target.id === "chart-modal") closeChart();
});
document.addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeChart();
});
function withChartClick(row, rows, index) {
  _chartRows = rows || [];
  _chartIndex = index != null ? index : -1;
  openChart(row.code, row.name, row.trigger_date);
}
document.getElementById("chart-modal").addEventListener("wheel", (e) => {
  const modal = document.getElementById("chart-modal");
  if (!modal.classList.contains("open")) return;
  const box = modal.querySelector(".modal-box");
  if (!box) return;
  // 弹窗内容比弹窗高的时候（比如两栏布局在窄屏下堆叠成很长一条），要先让滚轮
  // 正常滚动弹窗内部内容；只有已经滚到顶/滚到底了，继续往那个方向滚才切换股票
  // ——不然内容比弹窗高的图表根本没法完整看到，一滚就直接跳到下一只了。
  const atTop = box.scrollTop <= 0;
  const atBottom = box.scrollTop + box.clientHeight >= box.scrollHeight - 1;
  const scrollingDown = e.deltaY > 0;
  if ((scrollingDown && !atBottom) || (!scrollingDown && !atTop)) {
    return;
  }
  e.preventDefault();
  navigateChart(scrollingDown ? 1 : -1);
}, { passive: false });

document.getElementById("meta").textContent =
  "最后扫描时间：" + (DATA.last_scan_at || "无") + "　·　扫描范围：" + (DATA.universe_count || "无");

const stats = document.getElementById("stats");
[
  ["累计信号总数", DATA.signals.length + " 条"],
  ["观察中", DATA.signals.filter(s => s.status === "watching").length + " 只"],
  ["买点区间", DATA.signals.filter(s => s.status === "buy_signal").length + " 只"],
].forEach(([label, value]) => {
  stats.appendChild(el("div", { class: "stat" }, [
    el("div", { class: "label" }, [document.createTextNode(label)]),
    el("div", { class: "value" }, [document.createTextNode(value)]),
  ]));
});

renderTable(document.getElementById("board-table"), DATA.board_ranking, [
  { key: "board", label: "板块" },
  { label: "涨跌幅", render: r => pctCell(r.pct_chg), sort: r => r.pct_chg },
  { key: "group", label: "关注分组" },
  { key: "leader_name", label: "领涨股" },
]);

function macdCell(row) {
  if (row.macd_confirmed === 1 || row.macd_confirmed === true) return "✅ 确认";
  if (row.macd_confirmed === 0 || row.macd_confirmed === false) return "❌ 未确认";
  return "－";
}

function peCell(row) {
  if (row.pe == null) return "－";
  return row.pe <= 0 ? "亏损" : Number(row.pe).toFixed(1);
}
function hotRankCell(row) {
  if (row.hot_rank_change == null) return "－";
  const n = row.hot_rank_change;
  const span = el("span", { class: n > 0 ? "pct-pos" : (n < 0 ? "pct-neg" : "") },
    [document.createTextNode(n > 0 ? "↑" + n : (n < 0 ? "↓" + (-n) : "持平"))]);
  span.title = "今日第" + row.hot_rank + "名（前一日第" + row.hot_rank_prev + "名）";
  return span;
}
const indicatorColumns = [
  { label: "距涨停最高价涨幅", render: r => pctCell(r.gain_from_limit_high), sort: r => r.gain_from_limit_high },
  { label: "市盈率", render: peCell, sort: r => (r.pe == null || r.pe <= 0) ? null : r.pe },
  { label: "换手率", render: r => r.turnover_rate != null ? Number(r.turnover_rate).toFixed(2) + "%" : "", sort: r => r.turnover_rate },
  { label: "东财热度提高名次", render: hotRankCell, sort: r => r.hot_rank_change },
];
const todayPctColumn = { label: "当日涨跌幅", render: r => pctCell(r.pct_chg), sort: r => r.pct_chg };

const scanDate = (DATA.last_scan_at || "").slice(0, 10);
document.getElementById("new-heading").textContent = "扫描日期 " + scanDate + " 新增的首板信号";
const newSignals = DATA.signals.filter(s => (s.added_at || "").slice(0, 10) === scanDate);
const signalColumns = [
  { key: "code", label: "代码" },
  { key: "name", label: "名称" },
  { key: "board", label: "板块" },
  { label: "板块涨跌幅", render: r => pctCell(r.board_pct_chg), sort: r => r.board_pct_chg },
  { label: "首板日", key: "trigger_date" },
  { label: "首板价", render: r => r.trigger_price != null ? Number(r.trigger_price).toFixed(2) : "", sort: r => r.trigger_price },
  { label: "状态", render: r => statusBadge(r.status), sort: r => r.status },
  { label: "MACD确认", render: macdCell, sort: r => r.macd_confirmed == null ? null : Number(r.macd_confirmed) },
  { label: "备注", key: "note", cls: "note" },
];
// "本次扫描新增"表：跟完整信号记录共用同一套列，只是把最后的"备注"换成跟"重点关注"
// 一样的四个当日指标，再加一个当日涨跌幅。
const newSignalColumns = signalColumns.filter(c => c.label !== "备注")
  .concat(indicatorColumns, [todayPctColumn]);
renderTable(document.getElementById("new-table"), newSignals, newSignalColumns, withChartClick);

const buySignals = DATA.signals.filter(s => s.status === "buy_signal");
renderTable(document.getElementById("buy-table"), buySignals, [
  { key: "code", label: "代码" },
  { key: "name", label: "名称" },
  { key: "board", label: "板块" },
  { label: "首板日", key: "trigger_date" },
  { label: "首板价", render: r => r.trigger_price != null ? Number(r.trigger_price).toFixed(2) : "", sort: r => r.trigger_price },
  ...indicatorColumns,
  todayPctColumn,
  { label: "MACD确认", render: macdCell, sort: r => r.macd_confirmed == null ? null : Number(r.macd_confirmed) },
], withChartClick);

const filterSel = document.getElementById("status-filter");
[["all", "全部"], ["watching", "观察中"], ["buy_signal", "买点区间"], ["expired", "观察期结束"]]
  .forEach(([val, label]) => filterSel.appendChild(el("option", { value: val }, [document.createTextNode(label)])));
function renderAll() {
  const v = filterSel.value;
  const rows = (v === "all" ? DATA.signals : DATA.signals.filter(s => s.status === v))
    .slice().sort((a, b) => (b.trigger_date || "").localeCompare(a.trigger_date || ""));
  renderTable(document.getElementById("all-table"), rows, signalColumns, withChartClick);
}
filterSel.addEventListener("change", renderAll);
renderAll();

document.getElementById("vs-meta").textContent = DATA.vs_last_scan_at
  ? "最后扫描时间：" + DATA.vs_last_scan_at + "　·　扫描范围：" + (DATA.vs_universe_count || "无")
  : "还没跑过这个股票池的扫描（python scan_volume_surge.py）。";
renderTable(document.getElementById("vs-table"), DATA.volume_surge_signals, [
  { key: "code", label: "代码" },
  { key: "name", label: "名称" },
  { key: "trigger_date", label: "触发日" },
  { label: "触发价", render: r => r.trigger_price != null ? Number(r.trigger_price).toFixed(2) : "", sort: r => r.trigger_price },
  { label: "前30日均换手", render: r => r.avg_turnover_30d != null ? Number(r.avg_turnover_30d).toFixed(2) + "%" : "", sort: r => r.avg_turnover_30d },
  { label: "当日换手", render: r => r.today_turnover != null ? Number(r.today_turnover).toFixed(2) + "%" : "", sort: r => r.today_turnover },
  { label: "前30日均价", render: r => r.avg_price_30d != null ? Number(r.avg_price_30d).toFixed(2) : "", sort: r => r.avg_price_30d },
  { label: "备注", key: "note", cls: "note" },
], withChartClick);

// ---------------------------------------------------------------------------
// 下载按钮：把当前页面打包的数据导出成 CSV，纯前端生成（Blob + 临时<a>），不需要
// 服务器。导出的是这次网页打包的全部数据（不受"完整信号记录"筛选框影响），文件名
// 按扫描日期命名。Excel 打开中文不乱码需要开头加 UTF-8 BOM。
// ---------------------------------------------------------------------------
function csvEscape(v) {
  if (v == null) return "";
  const s = String(v);
  return /[",\\n]/.test(s) ? '"' + s.replace(/"/g, '""') + '"' : s;
}
function toCSV(rows, columns) {
  const header = columns.map(c => csvEscape(c.label)).join(",");
  const lines = rows.map(row => columns.map(c => csvEscape(c.value(row))).join(","));
  return "﻿" + [header].concat(lines).join("\\r\\n");
}
function downloadCSV(rows, columns, filename) {
  const blob = new Blob([toCSV(rows, columns)], { type: "text/csv;charset=utf-8;" });
  const url = URL.createObjectURL(blob);
  const a = el("a", { href: url, download: filename });
  document.body.appendChild(a);
  a.click();
  document.body.removeChild(a);
  URL.revokeObjectURL(url);
}

const pool1CsvColumns = [
  { label: "代码", value: r => r.code },
  { label: "名称", value: r => r.name },
  { label: "板块", value: r => r.board },
  { label: "板块涨跌幅(%)", value: r => r.board_pct_chg },
  { label: "首板日", value: r => r.trigger_date },
  { label: "首板价", value: r => r.trigger_price },
  { label: "涨停后高点", value: r => r.post_high },
  { label: "状态", value: r => STATUS_LABEL[r.status] || r.status },
  { label: "MACD确认", value: r => (r.macd_confirmed === 1 || r.macd_confirmed === true) ? "是"
      : ((r.macd_confirmed === 0 || r.macd_confirmed === false) ? "否" : "") },
  { label: "MACD说明", value: r => r.macd_note },
  { label: "备注", value: r => r.note },
  { label: "新增时间", value: r => r.added_at },
  { label: "更新时间", value: r => r.updated_at },
  { label: "距涨停最高价涨幅(%)", value: r => r.gain_from_limit_high },
  { label: "市盈率", value: r => r.pe },
  { label: "换手率(%)", value: r => r.turnover_rate },
  { label: "当日涨跌幅(%)", value: r => r.pct_chg },
  { label: "东财热度排名", value: r => r.hot_rank },
  { label: "东财热度提高名次", value: r => r.hot_rank_change },
];
const pool2CsvColumns = [
  { label: "代码", value: r => r.code },
  { label: "名称", value: r => r.name },
  { label: "触发日", value: r => r.trigger_date },
  { label: "触发价", value: r => r.trigger_price },
  { label: "前30日均换手(%)", value: r => r.avg_turnover_30d },
  { label: "当日换手(%)", value: r => r.today_turnover },
  { label: "前30日均价", value: r => r.avg_price_30d },
  { label: "备注", value: r => r.note },
  { label: "添加时间", value: r => r.added_at },
];

// 每个视图对应一份导出：键是 "板块/视图"。行取表格当前的内容（含排序和筛选）。
const EXPORTS = {};
const shownRows = (id) => document.getElementById(id).currentRows || [];
const cols = (pairs) => pairs.map(([label, value]) => ({ label, value: typeof value === "string" ? (r => r[value]) : value }));
function addExport(key, tableId, columns, name, date) {
  EXPORTS[key] = () => downloadCSV(shownRows(tableId), columns, "astock_" + name + "_" + (date || "无日期") + ".csv");
}
addExport("pool1/buy", "buy-table", pool1CsvColumns, "底部首板_重点关注", scanDate);
addExport("pool1/new", "new-table", pool1CsvColumns, "底部首板_本次新增", scanDate);
addExport("pool1/all", "all-table", pool1CsvColumns, "底部首板_完整记录", scanDate);
addExport("pool1/board", "board-table", cols([["板块", "board"], ["涨跌幅(%)", "pct_chg"], ["关注分组", "group"], ["领涨股", "leader_name"]]), "板块热门度", scanDate);
addExport("pool2/list", "vs-table", pool2CsvColumns, "地量放量", (DATA.vs_last_scan_at || "").slice(0, 10));

// ---------------------------------------------------------------------------
// 股票池三：题材短线。三块：情绪（闸门）→ 题材热度 → 当日涨停个股榜。
// 阶段/警示/综合分都是 generate_site.py 按 config.THEME_* 现算好打包进来的。
// ---------------------------------------------------------------------------
(function renderThemePool() {
  const T = DATA.theme;
  if (!T || !T.sentiment || T.sentiment.length === 0) {
    document.getElementById("theme-meta").textContent = "还没跑过这个股票池的采集（python scan_theme.py）。";
    return;
  }
  const stageBadge = (stage) => { const b = el("span", { class: "badge stage-" + stage }); b.textContent = stage; return b; };
  const fmtTime = (t) => t ? t.slice(0, 2) + ":" + t.slice(2, 4) + ":" + t.slice(4, 6) : "";
  const pctOrBlank = (v) => v == null ? "" : pctCell(v);

  document.getElementById("theme-meta").textContent =
    "最新交易日：" + T.latest_date + "　·　最后采集：" + (T.last_scan_at || "无") +
    "　·　涨停池只能回溯约两周，历史靠每天采集累积（目前共 " + T.sentiment.length + " 个交易日）。已排除ST和北交所，" +
    "不套用前两个池子的净资产/市值营收筛选。阶段和警示的阈值是研报/经验转述的起点值，没有单独回测过。";

  // 情绪卡片 + 警示
  const last = T.sentiment[T.sentiment.length - 1];
  const stats = document.getElementById("theme-stats");
  [
    ["情绪阶段", null, last.stage],
    ["涨停", last.zt_count + " 家"],
    ["跌停", last.dt_count == null ? "－" : last.dt_count + " 家"],
    ["炸板率", last.break_rate == null ? "－" : (last.break_rate * 100).toFixed(0) + "%"],
    ["最高连板", last.max_board + " 板"],
    ["昨日涨停今日均涨", last.prev_avg_pct == null ? "－" : (last.prev_avg_pct >= 0 ? "+" : "") + last.prev_avg_pct.toFixed(2) + "%"],
    ["两市成交额", last.market_amount_yi == null ? "－" : (last.market_amount_yi / 10000).toFixed(2) + " 万亿"],
  ].forEach(([label, value, stage]) => {
    stats.appendChild(el("div", { class: "stat" }, [
      el("div", { class: "label" }, [document.createTextNode(label)]),
      stage ? el("div", { class: "value" }, [stageBadge(stage)]) : el("div", { class: "value" }, [document.createTextNode(value)]),
    ]));
  });
  const warn = document.getElementById("theme-warn");
  last.warnings.forEach(w => warn.appendChild(text("span", "⚠ " + w, { class: "warn-tag" })));
  if (last.warnings.length === 0) warn.appendChild(text("span", "今日没有触发任何情绪警示。", { class: "meta" }));

  // 最近交易日情绪表（新→旧）
  renderTable(document.getElementById("sentiment-table"), T.sentiment.slice().reverse(), [
    { key: "date", label: "日期" },
    { label: "阶段", render: r => stageBadge(r.stage), sort: r => r.max_board },
    { label: "涨停", key: "zt_count" },
    { label: "跌停", render: r => r.dt_count == null ? "－" : r.dt_count, sort: r => r.dt_count },
    { label: "炸板率", render: r => r.break_rate == null ? "－" : (r.break_rate * 100).toFixed(0) + "%", sort: r => r.break_rate },
    { label: "最高连板", key: "max_board" },
    { label: "昨日涨停今日均涨", render: r => pctOrBlank(r.prev_avg_pct), sort: r => r.prev_avg_pct },
    { label: "昨日连板今日均涨", render: r => pctOrBlank(r.prev_lb_avg_pct), sort: r => r.prev_lb_avg_pct },
    { label: "上证", render: r => pctOrBlank(r.sh_pct), sort: r => r.sh_pct },
    { label: "创业板指", render: r => pctOrBlank(r.cyb_pct), sort: r => r.cyb_pct },
    { label: "警示", render: r => r.warnings.length ? r.warnings.join("；") : "", cls: "note" },
  ]);

  // 概念题材热度
  document.getElementById("concept-table-meta").textContent = T.concepts.length
    ? "来自同花顺涨停池的“涨停原因”（编辑归纳的题材标签）；一只股票有几个标签就算进几个题材，回购/增持/业绩这类公司事件标签不算。" +
      "同义标签不合并（如“机器人”和“人形机器人”分开）。阶段口径同下面的行业表，但炸板股没有原因标签，这张表判断不了“分歧”。"
    : "最新交易日的涨停原因没取到，个股题材暂时按行业算。";
  renderTable(document.getElementById("concept-table"), T.concepts, [
    { key: "tag", label: "题材" },
    { label: "阶段", render: r => stageBadge(r.stage), sort: r => config_stage_order(r.stage) },
    { label: "今日涨停", key: "zt_count" },
    { label: "较昨日", render: r => r.delta == null ? "" : (r.delta > 0 ? "+" + r.delta : String(r.delta)), sort: r => r.delta },
    { label: "近" + T.cfg.fade_lookback + "日涨停", render: r => r.history.join(" → "), sort: r => r.history.reduce((a, b) => a + b, 0) },
    { label: "最高连板", key: "max_board" },
    { label: "涨停股成交额", render: r => r.amount_yi.toFixed(1) + "亿", sort: r => r.amount_yi },
    { label: "题材龙头", key: "leader" },
  ]);

  // 行业热度
  document.getElementById("theme-table-meta").textContent =
    "阶段：萌芽（今日1~2家）→ 发酵（" + T.cfg.ferment_min + "~" + (T.cfg.climax_min - 1) + "家）→ 高潮（" + T.cfg.climax_min +
    "家以上）；题材内炸板率超过 " + (T.cfg.diverge_break_rate * 100).toFixed(0) + "% 为分歧；近" + T.cfg.fade_lookback +
    "日出现过规模、今天回落到发酵线以下或只剩峰值一半为退潮。行业口径是东财给每只股票标的行业（名称被接口截断到4个字），" +
    "不是概念题材（概念题材在旁边那一页）。";
  renderTable(document.getElementById("theme-table"), T.themes, [
    { key: "industry", label: "行业" },
    { label: "阶段", render: r => stageBadge(r.stage), sort: r => config_stage_order(r.stage) },
    { label: "今日涨停", key: "zt_count" },
    { label: "较昨日", render: r => r.delta == null ? "" : (r.delta > 0 ? "+" + r.delta : String(r.delta)), sort: r => r.delta },
    { label: "近" + T.cfg.fade_lookback + "日涨停", render: r => r.history.join(" → "), sort: r => r.history.reduce((a, b) => a + b, 0) },
    { label: "炸板", key: "zb_count" },
    { label: "炸板率", render: r => r.break_rate == null ? "" : (r.break_rate * 100).toFixed(0) + "%", sort: r => r.break_rate },
    { label: "最高连板", key: "max_board" },
    { label: "涨停股成交额", render: r => r.amount_yi.toFixed(1) + "亿", sort: r => r.amount_yi },
    { label: "题材龙头", key: "leader" },
  ]);
  function config_stage_order(stage) { return { "高潮": 5, "发酵": 4, "分歧": 3, "萌芽": 2, "退潮": 1 }[stage] || 0; }

  // 当日涨停个股榜
  document.getElementById("theme-stock-meta").textContent =
    "综合分（初版，0~100）= " + Object.entries(T.cfg.weights).map(([k, v]) => k + v).join(" / ") +
    " 加权，各项子分 0~10，再减去风险扣分；鼠标悬停在分数上看明细；拿不到的子项（没有历史行情、龙虎榜没发布）不计入、权重重新归一。" +
    "量比 = 当天成交量 / 前5个交易日平均成交量。风险 = 近30天公告标题关键词（立案/退市风险/减持/监管函问询/严重异动/诉讼冻结）+ 未来30天解禁 + 每股净资产≤1元；按标题匹配会有误报漏报，悬停看标题、点开原文核对。回测显示综合分挑不出赚钱的股票（见「历史回测」板块），只能当信息汇总看，不是买入依据，也不是上涨概率。主题材 = 涨停原因里今天涨停家数最多的那个（不足2只时退回行业，名称后标“行业”），题材阶段/家数/身位都按它算。封单占比 = 封板资金 / 流通市值。" +
    "股性 = 近250日（不含今天）涨停次数、涨停次日平均涨幅/上涨率、涨停次日继续涨停的比例（样本少时只是参考）；" +
    "位置 = 收盘价在近一年的分位（越低越是低位）、近10日涨幅、偏离20日线、距一年高点、5/10/20日均线多头。" +
    "龙虎榜 = 当天龙虎榜净买额，悬停看上榜原因和席位；机构净买只统计买卖前五席位里的“机构专用”；" +
    (T.known_seats ? "" : "“知名席位”名单还是空的（config.THEME_KNOWN_SEATS 里自己填营业部关键词后才会出这一列）；") +
    (T.lhb_ready ? "" : "最新交易日的龙虎榜还没发布（一般傍晚才出），所以这天的龙虎榜列显示“待发布”、也不计入综合分；") +
    "点表头可排序，点一行看K线（弹窗里滚轮切换上/下一只）。";
  const yiCell = (v, suffix) => { if (v == null || isNaN(v)) return "－"; const sp = el("span", { class: v >= 0 ? "pct-pos" : "pct-neg" }); sp.textContent = (v >= 0 ? "+" : "") + v.toFixed(2) + "亿" + (suffix || ""); return sp; };
  // 龙虎榜列：榜单还没发布 → "待发布"；发布了但没上榜 → "－"；上榜 → 净买额，悬停看原因/解读/席位。
  function lhbNetCell(r) {
    if (!r.lhb_ready) return "待发布";
    if (!r.lhb) return "－";
    const sp = yiCell(r.lhb.net_buy_yi);
    const seatLines = (r.lhb.seats || []).map(([n, b, s]) => n + "　买" + (b / 1e4).toFixed(0) + "万 卖" + (s / 1e4).toFixed(0) + "万");
    sp.title = ["上榜原因：" + r.lhb.reasons, r.lhb.interp ? "解读：" + r.lhb.interp : "",
      r.lhb.net_ratio != null ? "净买额占当日成交：" + r.lhb.net_ratio.toFixed(2) + "%" : "",
      r.lhb.hk_net_yi ? "沪深股通净买：" + r.lhb.hk_net_yi.toFixed(2) + "亿" : "",
      seatLines.length ? "前几大席位（仅买卖前五）：\\n" + seatLines.join("\\n") : "席位明细还没取到"].filter(Boolean).join("\\n");
    return sp;
  }
  // 风险列：没查到公告 → "未查"（不等于没风险）；查过没命中 → "－"；命中 → 类型+扣分，悬停看公告标题。
  function riskCell(r) {
    if (r.risks == null) return "未查";
    if (r.risks.length === 0) return "－";
    const sp = el("span", { class: "warn-tag" });
    sp.textContent = r.risks.map(f => f.type).join("、") + (r.penalty ? " −" + r.penalty : "");
    sp.title = r.risks.map(f => (f.date ? f.date + "　" : "") + f.title).join("\\n");
    return sp;
  }
  const LC_ORDER = ["启动迹象", "有苗头", "沉寂", "已拉升", "高位未深跌", "近期暴涨", "无暴涨史"];
  const trendCell = (r, k) => !r.cycle || r.cycle[k] == null ? "－" : (r.cycle[k] ? "✅ 上" : "下");
  const trendSort = (r, k) => !r.cycle || r.cycle[k] == null ? null : Number(r.cycle[k]);
  const themeStockColumns = [
    { key: "code", label: "代码" },
    { key: "name", label: "名称" },
    { label: "综合分", render: r => { const sp = text("span", r.score.toFixed(1)); sp.title = Object.entries(r.sub_scores).map(([k, v]) => k + "：" + v).join("　") + (r.penalty ? "　｜　加权分 " + r.base_score + " − 风险扣分 " + r.penalty : ""); return sp; }, sort: r => r.score },
    { label: "风险", render: riskCell, sort: r => r.risks == null ? null : r.penalty },
    // —— 大周期（月/季/年线和历史大行情）——
    { label: "大周期", render: r => { if (!r.cycle) return "－"; const b = text("span", r.cycle.stage, { class: "badge lc-" + r.cycle.stage }); b.title = cycleSummary(r.cycle); return b; },
      sort: r => r.cycle ? -LC_ORDER.indexOf(r.cycle.stage) : null },
    { label: "月线", render: r => trendCell(r, "above_m"), sort: r => trendSort(r, "above_m") },
    { label: "季线", render: r => trendCell(r, "above_q"), sort: r => trendSort(r, "above_q") },
    { label: "年线", render: r => trendCell(r, "above_y"), sort: r => trendSort(r, "above_y") },
    { label: "8年大行情", render: r => r.cycle ? r.cycle.rounds + "轮" : "－", sort: r => r.cycle && r.cycle.rounds },
    { label: "上轮涨幅", render: r => r.cycle && r.cycle.rounds ? "+" + r.cycle.surge_pct + "%" : "－", sort: r => r.cycle && r.cycle.surge_pct },
    { label: "见顶月份", render: r => r.cycle && r.cycle.rounds ? r.cycle.peak_month : "－", sort: r => r.cycle && r.cycle.months_since_peak },
    { label: "距前高", render: r => r.cycle && r.cycle.rounds ? pctCell(r.cycle.from_peak) : "－", sort: r => r.cycle && r.cycle.from_peak },
    { label: "5年分位", render: r => r.cycle ? r.cycle.pos5y.toFixed(0) + "%" : "－", sort: r => r.cycle && r.cycle.pos5y },
    { key: "industry", label: "行业" },
    { key: "theme", label: "主题材" },
    { label: "题材阶段", render: r => stageBadge(r.theme_stage), sort: r => config_stage_order(r.theme_stage) },
    { label: "题材涨停数", key: "theme_zt_count" },
    { label: "题材内身位", render: r => r.rank_in_theme === 1 ? "龙头" : "第" + r.rank_in_theme, sort: r => -r.rank_in_theme },
    { label: "连板数", key: "board_count" },
    { label: "首次封板", render: r => fmtTime(r.first_seal), sort: r => r.first_seal ? -Number(r.first_seal) : null },
    { label: "炸板次数", key: "break_count" },
    { label: "封单占比", render: r => r.seal_ratio == null ? "" : r.seal_ratio.toFixed(2) + "%", sort: r => r.seal_ratio },
    { label: "换手率", render: r => r.turnover_rate == null ? "" : r.turnover_rate.toFixed(2) + "%", sort: r => r.turnover_rate },
    { label: "量比", render: r => r.vol_ratio == null ? "－" : r.vol_ratio.toFixed(2), sort: r => r.vol_ratio },
    { label: "成交额", render: r => r.amount_yi == null ? "" : r.amount_yi.toFixed(2) + "亿", sort: r => r.amount_yi },
    { label: "流通市值", render: r => r.float_cap_yi == null ? "" : r.float_cap_yi.toFixed(1) + "亿", sort: r => r.float_cap_yi },
    { label: "涨停原因", key: "reason" },
    // —— 股性（近250日，不含今天）——
    { label: "近250日涨停", render: r => r.character ? String(r.character.n_limit_up) : "－", sort: r => r.character && r.character.n_limit_up },
    { label: "涨停次日均涨", render: r => r.character && r.character.next_avg != null ? pctCell(r.character.next_avg) : "－", sort: r => r.character && r.character.next_avg },
    { label: "次日上涨率", render: r => r.character && r.character.next_up_rate != null ? (r.character.next_up_rate * 100).toFixed(0) + "%（" + r.character.n_next + "次）" : "－", sort: r => r.character && r.character.next_up_rate },
    { label: "连板晋级率", render: r => r.character && r.character.promote_rate != null ? (r.character.promote_rate * 100).toFixed(0) + "%" : "－", sort: r => r.character && r.character.promote_rate },
    // —— 位置 ——
    { label: "一年分位", render: r => r.character ? r.character.pos250.toFixed(0) + "%" : "－", sort: r => r.character && r.character.pos250 },
    { label: "近10日涨幅", render: r => r.character && r.character.gain10 != null ? pctCell(r.character.gain10) : "－", sort: r => r.character && r.character.gain10 },
    { label: "偏离20日线", render: r => r.character ? pctCell(r.character.dev_ma20) : "－", sort: r => r.character && r.character.dev_ma20 },
    { label: "距一年高点", render: r => r.character ? pctCell(r.character.from_high250) : "－", sort: r => r.character && r.character.from_high250 },
    { label: "均线多头", render: r => r.character ? (r.character.ma_bull ? "✅" : "－") : "－", sort: r => r.character && (r.character.ma_bull ? 1 : 0) },
    // —— 龙虎榜 ——
    { label: "龙虎榜净买", render: lhbNetCell, sort: r => r.lhb ? r.lhb.net_buy_yi : null },
    { label: "机构净买", render: r => r.lhb && r.lhb.inst_n ? yiCell(r.lhb.inst_net_yi, "（" + r.lhb.inst_n + "席）") : (r.lhb && r.lhb.seats_fetched ? "－" : ""), sort: r => r.lhb && r.lhb.inst_net_yi },
  ].concat(T.known_seats ? [{ label: "知名席位净买", render: r => r.lhb && r.lhb.known_n ? yiCell(r.lhb.known_net_yi, "（" + r.lhb.known_n + "席）") : (r.lhb && r.lhb.seats_fetched ? "－" : ""), sort: r => r.lhb && r.lhb.known_net_yi }] : []);
  renderTable(document.getElementById("theme-stock-table"), T.stocks, themeStockColumns, withChartClick);

  const fromCycle = (k) => (r) => { const v = r.cycle ? r.cycle[k] : ""; return v === true ? "是" : (v === false ? "否" : v); };
  const csvCols = [
    { label: "代码", value: r => r.code }, { label: "名称", value: r => r.name },
    { label: "综合分", value: r => r.score }, { label: "行业", value: r => r.industry },
    ...[["大周期", "stage"], ["月线上方", "above_m"], ["季线上方", "above_q"], ["年线上方", "above_y"], ["8年大行情轮数", "rounds"],
      ["上轮涨幅(%)", "surge_pct"], ["见顶月份", "peak_month"], ["距前高(%)", "from_peak"], ["最深回撤(%)", "drawdown"],
      ["5年分位(%)", "pos5y"]].map(([label, key]) => ({ label, value: fromCycle(key) })),
    { label: "主题材", value: r => r.theme }, { label: "涨停原因", value: r => r.reason }, { label: "题材阶段", value: r => r.theme_stage }, { label: "题材涨停数", value: r => r.theme_zt_count },
    { label: "题材内身位", value: r => r.rank_in_theme }, { label: "连板数", value: r => r.board_count },
    { label: "首次封板", value: r => fmtTime(r.first_seal) }, { label: "炸板次数", value: r => r.break_count },
    { label: "封单占比(%)", value: r => r.seal_ratio }, { label: "换手率(%)", value: r => r.turnover_rate },
    { label: "量比", value: r => r.vol_ratio }, { label: "成交额(亿)", value: r => r.amount_yi }, { label: "流通市值(亿)", value: r => r.float_cap_yi },
    { label: "涨跌幅(%)", value: r => r.pct_chg }, { label: "交易日", value: r => r.trigger_date },
    { label: "近250日涨停次数", value: r => r.character && r.character.n_limit_up },
    { label: "涨停次日平均涨幅(%)", value: r => r.character && r.character.next_avg },
    { label: "涨停次日上涨率", value: r => r.character && r.character.next_up_rate },
    { label: "连板晋级率", value: r => r.character && r.character.promote_rate },
    { label: "一年分位(%)", value: r => r.character && r.character.pos250 },
    { label: "近10日涨幅(%)", value: r => r.character && r.character.gain10 },
    { label: "偏离20日线(%)", value: r => r.character && r.character.dev_ma20 },
    { label: "距一年高点(%)", value: r => r.character && r.character.from_high250 },
    { label: "均线多头", value: r => r.character && (r.character.ma_bull ? "是" : "否") },
    { label: "龙虎榜净买(亿)", value: r => r.lhb && r.lhb.net_buy_yi },
    { label: "龙虎榜机构净买(亿)", value: r => r.lhb && r.lhb.inst_net_yi },
    { label: "龙虎榜上榜原因", value: r => r.lhb && r.lhb.reasons },
    { label: "风险扣分", value: r => r.penalty },
    { label: "风险项", value: r => r.risks == null ? "未查" : r.risks.map(f => f.type + "：" + f.title).join("；") },
  ];
  addExport("theme/stocks", "theme-stock-table", csvCols, "题材短线_个股榜", T.latest_date);
  const heatCols = (first, key) => cols([
    [first, key], ["阶段", "stage"], ["今日涨停", "zt_count"], ["较昨日", "delta"],
    ["近" + T.cfg.fade_lookback + "日涨停", r => r.history.join(" / ")], ["最高连板", "max_board"],
    ["涨停股成交额(亿)", "amount_yi"], ["题材龙头", "leader"]]);
  addExport("theme/concept", "concept-table", heatCols("题材", "tag"), "题材短线_概念题材", T.latest_date);
  addExport("theme/industry", "theme-table",
    heatCols("行业", "industry").concat(cols([["炸板", "zb_count"], ["炸板率", "break_rate"]])), "题材短线_行业热度", T.latest_date);
  addExport("theme/sentiment", "sentiment-table", cols([
    ["日期", "date"], ["阶段", "stage"], ["涨停", "zt_count"], ["跌停", "dt_count"], ["炸板率", "break_rate"],
    ["最高连板", "max_board"], ["昨日涨停今日均涨(%)", "prev_avg_pct"], ["昨日连板今日均涨(%)", "prev_lb_avg_pct"],
    ["上证(%)", "sh_pct"], ["创业板指(%)", "cyb_pct"], ["警示", r => r.warnings.join("；")]]), "题材短线_市场情绪", T.latest_date);
})();

// ---------------------------------------------------------------------------
// 历史回测：backtest_theme.py 算好的结论（backtest_result.json），这里只负责展示。
// ---------------------------------------------------------------------------
(function renderBacktest() {
  const B = DATA.backtest;
  if (!B) { document.getElementById("bt-meta").textContent = "还没跑过回测（python backtest_theme.py）。"; return; }
  const sign = (v, d) => v == null ? "－" : (v >= 0 ? "+" : "") + v.toFixed(d == null ? 2 : d);
  const pct = (v) => v == null ? "－" : pctCell(v);
  const rate = (v) => v == null ? "－" : (v * 100).toFixed(0) + "%";
  const o = B.overall, cal = B.calibration;
  document.getElementById("bt-meta").textContent =
    "样本：" + B.range[0] + " ~ " + B.range[1] + "（" + B.days + " 个交易日，" + B.samples + " 个涨停股样本）　·　生成于 " + B.generated_at +
    "　·　收益口径：次日开盘价买入（开盘即涨停的算买不到，剔除），T+2 或 T+5 收盘卖出，扣 " + B.cost + "% 往返成本。" +
    "下面都是历史频率，不是这次的上涨概率。";
  const stats = document.getElementById("bt-stats");
  [["次日能买到的比例", rate(o.fill_rate)],
   ["T+2 平均收益", sign(o.mean2) + "%"], ["T+2 胜率", rate(o.win2)], ["T+2 盈亏比", o.pl2 == null ? "－" : o.pl2.toFixed(2)],
   ["T+5 平均收益", sign(o.mean5) + "%"], ["T+5 胜率", rate(o.win5)],
   ["次日收盘溢价（需已持有）", sign(o.next_close) + "%"]].forEach(([label, value]) => {
    stats.appendChild(el("div", { class: "stat" }, [
      el("div", { class: "label" }, [document.createTextNode(label)]),
      el("div", { class: "value" }, [document.createTextNode(value)])]));
  });

  document.getElementById("bt-factor-meta").textContent =
    "IC = 每个交易日里，因子分高低和之后 T+2 收益高低的秩相关，再对所有交易日取平均。0 = 完全没用；0.05 左右算有点用；" +
    "负数 = 分越高反而越差。t 绝对值 ≥2 才比较不像是碰巧（同时看了多个因子，偶尔碰上一个也正常）。" +
    "训练段 " + cal.train_range.join(" ~ ") + "，检验段 " + cal.test_range.join(" ~ ") + "。";
  const cand = cal.candidates, ic = cand["按训练段IC"];
  const curTest = cand["现行权重"].test;
  document.getElementById("bt-conclusion").textContent =
    "结论：这段时间里，涨停股次日开盘买入、T+2 卖出平均 " + sign(o.mean2) + "%（胜率 " + rate(o.win2) + "）。" +
    "现行综合分在检验段里，分数最高的20%平均 " + sign(curTest.top.mean2) + "%，全部股票平均 " + sign(curTest.all.mean2) + "%" +
    (curTest.top.mean2 <= 0 ? "——分数高的股票照样没赚到钱。" : "。") +
    (cal.recommend_new ? "按训练段定的新权重在检验段有改善。" : "换权重也没有明显改善。");
  document.getElementById("theme-bt-note").textContent =
    "⚠️ 历史回测：综合分最高的20%，次日开盘买入、T+2 卖出平均 " + sign(curTest.top.mean2) + "%（检验段 " +
    cal.test_range.join(" ~ ") + "）。分高不代表能赚钱，详见「历史回测」板块。";
  const factorRows = Object.entries(cal.factors).map(([name, f]) => {
    const all = f.all;
    const verdict = all.ic == null ? "样本不足"
      : (all.t >= 2 && f.train.ic > 0 && f.test.ic > 0) ? (all.ic >= 0.03 ? "有点用" : "很弱")
      : (all.t <= -2 && f.train.ic < 0 && f.test.ic < 0) ? (all.ic <= -0.03 ? "方向反了" : "很弱（反向）")
      : "看不出作用";
    return { name, cur: cand["现行权重"].weights[name] || 0, neu: ic ? ic.weights[name] || 0 : null, all, all5: f.all5, next: f.next, train: f.train, test: f.test, verdict };
  });
  const icText = (x) => x.ic == null ? "－" : sign(x.ic, 3) + "（t " + sign(x.t, 1) + "）";
  renderTable(document.getElementById("bt-factor-table"), factorRows, [
    { key: "name", label: "因子" },
    { label: "结论", key: "verdict" },
    { label: "全期IC", render: r => icText(r.all), sort: r => r.all.ic },
    { label: "训练段IC", render: r => icText(r.train), sort: r => r.train.ic },
    { label: "检验段IC", render: r => icText(r.test), sort: r => r.test.ic },
    { label: "全期IC（T+5）", render: r => icText(r.all5), sort: r => r.all5.ic },
    { label: "对次日收盘溢价的IC（已持有视角）", render: r => icText(r.next), sort: r => r.next.ic },
    { label: "现行权重", key: "cur" },
    { label: "按训练段IC算出的权重", render: r => r.neu == null ? "－" : String(r.neu), sort: r => r.neu },
  ]);

  const weightRows = Object.entries(cand).map(([name, c]) => ({ name, t: c.test }));
  renderTable(document.getElementById("bt-weight-table"), weightRows, [
    { key: "name", label: "方案" },
    { label: "综合分IC", render: r => icText(r.t.ic2), sort: r => r.t.ic2.ic },
    { label: "当天分数前20%：T+2均值", render: r => pct(r.t.top.mean2), sort: r => r.t.top.mean2 },
    { label: "前20%胜率", render: r => rate(r.t.top.win2), sort: r => r.t.top.win2 },
    { label: "后20%：T+2均值", render: r => pct(r.t.bottom.mean2), sort: r => r.t.bottom.mean2 },
    { label: "全部：T+2均值", render: r => pct(r.t.all.mean2), sort: r => r.t.all.mean2 },
    { label: "前20%：T+5均值", render: r => pct(r.t.top.mean5), sort: r => r.t.top.mean5 },
  ]);

  const day = B.range[1];
  addExport("backtest/factor", "bt-factor-table", cols([
    ["因子", "name"], ["结论", "verdict"], ["全期IC", r => r.all.ic], ["全期t", r => r.all.t],
    ["训练段IC", r => r.train.ic], ["检验段IC", r => r.test.ic], ["全期IC_T+5", r => r.all5.ic],
    ["对次日收盘溢价IC", r => r.next.ic], ["现行权重", "cur"], ["按训练段IC的权重", "neu"]]), "回测_因子", day);
  addExport("backtest/weight", "bt-weight-table", cols([
    ["方案", "name"], ["检验段IC", r => r.t.ic2.ic], ["t", r => r.t.ic2.t], ["前20%_T+2均值(%)", r => r.t.top.mean2],
    ["前20%胜率", r => r.t.top.win2], ["后20%_T+2均值(%)", r => r.t.bottom.mean2], ["全部_T+2均值(%)", r => r.t.all.mean2],
    ["前20%_T+5均值(%)", r => r.t.top.mean5]]), "回测_权重方案", day);
  // 分组统计一次导出所有维度，不只是下拉框里选中的那个
  EXPORTS["backtest/bucket"] = () => downloadCSV(
    Object.entries(B.buckets).flatMap(([name, rows]) => rows.map(r => Object.assign({ dim: name }, r))),
    cols([["维度", "dim"], ["分组", "bucket"], ["样本", "n"], ["次日能买到", "fill_rate"], ["次日收盘溢价(%)", "next_close"],
      ["T+2均值(%)", "mean2"], ["T+2中位(%)", "median2"], ["T+2胜率", "win2"], ["T+2盈亏比", "pl2"], ["T+2最差5%", "p5_2"],
      ["T+5均值(%)", "mean5"], ["T+5胜率", "win5"]]), "astock_回测_分组统计_" + day + ".csv");

  const dim = document.getElementById("bt-dim");
  Object.keys(B.buckets).forEach(k => dim.appendChild(el("option", { value: k }, [document.createTextNode(k)])));
  const showDim = () => renderTable(document.getElementById("bt-bucket-table"), B.buckets[dim.value], [
    { key: "bucket", label: dim.value },
    { label: "样本", key: "n" },
    { label: "次日能买到", render: r => rate(r.fill_rate), sort: r => r.fill_rate },
    { label: "次日收盘溢价", render: r => pct(r.next_close), sort: r => r.next_close },
    { label: "T+2均值", render: r => pct(r.mean2), sort: r => r.mean2 },
    { label: "T+2中位", render: r => pct(r.median2), sort: r => r.median2 },
    { label: "T+2胜率", render: r => rate(r.win2), sort: r => r.win2 },
    { label: "T+2盈亏比", render: r => r.pl2 == null ? "－" : r.pl2.toFixed(2), sort: r => r.pl2 },
    { label: "T+2最差5%", render: r => pct(r.p5_2), sort: r => r.p5_2 },
    { label: "T+5均值", render: r => pct(r.mean5), sort: r => r.mean5 },
    { label: "T+5胜率", render: r => rate(r.win5), sort: r => r.win5 },
  ]);
  dim.addEventListener("change", showDim);
  showDim();
  document.getElementById("bt-limits").textContent = "这份回测做不到的：" + B.limitations.map((s, i) => (i + 1) + ". " + s).join(" ");
})();

// ---------------------------------------------------------------------------
// 首页卡片 + 分板块切换。地址栏的 #板块/视图 决定显示什么，浏览器后退键可用，链接可以直接发给别人。
// ---------------------------------------------------------------------------
(function renderHome() {
  const T = DATA.theme, B = DATA.backtest;
  const vs = DATA.volume_surge_signals;
  const vsDay = vs.reduce((m, r) => (r.trigger_date || "") > m ? r.trigger_date : m, "");
  const last = T && T.sentiment && T.sentiment.length ? T.sentiment[T.sentiment.length - 1] : null;
  const sign = v => (v >= 0 ? "+" : "") + v.toFixed(2) + "%";
  const hot = T && T.concepts ? T.concepts.slice(0, 3).map(c => c.tag + " " + c.zt_count).join("、") : "";
  const cards = [
    { page: "pool1", title: "🎯 底部首板", desc: "30 个交易日内第一次涨停、位置不高的股票，等回调 3%~7%。",
      nums: [["买点区间", buySignals.length + " 只"], ["本次新增", newSignals.length + " 只"], ["累计信号", DATA.signals.length + " 条"]],
      foot: "扫描于 " + (DATA.last_scan_at || "无") },
    { page: "pool2", title: "🔍 放量突破", desc: "长期地量之后，第一天明显放量的股票。",
      nums: [["最新触发日新增", vs.filter(r => r.trigger_date === vsDay).length + " 只"], ["名单总数", vs.length + " 只"]],
      foot: "扫描于 " + (DATA.vs_last_scan_at || "无") },
    { page: "theme", title: "🔥 题材短线", desc: "当天涨停股的题材、身位、封板和资金情况。" + (hot ? "热门题材：" + hot + "。" : ""),
      nums: last ? [["情绪阶段", last.stage], ["涨停", last.zt_count + " 家"], ["最高连板", last.max_board + " 板"]] : [],
      foot: last ? "交易日 " + T.latest_date : "还没有数据" },
    { page: "backtest", title: "🧪 历史回测",
      desc: "题材短线这套打分，过去一年到底有没有用。" +
        (B && B.calibration.candidates["现行权重"].test.top.mean2 <= 0 ? "目前结论：分数高的股票也没赚到钱。" : ""),
      nums: B ? [["次日开盘买 T+2 平均", sign(B.overall.mean2)], ["胜率", (B.overall.win2 * 100).toFixed(0) + "%"]] : [],
      foot: B ? B.range[0] + " ~ " + B.range[1] : "还没跑过回测" },
  ];
  const box = document.getElementById("home-cards");
  cards.forEach(c => {
    box.appendChild(el("a", { class: "card", href: "#" + c.page }, [
      text("div", c.title, { class: "title" }),
      text("div", c.desc, { class: "desc" }),
      el("div", { class: "nums" }, c.nums.map(([label, value]) => el("div", { class: "num" }, [
        text("div", label, { class: "label" }), text("div", value, { class: "value" })]))),
      el("div", { class: "foot" }, [text("span", c.foot), text("span", "查看完整内容 →", { class: "go" })]),
    ]));
  });
})();

const PAGES = Array.from(document.querySelectorAll(".page"));
const viewsOf = page => Array.from(page.querySelectorAll(".view"));
let shownPage = null;
function route() {
  const [pageName, viewName] = location.hash.slice(1).split("/");
  const page = PAGES.find(p => p.dataset.page === pageName) || PAGES[0];
  PAGES.forEach(p => { p.hidden = p !== page; });
  document.querySelectorAll("#nav a").forEach(a => a.classList.toggle("active", a.dataset.page === page.dataset.page));
  // 窄屏上导航要横向滚动：把当前板块滚到看得见的位置
  const nav = document.getElementById("nav"), current = nav.querySelector("a.active");
  nav.scrollLeft = current.offsetLeft - (nav.clientWidth - current.offsetWidth) / 2;
  const views = viewsOf(page);
  const view = views.find(v => v.dataset.view === viewName) || views[0];
  views.forEach(v => { v.hidden = v !== view; });
  const bar = page.querySelector(".subbar");
  if (bar) {
    bar.innerHTML = "";
    if (views.length > 1) views.forEach(v => {
      const tab = text("button", v.dataset.label, { class: "subtab" + (v === view ? " active" : "") });
      tab.addEventListener("click", () => { location.hash = page.dataset.page + "/" + v.dataset.view; });
      bar.appendChild(tab);
    });
    const exporter = EXPORTS[page.dataset.page + "/" + view.dataset.view];
    if (exporter) {
      const btn = text("button", "📥 下载「" + view.dataset.label + "」CSV", { class: "btn" });
      btn.addEventListener("click", exporter);
      bar.appendChild(btn);
    }
  }
  if (shownPage !== page) window.scrollTo(0, 0);
  shownPage = page;
}
window.addEventListener("hashchange", () => { closeChart(); route(); });
route();
</script>
</body>
</html>
"""


PRICE_HISTORY_DAYS = 120  # 给K线图用，取每只股票最近N个交易日的本地缓存行情


def build_price_history(codes: set[str]) -> dict:
    """给点进去看K线图这个功能打包数据。数据来自 price_cache 本地缓存——扫描时
    （_get_history_with_cache）早就拉取过了，这里只是重新读出来打包进网页，不会
    再发起任何新的网络请求，跟扫描速度完全无关。

    压缩成 [date, open, high, low, close, volume] 数组而不是带字段名的对象，
    省掉重复的key名字，网页体积能小不少。
    """
    history = {}
    for code in codes:
        rows = db.get_cached_history(code)
        if not rows:
            continue
        rows = rows[-PRICE_HISTORY_DAYS:]
        history[code] = [
            [r["date"], r["open"], r["high"], r["low"], r["close"], r["volume"]]
            for r in rows
        ]
    return history


def build_fundamentals(codes: set[str]) -> dict:
    """给K线弹窗的基本面面板打包数据：每股净资产/净利润/毛利率/净利率/ROE/负债率/
    净利润趋势，来自 book_value_cache（check_book_value.py 查财报缓存的，不是
    每次生成网页时现查——这些数据本来就是"按季度更新，不用每天查"的东西）。
    """
    cache = db.get_all_book_value_cache()
    fundamentals = {}
    for code in codes:
        row = cache.get(code)
        if not row:
            continue
        entry = {"book_value_per_share": row.get("book_value_per_share")}
        if row.get("extra_json"):
            try:
                entry.update(json.loads(row["extra_json"]))
            except (TypeError, ValueError):
                pass
        if any(v is not None for v in entry.values()):
            fundamentals[code] = entry
    return fundamentals


def enrich_buy_signals(signals: list[dict], scan_date: str = "") -> None:
    """给"回调至买点区间"的信号、以及"本次扫描新增"的信号（added_at 日期 == scan_date）
    补五个当日指标（直接写进信号字典，随网页一起打包）：
      - pct_chg: 最新交易日涨跌幅(%)，用 price_cache 最近两个收盘价算。
      - gain_from_limit_high: 最新收盘价相对"首板涨停日最高价"的涨幅(%)，负数=比涨停日最高价低；
        用本地 price_cache 算，不发网络请求。
      - turnover_rate: 最新交易日换手率(%)，同样来自 price_cache。
      - pe: 市盈率，腾讯实时行情接口批量查一次。
      - hot_rank / hot_rank_change: 东方财富人气榜最新排名、比前一交易日提高的名次
        （正数=排名提高）。每只股票单独查一次，用线程池并发（纯 HTTP，没有 V8 的问题）。
    任何一项查不到都只是留空，不影响网页生成。
    """
    buy = [s for s in signals
           if s.get("status") == "buy_signal"
           or (scan_date and (s.get("added_at") or "")[:10] == scan_date)]
    if not buy:
        return
    for s in buy:
        rows = db.get_cached_history(s["code"])
        if not rows:
            continue
        last = rows[-1]
        limit_day = next((r for r in rows if r["date"] == s["trigger_date"]), None)
        if limit_day and limit_day.get("high") and last.get("close"):
            s["gain_from_limit_high"] = round((last["close"] / limit_day["high"] - 1) * 100, 2)
        s["turnover_rate"] = last.get("turnover_rate")
        # 不直接用缓存里的 pct_chg 列（增量缓存拼接处那一天可能是空值），用最近两个
        # 收盘价自己算，保证有值。
        if len(rows) >= 2 and rows[-2].get("close") and last.get("close"):
            s["pct_chg"] = round((last["close"] / rows[-2]["close"] - 1) * 100, 2)
    codes = sorted({s["code"] for s in buy})
    pe_map = ds.get_pe_map_via_tencent(codes)
    with ThreadPoolExecutor(max_workers=8) as ex:
        hot_map = dict(zip(codes, ex.map(ds.get_hot_rank_change, codes)))
    for s in buy:
        s["pe"] = pe_map.get(s["code"])
        hot = hot_map.get(s["code"])
        if hot:
            s["hot_rank"] = hot["rank"]
            s["hot_rank_prev"] = hot["prev_rank"]
            s["hot_rank_change"] = hot["change"]


def write_long_files(data: dict) -> None:
    """long/<代码>.json：最近15年的月线，网页点开月/季/年K时按需加载。为了不让仓库每天涨
    一大截，已有文件的数据日期落后不到7天就不重写（当月那根，网页打开时用实时价补最新）。"""
    os.makedirs(config.LONG_KLINE_DIR, exist_ok=True)
    for code, stock in data.items():
        path = os.path.join(config.LONG_KLINE_DIR, code + ".json")
        last = stock["last_date"]
        try:
            with open(path, encoding="utf-8") as f:
                old = json.load(f)["d"]
            if (datetime.fromisoformat(last) - datetime.fromisoformat(old)).days < 7:
                continue
        except (OSError, ValueError, KeyError, TypeError):
            pass
        rows = [[m, round(float(o), 3), round(float(h), 3), round(float(low), 3), round(float(c), 3), int(v)]
                for m, o, h, low, c, v in zip(stock["months"], stock["open"], stock["high"],
                                              stock["low"], stock["close"], stock["volume"])][-180:]
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"d": last, "m": rows}, f, separators=(",", ":"))


def build_theme_data() -> dict | None:
    """第三个股票池"题材短线"的网页数据：情绪表、题材热度表、当日涨停个股榜。
    原始数据来自 scan_theme.py 按日累积的表，阶段/警示/综合分在这里按 config 现算。
    """
    sent_rows = db.list_sentiment(30)
    if not sent_rows:
        return None
    dates = [r["date"] for r in sent_rows]
    zt_rows, zb_rows = db.list_zt(dates), db.list_zb(dates)
    themes = ts.build_theme_view(zt_rows, zb_rows, dates)
    concepts = ts.build_concept_view(zt_rows, dates)
    lhb_rows = db.list_lhb(dates)
    lhb_ready = any(r["date"] == dates[-1] for r in lhb_rows)  # 最新交易日的榜单发布了没有
    bvps_of = {c: v["book_value_per_share"] for c, v in db.get_all_book_value_cache().items()}
    long_data = {}
    if os.path.exists(config.LONG_DB_PATH):   # scan_theme.py 抓的月线缓存
        long_data = lc.load(r["code"] for r in zt_rows if r["date"] == dates[-1])
        write_long_files(long_data)
    return {
        "latest_date": dates[-1],
        "last_scan_at": db.get_setting("last_theme_scan_at") or "",
        "sentiment": ts.build_sentiment_view(sent_rows, zt_rows),
        "themes": themes,
        "concepts": concepts,
        "stocks": ts.build_stock_view(zt_rows, themes, dates[-1], hist_of=db.get_cached_history,
                                      lhb_rows=lhb_rows, lhb_ready=lhb_ready,
                                      risk_of=db.get_theme_risk(dates[-1]), bvps_of=bvps_of,
                                      concept_view=concepts,
                                      long_of=lambda code: lc.at(long_data, code, dates[-1])),
        "lhb_ready": lhb_ready,
        "known_seats": bool(config.THEME_KNOWN_SEATS),
        "cfg": {"ferment_min": config.THEME_FERMENT_MIN, "climax_min": config.THEME_CLIMAX_MIN,
                "diverge_break_rate": config.THEME_DIVERGE_BREAK_RATE,
                "fade_lookback": config.THEME_FADE_LOOKBACK, "weights": config.THEME_SCORE_WEIGHTS},
    }


def load_backtest() -> dict | None:
    """backtest_theme.py 的结论文件；没跑过或读不了就不展示。"""
    try:
        with open(config.BACKTEST_RESULT_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def build_data() -> dict:
    last_scan_at = db.get_setting("last_scan_at") or ""
    universe_count = db.get_setting("last_scan_universe_count") or ""
    ranking_json = db.get_setting("last_board_ranking_json")
    board_ranking = json.loads(ranking_json) if ranking_json else []
    signals = db.list_watchlist()
    enrich_buy_signals(signals, last_scan_at[:10])
    volume_surge_signals = db.list_volume_surge()
    theme = build_theme_data()
    codes = {r["code"] for r in signals} | {r["code"] for r in volume_surge_signals}
    if theme:
        codes |= {r["code"] for r in theme["stocks"]}
    return {
        "last_scan_at": last_scan_at,
        "universe_count": universe_count,
        "board_ranking": board_ranking,
        "signals": signals,
        "generated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "macd_lookback_days": config.MACD_CROSS_LOOKBACK_DAYS,
        "vs_last_scan_at": db.get_setting("last_volume_surge_scan_at") or "",
        "vs_universe_count": db.get_setting("last_volume_surge_universe_count") or "",
        "volume_surge_signals": volume_surge_signals,
        "theme": theme,
        "long_cycle": {r["code"]: r["cycle"] for r in theme["stocks"] if r.get("cycle")} if theme else {},
        "backtest": load_backtest(),
        "price_history": build_price_history(codes),
        "fundamentals": build_fundamentals(codes),
    }


def main():
    db.init_db()
    data = build_data()
    html = TEMPLATE.replace("__DATA_JSON__", json.dumps(data, ensure_ascii=False))
    with open(OUT_PATH, "w", encoding="utf-8") as f:
        f.write(html)
    print(f"已生成 {OUT_PATH}（{len(data['signals'])} 条信号，最后扫描时间 {data['last_scan_at'] or '无'}）")


if __name__ == "__main__":
    main()
