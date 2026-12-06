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
from itertools import chain
from pathlib import Path
from typing import TYPE_CHECKING

from . import __version__
from ._file_text import _decode_sql_text, read_profile_text
from .config import CONFIG_FILENAME, DEFAULT_CONFIG_TEMPLATE, DIALECTS, FAIL_LEVELS, load_config

if TYPE_CHECKING:
    from sqlglot import exp

    from .models import Catalog, ParsedStatement, ProfileDiffReport, ProfileReport
    from .online import OnlineExplainReport

_DDL_KEYWORD_RE = re.compile(r"\b(?:CREATE|REPLACE|ALTER|DROP)\b(?!\s*\()", re.IGNORECASE)
_DDL_CHANGE_HINT_RE = re.compile(
    r"(?:^|;)\s*(?:CREATE|REPLACE|ALTER|DROP)\s+"
    r"(?:(?:OR\s+REPLACE|EXTERNAL|TEMPORARY|MATERIALIZED)\s+)*(?:TABLE|VIEW)\b",
    re.IGNORECASE,
)
_ALTER_DROP_NAME_RE = re.compile(
    r"^\s*(?:ALTER|DROP)\s+(?:MATERIALIZED\s+)?(?:TABLE|VIEW)\s+(?:IF\s+EXISTS\s+)?([`\w.$]+)",
    re.IGNORECASE,
)


def verify_online_connection(dsn: str) -> None:
    from .online import verify_online_connection as verify

    verify(dsn)


def explain_statements_with_report(dsn: str, statements: list[ParsedStatement]) -> OnlineExplainReport:
    from .online import explain_statements_with_report as explain

    return explain(dsn, statements)


