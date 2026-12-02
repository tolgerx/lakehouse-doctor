"""Command-line interface for lakehouse-doctor (`lh-doctor`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from pathlib import Path

from . import __version__
from .catalog import build_catalog
from .config import CONFIG_FILENAME, DEFAULT_CONFIG_TEMPLATE, load_config
from .dqc import generate_dqc
from .formatters import (
    format_audit_json,
    format_audit_sarif,
    format_audit_text,
    format_catalog_text,
    format_impact_text,
    format_lineage_text,
    format_profile_diff_text,
    format_profile_text,
)
from .html_report import render_lineage_html
from .lineage import analyze_impact, build_lineage, to_mermaid
from .mcp_server import serve_stdio
from .models import Severity
from .online import (
    explain_statements_online,
    fetch_online_catalog,
    merge_catalogs,
    sanitize_dsn,
)
from .parser import discover_sql_files, parse_sql_files
from .profile_analyzer import analyze_profile, diff_profiles
from .profile_html import render_profile_html
from .rules import finalize_diagnostics, run_audit_with_report


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="lh-doctor",
        description="Zero-cluster SQL static auditor, schema catalog, and lineage analyzer for Doris/StarRocks/Paimon.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command", required=True)

    # audit
    p_audit = subparsers.add_parser("audit", help="Run schema-aware DDL & DML SQL audit checks")
    p_audit.add_argument("path", help="SQL file or project directory")
    p_audit.add_argument("--config", help="Path to .lh-doctor.toml config file")
    p_audit.add_argument(
        "--format",
        choices=["text", "json", "sarif"],
        default="text",
        help="Output format (default: text)",
    )
    p_audit.add_argument(
        "--dialect",
        choices=["auto", "doris", "starrocks", "paimon", "flink", "spark"],
        default=None,
        help="SQL dialect hint (default: from config or auto)",
    )
    p_audit.add_argument(
        "--fail-on",
        choices=["critical", "warning", "none"],
        default=None,
        help="Minimum severity that causes a non-zero exit code (default: from config or critical)",
    )
    p_audit.add_argument(
        "--dsn",
        help="Optional read-only MySQL DSN (`mysql://user:pass@host:9030/db`) to backfill missing DDLs",
    )
    p_audit.add_argument(
        "--explain",
        action="store_true",
        help="Run read-only FE EXPLAIN validation on DML queries (requires --dsn or LH_DOCTOR_DSN)",
    )

    # catalog
    p_cat = subparsers.add_parser("catalog", help="Inspect inferred offline schema catalog")
    p_cat.add_argument("path", help="SQL file or project directory")
    p_cat.add_argument("--config", help="Path to .lh-doctor.toml config file")
    p_cat.add_argument("--format", choices=["text", "json"], default="text")
    p_cat.add_argument(
        "--dialect",
        choices=["auto", "doris", "starrocks", "paimon", "flink", "spark"],
        default=None,
    )
    p_cat.add_argument("--dsn", help="Optional read-only FE MySQL DSN to backfill missing DDLs")

    # lineage
    p_lin = subparsers.add_parser("lineage", help="Extract table & column lineage graph")
    p_lin.add_argument("path", help="SQL file or project directory")
    p_lin.add_argument("--config", help="Path to .lh-doctor.toml config file")
    p_lin.add_argument(
        "--format",
        choices=["text", "mermaid", "json", "html"],
        default="text",
        help="Output format (default: text)",
    )
    p_lin.add_argument("--output", "-o", help="Write output to a file path")
    p_lin.add_argument(
        "--dialect",
        choices=["auto", "doris", "starrocks", "paimon", "flink", "spark"],
        default=None,
    )
    p_lin.add_argument("--dsn", help="Optional read-only FE MySQL DSN to backfill missing DDLs")

    # impact
    p_imp = subparsers.add_parser("impact", help="Trace upstream or downstream table/column impact")
    p_imp.add_argument("path", help="SQL file or project directory")
    p_imp.add_argument("--config", help="Path to .lh-doctor.toml config file")
    target_grp = p_imp.add_mutually_exclusive_group(required=True)
    target_grp.add_argument("--table", help="Target table name (e.g. ods_orders)")
    target_grp.add_argument("--column", help="Target column in TABLE.COL format (e.g. ods_orders.pay_amount)")
    p_imp.add_argument(
        "--direction",
        choices=["downstream", "upstream"],
        default="downstream",
        help="Traversal direction (default: downstream)",
    )
    p_imp.add_argument(
        "--upstream",
        action="store_true",
        help="Shortcut for `--direction upstream`",
    )
    p_imp.add_argument("--format", choices=["text", "json"], default="text")
    p_imp.add_argument(
        "--dialect",
        choices=["auto", "doris", "starrocks", "paimon", "flink", "spark"],
        default=None,
    )
    p_imp.add_argument("--dsn", help="Optional read-only FE MySQL DSN to backfill missing DDLs")

    # profile
    p_prof = subparsers.add_parser("profile", help="Analyze Doris/StarRocks Query Profile text")
    p_prof.add_argument("file", help="Path to Query Profile text file")
    p_prof.add_argument("--config", help="Path to .lh-doctor.toml config file")
    p_prof.add_argument(
        "--format",
        choices=["text", "json", "ai-json", "html"],
        default="text",
        help="Output format (default: text)",
    )
    p_prof.add_argument("--output", "-o", help="Write output to a file path")
    p_prof.add_argument(
        "--diff",
        metavar="AFTER_FILE",
        help="Compare baseline profile (`file`) against tuned profile (`AFTER_FILE`)",
    )

    # dqc
    p_dqc = subparsers.add_parser("dqc", help="Generate Data Quality Check (DQC) SQL assertions")
    p_dqc.add_argument("path", help="SQL file or project directory")
    p_dqc.add_argument("--config", help="Path to .lh-doctor.toml config file")
    p_dqc.add_argument("--table", help="Filter checks to a specific table")
    p_dqc.add_argument(
        "--date-var",
        default=None,
        help="Partition date placeholder variable (default: from config or ${biz_date})",
    )
    p_dqc.add_argument(
        "--format",
        choices=["sql", "json"],
        default="sql",
        help="Output format (default: sql)",
    )
    p_dqc.add_argument("--output", "-o", help="Write output to a file path")
    p_dqc.add_argument(
        "--dialect",
        choices=["auto", "doris", "starrocks", "paimon", "flink", "spark"],
        default=None,
    )
    p_dqc.add_argument("--dsn", help="Optional read-only FE MySQL DSN to backfill missing DDLs")

    # init
    p_init = subparsers.add_parser("init", help="Create a starter .lh-doctor.toml config file")
    p_init.add_argument("path", nargs="?", default=".", help="Target directory (default: .)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")

    # mcp
    subparsers.add_parser("mcp", help="Run zero-dependency MCP server over stdio")

    return parser


def _write_output(text: str, output_path: str | None) -> None:
    if output_path:
        out = Path(output_path)
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(text, encoding="utf-8")
        print(f"Wrote output to {out}")
    else:
        try:
            print(text, end="" if text.endswith("\n") else "\n", flush=True)
        except BrokenPipeError:
            # Gracefully exit when downstream pipeline closes stdout (e.g., `| head`)
            with contextlib.suppress(OSError):
                sys.stdout.close()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "mcp":
        serve_stdio()
        return 0

    if args.command == "init":
        target_dir = Path(args.path)
        cfg_file = target_dir if target_dir.name == CONFIG_FILENAME else target_dir / CONFIG_FILENAME
        if cfg_file.exists() and not args.force:
            print(
                f"Error: {cfg_file} already exists (pass --force to overwrite)",
                file=sys.stderr,
            )
            return 2
        cfg_file.parent.mkdir(parents=True, exist_ok=True)
        cfg_file.write_text(DEFAULT_CONFIG_TEMPLATE, encoding="utf-8")
        print(f"Created {cfg_file}")
        return 0

    if args.command == "profile":
        profile_path = Path(args.file)
        if not profile_path.is_file():
            print(f"Error: profile file not found: '{args.file}'", file=sys.stderr)
            return 2
        try:
            config = load_config(target=profile_path, config_path=args.config)
        except (FileNotFoundError, ValueError) as exc:
            print(f"Error loading config: {exc}", file=sys.stderr)
            return 2
        profile_text = profile_path.read_text(encoding="utf-8")
        if args.diff:
            after_path = Path(args.diff)
            if not after_path.is_file():
                print(f"Error: diff profile file not found: '{args.diff}'", file=sys.stderr)
                return 2
            after_text = after_path.read_text(encoding="utf-8")
            diff_report = diff_profiles(profile_text, after_text, config=config)
            if args.format == "ai-json":
                output = json.dumps(
                    diff_report.to_ai_summary_dict(), ensure_ascii=False, separators=(",", ":")
                )
            elif args.format == "json":
                output = json.dumps(diff_report.to_dict(), indent=2, ensure_ascii=False)
            else:
                output = format_profile_diff_text(diff_report)
            _write_output(output, args.output)
            return 0
        report = analyze_profile(profile_text, config=config)
        if args.format == "json":
            output = json.dumps(report.to_dict(), indent=2, ensure_ascii=False)
        elif args.format == "ai-json":
            output = json.dumps(
                report.to_ai_summary_dict(), ensure_ascii=False, separators=(",", ":")
            )
        elif args.format == "html":
            output = render_profile_html(report)
        else:
            output = format_profile_text(report)
        _write_output(output, args.output)
        return 0

    try:
        config = load_config(target=args.path, config_path=getattr(args, "config", None))
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error loading config: {exc}", file=sys.stderr)
        return 2

    effective_dialect = args.dialect or config.dialect
    effective_fail_on = getattr(args, "fail_on", None) or config.fail_on
    effective_date_var = getattr(args, "date_var", None) or config.date_var

    try:
        files = discover_sql_files(args.path, exclude_patterns=config.audit.exclude)
        if not files:
            print(f"Error: no .sql files found under '{args.path}'", file=sys.stderr)
            return 2
        statements = parse_sql_files(
            args.path,
            dialect=effective_dialect,
            exclude_patterns=config.audit.exclude,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    catalog = build_catalog(statements)
    dsn = getattr(args, "dsn", None) or os.environ.get("LH_DOCTOR_DSN")
    if dsn:
        try:
            online_catalog = fetch_online_catalog(dsn)
            catalog = merge_catalogs(catalog, online_catalog)
        except Exception as exc:
            print(f"Error fetching online catalog ({sanitize_dsn(dsn)}): {exc}", file=sys.stderr)
            return 2

    if args.command == "audit":
        if args.explain and not dsn:
            print(
                "Error: `--explain` requires `--dsn` or the `LH_DOCTOR_DSN` environment variable.",
                file=sys.stderr,
            )
            return 2

        diagnostics, coverage = run_audit_with_report(
            statements, catalog, config=config, file_count=len(files)
        )
        if args.explain and dsn:
            try:
                explain_diags = explain_statements_online(dsn, statements)
            except Exception as exc:
                print(
                    f"Error running online EXPLAIN validation ({sanitize_dsn(dsn)}): {exc}",
                    file=sys.stderr,
                )
                return 2
            diagnostics = finalize_diagnostics([*diagnostics, *explain_diags], config)

        if args.format == "json":
            output = format_audit_json(
                diagnostics,
                len(files),
                len(catalog.tables),
                statement_count=len(statements),
                coverage=coverage,
            )
        elif args.format == "sarif":
            output = format_audit_sarif(diagnostics, coverage=coverage)
        else:
            output = format_audit_text(
                diagnostics,
                len(files),
                len(catalog.tables),
                statement_count=len(statements),
                coverage=coverage,
            )
        _write_output(output, None)

        has_critical = any(d.severity == Severity.CRITICAL for d in diagnostics)
        has_warning = any(d.severity == Severity.WARNING for d in diagnostics)
        if effective_fail_on == "critical" and has_critical:
            return 1
        if effective_fail_on == "warning" and (has_critical or has_warning):
            return 1
        return 0

    if args.command == "catalog":
        if args.format == "json":
            output = json.dumps(catalog.to_dict(), indent=2, ensure_ascii=False)
        else:
            output = format_catalog_text(catalog)
        _write_output(output, None)
        return 0

    if args.command == "lineage":
        graph = build_lineage(statements, catalog)
        if args.format == "mermaid":
            output = to_mermaid(graph)
        elif args.format == "json":
            output = json.dumps(graph.to_dict(), indent=2, ensure_ascii=False)
        elif args.format == "html":
            output = render_lineage_html(graph)
        else:
            output = format_lineage_text(graph)
        _write_output(output, args.output)
        return 0

    if args.command == "impact":
        graph = build_lineage(statements, catalog)
        direction = "upstream" if args.upstream else args.direction
        if args.column:
            if "." not in args.column:
                print("Error: --column must use TABLE.COLUMN format", file=sys.stderr)
                return 2
            tbl_part, col_part = args.column.rsplit(".", 1)
            result = analyze_impact(graph, tbl_part, target_column=col_part, direction=direction)
        else:
            result = analyze_impact(graph, args.table, direction=direction)

        if args.format == "json":
            output = json.dumps(result.to_dict(), indent=2, ensure_ascii=False)
        else:
            output = format_impact_text(result)
        _write_output(output, None)
        return 0

    if args.command == "dqc":
        graph = build_lineage(statements, catalog)
        suite = generate_dqc(
            catalog,
            graph,
            target_table=args.table,
            date_var=effective_date_var,
        )
        if args.format == "json":
            output = json.dumps(suite.to_dict(), indent=2, ensure_ascii=False)
        else:
            output = suite.to_sql()
        _write_output(output, args.output)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
