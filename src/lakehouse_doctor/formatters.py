"""Output formatters (Rich terminal text, JSON, and SARIF 2.1.0)."""

from __future__ import annotations

import io
import json
from typing import Any

from rich.console import Console
from rich.markup import escape as rich_escape
from rich.table import Table

from . import __version__
from .models import (
    AuditCoverage,
    Catalog,
    Diagnostic,
    ImpactResult,
    LineageGraph,
    ProfileDiffReport,
    ProfileReport,
    Severity,
)
from .rules import RULE_SPECS

_SEVERITY_STYLES = {
    Severity.CRITICAL: "bold red",
    Severity.WARNING: "bold yellow",
    Severity.INFO: "bold cyan",
}

_SARIF_LEVEL = {
    Severity.CRITICAL: "error",
    Severity.WARNING: "warning",
    Severity.INFO: "note",
}


def _make_buffer_console(width: int = 100) -> tuple[Console, io.StringIO]:
    buf = io.StringIO()
    console = Console(file=buf, force_terminal=False, width=width, no_color=False)
    return console, buf


def compute_audit_scorecard(
    diagnostics: list[Diagnostic],
    statement_count: int = 0,
) -> dict[str, Any]:
    """Compute a 0-100 health scorecard and category breakdown from diagnostics."""
    crit = sum(1 for d in diagnostics if d.severity == Severity.CRITICAL)
    warn = sum(1 for d in diagnostics if d.severity == Severity.WARNING)
    info = sum(1 for d in diagnostics if d.severity == Severity.INFO)

    penalty = crit * 15 + warn * 5 + info * 1
    if statement_count > 0:
        score = max(
            0,
            round(100 - min(50, crit * 8) - (penalty / max(1, statement_count)) * 6),
        )
    else:
        score = max(0, 100 - penalty)
    if score >= 90:
        grade = "A"
    elif score >= 75:
        grade = "B"
    elif score >= 60:
        grade = "C"
    elif score >= 40:
        grade = "D"
    else:
        grade = "F"

    by_category = {
        "syntax": 0,
        "ddl_modeling": 0,
        "dml_query": 0,
        "online_explain": 0,
    }
    for d in diagnostics:
        rid = d.rule_id.upper()
        if rid.startswith("LH0"):
            by_category["syntax"] += 1
        elif rid.startswith("LH1"):
            by_category["ddl_modeling"] += 1
        elif rid.startswith("LH2"):
            by_category["dml_query"] += 1
        elif rid.startswith("LE"):
            by_category["online_explain"] += 1

    return {
        "score": score,
        "grade": grade,
        "by_category": by_category,
    }


def format_audit_text(
    diagnostics: list[Diagnostic],
    file_count: int,
    table_count: int,
    statement_count: int = 0,
    coverage: AuditCoverage | None = None,
) -> str:
    """Format audit diagnostics as readable terminal text."""
    console, buf = _make_buffer_console()
    crit = sum(1 for d in diagnostics if d.severity == Severity.CRITICAL)
    warn = sum(1 for d in diagnostics if d.severity == Severity.WARNING)
    info = sum(1 for d in diagnostics if d.severity == Severity.INFO)
    scorecard = compute_audit_scorecard(diagnostics, statement_count=statement_count)

    console.print(
        f"[bold]Lakehouse Doctor Audit[/bold]  "
        f"(files: {file_count}, catalog tables: {table_count})"
    )
    console.print(
        f"Summary: [red]{crit} CRITICAL[/red] | [yellow]{warn} WARNING[/yellow] | [cyan]{info} INFO[/cyan]"
    )
    if coverage is not None:
        cov_line = (
            f"Coverage: clean={coverage.parsed_clean}, normalized={coverage.parsed_normalized}, "
            f"parse_errors={coverage.parse_errors}, missing_tables={len(coverage.missing_tables)}, "
            f"ambiguous={len(coverage.ambiguous_tables)}, suppressed={coverage.suppressed_count}, "
            f"indeterminate={len(coverage.indeterminate_checks)}"
        )
        if coverage.baseline_filtered_count:
            cov_line += f", baseline_filtered={coverage.baseline_filtered_count}"
        console.print(cov_line)
        if coverage.online_explain is not None:
            report = coverage.online_explain
            console.print(
                f"Online EXPLAIN: {report['succeeded']} planned, {report['failed']} failed, "
                f"{len(report['skipped'])} skipped"
            )
            for skip in report["skipped"]:
                console.print(f"  {skip['file_path']}:{skip['line']} {skip['reason']}", markup=False)
            for plan in report["plans"]:
                console.print(f"  {plan['file_path']}:{plan['line']}", markup=False)
                console.print(plan["plan"], markup=False, soft_wrap=True)
    console.print(
        f"Health Score: {scorecard['score']}/100 (Grade {scorecard['grade']}) - heuristic summary\n"
    )

    if not diagnostics:
        if coverage is not None and not coverage.complete:
            console.print(
                "[yellow]No issues reported, but audit coverage is incomplete "
                "(check missing/ambiguous schemas, normalized fallback, or suppressions).[/yellow]"
            )
        else:
            console.print("[green]No issues detected. All checks passed.[/green]")
        return buf.getvalue()

    for diag in diagnostics:
        style = _SEVERITY_STYLES[diag.severity]
        console.print(
            f"[{style}][{diag.severity.value}][/{style}] "
            f"[bold]{diag.rule_id}[/bold] {diag.file_path}:{diag.line} - {diag.title}"
        )
        if diag.sql_snippet:
            console.print(f"  SQL:  {rich_escape(diag.sql_snippet)}")
        console.print(f"  Why:  {rich_escape(diag.message)}")
        console.print(f"  Fix:  {rich_escape(diag.suggestion)}\n")

    return buf.getvalue()