def _add_common_sql_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("path", help="SQL file or project directory")
    parser.add_argument("--config", help="Path to .lh-doctor.toml config file")
    parser.add_argument("--dialect", choices=DIALECTS, help="SQL dialect (default: from config or auto)")
    parser.add_argument(
        "--dsn", help="Read-only FE MySQL DSN (mysql://user:pass@host:9030/db) for missing DDLs",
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
    _add_common_sql_args(p_audit)
    p_audit.add_argument(
        "--format", choices=["text", "json", "ai-json", "sarif"], default="text",
        help="Output format (default: text)",
    )
    p_audit.add_argument(
        "--changed-files", action="append",
        help="Audit only specific SQL file(s) (comma-separated or repeated) while keeping full repo catalog",
    )
    p_audit.add_argument(
        "--since",
        help="Audit only SQL files changed since a git ref (e.g. origin/main) while keeping full repo catalog",
    )
    p_audit.add_argument(
        "--baseline", help="Path to a baseline JSON file of accepted findings to filter out",
    )
    p_audit.add_argument(
        "--write-baseline", help="Write the current audit findings to a baseline JSON file",
    )
    p_audit.add_argument(
        "--sarif-out", help="Also write SARIF 2.1.0 output to this file path",
    )
    p_audit.add_argument(
        "--fail-on", choices=FAIL_LEVELS, default=None,
        help="Minimum severity that causes a non-zero exit code (default: from config or critical)",
    )
    p_audit.add_argument(
        "--explain", action="store_true",
        help="Run read-only FE EXPLAIN validation on DML queries (requires --dsn or LH_DOCTOR_DSN)",
    )
    p_audit.add_argument(
        "--jobs", "-j", type=int, default=None,
        help="Parallel worker processes for parsing uncached SQL files (default: auto)",
    )
    p_audit.add_argument(
        "--strict-coverage", action="store_true",
        help="Exit non-zero (1) whenever audit coverage is incomplete (`coverage.complete == false`)",
    )

    # catalog
    p_cat = subparsers.add_parser("catalog", help="Inspect inferred offline schema catalog")
    _add_common_sql_args(p_cat)
    p_cat.add_argument("--format", choices=["text", "json"], default="text")

    # lineage
    p_lin = subparsers.add_parser("lineage", help="Extract table & column lineage graph")
    _add_common_sql_args(p_lin)
    p_lin.add_argument(
        "--format", choices=["text", "mermaid", "json", "html"], default="text",
        help="Output format (default: text)",
    )
    p_lin.add_argument("--output", "-o", help="Write output to a file path")

    # impact
    p_imp = subparsers.add_parser("impact", help="Trace upstream or downstream table/column impact")
    _add_common_sql_args(p_imp)
    target_grp = p_imp.add_mutually_exclusive_group(required=True)
    target_grp.add_argument("--table", help="Target table name (e.g. ods_orders)")
    target_grp.add_argument(
        "--column", help="Target column in TABLE.COL format (e.g. ods_orders.pay_amount)"
    )
    p_imp.add_argument(
        "--direction", choices=["downstream", "upstream"], default="downstream",
        help="Traversal direction (default: downstream)",
    )
    p_imp.add_argument(
        "--upstream", action="store_true", help="Shortcut for `--direction upstream`",
    )
    p_imp.add_argument("--format", choices=["text", "json"], default="text")

    # profile
    p_prof = subparsers.add_parser("profile", help="Analyze Doris/StarRocks Query Profile text")
    p_prof.add_argument("file", help="Path to Query Profile text file")
    p_prof.add_argument("--config", help="Path to .lh-doctor.toml config file")
    p_prof.add_argument(
        "--format", choices=["text", "json", "ai-json", "html"], default="text",
        help="Output format (default: text)",
    )
    p_prof.add_argument("--output", "-o", help="Write output to a file path")
    p_prof.add_argument(
        "--diff", metavar="AFTER_FILE",
        help="Compare baseline profile (`file`) against tuned profile (`AFTER_FILE`)",
    )

    # dqc
    p_dqc = subparsers.add_parser("dqc", help="Generate Data Quality Check (DQC) SQL assertions")
    _add_common_sql_args(p_dqc)
    p_dqc.add_argument("--table", help="Filter checks to a specific table")
    p_dqc.add_argument(
        "--date-var", default=None,
        help="Partition date placeholder variable (default: from config or ${biz_date})",
    )
    p_dqc.add_argument(
        "--format", choices=["sql", "json"], default="sql", help="Output format (default: sql)",
    )
    p_dqc.add_argument("--output", "-o", help="Write output to a file path")

    # init
    p_init = subparsers.add_parser("init", help="Create a starter .lh-doctor.toml config file")
    p_init.add_argument("path", nargs="?", default=".", help="Target directory (default: .)")
    p_init.add_argument("--force", action="store_true", help="Overwrite existing config file")

    # mcp
    subparsers.add_parser("mcp", help="Run zero-dependency MCP server over stdio")

    return parser


def _resolve_target_files(
    target_path: str | Path, changed_files: list[str] | None, since_ref: str | None,
    exclude_patterns: list[str] | None,
) -> tuple[set[str] | None, dict[str, str], set[str]]:
    """Return `(selected_paths, previous_sql, explicit_changed_paths)` for incremental audits."""
    from .parser import _is_excluded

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
                    rel = raw.replace("\\", "/").removeprefix("./")
                selected.add(rel)
                explicit_changed.add(rel)

    if since_ref:
        top_proc = subprocess.run(
            ["git", "rev-parse", "--show-toplevel"], cwd=root, capture_output=True, text=True,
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
            cwd=git_root, capture_output=True, text=True, check=False,
        )
        if tree_proc.returncode != 0:
            raise RuntimeError(f"Invalid Git ref for --since: {since_ref!r}")
        tree = tree_proc.stdout.strip()

        def git_paths(*arguments: str) -> list[str]:
            proc = subprocess.run(
                ["git", *arguments, "--", ":(icase,glob)**/*.sql"],
                cwd=git_root, capture_output=True, encoding="utf-8", check=False,
            )
            if proc.returncode:
                raise RuntimeError(f"Git {arguments[0]} failed for {since_ref!r}: {proc.stderr.strip()}")
            return proc.stdout.split("\0")[:-1]

        diff = git_paths("diff", "--raw", "--no-abbrev", "-z", "--no-renames", "--diff-filter=ADMT", tree)
        changes = (
            (git_path, descriptor[1:].split())
            for descriptor, git_path in zip(diff[::2], diff[1::2], strict=True)
        )
        untracked = git_paths("ls-files", "-z", "--others", "--exclude-standard")
        added = ("000000", "100644", "", "", "A")
        for git_path, (old_mode, new_mode, old_blob, _, status) in chain(
            changes, ((path, added) for path in untracked)
        ):
            try:
                rel_path = (git_root / git_path).relative_to(root).as_posix()
            except ValueError:
                continue
            if (tpath.is_file() and rel_path != tpath.name) or _is_excluded(
                rel_path, exclude_patterns
            ):
                continue
            current = git_root / git_path
            if new_mode.startswith("100") and current.is_file() and not current.is_symlink():
                selected.add(rel_path)
            if old_mode.startswith("100") and status in {"D", "M", "T"}:
                old = subprocess.run(
                    ["git", "cat-file", "blob", old_blob],
                    cwd=git_root, capture_output=True, check=False,
                )
                if old.returncode:
                    raise RuntimeError(f"Could not read {git_path!r} at Git ref {since_ref!r}.")
                old_text = _decode_sql_text(old.stdout)
                if _contains_ddl_change(old_text):
                    previous_sql[rel_path] = old_text

    return selected, previous_sql, explicit_changed


def _contains_ddl_change(sql: str) -> bool:
    from .sql_scanner import iter_sql_segments

    # Avoid scanning SQL tokens unless the text contains a candidate keyword.
    if not _DDL_KEYWORD_RE.search(sql):
        return False
    # Comments and Jinja tags can precede DDL. Quoted text cannot start a statement.
    ignored = {"line_comment", "block_comment", "hint", "jinja_tag", "jinja_comment"}
    code = "".join(
        sql[start:end] if kind == "code" else " " if kind in ignored else "_"
        for kind, start, end in iter_sql_segments(sql, templates=True)
    )
    return _DDL_CHANGE_HINT_RE.search(code) is not None


def _target_files_contain_ddl(
    files: list[Path], target_path: str | Path, target_files: set[str],
) -> bool:
    from .parser import _read_sql_text

    tpath = Path(target_path)
    root = tpath.parent if tpath.is_file() else tpath
    for fp in files:
        try:
            rel = fp.relative_to(root).as_posix()
        except ValueError:
            rel = fp.as_posix()
        if rel in target_files and _contains_ddl_change(_read_sql_text(fp)):
            return True
    return False


def _scoped_table_name(ref: str, stmt: ParsedStatement) -> str:
    parts = [part.strip("`\"' ").lower() for part in ref.split(".")]
    if len(parts) == 1 and stmt.default_database:
        parts.insert(0, stmt.default_database.lower())
    if len(parts) == 2 and stmt.default_catalog:
        parts.insert(0, stmt.default_catalog.lower())
    return ".".join(parts)


def _table_target(stmt: ParsedStatement) -> exp.Table | None:
    from sqlglot import exp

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
    from sqlglot import exp

    from .catalog import parse_table_ddl
    from .models import format_table_ref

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
    statements: list[ParsedStatement], catalog: Catalog, target_files: set[str],
    historical_statements: list[ParsedStatement],
) -> set[str]:
    """Find current readers of changed DDL and follow their write targets transitively."""
    from sqlglot import exp
    from sqlglot.optimizer.scope import build_scope

    from .models import format_table_ref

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


