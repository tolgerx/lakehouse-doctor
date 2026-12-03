"""Lakehouse Doctor: Zero-cluster SQL auditor, schema catalog, lineage, profile, DQC & MCP toolkit."""

__version__ = "0.10.2"

from .catalog import build_catalog
from .config import DoctorConfig, load_config
from .dqc import generate_dqc
from .html_report import render_lineage_html
from .lineage import analyze_impact, build_lineage, to_mermaid
from .mcp_server import LakehouseMcpServer
from .online import explain_statements_online, fetch_online_catalog, merge_catalogs
from .parser import parse_sql_files, parse_sql_text
from .profile_analyzer import analyze_profile, diff_profiles, parse_profile
from .profile_html import render_profile_html
from .rules import run_audit
from .suppressions import parse_suppressions
from .template_preprocessor import preprocess_sql_templates

__all__ = [
    "DoctorConfig",
    "LakehouseMcpServer",
    "__version__",
    "analyze_impact",
    "analyze_profile",
    "build_catalog",
    "build_lineage",
    "diff_profiles",
    "explain_statements_online",
    "fetch_online_catalog",
    "generate_dqc",
    "load_config",
    "merge_catalogs",
    "parse_profile",
    "parse_sql_files",
    "parse_sql_text",
    "parse_suppressions",
    "preprocess_sql_templates",
    "render_lineage_html",
    "render_profile_html",
    "run_audit",
    "to_mermaid",
]
