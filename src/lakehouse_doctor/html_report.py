"""Self-contained zero-CDN single-file HTML interactive lineage explorer."""

from __future__ import annotations

import json
from html import escape

from .models import LineageGraph

_HTML_TEMPLATE = """<!DOCTYPE html>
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
    --ods: #f59e0b;
    --dwd: #3b82f6;
    --dim: #a855f7;
    --dws: #10b981;
    --ads: #f43f5e;
    --other: #64748b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    display: flex;
    flex-direction: column;
    height: 100vh;
    overflow: hidden;
  }
  header {
    display: flex;
    align-items: center;
    justify-content: space-between;
    gap: 16px;
    padding: 12px 20px;
    background: var(--panel);
    border-bottom: 1px solid var(--border);
  }
  .brand { font-weight: 700; font-size: 16px; display: flex; align-items: center; gap: 10px; }
  .stats { color: var(--muted); font-size: 13px; }
  .controls { display: flex; gap: 10px; align-items: center; }
  input[type="search"] {
    background: var(--bg);
    border: 1px solid var(--border);
    color: var(--text);
    padding: 7px 12px;
    border-radius: 6px;
    width: 240px;
    outline: none;
  }
  input[type="search"]:focus { border-color: var(--accent); }
  button {
    background: var(--panel-alt);
    color: var(--text);
    border: 1px solid var(--border);
    padding: 7px 12px;
    border-radius: 6px;
    cursor: pointer;
    font-size: 13px;
  }
  button:hover { border-color: var(--accent); }
  main { display: flex; flex: 1; min-height: 0; }
  #canvas-wrap {
    flex: 1;
    position: relative;
    overflow: auto;
    background: radial-gradient(circle at 20px 20px, #1e293b 1px, transparent 0);
    background-size: 28px 28px;
  }
  svg { display: block; min-width: 100%; min-height: 100%; }
  .node-card { cursor: pointer; transition: opacity 0.15s ease; }
  .node-card rect.box { fill: var(--panel); stroke: var(--border); stroke-width: 1.5; rx: 8; }
  .node-card.selected rect.box { stroke: var(--accent); stroke-width: 2.5; }
  .node-card.dimmed { opacity: 0.22; }
  .edge-path { fill: none; stroke: #475569; stroke-width: 2; transition: opacity 0.15s ease, stroke 0.15s ease; }
  .edge-path.active { stroke: var(--accent); stroke-width: 2.8; }
  .edge-path.dimmed { opacity: 0.15; }
  aside {
    width: 390px;
    background: var(--panel);
    border-left: 1px solid var(--border);
    padding: 16px;
    overflow-y: auto;
    display: flex;
    flex-direction: column;
    gap: 14px;
  }
  .badge {
    display: inline-block;
    padding: 2px 8px;
    border-radius: 999px;
    font-size: 11px;
    font-weight: 700;
    color: #0f172a;
  }
  .sec-title {
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.06em;
    color: var(--muted);
    margin: 0 0 8px 0;
  }
  .list-item {
    background: var(--panel-alt);
    border: 1px solid var(--border);
    border-radius: 6px;
    padding: 8px 10px;
    margin-bottom: 6px;
    font-size: 12.5px;
    line-height: 1.45;
  }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--accent); }
  .muted { color: var(--muted); font-size: 12px; }
</style>
</head>
<body>
<header>
  <div class="brand">
    <span>Lakehouse Doctor Lineage Explorer</span>
    <span class="stats" id="stats-label"></span>
  </div>
  <div class="controls">
    <input type="search" id="search-box" placeholder="Search table or column..." />
    <button id="reset-btn" type="button">Reset Focus</button>
  </div>
</header>
<main>
  <div id="canvas-wrap">
    <svg id="graph-svg" xmlns="http://www.w3.org/2000/svg"></svg>
  </div>
  <aside id="inspector">
    <p class="muted">Click any table node in the graph to inspect its schema and column-level lineage.</p>
  </aside>
</main>
<script>
const GRAPH_DATA = __GRAPH_JSON__;
const LAYER_COLORS = {
  ODS: "#f59e0b",
  DWD: "#3b82f6",
  DIM: "#a855f7",
  DWS: "#10b981",
  ADS: "#f43f5e",
  OTHER: "#64748b"
};
const LAYER_ORDER = ["ODS", "DWD", "DIM", "DWS", "ADS", "OTHER"];

const svg = document.getElementById("graph-svg");
const inspector = document.getElementById("inspector");
const searchBox = document.getElementById("search-box");
const resetBtn = document.getElementById("reset-btn");
const statsLabel = document.getElementById("stats-label");

statsLabel.textContent = `${GRAPH_DATA.nodes.length} tables · ${GRAPH_DATA.table_edges.length} table edges · ${GRAPH_DATA.column_edges.length} column mappings`;

const nodeMap = new Map(GRAPH_DATA.nodes.map(n => [n.id, n]));
const downstreamAdj = new Map();
const upstreamAdj = new Map();
for (const e of GRAPH_DATA.table_edges) {
  if (!downstreamAdj.has(e.source)) downstreamAdj.set(e.source, []);
  downstreamAdj.get(e.source).push(e.target);
  if (!upstreamAdj.has(e.target)) upstreamAdj.set(e.target, []);
  upstreamAdj.get(e.target).push(e.source);
}

function collectReachable(start, adj) {
  const seen = new Set([start]);
  const q = [start];
  while (q.length) {
    const cur = q.shift();
    for (const nxt of (adj.get(cur) || [])) {
      if (!seen.has(nxt)) { seen.add(nxt); q.push(nxt); }
    }
  }
  return seen;
}

const columnsByLayer = {};
for (const l of LAYER_ORDER) columnsByLayer[l] = [];
for (const n of GRAPH_DATA.nodes) {
  const l = LAYER_ORDER.includes(n.layer) ? n.layer : "OTHER";
  columnsByLayer[l].push(n);
}
const activeLayers = LAYER_ORDER.filter(l => columnsByLayer[l].length > 0);
const cardW = 220, cardH = 74, colGap = 110, rowGap = 32, padX = 48, padY = 54;
const maxRows = Math.max(1, ...activeLayers.map(l => columnsByLayer[l].length));
const svgW = Math.max(960, padX * 2 + activeLayers.length * cardW + Math.max(0, activeLayers.length - 1) * colGap);
const svgH = Math.max(540, padY * 2 + maxRows * cardH + Math.max(0, maxRows - 1) * rowGap);
svg.setAttribute("width", svgW);
svg.setAttribute("height", svgH);

const positions = new Map();
activeLayers.forEach((layer, colIdx) => {
  const x = padX + colIdx * (cardW + colGap);
  const header = document.createElementNS("http://www.w3.org/2000/svg", "text");
  header.setAttribute("x", x + cardW / 2);
  header.setAttribute("y", 28);
  header.setAttribute("text-anchor", "middle");
  header.setAttribute("fill", LAYER_COLORS[layer] || "#94a3b8");
  header.setAttribute("font-size", "12");
  header.setAttribute("font-weight", "700");
  header.textContent = layer;
  svg.appendChild(header);

  columnsByLayer[layer].forEach((node, rowIdx) => {
    const y = padY + rowIdx * (cardH + rowGap);
    positions.set(node.id, { x, y });
  });
});

const defs = document.createElementNS("http://www.w3.org/2000/svg", "defs");
defs.innerHTML = `<marker id="arrow" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse"><path d="M 0 1 L 10 5 L 0 9 z" fill="#64748b"/></marker>`;
svg.appendChild(defs);

const edgeEls = [];
for (const e of GRAPH_DATA.table_edges) {
  const p1 = positions.get(e.source);
  const p2 = positions.get(e.target);
  if (!p1 || !p2) continue;
  const x1 = p1.x + cardW, y1 = p1.y + cardH / 2;
  const x2 = p2.x, y2 = p2.y + cardH / 2;
  const dx = Math.max(40, (x2 - x1) * 0.5);
  const path = document.createElementNS("http://www.w3.org/2000/svg", "path");
  path.setAttribute("d", `M ${x1} ${y1} C ${x1 + dx} ${y1}, ${x2 - dx} ${y2}, ${x2} ${y2}`);
  path.setAttribute("class", "edge-path");
  path.setAttribute("marker-end", "url(#arrow)");
  svg.appendChild(path);
  edgeEls.push({ edge: e, el: path });
}

const nodeEls = new Map();
for (const node of GRAPH_DATA.nodes) {
  const pos = positions.get(node.id);
  if (!pos) continue;
  const g = document.createElementNS("http://www.w3.org/2000/svg", "g");
  g.setAttribute("class", "node-card");
  g.setAttribute("transform", `translate(${pos.x}, ${pos.y})`);
  const color = LAYER_COLORS[node.layer] || "#64748b";
  const modelTxt = node.table_model && node.table_model !== "UNKNOWN" ? `${node.engine} · ${node.table_model}` : node.engine;
  g.innerHTML = `
    <rect class="box" width="${cardW}" height="${cardH}"></rect>
    <rect width="5" height="${cardH}" rx="2" fill="${color}"></rect>
    <text x="16" y="27" fill="#f8fafc" font-size="13.5" font-weight="600">${node.id}</text>
    <text x="16" y="49" fill="#94a3b8" font-size="11.5">${modelTxt} · ${node.columns.length} cols</text>
  `;
  g.addEventListener("click", () => selectNode(node.id));
  svg.appendChild(g);
  nodeEls.set(node.id, g);
}

let selectedId = null;
function applyFilterAndHighlight() {
  const query = searchBox.value.trim().toLowerCase();
  const focusSet = selectedId
    ? new Set([...collectReachable(selectedId, upstreamAdj), ...collectReachable(selectedId, downstreamAdj)])
    : null;

  for (const [id, el] of nodeEls.entries()) {
    const node = nodeMap.get(id);
    const matchesSearch = !query || id.toLowerCase().includes(query) ||
      node.columns.some(c => c.name.toLowerCase().includes(query));
    const inFocus = !focusSet || focusSet.has(id);
    el.classList.toggle("selected", id === selectedId);
    el.classList.toggle("dimmed", !(matchesSearch && inFocus));
  }

  for (const item of edgeEls) {
    const active = focusSet && focusSet.has(item.edge.source) && focusSet.has(item.edge.target);
    item.el.classList.toggle("active", Boolean(active));
    item.el.classList.toggle("dimmed", Boolean(focusSet && !active));
  }
}

function renderInspector(id) {
  const node = nodeMap.get(id);
  if (!node) return;
  const color = LAYER_COLORS[node.layer] || "#64748b";
  const incoming = GRAPH_DATA.column_edges.filter(e => e.target_table === id);
  const outgoing = GRAPH_DATA.column_edges.filter(e => e.source_table === id);
  inspector.innerHTML = `
    <div>
      <span class="badge" style="background:${color}">${node.layer}</span>
      <h2 style="margin:8px 0 4px 0;font-size:17px">${node.id}</h2>
      <div class="muted">Engine: ${node.engine} | Model: ${node.table_model}${node.bucket_count ? ` | Buckets: ${node.bucket_count}` : ""}</div>
      ${node.comment ? `<div class="muted" style="margin-top:4px">${node.comment}</div>` : ""}
    </div>
    <div>
      <h3 class="sec-title">Columns (${node.columns.length})</h3>
      ${node.columns.length ? node.columns.map(c => `<div class="list-item"><code>${c.name}</code> <span class="muted">${c.data_type}</span>${c.comment ? `<div class="muted">${c.comment}</div>` : ""}</div>`).join("") : `<div class="muted">No DDL metadata</div>`}
    </div>
    <div>
      <h3 class="sec-title">Incoming Column Lineage (${incoming.length})</h3>
      ${incoming.length ? incoming.map(e => `<div class="list-item"><code>${e.source_table}.${e.source_column}</code> &rarr; <code>${e.target_column}</code><div class="muted">${e.transform}</div></div>`).join("") : `<div class="muted">Source / root table</div>`}
    </div>
    <div>
      <h3 class="sec-title">Outgoing Column Lineage (${outgoing.length})</h3>
      ${outgoing.length ? outgoing.map(e => `<div class="list-item"><code>${e.source_column}</code> &rarr; <code>${e.target_table}.${e.target_column}</code><div class="muted">${e.file_path}</div></div>`).join("") : `<div class="muted">Leaf table</div>`}
    </div>
  `;
}

function selectNode(id) {
  selectedId = (selectedId === id) ? null : id;
  applyFilterAndHighlight();
  if (selectedId) renderInspector(selectedId);
  else inspector.innerHTML = `<p class="muted">Click any table node in the graph to inspect its schema and column-level lineage.</p>`;
}

searchBox.addEventListener("input", applyFilterAndHighlight);
resetBtn.addEventListener("click", () => {
  selectedId = null;
  searchBox.value = "";
  applyFilterAndHighlight();
  inspector.innerHTML = `<p class="muted">Click any table node in the graph to inspect its schema and column-level lineage.</p>`;
});
</script>
</body>
</html>
"""


def render_lineage_html(graph: LineageGraph, title: str = "Lakehouse Doctor - Lineage") -> str:
    """Render a self-contained single-file HTML interactive lineage explorer."""
    graph_json = json.dumps(graph.to_dict(), ensure_ascii=False)
    # Prevent accidental `</script>` breakouts in embedded JSON
    safe_json = graph_json.replace("</", "<\\/")
    return (
        _HTML_TEMPLATE.replace("__TITLE__", escape(title))
        .replace("__GRAPH_JSON__", safe_json)
    )
