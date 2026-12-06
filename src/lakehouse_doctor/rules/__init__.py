"""Audit rule registry and execution engine."""

from __future__ import annotations

import re
from typing import TYPE_CHECKING, Any

from sqlglot import exp

from ..catalog import parse_table_ddl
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
from .dml_rules import (
    DML_RULES,
    MissingPartitionFilterRule,
    SqlParseErrorRule,
    analyze_missing_partition_filters,
    visible_cte,
)

if TYPE_CHECKING:
    from ..config import DoctorConfig

ALL_RULES: list[AuditRule] = [*DDL_RULES, *DML_RULES]
RULE_SPECS: dict[str, RuleSpec] = {rule.spec.rule_id: rule.spec for rule in ALL_RULES}
_STATEMENT_DEDUP_RULES: frozenset[str] = frozenset({"LH105"})
_CATALOG_DDL_RE = re.compile(r"^\s*(?:CREATE|ALTER|DROP)\b", re.IGNORECASE)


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


def _has_create_query(stmt: ParsedStatement) -> bool:
    expr = stmt.expression
    return isinstance(expr, exp.Create) and isinstance(expr.expression, exp.Query)


def _collect_table_resolution_gaps(
    stmt: ParsedStatement,
    catalog: Catalog,
    missing_tables: set[str],
    ambiguous_tables: set[str],
    resolved_tables: set[str],
    empty_tables: set[str],
) -> None:
    if stmt.expression is None or isinstance(stmt.expression, exp.Use):
        return

    expr = stmt.expression
    target = expr.this
    if isinstance(target, exp.Schema):
        target = target.this
    ddl_targets: set[int] = set()
    if isinstance(expr, exp.Drop):
        ddl_targets = {id(table) for table in expr.args.get("tables") or [target]}
    elif isinstance(expr, exp.Create):
        ddl_targets = {id(target)}

    ast_idx = stmt.get_ast_index()
    cte_names = ast_idx.cte_names

    for tbl in ast_idx.tables:
        if not tbl.name:
            continue
        is_ddl_target = id(tbl) in ddl_targets
        if is_ddl_target and (expr.kind or "").upper() not in {"TABLE", "VIEW"}:
            continue
        if tbl is not target and tbl.name.lower() in cte_names and visible_cte(tbl) is not None:
            continue
        ref = format_table_ref(tbl)
        schema, status, _ = catalog.resolve_in_context(
            ref,
            default_catalog=stmt.default_catalog,
            default_database=stmt.default_database,
        )
        if schema is not None:
            if not schema.columns:
                empty_tables.add(schema.full_name)
            if not is_ddl_target:
                resolved_tables.add(schema.full_name.lower())
        elif is_ddl_target:
            continue
        elif status == "missing":
            missing_tables.add(ref)
        elif status == "ambiguous":
            ambiguous_tables.add(ref)


