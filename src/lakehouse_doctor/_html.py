"""Common shell and safe script embedding for standalone HTML reports."""

import json
import re
from html import escape
from typing import Any

_SHELL = """<!DOCTYPE html>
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
  }
  .badge { display: inline-block; padding: 2px 8px; border-radius: 999px;
    font-size: 11px; font-weight: 700; color: var(--bg); }
  code { font-family: ui-monospace, SFMono-Regular, Menlo, Consolas, monospace; color: var(--accent); }
  .muted { color: var(--muted); font-size: 12px; }
__STYLE__
</style>
</head>
<body>
__BODY__
<script>
function escapeHtml(value) {
  return String(value ?? "").replace(/[&<>"']/g, ch => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"
  })[ch]);
}
const __DATA_NAME__ = __DATA_JSON__;
__SCRIPT__
</script>
</body>
</html>
"""
_TOKENS = re.compile(r"__(?:TITLE|STYLE|BODY|SCRIPT|DATA_NAME|DATA_JSON)__")


def safe_embed_json(obj: Any) -> str:
    # Escape script boundaries with valid JSON escapes so the data round-trips.
    return json.dumps(obj, ensure_ascii=False).replace("</", r"<\/").replace("<!--", r"<\u0021--")


def render_html(
    title: str, style: str, body: str, script: str, data_name: str, payload: Any
) -> str:
    values = {
        "__TITLE__": escape(title), "__STYLE__": style, "__BODY__": body,
        "__SCRIPT__": script, "__DATA_NAME__": data_name, "__DATA_JSON__": safe_embed_json(payload),
    }
    return _TOKENS.sub(lambda match: values[match[0]], _SHELL)
