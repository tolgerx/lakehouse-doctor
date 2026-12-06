"""Project-level configuration loader for `.lh-doctor.toml`."""

from __future__ import annotations

from dataclasses import dataclass, field
from math import isfinite
from pathlib import Path
from typing import Any

try:
    import tomllib
except ModuleNotFoundError:  # pragma: no cover - Python 3.10 fallback
    import tomli as tomllib  # type: ignore[no-redef]

from .models import Severity

CONFIG_FILENAME = ".lh-doctor.toml"
DIALECTS = ("auto", "doris", "starrocks", "paimon", "flink", "spark")
FAIL_LEVELS = ("critical", "warning", "none")

DEFAULT_PARTITION_COLUMNS: tuple[str, ...] = (
    "dt", "ds", "pt", "p_date", "stat_date", "biz_date",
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
# Permit SELECT * within common table expressions
# allow_cte_select_star = false
# Fail the audit when coverage is incomplete
# strict_coverage = false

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


def _typed_value(section: dict[str, Any], key: str, default: Any, kind: type) -> Any:
    value = section.get(key, default)
    if not isinstance(value, kind):
        raise ValueError(f"{key} must be a {kind.__name__}")
    return value


def _positive_number(section: dict[str, Any], key: str, default: int | float) -> float:
    value = section.get(key, default)
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ValueError(f"{key} must be a positive finite number")
    try:
        number = float(value)
    except OverflowError as exc:
        raise ValueError(f"{key} must be a positive finite number") from exc
    if not isfinite(number):
        raise ValueError(f"{key} must be a positive finite number")
    return number


def _string_list(section: dict[str, Any], key: str, default: list[str]) -> list[str]:
    items = _typed_value(section, key, default, list)
    if any(not isinstance(item, str) for item in items):
        raise ValueError(f"{key} must be a list of strings")
    return [item.strip() for item in items if item.strip()]


def load_config(
    target: str | Path | None = None, config_path: str | Path | None = None,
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

    data = tomllib.loads(chosen.read_text(encoding="utf-8-sig"))
    general = _typed_value(data, "general", {}, dict)
    audit = _typed_value(data, "audit", {}, dict)
    profile = _typed_value(data, "profile", {}, dict)
    severity = _typed_value(audit, "severity", {}, dict)
    dialect = _typed_value(general, "dialect", "auto", str).lower()
    fail_on = _typed_value(general, "fail_on", "critical", str).lower()
    for key, value, choices in (("dialect", dialect, DIALECTS), ("fail_on", fail_on, FAIL_LEVELS)):
        if value not in choices:
            raise ValueError(f"Invalid {key} {value!r}; expected {', '.join(choices)}")

    max_buckets = int(_positive_number(audit, "max_buckets", 64))
    if max_buckets == 0:
        raise ValueError("max_buckets must be at least 1")
    return DoctorConfig(
        dialect=dialect, fail_on=fail_on,
        date_var=_typed_value(general, "date_var", "${biz_date}", str),
        audit=AuditConfig(
            ignore={r.upper() for r in _string_list(audit, "ignore", [])}, max_buckets=max_buckets,
            partition_columns=tuple(
                c.lower() for c in _string_list(audit, "partition_columns", list(DEFAULT_PARTITION_COLUMNS))
            ),
            layered_prefixes=tuple(
                p.lower() for p in _string_list(audit, "layered_prefixes", list(DEFAULT_LAYERED_PREFIXES))
            ),
            exclude=_string_list(audit, "exclude", []),
            severity_overrides={k.strip().upper(): _parse_severity(v, k) for k, v in severity.items()},
            allow_cte_select_star=_typed_value(audit, "allow_cte_select_star", False, bool),
            strict_coverage=_typed_value(audit, "strict_coverage", False, bool),
        ),
        profile=ProfileConfig(
            skew_ratio_threshold=_positive_number(profile, "skew_ratio_threshold", 3.0),
            max_peak_memory_gb=_positive_number(profile, "max_peak_memory_gb", 1.5),
            wait_stall_ms=_positive_number(profile, "wait_stall_ms", 3000.0),
        ),
        config_file=chosen.as_posix(),
    )
