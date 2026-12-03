"""Tests for MCP server resilience on malformed JSON, resident cache, annotations, structuredContent, and resources."""

from __future__ import annotations

import io
import json
from pathlib import Path

import lakehouse_doctor.mcp_server as mcp_mod
from lakehouse_doctor.mcp_server import LakehouseMcpServer, serve_stdio


def test_mcp_lsp_parse_errors_preserve_byte_framing() -> None:
    def frame(body: bytes) -> bytes:
        return f"Content-Length: {len(body)}\r\n\r\n".encode() + body

    messages = io.BytesIO(
        frame(b'{"broken":')
        + frame(b"null")
        + frame(b'{"jsonrpc":"2.0","id":7,"method":"initialize","params":{}}')
    )
    result = io.BytesIO()
    serve_stdio(messages, result)
    result.seek(0)
    replies = []
    for _ in range(3):
        header = result.readline()
        assert header.startswith(b"Content-Length: ")
        assert result.readline() == b"\r\n"
        replies.append(json.loads(result.read(int(header.split(b":")[1]))))
    assert replies[0]["error"]["code"] == -32700
    assert replies[1]["error"]["code"] == -32600
    assert replies[2]["id"] == 7
    assert result.read() == b""


def test_mcp_stdio_survives_malformed_json_and_non_object_payloads() -> None:
    raw_in = (
        b"{broken json here\n"
        b"[1, 2, 3]\n"
        b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18"}}\n'
        b'{"jsonrpc":"2.0","id":2,"method":"resources/list","params":{}}\n'
        b'{"jsonrpc":"2.0","id":3,"method":"resources/read","params":{"uri":"lakehouse-doctor://rules/catalog"}}\n'
    )
    in_buf = io.BytesIO(raw_in)
    out_buf = io.BytesIO()
    serve_stdio(in_stream=in_buf, out_stream=out_buf)

    lines = [
        json.loads(line) for line in out_buf.getvalue().decode("utf-8").splitlines() if line.strip()
    ]
    assert len(lines) == 5
    assert lines[0]["error"]["code"] == -32700
    assert lines[1]["error"]["code"] == -32600
    assert lines[2]["result"]["capabilities"] == {"tools": {}, "resources": {}}
    assert lines[3]["result"]["resources"][0]["uri"] == "lakehouse-doctor://rules/catalog"
    assert "LH203" in lines[4]["result"]["contents"][0]["text"]
    assert "LP005" in lines[4]["result"]["contents"][0]["text"]


def test_mcp_tool_annotations_structured_content_and_resident_cache(
    monkeypatch, tmp_path: Path
) -> None:
    sql_dir = tmp_path / "proj"
    sql_dir.mkdir()
    (sql_dir / "01.sql").write_text(
        "CREATE TABLE ods_t (id BIGINT COMMENT 'id', dt DATE COMMENT 'dt') "
        "DUPLICATE KEY(id) COMMENT 't' PARTITION BY RANGE(dt) () DISTRIBUTED BY HASH(id) BUCKETS 4;\n"
        "SELECT id FROM ods_t WHERE dt = '2026-12-01';\n",
        encoding="utf-8",
    )

    server = LakehouseMcpServer()
    init = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 0,
            "method": "initialize",
            "params": {"protocolVersion": "2025-06-18"},
        }
    )
    assert init["result"]["protocolVersion"] == "2025-06-18"
    tools = server.handle_message({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})["result"][
        "tools"
    ]
    for tool in tools:
        assert "annotations" in tool
        assert tool["annotations"]["readOnlyHint"] is True
        assert tool["annotations"]["destructiveHint"] is False

    parse_calls = 0
    real_parse_files = mcp_mod.parse_sql_files

    def _counting_parse(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return real_parse_files(*args, **kwargs)

    monkeypatch.setattr(mcp_mod, "parse_sql_files", _counting_parse)

    # First call parses project; second audit_sql & trace_impact calls hit resident cache
    r1 = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "audit_sql", "arguments": {"path": str(sql_dir)}},
        }
    )
    assert r1["result"]["structuredContent"]["coverage"]["complete"] is True
    assert r1["result"]["content"][0]["type"] == "text"
    assert json.loads(r1["result"]["content"][0]["text"])["coverage"]["complete"] is True
    r2 = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "audit_sql", "arguments": {"path": str(sql_dir)}},
        }
    )
    r3 = server.handle_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "inspect_catalog", "arguments": {"path": str(sql_dir)}},
        }
    )
    assert r2["result"]["isError"] is False
    assert r3["result"]["structuredContent"]["table_count"] == 1
    assert parse_calls == 1


def test_mcp_rejects_oversized_content_length_frame() -> None:
    oversized = b"Content-Length: 20000000\r\n\r\n"
    out = io.BytesIO()
    serve_stdio(io.BytesIO(oversized), out)
    out.seek(0)
    header = out.readline()
    assert header.startswith(b"Content-Length: ")
    assert out.readline() == b"\r\n"
    reply = json.loads(out.read(int(header.split(b":")[1])))
    assert reply["error"]["code"] == -32700
    assert "exceeds" in reply["error"]["message"]
