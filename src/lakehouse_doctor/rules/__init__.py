"""Audit rule registry and execution engine."""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..models import SEVERITY_ORDER, Catalog, Diagnostic, ParsedStatement
from .base import AuditRule, RuleSpec
from .ddl_rules import DDL_RULES
from .dml_rules import DML_RULES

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


def run_audit(
    statements: list[ParsedStatement],
    catalog: Catalog,
    rules: list[AuditRule] | None = None,
    config: DoctorConfig | None = None,
) -> list[Diagnostic]:
    """Run all configured audit rules over parsed SQL statements."""
    active_rules = rules if rules is not None else ALL_RULES
    if config is not None and config.audit.ignore:
        active_rules = [
            r for r in active_rules if r.spec.rule_id.upper() not in config.audit.ignore
        ]

    diagnostics: list[Diagnostic] = []

    for stmt in statements:
        stmt_diags: list[Diagnostic] = []
        for rule in active_rules:
            stmt_diags.extend(rule.check(stmt, catalog, config))
        if stmt.suppressions is not None:
            stmt_diags = [
                d
                for d in stmt_diags
                if not stmt.suppressions.is_suppressed(
                    d.rule_id, d.line, stmt.start_line, stmt.end_line
                )
            ]
        diagnostics.extend(stmt_diags)

    return finalize_diagnostics(diagnostics, config)


__all__ = [
    "ALL_RULES",
    "AuditRule",
    "DDL_RULES",
    "DML_RULES",
    "RULE_SPECS",
    "RuleSpec",
    "finalize_diagnostics",
    "run_audit",
]
