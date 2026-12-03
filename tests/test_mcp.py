"""Tests for the zero-dependency MCP stdio server."""

from __future__ import annotations

import io
import json
from pathlib import Path

from lakehouse_doctor.mcp_server import LakehouseMcpServer, serve_stdio


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def test_mcp_lifecycle_and_all_tools() -> None:
    server = LakehouseMcpServer()
    examples_dir = str(_repo_root() / "examples" / "ecommerce_lakehouse")
    profile_file = str(_repo_root() / "examples" / "profiles" / "doris_skewed_broadcast_join.txt")

    init_resp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {"protocolVersion": "2024-11-05"},
        }
    )
    assert init_resp["result"]["serverInfo"]["name"] == "lakehouse-doctor"
    assert server.handle_message({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert server.handle_message({"jsonrpc": "2.0", "id": 2, "method": "ping"})["result"] == {}

    tools_resp = server.handle_message({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
    tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
    assert tool_names == {
        "audit_sql",
        "inspect_catalog",
        "trace_impact",
        "analyze_profile",
        "compare_profiles",
        "generate_dqc",
    }

    # 1. audit_sql (both directory and inline sql + ddl_context)
    r_audit = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "audit_sql", "arguments": {"path": examples_dir}},
        }
    )
    assert not r_audit["result"]["isError"]
    assert "structuredContent" not in r_audit["result"]
    audit_data = json.loads(r_audit["result"]["content"][0]["text"])
    assert audit_data["summary"]["critical"] == 3
    assert "scorecard" not in audit_data["summary"]

    r_inline = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {
                "name": "audit_sql",
                "arguments": {
                    "ddl_context": "CREATE TABLE ods_a (id VARCHAR(32), dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4; CREATE TABLE ods_b (id BIGINT, dt DATE) DUPLICATE KEY(id) PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;",
                    "sql": "SELECT a.id FROM ods_a a JOIN ods_b b ON a.id = b.id AND a.dt = b.dt WHERE a.dt = '2026-11-30';",
                },
            },
        }
    )
    inline_data = json.loads(r_inline["result"]["content"][0]["text"])
    assert any(d["rule_id"] == "LH203" for d in inline_data["diagnostics"])

    # 2. inspect_catalog
    r_cat = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "inspect_catalog", "arguments": {"path": examples_dir}},
        }
    )
    assert json.loads(r_cat["result"]["content"][0]["text"])["table_count"] == 5

    # 3. trace_impact
    r_imp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {
                "name": "trace_impact",
                "arguments": {"path": examples_dir, "column": "ods_orders.pay_amount"},
            },
        }
    )
    assert json.loads(r_imp["result"]["content"][0]["text"])["total_affected"] == 3

    # 4. analyze_profile
    r_prof = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "analyze_profile", "arguments": {"file_path": profile_file}},
        }
    )
    prof_data = json.loads(r_prof["result"]["content"][0]["text"])
    assert prof_data["engine"] == "doris"
    assert len(prof_data["findings"]) == 6

    # 4b. compare_profiles
    sr_profile = str(_repo_root() / "examples" / "profiles" / "starrocks_heavy_scan.txt")
    r_cmp = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "compare_profiles",
                "arguments": {"before_file_path": profile_file, "after_file_path": sr_profile},
            },
        }
    )
    assert not r_cmp["result"]["isError"]
    cmp_data = json.loads(r_cmp["result"]["content"][0]["text"])
    assert cmp_data["before_total_ms"] == 14820.0
    assert cmp_data["after_total_ms"] == 8400.0
    assert "operator_diffs" in cmp_data

    # 5. generate_dqc
    r_dqc = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {
                "name": "generate_dqc",
                "arguments": {"path": examples_dir, "table": "dwd_order_detail"},
            },
        }
    )
    dqc_data = json.loads(r_dqc["result"]["content"][0]["text"])
    assert dqc_data["total_checks"] == 4
    assert "DQC_PK_UNIQUE_DWD_ORDER_DETAIL" in dqc_data["sql"]

    # Error handling & unknown method
    err_tool = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "nope", "arguments": {}},
        }
    )
    assert err_tool["result"]["isError"] is True

    err_method = server.handle_message({"jsonrpc": "2.0", "id": 11, "method": "unknown/method"})
    assert err_method["error"]["code"] == -32601


def test_mcp_stdio_ndjson_and_content_length_framing() -> None:
    # Newline-delimited JSON-RPC
    ndjson_in = io.BytesIO(
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}\n'
        b'{"jsonrpc":"2.0","method":"notifications/initialized"}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"tools/list","params":{}}\n'
    )
    ndjson_out = io.BytesIO()
    serve_stdio(ndjson_in, ndjson_out)
    lines = [
        json.loads(line)
        for line in ndjson_out.getvalue().decode("utf-8").splitlines()
        if line.strip()
    ]
    assert len(lines) == 2
    assert lines[0]["id"] == 1
    assert len(lines[1]["result"]["tools"]) == 6

    # Content-Length framed JSON-RPC
    req1 = b'{"jsonrpc":"2.0","id":10,"method":"ping","params":{}}'
    lsp_in = io.BytesIO(f"Content-Length: {len(req1)}\r\n\r\n".encode("ascii") + req1)
    lsp_out = io.BytesIO()
    serve_stdio(lsp_in, lsp_out)
    raw = lsp_out.getvalue().decode("utf-8")
    assert raw.startswith("Content-Length: ")
    body = json.loads(raw.split("\r\n\r\n", 1)[1])
    assert body == {"jsonrpc": "2.0", "id": 10, "result": {}}
