"""Output formatters (Rich terminal text, JSON, and SARIF 2.1.0)."""

from __future__ import annotations

import io
import json
from typing import Any

from rich.console import Console
from rich.table import Table

from . import __version__
from .models import Catalog, Diagnostic, ImpactResult, LineageGraph, Severity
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


def format_audit_text(diagnostics: list[Diagnostic], file_count: int, table_count: int) -> str:
    """Format audit diagnostics as readable terminal text."""
    console, buf = _make_buffer_console()
    crit = sum(1 for d in diagnostics if d.severity == Severity.CRITICAL)
    warn = sum(1 for d in diagnostics if d.severity == Severity.WARNING)
    info = sum(1 for d in diagnostics if d.severity == Severity.INFO)

    console.print(
        f"[bold]Lakehouse Doctor Audit[/bold]  "
        f"(files: {file_count}, catalog tables: {table_count})"
    )
    console.print(
        f"Summary: [red]{crit} CRITICAL[/red] | [yellow]{warn} WARNING[/yellow] | [cyan]{info} INFO[/cyan]\n"
    )

    if not diagnostics:
        console.print("[green]No issues detected. All checks passed.[/green]")
        return buf.getvalue()

    for diag in diagnostics:
        style = _SEVERITY_STYLES[diag.severity]
        console.print(
            f"[{style}][{diag.severity.value}][/{style}] "
            f"[bold]{diag.rule_id}[/bold] {diag.file_path}:{diag.line} - {diag.title}"
        )
        if diag.sql_snippet:
            console.print(f"  SQL:  {diag.sql_snippet}")
        console.print(f"  Why:  {diag.message}")
        console.print(f"  Fix:  {diag.suggestion}\n")

    return buf.getvalue()


def format_audit_json(diagnostics: list[Diagnostic], file_count: int, table_count: int) -> str:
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
        },
        "diagnostics": [d.to_dict() for d in diagnostics],
    }
    return json.dumps(payload, indent=2, ensure_ascii=False)


def format_audit_sarif(diagnostics: list[Diagnostic]) -> str:
    """Format audit diagnostics as SARIF 2.1.0 for GitHub Code Scanning."""
    rules_meta = []
    for spec in sorted(RULE_SPECS.values(), key=lambda r: r.rule_id):
        rules_meta.append(
            {
                "id": spec.rule_id,
                "name": spec.title,
                "shortDescription": {"text": spec.title},
                "fullDescription": {"text": spec.description},
                "defaultConfiguration": {"level": _SARIF_LEVEL[spec.severity]},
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

    sarif: dict[str, Any] = {
        "$schema": "https://raw.githubusercontent.com/oasis-tcs/sarif-spec/master/Schemata/sarif-schema-2.1.0.json",
        "version": "2.1.0",
        "runs": [
            {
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
        ],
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
        console.print(
            f"  {cedge.source_table}.{cedge.source_column} -> "
            f"{cedge.target_table}.{cedge.target_column}  [dim][{cedge.transform}][/dim]"
        )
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
        chain = " -> ".join(node.path)
        console.print(f"  [Hop {node.hop} | {node.layer}] {label}")
        console.print(f"    Path: {chain}")
    return buf.getvalue()
