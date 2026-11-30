"""Audit rule registry and execution engine."""

from __future__ import annotations

from ..models import SEVERITY_ORDER, Catalog, Diagnostic, ParsedStatement
from .base import AuditRule, RuleSpec
from .ddl_rules import DDL_RULES
from .dml_rules import DML_RULES

ALL_RULES: list[AuditRule] = [*DDL_RULES, *DML_RULES]
RULE_SPECS: dict[str, RuleSpec] = {rule.spec.rule_id: rule.spec for rule in ALL_RULES}


def run_audit(
    statements: list[ParsedStatement],
    catalog: Catalog,
    rules: list[AuditRule] | None = None,
) -> list[Diagnostic]:
    """Run all configured audit rules over parsed SQL statements."""
    active_rules = rules if rules is not None else ALL_RULES
    diagnostics: list[Diagnostic] = []

    for stmt in statements:
        for rule in active_rules:
            diagnostics.extend(rule.check(stmt, catalog))

    diagnostics.sort(
        key=lambda d: (
            SEVERITY_ORDER[d.severity],
            d.file_path,
            d.line,
            d.rule_id,
        )
    )
    return diagnostics


__all__ = [
    "ALL_RULES",
    "AuditRule",
    "DDL_RULES",
    "DML_RULES",
    "RULE_SPECS",
    "RuleSpec",
    "run_audit",
]
