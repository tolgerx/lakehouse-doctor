"""Zero-dependency Model Context Protocol (MCP) stdio server for lakehouse-doctor."""

from __future__ import annotations

import json
import os
import re
import sys
from collections import OrderedDict
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any, BinaryIO

from . import __version__
from ._file_text import read_profile_text
from ._service import audit_summary, parse_column_target
from .catalog import build_catalog
from .config import DIALECTS, DoctorConfig, load_config
from .dqc import generate_dqc
from .lineage import analyze_impact, build_lineage
from .models import SEVERITY_ORDER, Catalog, LineageGraph, ParsedStatement, Severity
from .online import apply_online_explain, backfill_catalog
from .parser import discover_sql_files, parse_sql_files, parse_sql_text
from .profile_analyzer import analyze_profile, diff_profiles
from .rules import run_audit_with_report

_SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
_RULES_RESOURCE_URI = "lakehouse-doctor://rules/catalog"

_RESOURCE_DEFINITIONS: list[dict[str, Any]] = [
    {
        "uri": _RULES_RESOURCE_URI, "name": "Lakehouse Doctor Rules Reference",
        "description": "Catalog of LH001-LH213 static SQL audit rules, LP001-LP009 profile rules, and LE001.",
        "mimeType": "text/markdown",
    }
]


@lru_cache(maxsize=1)
def _render_rules_markdown() -> str:
    from .rules import RULE_SPECS

    lines = [
        "# Lakehouse Doctor Rules Catalog",
        "",
        "## SQL & DDL Static Rules",
        "", "| Rule ID | Severity | Title | Description |", "| :--- | :--- | :--- | :--- |",
    ]
    for spec in sorted(RULE_SPECS.values(), key=lambda r: r.rule_id):
        lines.append(
            f"| `{spec.rule_id}` | `{spec.severity.value}` | {spec.title} | {spec.description} |"
        )
    lines.extend(
        [
            "",
            "## Query Profile Rules (`LP001`–`LP009`)",
            "- `LP001`: Instance time/row skew (`>= 3x`)",
            "- `LP002`: Dominant bottleneck operator time share",
            "- `LP003`: Low scan selectivity (`< 20%` on heavy scans)",
            "- `LP004`: Large BROADCAST join memory / probe fan-out",
            "- `LP005`: High operator peak memory or disk spill",
            "- `LP006`: Heavy EXCHANGE shuffle volume or time share",
            "- `LP007`: Pipeline dependency / Runtime Filter wait stall",
            "- `LP008`: Inverted Hash Join build/probe row ratio",
            "- `LP009`: Low pre-aggregation reduction ratio", "",
            "## Online Validation (`LE001`)",
            "- `LE001`: Read-only Doris/StarRocks FE `EXPLAIN` error (`explain=True` + DSN)",
        ]
    )
    return "\n".join(lines)


_MAX_MESSAGE_BYTES = 10 * 1024 * 1024
_MAX_LSP_HEADER_BYTES = 64 * 1024
_MAX_LSP_DRAIN_BYTES = 32 * 1024 * 1024

def _string(description: str) -> dict[str, str]:
    return {"type": "string", "description": description}


_CONFIG_PATH = _string("Optional path to `.lh-doctor.toml`.")
_DIALECT = {"type": "string", "enum": list(DIALECTS), "default": "auto"}


def _tool(
    name: str, description: str, properties: dict[str, Any], *,
    open_world: bool = False, path_required: bool = False,
) -> dict[str, Any]:
    schema = {"type": "object", "properties": {**properties, "config_path": _CONFIG_PATH}}
    if path_required:
        schema["required"] = ["path"]
    return {
        "name": name, "description": description, "inputSchema": schema,
        "annotations": {
            "readOnlyHint": True, "destructiveHint": False,
            "idempotentHint": True, "openWorldHint": open_world,
        },
    }


