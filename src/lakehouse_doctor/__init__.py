"""Lakehouse Doctor: Zero-cluster SQL auditor, schema catalog, lineage, profile, DQC & MCP toolkit."""

from importlib import import_module

__version__ = "1.2.0"

_EXPORTS = {
    "DoctorConfig": "config",
    "LakehouseMcpServer": "mcp_server",
    "analyze_impact": "lineage",
    "analyze_profile": "profile_analyzer",
    "build_catalog": "catalog",
    "build_lineage": "lineage",
    "diff_profiles": "profile_analyzer",
    "explain_statements_online": "online",
    "fetch_online_catalog": "online",
    "generate_dqc": "dqc",
    "load_config": "config",
    "merge_catalogs": "online",
    "parse_profile": "profile_analyzer",
    "parse_sql_files": "parser",
    "parse_sql_text": "parser",
    "parse_suppressions": "suppressions",
    "preprocess_sql_templates": "template_preprocessor",
    "render_lineage_html": "html_report",
    "render_profile_html": "profile_html",
    "run_audit": "rules",
    "to_mermaid": "lineage",
}
__all__ = ["__version__", *_EXPORTS]


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{_EXPORTS[name]}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
