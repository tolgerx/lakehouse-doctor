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
        for rule in active_rules:
            diagnostics.extend(rule.check(stmt, catalog, config))

    if config is not None and config.audit.severity_overrides:
        for diag in diagnostics:
            override = config.audit.severity_overrides.get(diag.rule_id.upper())
            if override is not None:
                diag.severity = override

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