_TOOL_DEFINITIONS = [
    _tool(
        'audit_sql',
        'Run schema-aware syntax (LH001), DDL (LH101-LH106), and DML (LH201-LH213) static SQL '
        'audit checks against a SQL directory, file, or inline SQL snippet with optional DDL '
        'context, respecting inline suppression comments and returning diagnostics plus coverage '
        'metadata (and LE001 when optional read-only `LH_DOCTOR_DSN` / `dsn` + `explain=True` is '
        'enabled).',
        {
            'path': _string('Path to a .sql file or directory containing DDL/DML files.'),
            'sql': _string('Inline SQL text to audit (used if `path` is omitted).'),
            'ddl_context': _string(
                'Optional inline CREATE TABLE DDL context when auditing inline `sql`.'
            ),
            'dialect': _DIALECT,
            'dsn': _string(
                'Optional read-only FE MySQL DSN override. Prefer setting the `LH_DOCTOR_DSN` '
                'environment variable so credentials never enter LLM context.'
            ),
            'explain': {
                'type': 'boolean', 'default': False,
                'description': 'Run read-only FE EXPLAIN validation on DML queries (requires `LH_DOCTOR_DSN` or '
                '`dsn`).',
            },
            'max_findings': {
                'type': 'integer', 'default': 50,
                'description': 'Maximum diagnostics to return (`0` = unlimited, default: `50`).',
            },
            'min_severity': {
                'type': 'string', 'enum': ['INFO', 'WARNING', 'CRITICAL'], 'default': 'INFO',
                'description': 'Minimum severity level to return (default: `INFO`).',
            },
            'compact': {
                'type': 'boolean', 'default': True,
                'description': 'Serialize compact JSON without extra indentation whitespace (default: `true`).',
            },
            'changed_files': {
                'type': 'array', 'items': {'type': 'string'},
                'description': 'Optional relative file paths to audit while using the full project catalog.',
            },
        },
        open_world=True,
    ),
    _tool(
        'inspect_catalog',
        'Build and inspect the offline metadata catalog (columns, type families, keys, '
        'partitions, buckets, properties) from Doris, StarRocks, and Paimon/Flink DDLs.',
        {
            'path': _string('Path to a .sql file or directory.'),
            'sql': _string('Inline DDL SQL text (used if `path` is omitted).'), 'dialect': _DIALECT,
            'dsn': _string(
                'Optional read-only FE MySQL DSN override. Prefer setting `LH_DOCTOR_DSN`.'
            ),
        },
        open_world=True,
    ),
    _tool(
        'trace_impact',
        'Trace upstream or downstream table-level or column-level lineage impact across a SQL '
        'project.',
        {
            'path': _string('Path to SQL file or project directory.'),
            'table': _string('Target table name (e.g. `ods_orders`).'),
            'column': _string(
                'Target column in `TABLE.COLUMN` format (e.g. `ods_orders.pay_amount`).'
            ),
            'direction': {'type': 'string', 'enum': ['downstream', 'upstream'], 'default': 'downstream'},
        },
        path_required=True,
    ),
    _tool(
        'analyze_profile',
        'Parse and diagnose a Doris or StarRocks Query Profile text for data skew (LP001), '
        'bottleneck operators (LP002), scan selectivity (LP003), broadcast join explosion '
        '(LP004), memory/spill (LP005), heavy shuffle (LP006), pipeline wait stalls (LP007), '
        'inverted hash join build/probe sides (LP008), and low pre-aggregation reduction '
        '(LP009).',
        {
            'file_path': _string('Path to Query Profile text file.'),
            'profile_text': _string('Raw Query Profile text (used if `file_path` is omitted).'),
            'compact': {
                'type': 'boolean', 'default': True,
                'description': 'Return token-compressed AI summary JSON (default: true).',
            },
        },
    ),
    _tool(
        'compare_profiles',
        'Compare before vs after Doris/StarRocks Query Profiles to measure total speedup, '
        'operator latency deltas, and resolved vs newly introduced bottlenecks.',
        {
            'before_file_path': _string('Path to baseline Query Profile text file.'),
            'before_profile_text': _string('Raw baseline Query Profile text.'),
            'after_file_path': _string('Path to tuned Query Profile text file.'),
            'after_profile_text': _string('Raw tuned Query Profile text.'),
            'compact': {
                'type': 'boolean', 'default': True,
                'description': 'Return token-compressed diff summary JSON under output budget (default: true).',
            },
        },
    ),
    _tool(
        'generate_dqc',
        'Generate runnable single-table Data Quality Check (DQC) SQL templates (freshness, key '
        'uniqueness, null checks, and non-negative metrics) from DDL.',
        {
            'path': _string('Path to SQL file or project directory.'),
            'table': _string('Optional table name filter.'),
            'date_var': {
                'type': 'string', 'default': '${biz_date}',
                'description': 'Partition date placeholder (default: `${biz_date}`).',
            },
        },
        path_required=True,
    ),
]