def _run_profile(args: argparse.Namespace) -> int:
    from .profile_analyzer import analyze_profile, diff_profiles

    if args.diff and args.format == "html":
        print("Error: --format html is unavailable with profile --diff", file=sys.stderr)
        return 2
    try:
        profile_text = read_profile_text(args.file)
        config = load_config(target=args.file, config_path=args.config)
        after_text = read_profile_text(args.diff, "Diff profile") if args.diff else None
    except (OSError, ValueError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    if after_text is not None:
        diff = diff_profiles(profile_text, after_text, config=config)
        if args.format == "text":
            from .formatters import format_profile_diff_text

            output = format_profile_diff_text(diff)
        else:
            output = _profile_json(diff, args.format)
        code = 2 if any(
            cov.get("operator_count", 0) == 0 for cov in (diff.before_coverage, diff.after_coverage)
        ) else 0
    else:
        report = analyze_profile(profile_text, config=config)
        if args.format == "text":
            from .formatters import format_profile_text

            output = format_profile_text(report)
        elif args.format == "html":
            from .profile_html import render_profile_html

            output = render_profile_html(report)
        else:
            output = _profile_json(report, args.format)
        code = 0 if report.operators or report.recognized_format else 2
    _write_output(output, args.output)
    return code


def _profile_json(report: ProfileReport | ProfileDiffReport, fmt: str) -> str:
    if fmt == "ai-json":
        return json.dumps(report.to_ai_summary_dict(), ensure_ascii=False, separators=(",", ":"))
    return json.dumps(report.to_dict(), ensure_ascii=False, indent=2)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint returning process exit code."""
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.command == "mcp":
        from .mcp_server import serve_stdio

        serve_stdio()
        return 0

    if args.command == "init":
        target_dir = Path(args.path)
        cfg_file = (
            target_dir if target_dir.name == CONFIG_FILENAME else target_dir / CONFIG_FILENAME
        )
        if cfg_file.exists() and not args.force:
            print(
                f"Error: {cfg_file} already exists (pass --force to overwrite)", file=sys.stderr,
            )
            return 2
        try:
            cfg_file.parent.mkdir(parents=True, exist_ok=True)
            cfg_file.write_text(DEFAULT_CONFIG_TEMPLATE, encoding="utf-8")
        except OSError as exc:
            print(f"Error creating config: {exc}", file=sys.stderr)
            return 2
        print(f"Created {cfg_file}")
        return 0

    if args.command == "profile":
        return _run_profile(args)

    dsn = args.dsn or os.environ.get("LH_DOCTOR_DSN")
    if getattr(args, "explain", False) and not dsn:
        print("Error: `--explain` requires `--dsn` or the `LH_DOCTOR_DSN` environment variable.", file=sys.stderr)
        return 2

    from .catalog import build_catalog
    from .parser import discover_sql_files, parse_sql_files, parse_sql_text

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
            args.path, dialect=effective_dialect, exclude_patterns=config.audit.exclude,
            jobs=getattr(args, "jobs", None),
            ddl_only_except=None if has_ddl_change else target_files, discovered_files=files,
        )
    except FileNotFoundError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2

    catalog = build_catalog(statements)
    if dsn:
        from .online import backfill_catalog, sanitize_dsn

        try:
            catalog, checked = backfill_catalog(
                dsn, statements, catalog, target_files,
                full_catalog=args.command == "catalog", verify=verify_online_connection,
            )
        except RuntimeError as exc:
            print(exc, file=sys.stderr)
            return 2
        if checked:
            print(
                f"Note: verified FE connection ({sanitize_dsn(dsn)}); 0 missing tables needed catalog backfill.",
                file=sys.stderr,
            )

    if target_files is not None and has_ddl_change:
        historical_statements = [
            stmt
            for path, sql in previous_sql.items()
            for stmt in parse_sql_text(sql, file_path=path, dialect=effective_dialect)
        ]
        target_files = _expand_ddl_impact_targets(
            statements, catalog, target_files, historical_statements
        )
    if args.command == "audit":
        from .cache import filter_with_baseline, load_baseline, write_baseline
        from .formatters import (
            format_audit_ai_json,
            format_audit_json,
            format_audit_sarif,
            format_audit_text,
        )
        from .models import Severity
        from .rules import run_audit_with_report

        diagnostics, coverage = run_audit_with_report(
            statements, catalog, config=config,
            file_count=len(target_files) if target_files is not None else len(files),
            target_files=target_files,
        )
        if args.explain and dsn:
            from .online import apply_online_explain

            try:
                diagnostics = apply_online_explain(
                    dsn, statements, target_files, diagnostics, coverage, config,
                    explain=explain_statements_with_report,
                )
            except RuntimeError as exc:
                print(exc, file=sys.stderr)
                return 2

        unfiltered = diagnostics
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
            write_baseline(Path(args.write_baseline), unfiltered)

        sarif = (
            format_audit_sarif(diagnostics, coverage=coverage)
            if args.sarif_out or args.format == "sarif" else ""
        )
        if args.sarif_out:
            sarif_path = Path(args.sarif_out)
            sarif_path.parent.mkdir(parents=True, exist_ok=True)
            sarif_path.write_text(sarif, encoding="utf-8")

        if args.format == "sarif":
            output = sarif
        else:
            formatter = {"ai-json": format_audit_ai_json, "json": format_audit_json,
                         "text": format_audit_text}[args.format]
            output = formatter(
                diagnostics, coverage.files_scanned, len(catalog.tables),
                statement_count=coverage.statements_total, coverage=coverage,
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
            from .formatters import format_catalog_text

            output = format_catalog_text(catalog)
        _write_output(output, None)
        return 0

    if args.command == "lineage":
        from .lineage import build_lineage, to_mermaid

        graph = build_lineage(statements, catalog)
        if args.format == "mermaid":
            output = to_mermaid(graph)
        elif args.format == "json":
            output = json.dumps(graph.to_dict(), indent=2, ensure_ascii=False)
        elif args.format == "html":
            from .html_report import render_lineage_html

            output = render_lineage_html(graph)
        else:
            from .formatters import format_lineage_text

            output = format_lineage_text(graph)
        _write_output(output, args.output)
        return 0

    if args.command == "impact":
        from ._service import parse_column_target
        from .lineage import AmbiguousTableError, analyze_impact, build_lineage

        try:
            table, column = parse_column_target(args.column) if args.column is not None else (args.table, None)
            graph = build_lineage(statements, catalog)
            direction = "upstream" if args.upstream else args.direction
            result = analyze_impact(graph, table, target_column=column, direction=direction)
        except (ValueError, AmbiguousTableError) as exc:
            print(f"Error: {exc}", file=sys.stderr)
            return 2

        if args.format == "json":
            output = json.dumps(result.to_dict(), indent=2, ensure_ascii=False)
        else:
            from .formatters import format_impact_text

            output = format_impact_text(result)
        _write_output(output, None)
        return 0

    if args.command == "dqc":
        from .dqc import generate_dqc

        suite = generate_dqc(catalog, graph=None, target_table=args.table, date_var=effective_date_var)
        if args.format == "json":
            output = json.dumps(suite.to_dict(), indent=2, ensure_ascii=False)
        else:
            output = suite.to_sql()
        _write_output(output, args.output)
        return 0

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
