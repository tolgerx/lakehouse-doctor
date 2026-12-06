"""Shared request and result helpers for the CLI and MCP server."""

from __future__ import annotations

from collections import Counter

from .models import Diagnostic, ParsedStatement


def _count_severities(diagnostics: list[Diagnostic]) -> dict[str, int]:
    counts = Counter(diag.severity.value for diag in diagnostics)
    return {level.lower(): counts[level] for level in ("CRITICAL", "WARNING", "INFO")}


def audit_summary(diagnostics: list[Diagnostic], files: int, tables: int, statements: int) -> dict:
    return {
        "files_scanned": files, "statements_scanned": statements, "catalog_tables": tables,
        "total": len(diagnostics), **_count_severities(diagnostics),
    }


def parse_column_target(value: str) -> tuple[str, str]:
    table, _, column = value.rpartition(".")
    if not table.strip() or not column.strip():
        raise ValueError("column must use TABLE.COLUMN format")
    return table, column


def select_statements(
    statements: list[ParsedStatement], target_files: set[str] | None
) -> list[ParsedStatement]:
    return statements if target_files is None else [
        stmt for stmt in statements if stmt.file_path in target_files
    ]