@dataclass(slots=True)
class _ProjectBundle:
    fingerprint: tuple[tuple[str, int, int], ...]
    statements: list[ParsedStatement]
    catalog: Catalog
    graph: LineageGraph | None = None

    @property
    def file_count(self) -> int:
        return len(self.fingerprint)


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


class LakehouseMcpServer:
    """In-process JSON-RPC 2.0 handler implementing the MCP server toolset with resident caching."""

    def __init__(self) -> None:
        self._protocol_version = "2025-03-26"
        self._project_cache: OrderedDict[tuple[str, str, tuple[str, ...]], _ProjectBundle] = (
            OrderedDict()
        )

    def handle_message(self, msg: dict[str, Any]) -> dict[str, Any] | None:
        """Process one JSON-RPC 2.0 request or notification."""
        method, req_id = msg.get("method"), msg.get("id")
        if "id" not in msg:
            return None
        if (isinstance(req_id, bool) or not isinstance(req_id, (int, float, str))
                or not isinstance(method, str)):
            return _rpc_error(None, -32600, "Invalid Request")
        params = msg.get("params", {})
        if not isinstance(params, dict):
            return _rpc_error(req_id, -32602, "params must be an object")

        if method == "initialize":
            req_ver = params.get("protocolVersion")
            # Retain the established default for clients requesting unsupported versions.
            self._protocol_version = req_ver if req_ver in _SUPPORTED_PROTOCOL_VERSIONS else "2025-03-26"
            result = {
                "protocolVersion": self._protocol_version,
                "capabilities": {"tools": {}, "resources": {}},
                "serverInfo": {"name": "lakehouse-doctor", "version": __version__},
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": _TOOL_DEFINITIONS}
        elif method == "resources/list":
            result = {"resources": _RESOURCE_DEFINITIONS}
        elif method == "resources/read":
            uri = params.get("uri", "")
            if uri != _RULES_RESOURCE_URI:
                return _rpc_error(req_id, -32602, f"Unknown resource URI: {uri}")
            result = {"contents": [
                {"uri": uri, "mimeType": "text/markdown", "text": _render_rules_markdown()}
            ]}
        elif method == "tools/call":
            arguments = params.get("arguments", {})
            tool = params.get("name", "")
            if not isinstance(arguments, dict) or not isinstance(tool, str):
                return _rpc_error(req_id, -32602, "arguments must be an object and name a string")
            compact = arguments.get("compact", True)
            if not isinstance(compact, bool):
                return _rpc_error(req_id, -32602, "compact must be a boolean")
            try:
                payload = self._dispatch_tool(tool, arguments)
                options = {"separators": (",", ":")} if compact else {"indent": 2}
                serialized = json.dumps(payload, ensure_ascii=False, **options)
                result = {"content": [{"type": "text", "text": serialized}], "isError": False}
                if self._protocol_version >= "2025-06-18":
                    result["structuredContent"] = payload
            except Exception as exc:
                result = {"content": [{"type": "text", "text": f"Error: {exc}"}], "isError": True}
        else:
            return _rpc_error(req_id, -32601, f"Method not found: {method}")
        return {"jsonrpc": "2.0", "id": req_id, "result": result}

    def _dispatch_tool(self, name: str, args: dict[str, Any]) -> dict[str, Any]:
        if not any(tool["name"] == name for tool in _TOOL_DEFINITIONS):
            raise ValueError(f"Unknown tool: {name}")
        return getattr(self, f"_tool_{name}")(args)

    def _load_project_bundle(
        self, path_arg: str, config: DoctorConfig | None = None,
        dialect_override: str | None = None,
    ) -> _ProjectBundle:
        dialect = dialect_override or (config.dialect if config else "auto")
        excludes = tuple(config.audit.exclude) if config else ()
        key = (str(Path(path_arg).resolve()), dialect, excludes)
        fingerprint, files = [], []
        for file in discover_sql_files(path_arg, exclude_patterns=list(excludes)):
            try:
                stat = file.stat()
            except OSError:
                continue
            fingerprint.append((file.as_posix(), stat.st_mtime_ns, stat.st_size))
            files.append(file)
        if not files:
            raise FileNotFoundError(f"No .sql files found under '{path_arg}'")

        signature = tuple(fingerprint)
        bundle = self._project_cache.get(key)
        if bundle is None or bundle.fingerprint != signature:
            statements = parse_sql_files(path_arg, dialect=dialect, discovered_files=files)
            bundle = self._project_cache[key] = _ProjectBundle(
                signature, statements, build_catalog(statements)
            )
        self._project_cache.move_to_end(key)
        if len(self._project_cache) > 32:
            self._project_cache.popitem(last=False)
        return bundle

    def _load_statements_and_catalog(
        self, args: dict[str, Any], config: DoctorConfig | None = None,
    ) -> tuple[list[ParsedStatement], Catalog, int]:
        if args.get("path"):
            bundle = self._load_project_bundle(str(args["path"]), config, args.get("dialect"))
            return bundle.statements, bundle.catalog, bundle.file_count

        sql = args.get("sql")
        if not sql:
            raise ValueError("Either `path` or `sql` must be provided.")
        dialect = args.get("dialect") or (config.dialect if config is not None else "auto")
        ddl_context = (args.get("ddl_context") or "").rstrip()
        if ddl_context:
            from .sql_scanner import blank_sql_comments

            if not blank_sql_comments(ddl_context).rstrip().endswith(";"):
                # End any trailing line comment before inserting the delimiter.
                ddl_context += "\n;"
            sql = f"{ddl_context}\n{sql}"
        stmts = parse_sql_text(sql, file_path="<inline>", dialect=dialect)
        return stmts, build_catalog(stmts), 1

    def _tool_audit_sql(self, args: dict[str, Any]) -> dict[str, Any]:
        dsn = args.get("dsn") or os.environ.get("LH_DOCTOR_DSN")
        explain = args.get("explain", False)
        if not isinstance(explain, bool):
            raise ValueError("explain must be a boolean")
        if explain and not dsn:
            raise ValueError("`explain=True` requires `LH_DOCTOR_DSN` or `dsn`.")
        max_findings = args.get("max_findings", 50)
        if type(max_findings) is not int or max_findings < 0:
            raise ValueError("max_findings must be a non-negative integer")
        changed = args.get("changed_files", [])
        if not isinstance(changed, list) or any(not isinstance(p, str) for p in changed):
            raise ValueError("changed_files must be an array of strings")
        target_files = {p.strip().replace("\\", "/").removeprefix("./") for p in changed if p.strip()} or None

        config = load_config(target=args.get("path"), config_path=args.get("config_path"))
        statements, catalog, file_count = self._load_statements_and_catalog(args, config)
        if dsn:
            catalog, _ = backfill_catalog(str(dsn), statements, catalog, target_files)
        diagnostics, coverage = run_audit_with_report(
            statements, catalog, config=config, target_files=target_files,
            file_count=len(target_files) if target_files is not None else file_count,
        )
        if explain and dsn:
            diagnostics = apply_online_explain(
                str(dsn), statements, target_files, diagnostics, coverage, config
            )

        min_sev_raw = str(args.get("min_severity", "INFO")).strip().upper()
        try:
            min_sev = Severity(min_sev_raw)
        except ValueError as exc:
            raise ValueError(
                f"Invalid min_severity '{min_sev_raw}'; expected INFO, WARNING, or CRITICAL."
            ) from exc
        min_rank = SEVERITY_ORDER[min_sev]
        filtered = [d for d in diagnostics if SEVERITY_ORDER[d.severity] <= min_rank]

        returned = filtered[:max_findings] if max_findings else filtered
        return {
            "summary": {
                **audit_summary(diagnostics, coverage.files_scanned, len(catalog.tables), coverage.statements_total),
                "returned_count": len(returned), "truncated": len(returned) < len(filtered),
            },
            "coverage": coverage.to_dict(), "diagnostics": [d.to_dict() for d in returned],
        }

    def _tool_inspect_catalog(self, args: dict[str, Any]) -> dict[str, Any]:
        config = load_config(target=args.get("path"), config_path=args.get("config_path"))
        statements, catalog, _ = self._load_statements_and_catalog(args, config)
        dsn = args.get("dsn") or os.environ.get("LH_DOCTOR_DSN")
        if dsn:
            catalog, _ = backfill_catalog(str(dsn), statements, catalog, full_catalog=True)
        return catalog.to_dict()

    def _tool_trace_impact(self, args: dict[str, Any]) -> dict[str, Any]:
        path = args.get("path")
        if not path:
            raise ValueError("`path` is required.")
        config = load_config(target=path, config_path=args.get("config_path"))
        direction = args.get("direction", "downstream")
        if direction not in ("downstream", "upstream"):
            raise ValueError("direction must be downstream or upstream")
        column_arg = args.get("column")
        table = args.get("table")
        column = None
        if column_arg is not None:
            if not isinstance(column_arg, str):
                raise ValueError("column must be a string")
            table, column = parse_column_target(column_arg)
        if not table:
            raise ValueError("Either `table` or `column` must be provided.")

        bundle = self._load_project_bundle(str(path), config)
        if bundle.graph is None:
            bundle.graph = build_lineage(bundle.statements, bundle.catalog)
        graph = bundle.graph
        result = analyze_impact(graph, table, target_column=column, direction=direction)
        payload = result.to_dict()
        if graph.warnings:
            payload["warnings"] = graph.warnings
        return payload

    @staticmethod
    def _profile_input(args: dict[str, Any], prefix: str = "") -> str:
        file_key, text_key = f"{prefix}file_path", f"{prefix}profile_text"
        if path := args.get(file_key):
            return read_profile_text(path, (prefix.replace("_", " ") + "profile").capitalize())
        if text := args.get(text_key):
            return str(text)
        raise ValueError(f"Either `{file_key}` or `{text_key}` must be provided.")

    def _tool_analyze_profile(self, args: dict[str, Any]) -> dict[str, Any]:
        config = load_config(target=args.get("file_path"), config_path=args.get("config_path"))
        report = analyze_profile(self._profile_input(args), config=config)
        return report.to_ai_summary_dict() if args.get("compact", True) else report.to_dict()

    def _tool_compare_profiles(self, args: dict[str, Any]) -> dict[str, Any]:
        config = load_config(
            target=args.get("after_file_path") or args.get("before_file_path"),
            config_path=args.get("config_path"),
        )
        report = diff_profiles(
            self._profile_input(args, "before_"), self._profile_input(args, "after_"), config=config
        )
        return report.to_ai_summary_dict() if args.get("compact", True) else report.to_dict()

    def _tool_generate_dqc(self, args: dict[str, Any]) -> dict[str, Any]:
        path = args.get("path")
        if not path:
            raise ValueError("`path` is required.")
        config = load_config(target=path, config_path=args.get("config_path"))
        bundle = self._load_project_bundle(str(path), config)
        suite = generate_dqc(
            bundle.catalog, graph=None, target_table=args.get("table"),
            date_var=args.get("date_var") or config.date_var,
        )
        payload = suite.to_dict()
        payload["sql"] = suite.to_sql()
        return payload


class _MessageParseError(ValueError):
    def __init__(self, error: Exception, framing: str) -> None:
        super().__init__(str(error))
        self.framing = framing
        self.close_stream = isinstance(error, _FramingError)


class _FramingError(ValueError):
    """The next message boundary cannot be established safely."""


_HEADER_LINE = re.compile(rb"[A-Za-z][A-Za-z0-9-]*:")


def _read_exact(stream: BinaryIO, length: int, *, discard: bool = False) -> bytes:
    data = bytearray()
    while length:
        chunk = stream.read(min(length, 65536))
        if not chunk:
            raise _FramingError("Truncated Content-Length frame body")
        length -= len(chunk)
        if not discard:
            data.extend(chunk)
    return bytes(data)


def _read_lsp_body(stream: BinaryIO, first_header: bytes) -> bytes:
    lengths: set[bytes] = set()
    invalid_length = False
    header_size = 0
    header = first_header
    while header and header not in (b"\r\n", b"\n"):
        header_size += len(header)
        if header_size > _MAX_LSP_HEADER_BYTES:
            raise _FramingError(f"LSP headers exceed {_MAX_LSP_HEADER_BYTES} byte limit")
        key, _, value = header.partition(b":")
        if key.strip().lower() == b"content-length":
            digits = value.strip()
            if digits.isdigit():
                lengths.add(digits.lstrip(b"0") or b"0")
            else:
                invalid_length = True
        header = stream.readline(_MAX_LSP_HEADER_BYTES - header_size + 1)
    if not header or invalid_length or len(lengths) != 1:
        raise _FramingError("Invalid Content-Length header")
    digits = lengths.pop()
    if len(digits) > len(str(_MAX_LSP_DRAIN_BYTES)):
        raise _FramingError(f"Content-Length exceeds {_MAX_MESSAGE_BYTES} byte limit")
    length = int(digits)
    if length > _MAX_LSP_DRAIN_BYTES:
        raise _FramingError(f"Content-Length {length} exceeds {_MAX_MESSAGE_BYTES} byte limit")
    if length > _MAX_MESSAGE_BYTES:
        error = f"Content-Length {length} exceeds {_MAX_MESSAGE_BYTES} byte limit"
        try:
            _read_exact(stream, length, discard=True)
        except _FramingError as exc:
            raise _FramingError(error) from exc
        raise ValueError(error)
    return _read_exact(stream, length)


def _read_message(stream: BinaryIO) -> tuple[Any, str | None]:
    """Read one newline-delimited or Content-Length-framed JSON-RPC message."""
    while line := stream.readline(max(_MAX_MESSAGE_BYTES, _MAX_LSP_HEADER_BYTES) + 1):
        stripped = line.strip()
        if not stripped:
            continue
        framing = "lsp" if _HEADER_LINE.match(stripped) else "ndjson"
        try:
            if framing == "lsp":
                body = _read_lsp_body(stream, line)
            elif len(line) > _MAX_MESSAGE_BYTES:
                while line and not line.endswith(b"\n"):
                    line = stream.readline(65536)
                raise ValueError(f"JSON-RPC line exceeds {_MAX_MESSAGE_BYTES} byte limit")
            else:
                body = stripped
            return json.loads(body.decode("utf-8")), framing
        except (ValueError, RecursionError) as exc:
            raise _MessageParseError(exc, framing) from exc
    return None, None


def _write_message(stream: BinaryIO, payload: dict[str, Any], framing: str) -> None:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8", errors="backslashreplace")
    if framing == "lsp":
        header = f"Content-Length: {len(body)}\r\n\r\n".encode("ascii")
        stream.write(header + body)
    else:
        stream.write(body + b"\n")
    stream.flush()


def serve_stdio(
    in_stream: BinaryIO | None = None, out_stream: BinaryIO | None = None,
) -> None:
    """Run the MCP JSON-RPC 2.0 server over stdin/stdout until EOF without crashing on malformed input."""
    stdin_bin = in_stream or getattr(sys.stdin, "buffer", sys.stdin)
    stdout_bin = out_stream or getattr(sys.stdout, "buffer", sys.stdout)
    server = LakehouseMcpServer()

    while True:
        try:
            msg, framing = _read_message(stdin_bin)
        except _MessageParseError as exc:
            _write_message(stdout_bin, _rpc_error(None, -32700, f"Parse error: {exc}"), exc.framing)
            if exc.close_stream:
                break
            continue
        if framing is None:
            break
        if not isinstance(msg, dict):
            response = _rpc_error(None, -32600, "Invalid Request: expected JSON object")
        else:
            try:
                response = server.handle_message(msg)
            except (ValueError, TypeError):
                response = _rpc_error(msg.get("id"), -32602, "Invalid params")
            except Exception:
                response = _rpc_error(msg.get("id"), -32603, "Internal error")
        if response is not None:
            _write_message(stdout_bin, response, framing)
