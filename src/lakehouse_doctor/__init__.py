"""Lakehouse Doctor: Zero-cluster SQL auditor, schema catalog, and lineage analyzer."""

from .catalog import build_catalog
from .html_report import render_lineage_html
from .lineage import analyze_impact, build_lineage, to_mermaid
from .parser import parse_sql_files, parse_sql_text
from .rules import run_audit

__version__ = "0.1.0"

__all__ = [
    "__version__",
    "analyze_impact",
    "build_catalog",
    "build_lineage",
    "parse_sql_files",
    "parse_sql_text",
    "render_lineage_html",
    "run_audit",
    "to_mermaid",
]