def run_audit_with_report(
    statements: list[ParsedStatement],
    catalog: Catalog,
    rules: list[AuditRule] | None = None,
    config: DoctorConfig | None = None,
    file_count: int = 0,
    target_files: set[str] | None = None,
) -> tuple[list[Diagnostic], AuditCoverage]:
    """Run all configured audit rules and return `(diagnostics, coverage)`."""
    active_rules = rules if rules is not None else ALL_RULES
    if config is not None and config.audit.ignore:
        active_rules = [
            r for r in active_rules if r.spec.rule_id.upper() not in config.audit.ignore
        ]

    active_parse_checker = next(
        (rule for rule in active_rules if isinstance(rule, SqlParseErrorRule)), None
    )
    parse_checker = (
        active_parse_checker if active_parse_checker is not None else SqlParseErrorRule()
    )
    ddl_ids = {rule.spec.rule_id for rule in DDL_RULES}
    dml_ids = {rule.spec.rule_id for rule in DML_RULES}
    overrides = config.audit.severity_overrides if config is not None else {}
    diagnostics: list[Diagnostic] = []
    missing_tables: set[str] = set()
    ambiguous_tables: set[str] = set()
    resolved_tables: set[str] = set()
    parsed_clean = 0
    parsed_normalized = 0
    templated_statements = 0
    parse_errors = 0
    suppressed_count = 0
    suppressed_without_reason = 0
    suppressed_by_rule: dict[str, int] = {}
    suppressed_findings: list[dict[str, object]] = []
    indeterminate_checks: list[dict[str, object]] = []

    audited_stmts = (
        [s for s in statements if s.file_path in target_files]
        if target_files is not None
        else statements
    )
    seen_diag_keys: set[tuple[str, str, int, str]] = set()
    seen_stmt_rule_lines: set[tuple[str, str, int]] = set()
    seen_tmpl_table_rules: set[tuple[str, str, str]] = set()
    seen_supp_keys: set[tuple[str, str, int, str]] = set()
    seen_supp_tmpl_rules: set[tuple[str, str, str]] = set()
    seen_supp_stmt_lines: set[tuple[str, str, int]] = set()
    seen_indet_keys: set[tuple[Any, ...]] = set()

    if target_files is not None:
        for stmt in statements:
            if (
                stmt.file_path not in target_files and stmt.parse_error
                and _CATALOG_DDL_RE.match(stmt.sanitized_sql or stmt.sql)
            ):
                key = ("CATALOG", stmt.file_path, stmt.start_line, None)
                if key not in seen_indet_keys:
                    seen_indet_keys.add(key)
                    indeterminate_checks.append({
                        "rule_id": "CATALOG", "file_path": stmt.file_path, "line": stmt.start_line,
                        "reason": "DDL outside the audit targets failed to parse, so the catalog may be incomplete.",
                    })

    for stmt in audited_stmts:
        if stmt.used_template_preprocessing:
            templated_statements += 1
        parse_diags = parse_checker.check(stmt, catalog, config)
        if parse_diags:
            parse_errors += 1
        elif stmt.used_syntax_normalization:
            parsed_normalized += 1
        else:
            parsed_clean += 1

        schema = parse_table_ddl(stmt)
        run_dml = schema is None or _has_create_query(stmt)
        empty_tables: set[str] = set()
        if run_dml:
            _collect_table_resolution_gaps(
                stmt, catalog, missing_tables, ambiguous_tables, resolved_tables, empty_tables
            )
        if schema is not None:
            registered = catalog.tables.get(schema.full_name.lower())
            if registered is not None and not registered.columns:
                empty_tables.add(registered.full_name)
        for table in sorted(empty_tables):
            key = ("CATALOG", stmt.file_path, stmt.start_line, table)
            if key not in seen_indet_keys:
                seen_indet_keys.add(key)
                indeterminate_checks.append({
                    "rule_id": "CATALOG", "file_path": stmt.file_path, "line": stmt.start_line,
                    "table": table, "reason": "The resolved catalog table has no known columns.",
                })
        for branch_line in stmt.dropped_template_branch_lines:
            item = {
                "rule_id": "TEMPLATE",
                "file_path": stmt.file_path,
                "line": branch_line,
                "reason": "Jinja control flow could not be fully expanded. Check for dynamic blocks, malformed tags, or more than 16 branch combinations.",
            }
            ik = (item["rule_id"], item["file_path"], item["line"], item["reason"])
            if ik not in seen_indet_keys:
                seen_indet_keys.add(ik)
                indeterminate_checks.append(item)

        stmt_diags: list[Diagnostic] = []
        for rule in active_rules:
            rule_id = rule.spec.rule_id
            if (rule_id in ddl_ids and schema is None) or (
                rule_id in dml_ids and not run_dml and rule_id != "LH001"
            ):
                continue
            if isinstance(rule, SqlParseErrorRule):
                if rule is active_parse_checker:
                    stmt_diags.extend(parse_diags)
            elif type(rule) is MissingPartitionFilterRule:
                lh202_diags, lh202_indet = analyze_missing_partition_filters(stmt, catalog)
                stmt_diags.extend(lh202_diags)
                for ind in lh202_indet:
                    ik = (
                        ind.get("rule_id"),
                        ind.get("file_path"),
                        ind.get("line"),
                        ind.get("table"),
                    )
                    if ik not in seen_indet_keys:
                        seen_indet_keys.add(ik)
                        indeterminate_checks.append(ind)
            else:
                stmt_diags.extend(rule.check(stmt, catalog, config))
        for diag in stmt_diags:
            diag.severity = overrides.get(diag.rule_id.upper(), diag.severity)
        templated_table = (
            schema.full_name.lower()
            if schema is not None and (stmt.used_template_preprocessing or stmt.is_branch_variant)
            else None
        )
        if stmt.suppressions is not None:
            kept: list[Diagnostic] = []
            for d in stmt_diags:
                if stmt.suppressions.is_suppressed(
                    d.rule_id, d.line, stmt.start_line, stmt.end_line
                ):
                    sk = (d.rule_id, d.file_path, d.line, d.message)
                    if sk in seen_supp_keys:
                        continue
                    if d.rule_id in _STATEMENT_DEDUP_RULES:
                        slk = (d.rule_id, d.file_path, d.line)
                        if slk in seen_supp_stmt_lines:
                            continue
                        if templated_table is not None:
                            tk = (d.rule_id, d.file_path, templated_table)
                            if tk in seen_supp_tmpl_rules:
                                continue
                            seen_supp_tmpl_rules.add(tk)
                        seen_supp_stmt_lines.add(slk)
                    seen_supp_keys.add(sk)
                    reason = stmt.suppressions.get_reason(
                        d.rule_id, d.line, stmt.start_line, stmt.end_line
                    )
                    if not reason:
                        suppressed_without_reason += 1
                    suppressed_count += 1
                    suppressed_by_rule[d.rule_id] = suppressed_by_rule.get(d.rule_id, 0) + 1
                    if len(suppressed_findings) < 50:
                        suppressed_findings.append(
                            {
                                "rule_id": d.rule_id,
                                "severity": d.severity.value,
                                "file_path": d.file_path,
                                "line": d.line,
                                "reason": reason,
                            }
                        )
                else:
                    kept.append(d)
            stmt_diags = kept
        for d in stmt_diags:
            if d.rule_id in _STATEMENT_DEDUP_RULES:
                lk = (d.rule_id, d.file_path, d.line)
                if lk in seen_stmt_rule_lines:
                    continue
                if templated_table is not None:
                    tk = (d.rule_id, d.file_path, templated_table)
                    if tk in seen_tmpl_table_rules:
                        continue
                    seen_tmpl_table_rules.add(tk)
                seen_stmt_rule_lines.add(lk)
            dk = (d.rule_id, d.file_path, d.line, d.message)
            if dk not in seen_diag_keys:
                seen_diag_keys.add(dk)
                diagnostics.append(d)

    for conflict in getattr(catalog, "schema_conflicts", ()):
        if target_files is not None:
            conflict_files = conflict.get("source_files", [conflict.get("file_path")])
            if (
                not target_files.intersection(conflict_files)
                and str(conflict.get("table", "")).lower() not in resolved_tables
            ):
                continue
        ik = (
            conflict.get("rule_id"),
            conflict.get("file_path"),
            conflict.get("line"),
            conflict.get("table"),
        )
        if ik not in seen_indet_keys:
            seen_indet_keys.add(ik)
            indeterminate_checks.append(dict(conflict))

    coverage = AuditCoverage(
        files_scanned=file_count or len({s.file_path for s in audited_stmts}),
        statements_total=len(audited_stmts),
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
        suppressed_without_reason=suppressed_without_reason,
        indeterminate_checks=indeterminate_checks[:50],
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