def format_audit_json(
    diagnostics: list[Diagnostic],
    file_count: int,
    table_count: int,
    statement_count: int = 0,
    coverage: AuditCoverage | None = None,
) -> str:
    """Format audit diagnostics as structured JSON."""
    payload: dict[str, Any] = {
        "version": __version__,
        "summary": {
            "files_scanned": file_count,
            "catalog_tables": table_count,
            "total": len(diagnostics),
            "critical": sum(1 for d in diagnostics if d.severity == Severity.CRITICAL),
            "warning": sum(1 for d in diagnostics if d.severity == Severity.WARNING),
            "info": sum(1 for d in diagnostics if d.severity == Severity.INFO),
            "scorecard": compute_audit_scorecard(diagnostics, statement_count=statement_count),
        },
        "diagnostics": [d.to_dict() for d in diagnostics],
    }
    if coverage is not None:
        payload["coverage"] = coverage.to_dict()
    return json.dumps(payload, indent=2, ensure_ascii=False)


def _trim_text(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..." if limit > 3 else text[:limit]


def format_audit_ai_json(
    diagnostics: list[Diagnostic],
    file_count: int,
    table_count: int,
    statement_count: int = 0,
    coverage: AuditCoverage | None = None,
    max_findings: int = 50,
) -> str:
    """Format audit diagnostics as compact budgeted JSON tailored for coding agents."""
    returned = diagnostics[:max_findings] if max_findings > 0 else diagnostics
    by_rule: dict[str, int] = {}
    for d in diagnostics:
        by_rule[d.rule_id] = by_rule.get(d.rule_id, 0) + 1

    payload: dict[str, Any] = {
        "version": __version__,
        "summary": {
            "files_scanned": file_count,
            "statements_scanned": statement_count,
            "catalog_tables": table_count,
            "total": len(diagnostics),
            "returned": len(returned),
            "truncated": len(diagnostics) > len(returned),
            "critical": sum(1 for d in diagnostics if d.severity == Severity.CRITICAL),
            "warning": sum(1 for d in diagnostics if d.severity == Severity.WARNING),
            "info": sum(1 for d in diagnostics if d.severity == Severity.INFO),
            "by_rule": by_rule,
        },
        "diagnostics": [
            {
                "rule_id": d.rule_id,
                "severity": d.severity.value,
                "file_path": d.file_path,
                "line": d.line,
                "message": _trim_text(d.message, 140),
                "suggestion": _trim_text(d.suggestion, 120),
                "sql_snippet": _trim_text(d.sql_snippet, 90),
            }
            for d in returned
        ],
    }
    if coverage is not None:
        payload["coverage"] = coverage.to_dict()
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def format_audit_sarif(
    diagnostics: list[Diagnostic],
    coverage: AuditCoverage | None = None,
) -> str:
    """Format audit diagnostics as SARIF 2.1.0 for GitHub Code Scanning."""
    rules_meta = []
    known_ids: set[str] = set()
    for spec in sorted(RULE_SPECS.values(), key=lambda r: r.rule_id):
        known_ids.add(spec.rule_id)
        rules_meta.append(
            {
                "id": spec.rule_id,
                "name": spec.title,
                "shortDescription": {"text": spec.title},
                "fullDescription": {"text": spec.description},
                "defaultConfiguration": {"level": _SARIF_LEVEL[spec.severity]},
            }
        )

    for diag in diagnostics:
        if diag.rule_id not in known_ids:
            known_ids.add(diag.rule_id)
            if diag.rule_id == "LE001":
                title = "Online FE EXPLAIN validation failed"
                desc = "Read-only Doris/StarRocks FE EXPLAIN optimizer validation failed for a SQL statement."
            else:
                title = diag.title
                desc = diag.title
            rules_meta.append(
                {
                    "id": diag.rule_id,
                    "name": title,
                    "shortDescription": {"text": title},
                    "fullDescription": {"text": desc},
                    "defaultConfiguration": {"level": _SARIF_LEVEL[diag.severity]},
                }
            )

    results = []
    for diag in diagnostics:
        results.append(
            {
                "ruleId": diag.rule_id,
                "level": _SARIF_LEVEL[diag.severity],
                "message": {"text": f"{diag.message} Suggestion: {diag.suggestion}"},
                "locations": [
                    {
                        "physicalLocation": {
                            "artifactLocation": {"uri": diag.file_path},
                            "region": {"startLine": max(1, diag.line)},
                        }
                    }
                ],
            }
        )

    run_obj: dict[str, Any] = {
        "tool": {
            "driver": {
                "name": "lakehouse-doctor",
                "version": __version__,
                "informationUri": "https://github.com/tolgerx/lakehouse-doctor",
                "rules": rules_meta,
            }
        },
        "results": results,
    }
    if coverage is not None:
        run_obj["properties"] = {"auditCoverage": coverage.to_dict()}

    sarif: dict[str, Any] = {
        "$schema": "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json",
        "version": "2.1.0",
        "runs": [run_obj],
    }
    return json.dumps(sarif, indent=2, ensure_ascii=False)


def format_catalog_text(catalog: Catalog) -> str:
    """Format the offline schema catalog as a Rich table."""
    console, buf = _make_buffer_console(width=120)
    tables = catalog.all_tables()
    if not tables:
        console.print("No CREATE TABLE definitions discovered.")
        return buf.getvalue()

    table = Table(title=f"Offline Lakehouse Catalog ({len(tables)} tables)")
    table.add_column("Table", style="bold cyan")
    table.add_column("Layer")
    table.add_column("Engine")
    table.add_column("Model")
    table.add_column("Cols", justify="right")
    table.add_column("Partitions")
    table.add_column("Buckets")
    table.add_column("Source")

    for schema in tables:
        parts = ", ".join(schema.partition_columns) if schema.partition_columns else "-"
        if schema.bucket_columns and schema.bucket_count is not None:
            buckets = f"HASH({', '.join(schema.bucket_columns)}) x {schema.bucket_count}"
        elif schema.bucket_count is not None:
            buckets = str(schema.bucket_count)
        else:
            buckets = "-"
        table.add_row(
            schema.full_name,
            schema.layer,
            schema.engine,
            schema.table_model,
            str(len(schema.columns)),
            parts,
            buckets,
            schema.source_file,
        )

    console.print(table)
    if catalog.schema_conflicts:
        console.print("\n[bold yellow]Schema Conflicts:[/bold yellow]")
        for conflict in catalog.schema_conflicts:
            loc = f"{conflict.get('file_path', '')}:{conflict.get('line', 1)}"
            console.print(
                f"  - [yellow]{rich_escape(loc)}[/yellow] "
                f"{rich_escape(str(conflict.get('reason', '')))}"
            )
    return buf.getvalue()


def format_lineage_text(graph: LineageGraph) -> str:
    """Format table and column lineage edges as readable text."""
    console, buf = _make_buffer_console(width=120)
    console.print(
        f"[bold]Lakehouse Lineage[/bold]  "
        f"(tables: {len(graph.tables)}, table edges: {len(graph.table_edges)}, "
        f"column edges: {len(graph.column_edges)})\n"
    )
    console.print("[bold]Table Dependencies:[/bold]")
    if not graph.table_edges:
        console.print("  (none)")
    for edge in graph.table_edges:
        console.print(f"  {edge.source} -> {edge.target}  [dim]({edge.file_path})[/dim]")

    console.print("\n[bold]Column Mappings:[/bold]")
    if not graph.column_edges:
        console.print("  (none)")
    for cedge in graph.column_edges:
        edge_badge = rich_escape(f"[{cedge.edge_type}]")
        tx_badge = rich_escape(f"[{cedge.transform}]")
        console.print(
            f"  {cedge.source_table}.{cedge.source_column} -> "
            f"{cedge.target_table}.{cedge.target_column} "
            f"[magenta]{edge_badge}[/magenta] [dim]{tx_badge}[/dim]"
        )
    if graph.warnings:
        console.print("\n[bold yellow]Lineage Warnings:[/bold yellow]")
        for warn in graph.warnings:
            console.print(f"  - [yellow]{rich_escape(str(warn.get('reason', '')))}[/yellow]")
    return buf.getvalue()


def format_impact_text(result: ImpactResult) -> str:
    """Format impact analysis results as readable text."""
    console, buf = _make_buffer_console(width=120)
    target = f"{result.root}.{result.column}" if result.column else result.root
    console.print(
        f"[bold]Impact Analysis[/bold] ({result.direction}): [cyan]{target}[/cyan] "
        f"-> {len(result.affected)} affected target(s)\n"
    )
    if not result.affected:
        console.print("  No affected dependencies found.")
        return buf.getvalue()

    for node in result.affected:
        label = f"{node.table}.{node.column}" if node.column else node.table
        view_tag = " (VIEW)" if node.is_view else ""
        type_tag = f" {rich_escape(f'[{node.edge_type}]')}" if node.edge_type else ""
        hop_tag = rich_escape(f"[Hop {node.hop} | {node.layer}]")
        chain = " -> ".join(node.path)
        console.print(f"  {hop_tag} {rich_escape(label)}{view_tag}{type_tag}")
        console.print(f"    Path: {rich_escape(chain)}")
    return buf.getvalue()


def _fmt_ms(val: float | None) -> str:
    if val is None:
        return "-"
    return f"{val / 1000.0:.2f}s" if val >= 1000.0 else f"{val:.1f}ms"


def _fmt_bytes(val: float | None) -> str:
    if not val:
        return "-"
    gb = 1024.0**3
    mb = 1024.0**2
    if val >= gb:
        return f"{val / gb:.2f} GB"
    if val >= mb:
        return f"{val / mb:.1f} MB"
    return f"{val / 1024.0:.1f} KB"


def format_profile_text(report: ProfileReport) -> str:
    """Format parsed Query Profile operators, skew bars, and findings as terminal text."""
    console, buf = _make_buffer_console(width=116)
    total_ms = report.total_time_ms or report.execution_time_ms
    console.print(
        f"[bold]Lakehouse Doctor Query Profile[/bold]  "
        f"(engine: {report.engine.upper()}, total: {_fmt_ms(total_ms)}, "
        f"operators: {len(report.operators)}, findings: {len(report.findings)})"
    )
    if report.query_id:
        console.print(f"Query ID: {report.query_id}")
    if report.sql_statement:
        snippet = report.sql_statement[:140] + ("..." if len(report.sql_statement) > 140 else "")
        console.print(f"SQL:      {snippet}")
    for warn in report.parse_warnings:
        console.print(f"[yellow]Warning:  {rich_escape(warn)}[/yellow]")
    console.print("")

    if report.operators:
        max_op_ms = max(
            (op.exec_time_ms.max_val or op.exec_time_ms.avg_val or 0.0)
            for op in report.operators
        ) or 1.0
        table = Table(title="Execution Flame Tree")
        table.add_column("Fragment")
        table.add_column("Operator", style="bold cyan")
        table.add_column("Bar (Max Time)", no_wrap=True)
        table.add_column("Avg / Max", justify="right")
        table.add_column("Share", justify="right")
        table.add_column("Skew", justify="right")
        table.add_column("Peak Mem", justify="right")

        for op in report.operators:
            op_max = op.exec_time_ms.max_val or op.exec_time_ms.avg_val or 0.0
            op_avg = op.exec_time_ms.avg_val
            bar_len = max(1, min(18, int(round((op_max / max_op_ms) * 18))))
            bar = "#" * bar_len + "-" * (18 - bar_len)
            tag = f" [{op.distribution}]" if op.distribution else (f" [{op.table_name}]" if op.table_name else "")
            skew_val = max(op.time_skew_ratio, op.row_skew_ratio)
            skew_str = f"{skew_val:.1f}x"
            if skew_val >= 3.0:
                skew_str = f"[red]{skew_str}[/red]"
            mem = _fmt_bytes(op.peak_mem_bytes.max_val or op.peak_mem_bytes.avg_val)
            table.add_row(
                op.fragment,
                f"{op.name}{tag}",
                bar,
                f"{_fmt_ms(op_avg)} / {_fmt_ms(op_max)}",
                f"{op.time_share_pct:.1f}%",
                skew_str,
                mem,
            )
        console.print(table)
        console.print("")

    console.print("[bold]Profile Findings:[/bold]")
    if not report.findings:
        if not report.operators:
            console.print("  [yellow]Profile input could not be parsed into operators; no reliable diagnosis.[/yellow]")
        else:
            console.print("  [green]No major bottlenecks or data skew detected.[/green]")
        return buf.getvalue()

    for finding in report.findings:
        style = _SEVERITY_STYLES[finding.severity]
        console.print(
            f"[{style}][{finding.severity.value}][/{style}] "
            f"[bold]{finding.rule_id}[/bold] {rich_escape(finding.fragment)} / {rich_escape(finding.operator)} - {rich_escape(finding.title)}"
        )
        console.print(f"  Why: {rich_escape(finding.message)}")
        console.print(f"  Fix: {rich_escape(finding.suggestion)}\n")

    return buf.getvalue()


def format_profile_diff_text(diff: ProfileDiffReport) -> str:
    """Format a before/after Query Profile comparison report."""
    console, buf = _make_buffer_console(width=118)
    speedup_txt = f"{diff.speedup_ratio:.2f}x" if diff.speedup_ratio is not None else "-"
    delta_sign = "+" if diff.delta_total_ms > 0 else ""
    console.print(
        f"[bold]Lakehouse Doctor Query Profile Diff[/bold]  "
        f"(engine: {diff.engine.upper()}, before: {_fmt_ms(diff.before_total_ms)}, "
        f"after: {_fmt_ms(diff.after_total_ms)}, delta: {delta_sign}{_fmt_ms(diff.delta_total_ms)}, "
        f"speedup: {speedup_txt})\n"
    )
    if not diff.comparable or diff.comparability_warnings:
        tag = "[red]NOT RELIABLY COMPARABLE[/red]" if not diff.comparable else "[yellow]COMPARABILITY NOTICE[/yellow]"
        console.print(f"Comparability: {tag}")
        for warn in diff.comparability_warnings:
            console.print(f"  - {rich_escape(warn)}")
        console.print("")

    if diff.operator_diffs:
        table = Table(title="Operator Execution Delta")
        table.add_column("Fragment")
        table.add_column("Operator", style="bold cyan")
        table.add_column("Before", justify="right")
        table.add_column("After", justify="right")
        table.add_column("Delta", justify="right")
        table.add_column("Skew (B -> A)", justify="right")
        table.add_column("Status")

        status_styles = {
            "improved": "green",
            "regressed": "red",
            "added": "cyan",
            "removed": "yellow",
            "unchanged": "dim",
        }
        for op in diff.operator_diffs:
            delta_str = "-"
            if op.delta_ms is not None:
                sign = "+" if op.delta_ms > 0 else ""
                pct = f" ({op.delta_pct:+.1f}%)" if op.delta_pct is not None else ""
                delta_str = f"{sign}{_fmt_ms(op.delta_ms)}{pct}"
            b_sk = f"{op.before_skew:.1f}x" if op.before_skew is not None else "-"
            a_sk = f"{op.after_skew:.1f}x" if op.after_skew is not None else "-"
            st_style = status_styles.get(op.status, "dim")
            op_label = f"{op.name} ({op.operator_id})" if op.operator_id else op.name
            if op.table_name:
                op_label = f"{op_label} [{op.table_name}]"
            table.add_row(
                rich_escape(op.fragment),
                rich_escape(op_label),
                _fmt_ms(op.before_ms),
                _fmt_ms(op.after_ms),
                rich_escape(delta_str),
                f"{b_sk} -> {a_sk}",
                f"[{st_style}]{op.status.upper()}[/{st_style}]",
            )
        console.print(table)
        console.print("")

    if not diff.comparable:
        console.print("[dim]Findings Summary: suppressed (profiles are not reliably comparable).[/dim]")
        return buf.getvalue()

    console.print(
        f"[bold]Findings Summary:[/bold] "
        f"[green]{len(diff.resolved_findings)} resolved[/green] | "
        f"[red]{len(diff.new_findings)} new[/red] | "
        f"[yellow]{len(diff.persisting_findings)} persisting[/yellow]"
    )
    for finding in diff.resolved_findings:
        console.print(
            f"  [green][RESOLVED][/green] {finding.rule_id} "
            f"{rich_escape(finding.operator)} - {rich_escape(finding.title)}"
        )
    for finding in diff.new_findings:
        console.print(
            f"  [red][NEW][/red] {finding.rule_id} "
            f"{rich_escape(finding.operator)} - {rich_escape(finding.title)}"
        )
    for finding in diff.persisting_findings:
        console.print(
            f"  [yellow][PERSISTING][/yellow] {finding.rule_id} "
            f"{rich_escape(finding.operator)} - {rich_escape(finding.title)}"
        )

    return buf.getvalue()
