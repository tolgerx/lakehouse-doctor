"""Audit rule registry and execution engine."""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlglot import exp

from ..catalog import is_create_table_statement, parse_table_ddl
from ..models import (
    SEVERITY_ORDER,
    AuditCoverage,
    Catalog,
    Diagnostic,
    ParsedStatement,
    format_table_ref,
)
from .base import AuditRule, RuleSpec
from .ddl_rules import DDL_RULES
from .dml_rules import DML_RULES, SqlParseErrorRule

if TYPE_CHECKING:
    from ..config import DoctorConfig

ALL_RULES: list[AuditRule] = [*DDL_RULES, *DML_RULES]
RULE_SPECS: dict[str, RuleSpec] = {rule.spec.rule_id: rule.spec for rule in ALL_RULES}


def finalize_diagnostics(
    diagnostics: list[Diagnostic],
    config: DoctorConfig | None = None,
) -> list[Diagnostic]:
    """Apply config ignores/severity overrides and deterministic diagnostic ordering."""
    filtered = list(diagnostics)
    if config is not None and config.audit.ignore:
        filtered = [d for d in filtered if d.rule_id.upper() not in config.audit.ignore]
    if config is not None and config.audit.severity_overrides:
        for diag in filtered:
            override = config.audit.severity_overrides.get(diag.rule_id.upper())
            if override is not None:
                diag.severity = override

    filtered.sort(
        key=lambda d: (
            SEVERITY_ORDER[d.severity],
            d.file_path,
            d.line,
            d.rule_id,
        )
    )
    return filtered


def _collect_table_resolution_gaps(
    stmt: ParsedStatement,
    catalog: Catalog,
    missing_tables: set[str],
    ambiguous_tables: set[str],
) -> None:
    if stmt.expression is None or parse_table_ddl(stmt) is not None or is_create_table_statement(stmt):
        return

    skip_nodes: set[int] = set()
    if isinstance(stmt.expression, (exp.Create, exp.Drop)):
        target = stmt.expression.this
        if isinstance(target, exp.Schema):
            target = target.this
        if isinstance(target, exp.Table):
            skip_nodes.add(id(target))

    cte_names = {
        cte.alias_or_name.lower()
        for cte in stmt.expression.find_all(exp.CTE)
        if cte.alias_or_name
    }

    for tbl in stmt.expression.find_all(exp.Table):
        if id(tbl) in skip_nodes or not tbl.name:
            continue
        if not tbl.db and not tbl.catalog and tbl.name.lower() in cte_names:
            continue
        ref = format_table_ref(tbl)
        _, status, _ = catalog.resolve(ref)
        if status == "missing":
            missing_tables.add(ref)
        elif status == "ambiguous":
            ambiguous_tables.add(ref)


def run_audit_with_report(
    statements: list[ParsedStatement],
    catalog: Catalog,
    rules: list[AuditRule] | None = None,
    config: DoctorConfig | None = None,
    file_count: int = 0,
) -> tuple[list[Diagnostic], AuditCoverage]:
    """Run all configured audit rules and return `(diagnostics, coverage)`."""
    active_rules = rules if rules is not None else ALL_RULES
    if config is not None and config.audit.ignore:
        active_rules = [
            r for r in active_rules if r.spec.rule_id.upper() not in config.audit.ignore
        ]

    parse_checker = SqlParseErrorRule()
    diagnostics: list[Diagnostic] = []
    missing_tables: set[str] = set()
    ambiguous_tables: set[str] = set()
    parsed_clean = 0
    parsed_normalized = 0
    templated_statements = 0
    parse_errors = 0
    suppressed_count = 0
    suppressed_by_rule: dict[str, int] = {}
    suppressed_findings: list[dict[str, object]] = []

    for stmt in statements:
        if stmt.used_template_preprocessing:
            templated_statements += 1

        if parse_checker.check(stmt, catalog, config):
            parse_errors += 1
        elif stmt.used_syntax_normalization:
            parsed_normalized += 1
        else:
            parsed_clean += 1

        _collect_table_resolution_gaps(stmt, catalog, missing_tables, ambiguous_tables)

        stmt_diags: list[Diagnostic] = []
        for rule in active_rules:
            stmt_diags.extend(rule.check(stmt, catalog, config))
        if stmt.suppressions is not None:
            kept: list[Diagnostic] = []
            for d in stmt_diags:
                if stmt.suppressions.is_suppressed(
                    d.rule_id, d.line, stmt.start_line, stmt.end_line
                ):
                    suppressed_count += 1
                    suppressed_by_rule[d.rule_id] = suppressed_by_rule.get(d.rule_id, 0) + 1
                    if len(suppressed_findings) < 50:
                        suppressed_findings.append(
                            {
                                "rule_id": d.rule_id,
                                "severity": d.severity.value,
                                "file_path": d.file_path,
                                "line": d.line,
                            }
                        )
                else:
                    kept.append(d)
            stmt_diags = kept
        diagnostics.extend(stmt_diags)

    coverage = AuditCoverage(
        files_scanned=file_count or len({s.file_path for s in statements}),
        statements_total=len(statements),
        parsed_clean=parsed_clean,
        parsed_normalized=parsed_normalized,
        templated_statements=templated_statements,
        parse_errors=parse_errors,
        catalog_tables=len(catalog.tables),
        missing_tables=sorted(missing_tables),
        ambiguous_tables=sorted(ambiguous_tables),
        suppressed_count=suppressed_count,
        suppressed_by_rule=dict(sorted(suppressed_by_rule.items())),
        suppressed_findings=suppressed_findings,
    )
    return finalize_diagnostics(diagnostics, config), coverage


def run_audit(
    statements: list[ParsedStatement],
    catalog: Catalog,
    rules: list[AuditRule] | None = None,
    config: DoctorConfig | None = None,
) -> list[Diagnostic]:
    """Run all configured audit rules over parsed SQL statements."""
    diagnostics, _ = run_audit_with_report(statements, catalog, rules=rules, config=config)
    return diagnostics


__all__ = [
    "ALL_RULES",
    "AuditRule",
    "DDL_RULES",
    "DML_RULES",
    "RULE_SPECS",
    "RuleSpec",
    "finalize_diagnostics",
    "run_audit",
    "run_audit_with_report",
]
