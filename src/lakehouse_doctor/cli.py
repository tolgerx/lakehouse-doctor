"""Command-line interface for lakehouse-doctor (`lh-doctor`)."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import subprocess
import sys
from collections import defaultdict, deque
from pathlib import Path

from sqlglot import exp
from sqlglot.optimizer.scope import build_scope

from . import __version__
from .cache import filter_with_baseline, load_baseline, write_baseline
from .catalog import build_catalog, parse_table_ddl
from .config import CONFIG_FILENAME, DEFAULT_CONFIG_TEMPLATE, load_config
from .dqc import generate_dqc
from .formatters import (
    format_audit_ai_json,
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
from .lineage import AmbiguousTableError, analyze_impact, build_lineage, to_mermaid
from .mcp_server import serve_stdio
from .models import Catalog, ParsedStatement, Severity, format_table_ref
from .online import (
    collect_missing_table_refs,
    explain_statements_with_report,
    fetch_online_catalog,
    merge_catalogs,
    parse_dsn,
    sanitize_dsn,
    verify_online_connection,
)
from .parser import (
    _decode_sql_text,
    _is_excluded,
    _read_sql_text,
    discover_sql_files,
    parse_sql_files,
    parse_sql_text,
)
from .profile_analyzer import analyze_profile, diff_profiles
from .profile_html import render_profile_html
from .rules import finalize_diagnostics, run_audit_with_report

_DDL_CHANGE_HINT_RE = re.compile(r"\b(?:CREATE|REPLACE|ALTER|DROP)\b", re.IGNORECASE)
_ALTER_DROP_NAME_RE = re.compile(
    r"^\s*(?:ALTER|DROP)\s+(?:MATERIALIZED\s+)?(?:TABLE|VIEW)\s+(?:IF\s+EXISTS\s+)?([`\w.$]+)",
    re.IGNORECASE,
)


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
        choices=["text", "json", "ai-json", "sarif"],
        default="text",
        help="Output format (default: text)",
    )
    p_audit.add_argument(
        "--changed-files",
        action="append",
        help="Audit only specific SQL file(s) (comma-separated or repeated) while keeping full repo catalog",
    )
    p_audit.add_argument(
        "--since",
        help="Audit only SQL files changed since a git ref (e.g. origin/main) while keeping full repo catalog",
    )
    p_audit.add_argument(
        "--baseline",
        help="Path to a baseline JSON file of accepted findings to filter out",
    )
    p_audit.add_argument(
        "--write-baseline",
        help="Write the current audit findings to a baseline JSON file",
    )
    p_audit.add_argument(
        "--sarif-out",
        help="Also write SARIF 2.1.0 output to this file path",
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
    p_audit.add_argument(
        "--jobs",
        "-j",
        type=int,
        default=None,
        help="Parallel worker processes for parsing uncached SQL files (default: auto)",
    )
    p_audit.add_argument(
        "--strict-coverage",
        action="store_true",
        help="Exit non-zero (1) whenever audit coverage is incomplete (`coverage.complete == false`)",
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
    target_grp.add_argument(
        "--column", help="Target column in TABLE.COL format (e.g. ods_orders.pay_amount)"
    )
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


def _resolve_target_files(
    target_path: str | Path,
    changed_files: list[str] | None,
    since_ref: str | None,
    exclude_patterns: list[str] | None,
) -> tuple[set[str] | None, dict[str, str], set[str]]:
    """Return `(selected_paths, previous_sql, explicit_changed_paths)` for incremental audits."""
    if not changed_files and not since_ref:
        return None, {}, set()

    tpath = Path(target_path).resolve()
    root = tpath.parent if tpath.is_file() else tpath
    selected: set[str] = set()
    previous_sql: dict[str, str] = {}
    explicit_changed: set[str] = set()

    if changed_files:
        for entry in changed_files:
            for item in entry.split(","):
                raw = item.strip()
                if not raw:
                    continue
                cand = (root / raw).resolve() if (root / raw).exists() else Path(raw).resolve()
                try:
                    rel = cand.relative_to(root).as_posix()
                except ValueError:
                    rel = raw.replace("\\", "/").lstrip("./")
                selected.add(rel)
                explicit_changed.add(rel)

    if since_ref:
        top_proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=root,
            capture_output=True,
            text=True,
            check=False,
        )
        if top_proc.returncode != 0:
            raise RuntimeError(
                f"Failed to resolve git repository for `--since {since_ref}`: "
                f"{top_proc.stderr.strip() or 'not a git repository'}"
            )
        git_root = Path(top_proc.stdout.strip()).resolve()
        tree_proc = subprocess.run(
            ["git", "rev-parse", "--verify", "--end-of-options", f"{since_ref}^{{tree}}"],
            cwd=git_root,
            capture_output=True,
            text=True,
            check=False,
        )
        if tree_proc.returncode != 0:
            raise RuntimeError(f"Invalid Git ref for --since: {since_ref!r}")
        tree = tree_proc.stdout.strip()
        diff_proc = subprocess.run(
            [
                "git",
                "diff",
                "--name-status",
                "-z",
                "--no-renames",
                "--diff-filter=ADMT",
                tree,
                "--",
                "*.sql",
            ],
            cwd=git_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            check=False,
        )
        if diff_proc.returncode != 0:
            raise RuntimeError(f"Git diff failed for ref {since_ref!r}: {diff_proc.stderr.strip()}")
        changes = diff_proc.stdout.split("\0")[:-1]
        for status, git_path in zip(changes[::2], changes[1::2], strict=True):
            try:
                rel_path = (git_root / git_path).relative_to(root).as_posix()
            except ValueError:
                continue
            if (tpath.is_file() and rel_path != tpath.name) or _is_excluded(
                rel_path, exclude_patterns
            ):
                continue
            if status != "D":
                selected.add(rel_path)
            if status in {"D", "M", "T"}:
                old = subprocess.run(
                    ["git", "show", f"{tree}:{git_path}"],
                    cwd=git_root,
                    capture_output=True,
                    check=False,
                )
                if old.returncode != 0:
                    raise RuntimeError(f"Could not read {git_path!r} at Git ref {since_ref!r}.")
                old_text = _decode_sql_text(old.stdout)
                if _DDL_CHANGE_HINT_RE.search(old_text):
                    previous_sql[rel_path] = old_text

    return selected, previous_sql, explicit_changed


def _target_files_contain_ddl(
    files: list[Path],
    target_path: str | Path,
    target_files: set[str],
) -> bool:
    tpath = Path(target_path)
    root = tpath.parent if tpath.is_file() else tpath
    for fp in files:
        try:
            rel = fp.relative_to(root).as_posix()
        except ValueError:
            rel = fp.as_posix()
        if rel in target_files and _DDL_CHANGE_HINT_RE.search(_read_sql_text(fp)):
            return True
    return False


def _scoped_table_name(ref: str, stmt: ParsedStatement) -> str:
    parts = [part.strip("`\"' ").lower() for part in ref.split(".")]
    if len(parts) == 1 and stmt.default_database:
        parts.insert(0, stmt.default_database.lower())
    if len(parts) < 3 and stmt.default_catalog:
        parts.insert(0, stmt.default_catalog.lower())
    return ".".join(parts)


def _table_target(stmt: ParsedStatement) -> exp.Table | None:
    if not isinstance(stmt.expression, (exp.Create, exp.Alter, exp.Drop, exp.Insert)):
        return None
    node = stmt.expression.this
    if isinstance(node, exp.Schema):
        node = node.this
    return node if isinstance(node, exp.Table) and node.name else None


def _reference_names(ref: str, stmt: ParsedStatement, catalog: Catalog) -> set[str]:
    _, _, candidates = catalog.resolve_in_context(
        ref, default_catalog=stmt.default_catalog, default_database=stmt.default_database
    )
    return {_scoped_table_name(ref, stmt), *(name.lower() for name in candidates)}


def _ddl_impact_names(statements: list[ParsedStatement]) -> set[str]:
    names: set[str] = set()
    for stmt in statements:
        schema = parse_table_ddl(stmt)
        if schema is not None:
            names.add(schema.full_name.lower())
        elif isinstance(stmt.expression, (exp.Create, exp.Alter, exp.Drop)) and (
            target := _table_target(stmt)
        ):
            names.add(_scoped_table_name(format_table_ref(target), stmt))
        elif match := _ALTER_DROP_NAME_RE.match(stmt.sanitized_sql or stmt.sql):
            names.add(_scoped_table_name(match[1], stmt))
    return names


def _expand_ddl_impact_targets(
    statements: list[ParsedStatement],
    catalog: Catalog,
    target_files: set[str],
    historical_statements: list[ParsedStatement],
) -> set[str]:
    """Find current readers of changed DDL and follow their write targets transitively."""
    changed = _ddl_impact_names([stmt for stmt in statements if stmt.file_path in target_files])
    old_names = _ddl_impact_names(historical_statements)
    changed.update(old_names)
    if not changed:
        return target_files

    old_name_index: dict[str, set[str]] = defaultdict(set)
    for name in old_names:
        parts = name.split(".")
        for index in range(len(parts)):
            old_name_index[".".join(parts[index:])].add(name)

    downstream: dict[str, set[str]] = defaultdict(set)
    readers: dict[str, set[str]] = defaultdict(set)
    for stmt in statements:
        expr = stmt.expression
        if expr is None:
            continue
        target = _table_target(stmt) if isinstance(expr, (exp.Create, exp.Insert)) else None
        target_names = (
            _reference_names(format_table_ref(target), stmt, catalog)
            if target is not None
            else set()
        )
        root_scope = build_scope(expr.expression if target is not None else expr)
        if root_scope is not None:
            sources = (
                source
                for scope in root_scope.traverse()
                for source in scope.sources.values()
                if isinstance(source, exp.Table)
            )
        else:
            sources = (source for source in stmt.get_ast_index().tables if source is not target)

        for source in sources:
            if not source.name:
                continue
            ref = format_table_ref(source).lower()
            names = _reference_names(ref, stmt, catalog)
            if not stmt.default_database and not stmt.default_catalog:
                names.update(old_name_index.get(ref, ()))
            for name in names:
                readers[name].add(stmt.file_path)
                downstream[name].update(target_names)

    expanded = set(target_files)
    queue = deque(changed)
    while queue:
        name = queue.popleft()
        expanded.update(readers[name])
        for target_name in downstream[name] - changed:
            changed.add(target_name)
            queue.append(target_name)
    return expanded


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
        cfg_file = (
            target_dir if target_dir.name == CONFIG_FILENAME else target_dir / CONFIG_FILENAME
        )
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
            if (
                diff_report.before_coverage.get("operator_count", 0) == 0
                or diff_report.after_coverage.get("operator_count", 0) == 0
            ):
                return 2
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
        if not report.operators and not report.recognized_format:
            return 2
        return 0

    try:
        config = load_config(target=args.path, config_path=getattr(args, "config", None))
    except (FileNotFoundError, ValueError) as exc:
        print(f"Error loading config: {exc}", file=sys.stderr)
        return 2

    effective_dialect = args.dialect or config.dialect
    effective_fail_on = getattr(args, "fail_on", None) or config.fail_on
    effective_date_var = getattr(args, "date_var", None) or config.date_var

    target_files: set[str] | None = None
    previous_sql: dict[str, str] = {}
    explicit_changed: set[str] = set()
    if args.command == "audit":
        try:
            target_files, previous_sql, explicit_changed = _resolve_target_files(
                args.path, args.changed_files, args.since, config.audit.exclude
            )
        except RuntimeError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

    has_ddl_change = False
    try:
        files = discover_sql_files(args.path, exclude_patterns=config.audit.exclude)
        if not files and not (args.command == "audit" and args.since and not explicit_changed):
            print(f"Error: no .sql files found under '{args.path}'", file=sys.stderr)
            return 2
        if target_files is not None:
            target_path = Path(args.path)
            root = target_path.parent if target_path.is_file() else target_path
            discovered = {file.relative_to(root).as_posix() for file in files}
            if explicit_changed:
                missing_explicit = sorted(explicit_changed - discovered)
                if missing_explicit:
                    print(
                        f"Error: --changed-files path(s) matched no discovered .sql files under '{args.path}': "
                        f"{', '.join(missing_explicit)}",
                        file=sys.stderr,
                    )
                    return 2
            target_files.intersection_update(discovered)
            has_ddl_change = bool(previous_sql) or _target_files_contain_ddl(
                files, args.path, target_files
            )
        statements = parse_sql_files(
            args.path,
            dialect=effective_dialect,
            exclude_patterns=config.audit.exclude,
            jobs=getattr(args, "jobs", None),
            ddl_only_except=None if has_ddl_change else target_files,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    catalog = build_catalog(statements)
    if target_files is not None and has_ddl_change:
        historical_statements = [
            stmt
            for path, sql in previous_sql.items()
            for stmt in parse_sql_text(sql, file_path=path, dialect=effective_dialect)
        ]
        target_files = _expand_ddl_impact_targets(
            statements, catalog, target_files, historical_statements
        )
    dsn = getattr(args, "dsn", None) or os.environ.get("LH_DOCTOR_DSN")
    if dsn:
        try:
            parse_dsn(dsn)
            if args.command == "catalog":
                online_catalog = fetch_online_catalog(dsn)
                catalog = merge_catalogs(catalog, online_catalog)
            else:
                missing_refs = collect_missing_table_refs(statements, catalog)
                if missing_refs:
                    online_catalog = fetch_online_catalog(dsn, tables=missing_refs)
                    catalog = merge_catalogs(catalog, online_catalog)
                else:
                    verify_online_connection(dsn)
                    print(
                        f"Note: verified FE connection ({sanitize_dsn(dsn)}); 0 missing tables needed catalog backfill.",
                        file=sys.stderr,
                    )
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
            statements,
            catalog,
            config=config,
            file_count=len(target_files) if target_files is not None else len(files),
            target_files=target_files,
        )
        if args.explain and dsn:
            explain_targets = (
                [s for s in statements if s.file_path in target_files]
                if target_files is not None
                else statements
            )
            try:
                explain_report = explain_statements_with_report(dsn, explain_targets)
            except Exception as exc:
                print(
                    f"Error running online EXPLAIN validation ({sanitize_dsn(dsn)}): {exc}",
                    file=sys.stderr,
                )
                return 2
            diagnostics = finalize_diagnostics([*diagnostics, *explain_report.diagnostics], config)
            coverage.online_explain = explain_report.to_dict()

        if args.baseline:
            try:
                baseline_version, baseline_fps = load_baseline(Path(args.baseline))
            except (FileNotFoundError, ValueError, json.JSONDecodeError) as exc:
                print(f"Error loading baseline file '{args.baseline}': {exc}", file=sys.stderr)
                return 2
            if baseline_version == 1:
                print(
                    "Warning: baseline v1 has no statement context. All findings are shown. "
                    "Regenerate it with --write-baseline against the accepted SQL revision.",
                    file=sys.stderr,
                )
            else:
                diagnostics, coverage.baseline_filtered_count = filter_with_baseline(
                    diagnostics, baseline_fps
                )

        if args.write_baseline:
            write_baseline(Path(args.write_baseline), diagnostics)

        if args.sarif_out:
            sarif_path = Path(args.sarif_out)
            sarif_path.parent.mkdir(parents=True, exist_ok=True)
            sarif_path.write_text(
                format_audit_sarif(diagnostics, coverage=coverage),
                encoding="utf-8",
            )

        stmt_count = coverage.statements_total
        file_count = coverage.files_scanned
        if args.format == "ai-json":
            output = format_audit_ai_json(
                diagnostics,
                file_count,
                len(catalog.tables),
                statement_count=stmt_count,
                coverage=coverage,
            )
        elif args.format == "json":
            output = format_audit_json(
                diagnostics,
                file_count,
                len(catalog.tables),
                statement_count=stmt_count,
                coverage=coverage,
            )
        elif args.format == "sarif":
            output = format_audit_sarif(diagnostics, coverage=coverage)
        else:
            output = format_audit_text(
                diagnostics,
                file_count,
                len(catalog.tables),
                statement_count=stmt_count,
                coverage=coverage,
            )
        _write_output(output, None)

        has_critical = any(d.severity == Severity.CRITICAL for d in diagnostics)
        has_warning = any(d.severity == Severity.WARNING for d in diagnostics)
        effective_strict = getattr(args, "strict_coverage", False) or config.audit.strict_coverage
        if effective_fail_on == "critical" and has_critical:
            return 1
        if effective_fail_on == "warning" and (has_critical or has_warning):
            return 1
        if effective_strict and not coverage.complete:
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
        try:
            if args.column:
                if "." not in args.column:
                    print("Error: --column must use TABLE.COLUMN format", file=sys.stderr)
                    return 2
                tbl_part, col_part = args.column.rsplit(".", 1)
                result = analyze_impact(
                    graph, tbl_part, target_column=col_part, direction=direction
                )
            else:
                result = analyze_impact(graph, args.table, direction=direction)
        except AmbiguousTableError as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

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
