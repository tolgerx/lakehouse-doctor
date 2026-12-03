"""Project-level configuration loader for `.lh-doctor.toml`."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

from .models import Severity

CONFIG_FILENAME = ".lh-doctor.toml"

DEFAULT_PARTITION_COLUMNS: tuple[str, ...] = (
    "dt",
    "ds",
    "pt",
    "p_date",
    "stat_date",
    "biz_date",
)
DEFAULT_LAYERED_PREFIXES: tuple[str, ...] = ("ods_", "dwd_", "dws_", "ads_")

DEFAULT_CONFIG_TEMPLATE = """# Lakehouse Doctor project configuration
# Place `.lh-doctor.toml` at your repository root or SQL directory.

[general]
dialect = "auto"        # auto | doris | starrocks | paimon | flink | spark
fail_on = "critical"    # critical | warning | none
date_var = "${biz_date}"

[audit]
# Rules to disable globally (e.g. ["LH105", "LH209"])
ignore = []
max_buckets = 64
partition_columns = ["dt", "ds", "pt", "p_date", "stat_date", "biz_date"]
layered_prefixes = ["ods_", "dwd_", "dws_", "ads_"]
# Relative glob patterns under the scanned SQL root to skip
exclude = []

[audit.severity]
# Override default severities per rule ID (CRITICAL | WARNING | INFO)
# LH204 = "CRITICAL"

[profile]
skew_ratio_threshold = 3.0
max_peak_memory_gb = 1.5
wait_stall_ms = 3000.0
"""


@dataclass(slots=True)
class AuditConfig:
    """Audit rule toggles, thresholds, and file exclusions."""

    ignore: set[str] = field(default_factory=set)
    max_buckets: int = 64
    partition_columns: tuple[str, ...] = DEFAULT_PARTITION_COLUMNS
    layered_prefixes: tuple[str, ...] = DEFAULT_LAYERED_PREFIXES
    exclude: list[str] = field(default_factory=list)
    severity_overrides: dict[str, Severity] = field(default_factory=dict)
    allow_cte_select_star: bool = False
    strict_coverage: bool = False


@dataclass(slots=True)
class ProfileConfig:
    """Query Profile bottleneck & skew thresholds."""

    skew_ratio_threshold: float = 3.0
    max_peak_memory_gb: float = 1.5
    wait_stall_ms: float = 3000.0


@dataclass(slots=True)
class DoctorConfig:
    """Top-level configuration loaded from `.lh-doctor.toml`."""

    dialect: str = "auto"
    fail_on: str = "critical"
    date_var: str = "${biz_date}"
    audit: AuditConfig = field(default_factory=AuditConfig)
    profile: ProfileConfig = field(default_factory=ProfileConfig)
    config_file: str | None = None


def discover_config_file(target: str | Path) -> Path | None:
    """Walk upward from `target` looking for `.lh-doctor.toml` until repo root."""
    start = Path(target).resolve()
    cur = start.parent if start.is_file() else start
    if not cur.exists():
        cur = cur.parent

    while True:
        candidate = cur / CONFIG_FILENAME
        if candidate.is_file():
            return candidate
        if (cur / ".git").exists() or cur.parent == cur:
            return None
        cur = cur.parent


def _parse_severity(raw: str, rule_id: str) -> Severity:
    upper = str(raw).strip().upper()
    try:
        return Severity(upper)
    except ValueError as exc:
        raise ValueError(
            f"Invalid severity '{raw}' for rule '{rule_id}' in {CONFIG_FILENAME}; "
            "expected CRITICAL, WARNING, or INFO."
        ) from exc


def load_config(
    target: str | Path | None = None,
    config_path: str | Path | None = None,
) -> DoctorConfig:
    """Load `.lh-doctor.toml` explicitly or by discovering from `target`."""
    chosen: Path | None = None
    if config_path is not None:
        chosen = Path(config_path)
        if not chosen.is_file():
            raise FileNotFoundError(f"Config file not found: {config_path}")
    elif target is not None:
        chosen = discover_config_file(target)

    if chosen is None:
        return DoctorConfig()

    data: dict[str, Any] = tomllib.loads(chosen.read_text(encoding="utf-8"))
    general = data.get("general") or {}
    audit_raw = data.get("audit") or {}
    profile_raw = data.get("profile") or {}
    severity_raw = audit_raw.get("severity") or {}

    ignore = {str(r).strip().upper() for r in audit_raw.get("ignore", []) if str(r).strip()}
    severity_overrides = {
        str(rule_id).strip().upper(): _parse_severity(sev, str(rule_id))
        for rule_id, sev in severity_raw.items()
    }

    part_cols_raw = audit_raw.get("partition_columns")
    partition_columns = (
        tuple(str(c).strip().lower() for c in part_cols_raw if str(c).strip())
        if part_cols_raw is not None
        else DEFAULT_PARTITION_COLUMNS
    )

    prefixes_raw = audit_raw.get("layered_prefixes")
    layered_prefixes = (
        tuple(str(p).strip().lower() for p in prefixes_raw if str(p).strip())
        if prefixes_raw is not None
        else DEFAULT_LAYERED_PREFIXES
    )

    audit_cfg = AuditConfig(
        ignore=ignore,
        max_buckets=int(audit_raw.get("max_buckets", 64)),
        partition_columns=partition_columns,
        layered_prefixes=layered_prefixes,
        exclude=[str(p).strip() for p in audit_raw.get("exclude", []) if str(p).strip()],
        severity_overrides=severity_overrides,
        allow_cte_select_star=bool(audit_raw.get("allow_cte_select_star", False)),
        strict_coverage=bool(audit_raw.get("strict_coverage", False)),
    )

    profile_cfg = ProfileConfig(
        skew_ratio_threshold=float(profile_raw.get("skew_ratio_threshold", 3.0)),
        max_peak_memory_gb=float(profile_raw.get("max_peak_memory_gb", 1.5)),
        wait_stall_ms=float(profile_raw.get("wait_stall_ms", 3000.0)),
    )

    return DoctorConfig(
        dialect=str(general.get("dialect", "auto")).lower(),
        fail_on=str(general.get("fail_on", "critical")).lower(),
        date_var=str(general.get("date_var", "${biz_date}")),
        audit=audit_cfg,
        profile=profile_cfg,
        config_file=chosen.as_posix(),
    )
