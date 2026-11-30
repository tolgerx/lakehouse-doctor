"""Lakehouse Doctor: Zero-cluster SQL auditor, schema catalog, lineage, profile, DQC & MCP toolkit."""

__version__ = "0.3.0"

from .catalog import build_catalog
from .dqc import generate_dqc
from .html_report import render_lineage_html
from .lineage import analyze_impact, build_lineage, to_mermaid
from .mcp_server import LakehouseMcpServer
from .parser import parse_sql_files, parse_sql_text
from .profile_analyzer import analyze_profile, parse_profile
from .profile_html import render_profile_html
from .rules import run_audit

__all__ = [
    "LakehouseMcpServer",
    "__version__",
    "analyze_impact",
    "analyze_profile",
    "build_catalog",
    "build_lineage",
    "generate_dqc",
    "parse_profile",
    "parse_sql_files",
    "parse_sql_text",
    "render_lineage_html",
    "render_profile_html",
    "run_audit",
    "to_mermaid",
]
