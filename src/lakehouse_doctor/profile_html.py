"""Self-contained zero-CDN HTML flame-tree report for Query Profile analysis."""

from __future__ import annotations

import json
from html import escape

from .models import ProfileReport

_PROFILE_HTML_TEMPLATE = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>__TITLE__</title>
<style>
  :root {
    --bg: #0f172a;
    --panel: #1e293b;
    --panel-alt: #162033;
    --border: #334155;
    --text: #e2e8f0;
    --muted: #94a3b8;
    --accent: #38bdf8;
    --crit: #ef4444;
    --warn: #f59e0b;
    --info: #06b6d4;
    --ok: #10b981;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    padding: 20px 26px 40px;
  }
  h1 { margin: 0 0 6px 0; font-size: 20px; }
  .sub { color: var(--muted); font-size: 13px; margin-bottom: 18px; }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(170px, 1fr));
    gap: 12px;
    margin-bottom: 20px;
  }
  .kpi {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 12px 14px;
  }
  .kpi-label { color: var(--muted); font-size: 11.5px; text-transform: uppercase; letter-spacing: 0.05em; }
  .kpi-val { font-size: 20px; font-weight: 700; margin-top: 4px; }
  .panel {
    background: var(--panel);
    border: 1px solid var(--border);
    border-radius: 8px;
    padding: 16px;
    margin-bottom: 18px;
  }
  .panel h2 { margin: 0 0 12px 0; font-size: 15px; }
  .finding {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-left: 4px solid var(--accent);
    border-radius: 6px;
    padding: 10px 12px;
    margin-bottom: 10px;
  }
  .finding.CRITICAL { border-left-color: var(--crit); }
  .finding.WARNING { border-left-color: var(--warn); }
  .finding.INFO { border-left-color: var(--info); }
  .badge {
    display: inline-block;
    padding: 2px 7px;
    border-radius: 4px;
    font-size: 11px;
    font-weight: 700;
    color: #0f172a;
    margin-right: 6px;
  }
  .badge.CRITICAL { background: var(--crit); color: #fff; }
  .badge.WARNING { background: var(--warn); }
  .badge.INFO { background: var(--info); }
  .flame-row {
    display: grid;
    grid-template-columns: 290px 1fr 140px;
    align-items: center;
    gap: 12px;
    padding: 7px 0;
    border-bottom: 1px solid rgba(51, 65, 85, 0.5);
    font-size: 13px;
  }
  .bar-track {
    position: relative;
    height: 18px;
    background: var(--bg);
    border-radius: 4px;
    overflow: hidden;
  }
  .bar-max {
    position: absolute;
    left: 0; top: 0; bottom: 0;
    background: rgba(245, 158, 11, 0.45);
    border-right: 2px solid var(--warn);
  }
  .bar-max.hot {
    background: rgba(239, 68, 68, 0.42);
    border-right-color: var(--crit);
  }
  .bar-avg {
    position: absolute;
    left: 0; top: 3px; bottom: 3px;
    background: var(--accent);
    border-radius: 2px;
  }
  table { width: 100%; border-collapse: collapse; font-size: 12.5px; }
  th, td { text-align: left; padding: 8px 10px; border-bottom: 1px solid var(--border); }
  th { color: var(--muted); font-weight: 600; }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--accent); }
  .muted { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
  <h1>Lakehouse Doctor - Query Profile Flame Report</h1>
  <div class="sub" id="sub-line"></div>
  <div class="kpi-grid" id="kpi-grid"></div>
  <div class="panel">
    <h2>Operator Flame Bars (Blue = Avg Time, Amber/Red = Max Time Skew)</h2>
    <div id="flame-tree"></div>
  </div>
  <div class="panel">
    <h2>Diagnostic Findings</h2>
    <div id="findings-list"></div>
  </div>
  <div class="panel">
    <h2>Operator Metrics Breakdown</h2>
    <div style="overflow-x:auto">
      <table>
        <thead>
          <tr>
            <th>Fragment</th>
            <th>Operator</th>
            <th>Avg ms</th>
            <th>Max ms</th>
            <th>Share</th>
            <th>Time Skew</th>
            <th>Rows Read</th>
            <th>Selectivity</th>
            <th>Peak Mem</th>
          </tr>
        </thead>
        <tbody id="op-tbody"></tbody>
      </table>
    </div>
  </div>
<script>
const REPORT = __REPORT_JSON__;

function fmtMs(v) {
  if (v === null || v === undefined) return "-";
  return v >= 1000 ? (v / 1000).toFixed(2) + "s" : v.toFixed(1) + "ms";
}
function fmtBytes(b) {
  if (!b) return "-";
  const gb = 1024 ** 3, mb = 1024 ** 2;
  if (b >= gb) return (b / gb).toFixed(2) + " GB";
  if (b >= mb) return (b / mb).toFixed(1) + " MB";
  return (b / 1024).toFixed(1) + " KB";
}
function fmtRows(n) {
  if (n === null || n === undefined) return "-";
  if (n >= 1e6) return (n / 1e6).toFixed(2) + "M";
  if (n >= 1e3) return (n / 1e3).toFixed(1) + "K";
  return String(Math.round(n));
}

document.getElementById("sub-line").innerHTML =
  `Engine: <strong>${REPORT.engine.toUpperCase()}</strong> | Query ID: <code>${REPORT.query_id || "unknown"}</code>` +
  (REPORT.sql_statement ? `<div style="margin-top:6px"><code>${REPORT.sql_statement}</code></div>` : "");

const maxTime = Math.max(1, ...REPORT.operators.map(o => o.exec_time_ms.max || o.exec_time_ms.avg || 0));
const maxSkew = Math.max(1, ...REPORT.operators.map(o => Math.max(o.time_skew_ratio || 1, o.row_skew_ratio || 1)));
const maxMem = Math.max(0, ...REPORT.operators.map(o => o.peak_mem_bytes.max || o.peak_mem_bytes.avg || 0));
const topOp = [...REPORT.operators].sort((a, b) => (b.exec_time_ms.max || 0) - (a.exec_time_ms.max || 0))[0];

const kpis = [
  ["Total Time", fmtMs(REPORT.total_time_ms || REPORT.execution_time_ms)],
  ["Top Bottleneck", topOp ? `${topOp.name} (${topOp.time_share_pct}%)` : "-"],
  ["Max Skew", maxSkew.toFixed(1) + "x"],
  ["Peak Operator Mem", fmtBytes(maxMem)],
  ["Findings", String(REPORT.finding_count)]
];
document.getElementById("kpi-grid").innerHTML = kpis.map(([k, v]) =>
  `<div class="kpi"><div class="kpi-label">${k}</div><div class="kpi-val">${v}</div></div>`
).join("");

document.getElementById("flame-tree").innerHTML = REPORT.operators.map(op => {
  const opMax = op.exec_time_ms.max || op.exec_time_ms.avg || 0;
  const opAvg = op.exec_time_ms.avg || 0;
  const maxPct = Math.min(100, (opMax / maxTime) * 100);
  const avgPct = Math.min(100, (opAvg / maxTime) * 100);
  const hot = op.time_skew_ratio >= 3 || op.time_share_pct >= 40;
  const tag = op.distribution ? ` [${op.distribution}]` : (op.table_name ? ` [${op.table_name}]` : "");
  return `
    <div class="flame-row">
      <div><strong>${op.fragment}</strong> · <code>${op.name}</code><span class="muted">${tag}</span></div>
      <div class="bar-track">
        <div class="bar-max ${hot ? "hot" : ""}" style="width:${maxPct}%"></div>
        <div class="bar-avg" style="width:${avgPct}%"></div>
      </div>
      <div style="text-align:right">${fmtMs(opAvg)} / <strong>${fmtMs(opMax)}</strong></div>
    </div>
  `;
}).join("");

const fEl = document.getElementById("findings-list");
fEl.innerHTML = REPORT.findings.length ? REPORT.findings.map(f => `
  <div class="finding ${f.severity}">
    <div><span class="badge ${f.severity}">${f.severity}</span><strong>${f.rule_id}</strong> ${f.title} <span class="muted">(${f.fragment} · ${f.operator})</span></div>
    <div style="margin-top:6px;font-size:13px">${f.message}</div>
    <div class="muted" style="margin-top:4px">Fix: ${f.suggestion}</div>
  </div>
`).join("") : `<div class="muted">No major bottlenecks or skew issues detected.</div>`;

document.getElementById("op-tbody").innerHTML = REPORT.operators.map(op => `
  <tr>
    <td>${op.fragment}</td>
    <td><code>${op.name}</code>${op.operator_id ? ` (id=${op.operator_id})` : ""}</td>
    <td>${fmtMs(op.exec_time_ms.avg)}</td>
    <td><strong>${fmtMs(op.exec_time_ms.max)}</strong></td>
    <td>${op.time_share_pct.toFixed(1)}%</td>
    <td>${op.time_skew_ratio.toFixed(1)}x</td>
    <td>${fmtRows(op.rows_read.sum || op.rows_read.avg)}</td>
    <td>${op.scan_selectivity !== null ? (op.scan_selectivity * 100).toFixed(2) + "%" : "-"}</td>
    <td>${fmtBytes(op.peak_mem_bytes.max || op.peak_mem_bytes.avg)}</td>
  </tr>
`).join("");
</script>
</body>
</html>
"""


def render_profile_html(
    report: ProfileReport,
    title: str = "Lakehouse Doctor - Query Profile",
) -> str:
    """Render a zero-CDN interactive HTML flame-tree report for a Query Profile."""
    report_json = json.dumps(report.to_dict(), ensure_ascii=False).replace("</", "<\\/")
    return (
        _PROFILE_HTML_TEMPLATE.replace("__TITLE__", escape(title))
        .replace("__REPORT_JSON__", report_json)
    )
