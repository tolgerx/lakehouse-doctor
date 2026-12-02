"""Zero-dependency Model Context Protocol (MCP) stdio server for lakehouse-doctor."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from .catalog import build_catalog
from .config import DoctorConfig, load_config
from .dqc import generate_dqc
from .formatters import compute_audit_scorecard
from .lineage import analyze_impact, build_lineage
from .models import SEVERITY_ORDER, Severity
from .online import explain_statements_online, fetch_online_catalog, merge_catalogs
from .parser import discover_sql_files, parse_sql_files, parse_sql_text
from .profile_analyzer import analyze_profile, diff_profiles
from .rules import finalize_diagnostics, run_audit_with_report

_SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")

_TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "audit_sql",
        "description": (
            "Run schema-aware syntax (LH001), DDL (LH101-LH106), and DML (LH201-LH212) static SQL audit "
            "checks against a SQL directory, file, or inline SQL snippet with optional DDL context, "
            "respecting inline suppression comments and returning an Audit Health Scorecard (plus LE001 "
            "when optional read-only `LH_DOCTOR_DSN` / `dsn` + `explain=True` is enabled)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to a .sql file or directory containing DDL/DML files.",
                },
                "sql": {
                    "type": "string",
                    "description": "Inline SQL text to audit (used if `path` is omitted).",
                },
                "ddl_context": {
                    "type": "string",
                    "description": "Optional inline CREATE TABLE DDL context when auditing inline `sql`.",
                },
                "dialect": {
                    "type": "string",
                    "enum": ["auto", "doris", "starrocks", "paimon", "flink", "spark"],
                    "default": "auto",
                },
                "dsn": {
                    "type": "string",
                    "description": (
                        "Optional read-only FE MySQL DSN override. Prefer setting the `LH_DOCTOR_DSN` "
                        "environment variable so credentials never enter LLM context."
                    ),
                },
                "explain": {
                    "type": "boolean",
                    "description": "Run read-only FE EXPLAIN validation on DML queries (requires `LH_DOCTOR_DSN` or `dsn`).",
                    "default": False,
                },
                "max_findings": {
                    "type": "integer",
                    "description": "Maximum diagnostics to return (`0` = unlimited, default: `50`).",
                    "default": 50,
                },
                "min_severity": {
                    "type": "string",
                    "enum": ["INFO", "WARNING", "CRITICAL"],
                    "description": "Minimum severity level to return (default: `INFO`).",
                    "default": "INFO",
                },
                "compact": {
                    "type": "boolean",
                    "description": "Serialize compact JSON without extra indentation whitespace (default: `true`).",
                    "default": True,
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to `.lh-doctor.toml`.",
                },
            },
        },
    },
    {
        "name": "inspect_catalog",
        "description": (
            "Build and inspect the offline metadata catalog (columns, type families, keys, partitions, "
            "buckets, properties) from Doris, StarRocks, and Paimon/Flink DDLs."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to a .sql file or directory.",
                },
                "sql": {
                    "type": "string",
                    "description": "Inline DDL SQL text (used if `path` is omitted).",
                },
                "dialect": {
                    "type": "string",
                    "enum": ["auto", "doris", "starrocks", "paimon", "flink", "spark"],
                    "default": "auto",
                },
                "dsn": {
                    "type": "string",
                    "description": (
                        "Optional read-only FE MySQL DSN override. Prefer setting `LH_DOCTOR_DSN`."
                    ),
                },
                "explain": {
                    "type": "boolean",
                    "description": "Run read-only FE EXPLAIN validation on DML queries (requires `dsn`).",
                    "default": False,
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to `.lh-doctor.toml`.",
                },
            },
        },
    },
    {
        "name": "trace_impact",
        "description": (
            "Trace upstream or downstream table-level or column-level lineage impact across a SQL project."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to SQL file or project directory.",
                },
                "table": {
                    "type": "string",
                    "description": "Target table name (e.g. `ods_orders`).",
                },
                "column": {
                    "type": "string",
                    "description": "Target column in `TABLE.COLUMN` format (e.g. `ods_orders.pay_amount`).",
                },
                "direction": {
                    "type": "string",
                    "enum": ["downstream", "upstream"],
                    "default": "downstream",
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to `.lh-doctor.toml`.",
                },
            },
            "required": ["path"],
        },
    },
    {
        "name": "analyze_profile",
        "description": (
            "Parse and diagnose a Doris or StarRocks Query Profile text for data skew (LP001), "
            "bottleneck operators (LP002), scan selectivity (LP003), broadcast join explosion (LP004), "
            "memory/spill (LP005), heavy shuffle (LP006), pipeline wait stalls (LP007), "
            "inverted hash join build/probe sides (LP008), and low pre-aggregation reduction (LP009)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "file_path": {
                    "type": "string",
                    "description": "Path to Query Profile text file.",
                },
                "profile_text": {
                    "type": "string",
                    "description": "Raw Query Profile text (used if `file_path` is omitted).",
                },
                "compact": {
                    "type": "boolean",
                    "description": "Return token-compressed AI summary JSON (default: true).",
                    "default": True,
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to `.lh-doctor.toml`.",
                },
            },
        },
    },
    {
        "name": "compare_profiles",
        "description": (
            "Compare before vs after Doris/StarRocks Query Profiles to measure total speedup, "
            "operator latency deltas, and resolved vs newly introduced bottlenecks."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "before_file_path": {
                    "type": "string",
                    "description": "Path to baseline Query Profile text file.",
                },
                "before_profile_text": {
                    "type": "string",
                    "description": "Raw baseline Query Profile text.",
                },
                "after_file_path": {
                    "type": "string",
                    "description": "Path to tuned Query Profile text file.",
                },
                "after_profile_text": {
                    "type": "string",
                    "description": "Raw tuned Query Profile text.",
                },
                "compact": {
                    "type": "boolean",
                    "description": "Return token-compressed diff summary JSON under output budget (default: true).",
                    "default": True,
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to `.lh-doctor.toml`.",
                },
            },
        },
    },
    {
        "name": "generate_dqc",
        "description": (
            "Generate runnable Data Quality Check (DQC) SQL assertions (freshness, key uniqueness, "
            "null checks, non-negative metrics, and lineage reconciliation) from DDL + lineage."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "path": {
                    "type": "string",
                    "description": "Path to SQL file or project directory.",
                },
                "table": {
                    "type": "string",
                    "description": "Optional table name filter.",
                },
                "date_var": {
                    "type": "string",
                    "description": "Partition date placeholder (default: `${biz_date}`).",
                    "default": "${biz_date}",
                },
                "config_path": {
                    "type": "string",
                    "description": "Optional path to `.lh-doctor.toml`.",
                },
            },
            "required": ["path"],
        },
    },
]


class LakehouseMcpServer:
    """In-process JSON-RPC 2.0 handler implementing the MCP server toolset."""

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process a single JSON-RPC 2.0 request or notification."""
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") or {}

        # Notifications carry no `id` and expect no response
        if req_id is None:
            return None

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            protocol_version = req_ver if req_ver in _SUPPORTED_PROTOCOL_VERSIONS else "2025-03-26"
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": protocol_version,
                    "capabilities": {"tools": {}},
                    "serverInfo": {
                        "name": "lakehouse-doctor",
                        "version": __version__,
                    },
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"tools": _TOOL_DEFINITIONS},
            }

        if method == "tools/call":
            tool_name = params.get("name", "")
            arguments = params.get("arguments") or {}
            compact = bool(arguments.get("compact", True))
            try:
                payload = self._dispatch_tool(tool_name, arguments)
                serialized = (
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
                    if compact
                    else json.dumps(payload, indent=2, ensure_ascii=False)
                )
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [
                            {
                                "type": "text",
                                "text": serialized,
                            }
                        ],
                        "isError": False,
                    },
                }
            except Exception as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {exc}"}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Method not found: {method}",
            },
        }

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if name == "audit_sql":
            return self._tool_audit_sql(args)
        if name == "inspect_catalog":
            return self._tool_inspect_catalog(args)
        if name == "trace_impact":
            return self._tool_trace_impact(args)
        if name == "analyze_profile":
            return self._tool_analyze_profile(args)
        if name == "compare_profiles":
            return self._tool_compare_profiles(args)
        if name == "generate_dqc":
            return self._tool_generate_dqc(args)
        raise ValueError(f"Unknown tool: {name}")

    def _load_statements(
        self,
        args: dict[str, Any],
        config: DoctorConfig | None = None,
    ) -> tuple[list[Any], int]:
        dialect = args.get("dialect") or (config.dialect if config is not None else "auto")
        excludes = config.audit.exclude if config is not None else None
        if args.get("path"):
            files = discover_sql_files(args["path"], exclude_patterns=excludes)
            if not files:
                raise FileNotFoundError(f"No .sql files found under '{args['path']}'")
            return (
                parse_sql_files(args["path"], dialect=dialect, exclude_patterns=excludes),
                len(files),
            )

        sql = args.get("sql")
        if not sql:
            raise ValueError("Either `path` or `sql` must be provided.")
        ddl_context = args.get("ddl_context") or ""
        combined = f"{ddl_context}\n{sql}".strip() if ddl_context else sql
        return parse_sql_text(combined, file_path="<inline>", dialect=dialect), 1

    def _tool_audit_sql(self, args: dict[str, Any]) -> dict[str, Any]:
        config = load_config(target=args.get("path"), config_path=args.get("config_path"))
        statements, file_count = self._load_statements(args, config)
        catalog = build_catalog(statements)
        dsn = args.get("dsn") or os.environ.get("LH_DOCTOR_DSN")
        explain = bool(args.get("explain", False))
        if explain and not dsn:
            raise ValueError("`explain=True` requires `LH_DOCTOR_DSN` or `dsn`.")
        if dsn:
            catalog = merge_catalogs(catalog, fetch_online_catalog(str(dsn)))
        diagnostics, coverage = run_audit_with_report(
            statements, catalog, config=config, file_count=file_count
        )
        if explain and dsn:
            explain_diags = explain_statements_online(str(dsn), statements)
            diagnostics = finalize_diagnostics([*diagnostics, *explain_diags], config)

        min_sev_raw = str(args.get("min_severity", "INFO")).strip().upper()
        try:
            min_sev = Severity(min_sev_raw)
        except ValueError as exc:
            raise ValueError(
                f"Invalid min_severity '{min_sev_raw}'; expected INFO, WARNING, or CRITICAL."
            ) from exc
        min_rank = SEVERITY_ORDER[min_sev]
        filtered = [d for d in diagnostics if SEVERITY_ORDER[d.severity] <= min_rank]

        max_findings = int(args.get("max_findings", 50))
        if max_findings > 0:
            returned = filtered[:max_findings]
            truncated = len(filtered) > max_findings
        else:
            returned = filtered
            truncated = False

        return {
            "summary": {
                "files_scanned": file_count,
                "statements_scanned": len(statements),
                "catalog_tables": len(catalog.tables),
                "total": len(diagnostics),
                "returned_count": len(returned),
                "truncated": truncated,
                "critical": sum(1 for d in diagnostics if d.severity == Severity.CRITICAL),
                "warning": sum(1 for d in diagnostics if d.severity == Severity.WARNING),
                "info": sum(1 for d in diagnostics if d.severity == Severity.INFO),
                "scorecard": compute_audit_scorecard(
                    diagnostics, statement_count=len(statements)
                ),
            },
            "coverage": coverage.to_dict(),
            "diagnostics": [d.to_dict() for d in returned],
        }

    def _tool_inspect_catalog(self, args: dict[str, Any]) -> dict[str, Any]:
        config = load_config(target=args.get("path"), config_path=args.get("config_path"))
        statements, _ = self._load_statements(args, config)
        catalog = build_catalog(statements)
        dsn = args.get("dsn") or os.environ.get("LH_DOCTOR_DSN")
        if dsn:
            catalog = merge_catalogs(catalog, fetch_online_catalog(str(dsn)))
        return catalog.to_dict()

    def _tool_trace_impact(self, args: dict[str, Any]) -> dict[str, Any]:
        path = args.get("path")
        if not path:
            raise ValueError("`path` is required.")
        config = load_config(target=path, config_path=args.get("config_path"))
        statements = parse_sql_files(
            path,
            dialect=config.dialect,
            exclude_patterns=config.audit.exclude,
        )
        catalog = build_catalog(statements)
        graph = build_lineage(statements, catalog)
        direction = args.get("direction", "downstream")

        column_arg = args.get("column")
        table_arg = args.get("table")
        if column_arg:
            if "." not in column_arg:
                raise ValueError("`column` must use TABLE.COLUMN format.")
            tbl, col = column_arg.rsplit(".", 1)
            result = analyze_impact(graph, tbl, target_column=col, direction=direction)
        elif table_arg:
            result = analyze_impact(graph, table_arg, direction=direction)
        else:
            raise ValueError("Either `table` or `column` must be provided.")
        return result.to_dict()

    def _tool_analyze_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        file_path = args.get("file_path")
        config = load_config(target=file_path, config_path=args.get("config_path"))
        if file_path:
            p = Path(file_path)
            if not p.is_file():
                raise FileNotFoundError(f"Profile file not found: '{file_path}'")
            text = p.read_text(encoding="utf-8")
        elif args.get("profile_text"):
            text = str(args["profile_text"])
        else:
            raise ValueError("Either `file_path` or `profile_text` must be provided.")

        report = analyze_profile(text, config=config)
        compact = args.get("compact", True)
        return report.to_ai_summary_dict() if compact else report.to_dict()

    def _tool_compare_profiles(self, args: dict[str, Any]) -> dict[str, Any]:
        before_file = args.get("before_file_path")
        after_file = args.get("after_file_path")
        config = load_config(
            target=after_file or before_file,
            config_path=args.get("config_path"),
        )

        if before_file:
            bp = Path(before_file)
            if not bp.is_file():
                raise FileNotFoundError(f"Before profile file not found: '{before_file}'")
            before_text = bp.read_text(encoding="utf-8")
        elif args.get("before_profile_text"):
            before_text = str(args["before_profile_text"])
        else:
            raise ValueError("Either `before_file_path` or `before_profile_text` must be provided.")

        if after_file:
            ap = Path(after_file)
            if not ap.is_file():
                raise FileNotFoundError(f"After profile file not found: '{after_file}'")
            after_text = ap.read_text(encoding="utf-8")
        elif args.get("after_profile_text"):
            after_text = str(args["after_profile_text"])
        else:
            raise ValueError("Either `after_file_path` or `after_profile_text` must be provided.")

        diff_report = diff_profiles(before_text, after_text, config=config)
        compact = args.get("compact", True)
        return diff_report.to_ai_summary_dict() if compact else diff_report.to_dict()

    def _tool_generate_dqc(self, args: dict[str, Any]) -> dict[str, Any]:
        path = args.get("path")
        if not path:
            raise ValueError("`path` is required.")
        config = load_config(target=path, config_path=args.get("config_path"))
        statements = parse_sql_files(
            path,
            dialect=config.dialect,
            exclude_patterns=config.audit.exclude,
        )
        catalog = build_catalog(statements)
        graph = build_lineage(statements, catalog)
        suite = generate_dqc(
            catalog,
            graph,
            target_table=args.get("table"),
            date_var=args.get("date_var") or config.date_var,
        )
        payload = suite.to_dict()
        payload["sql"] = suite.to_sql()
        return payload


def _read_message(stream: BinaryIO) -> tuple[dict[str, Any] | None, str]:
    """Read one JSON-RPC message (supporting both newline-delimited and Content-Length framing)."""
    while True:
        line = stream.readline()
        if not line:
            return None, "ndjson"
        stripped = line.strip()
        if not stripped:
            continue

        low = stripped.lower()
        if low.startswith(b"content-length:"):
            length = int(stripped.split(b":", 1)[1].strip())
            # Consume remaining headers until empty line
            while True:
                hdr = stream.readline()
                if not hdr or not hdr.strip():
                    break
            body = stream.read(length)
            if not body:
                return None, "lsp"
            return json.loads(body.decode("utf-8")), "lsp"

        return json.loads(stripped.decode("utf-8")), "ndjson"


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    if framing == "lsp":
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        stream.write(header + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def serve_stdio(
    in_stream: BinaryIO | None = None,
    out_stream: BinaryIO | None = None,
) -> None:
    """Run the MCP JSON-RPC 2.0 server over stdin/stdout until EOF."""
    stdin_bin = in_stream or getattr(sys.stdin, "buffer", sys.stdin)
    stdout_bin = out_stream or getattr(sys.stdout, "buffer", sys.stdout)
    server = LakehouseMcpServer()

    while True:
        msg, framing = _read_message(stdin_bin)
        if msg is None:
            break
        response = server.handle_message(msg)
        if response is not None:
            _write_message(stdout_bin, response, framing)
