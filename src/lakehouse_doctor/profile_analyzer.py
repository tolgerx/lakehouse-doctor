"""Doris and StarRocks Query Profile parser, bottleneck detector, and skew analyzer."""

from __future__ import annotations

import re
import string
from collections.abc import Callable
from functools import lru_cache
from typing import TYPE_CHECKING

from .models import (
    SEVERITY_ORDER,
    MetricStats,
    OperatorDiff,
    OperatorNode,
    ProfileDiffReport,
    ProfileFinding,
    ProfileReport,
    Severity,
)
from .sql_scanner import blank_non_newlines, blank_sql_comments, iter_sql_segments

if TYPE_CHECKING:
    from .config import DoctorConfig

_ValueParser = Callable[[str], float | None]
_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(ns|us|ms|sec|min|hr|s|m|h)(?![A-Za-z])", re.IGNORECASE,
)
_BYTES_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|B)\b", re.IGNORECASE)
_PAREN_INT_RE = re.compile(r"\((\d+)\)")
_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMBT])?\b", re.IGNORECASE)
_SQL_IDENTIFIER = r'''(?:`(?:``|[^`])+`|"(?:""|[^"])+"|[A-Za-z_$][\w$]*)'''
_SQL_IDENTIFIER_RE = re.compile(_SQL_IDENTIFIER)
_SQL_TABLE_REF_RE = re.compile(rf"\s+{_SQL_IDENTIFIER}(?:\s*\.\s*{_SQL_IDENTIFIER})*")

_DURATION_MULT = {
    "ns": 1e-6, "us": 1e-3, "ms": 1.0, "s": 1000.0, "sec": 1000.0, "m": 60_000.0, "min": 60_000.0,
    "h": 3_600_000.0, "hr": 3_600_000.0,
}
_BYTE_SCALE = {unit: 1024.0**power for power, unit in enumerate(("B", "KB", "MB", "GB", "TB"))}
_COUNT_SCALE = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}
_BRACKET_STATS_RE = re.compile(r"^\s*([^\[]+?)\s*\[([^\]]+)\]\s*$")
_BRACKET_KV_RE = re.compile(
    r"\b(min|max|avg|sum)\s*=\s*(.*?)(?=,\s*(?:min|max|avg|sum)\s*=|$)", re.IGNORECASE,
)
_LABELED_STAT_RE = re.compile(
    r"\b(sum|avg|max|min)\s+(.+?)(?=,\s*(?:sum|avg|max|min)\s+|$)", re.IGNORECASE
)
_RECOGNIZED_PROFILE_RE = re.compile(
    r"^[ \t]*(?:Query\s+Profile|Summary|Execution\s+Profile)\s*:", re.IGNORECASE | re.MULTILINE,
)
_PIPELINE_INSTANCES_RE = re.compile(r"(?:instance_num|dop)\s*=\s*(\d+)", re.IGNORECASE)
_PAREN_TAG_RE = re.compile(r"\(([^)]*)\)")
_ACTIVE_TIME_RE = re.compile(r"\bActive\s*:\s*([^,)]+)", re.IGNORECASE)
_NESTED_TIMING_RE = re.compile(r"^(?:OlapScanner|RuntimeFilters)\b", re.IGNORECASE)

_MERGED_SECTION_RE = re.compile(r"^\s*MergedProfile\s*:", re.IGNORECASE | re.MULTILINE)
_EXEC_SECTION_START_RE = re.compile(
    r"(?<![^\r\n])[^\S\r\n]*(?:Execution[^\S\r\n]+Profile(?:[^\S\r\n]+\S+)?"
    r"|Instance[^\S\r\n]+[0-9a-f-]+)[^\S\r\n]*:", re.IGNORECASE,
)
_SECTION_SUBHEADER_RE = re.compile(
    r"^\s*(?:Query\s+Profile|Query|Summary|MergedProfile|Execution\s+Profile(?:\s+\S+)?|Execution|"
    r"CommonCounters|CustomCounters|CommonMetrics|UniqueMetrics|RuntimeFilters|OlapScanner|WaitForDependency)\s*:?\s*$",
    re.IGNORECASE,
)
_FRAGMENT_RE = re.compile(r"^\s*(Fragment\s+\d+)\s*:?\s*$", re.IGNORECASE)
_PIPELINE_RE = re.compile(
    r"^\s*(Pipeline(?:\s+\d+)?)\s*(?:\(([^)]*)\))?\s*:?\s*$", re.IGNORECASE,
)
_OPERATOR_HEADER_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*((?:\([^)]*\)\s*)*):\s*(?:\(([^)]*)\))?\s*$"
)
_KNOWN_OP_PREFIXES = (
    "OLAP_SCAN", "CONNECTOR_SCAN", "HASH_JOIN", "NESTLOOP_JOIN", "AGGREGATION", "AGGREGATE",
    "STREAMING_AGGREGATION", "EXCHANGE", "SORT", "TOP_N", "ANALYTIC", "RESULT_SINK",
    "DATA_STREAM_SINK", "EXCHANGE_SINK", "OLAP_TABLE_SINK", "PROJECT", "LIMIT", "UNION",
    "ASSERT_NUM_ROWS", "VOLAPSCAN", "VHASHJOIN", "VAGGREGATION", "VEXCHANGE", "VSORT",
)
_KV_METRIC_RE = re.compile(r"^([A-Za-z0-9_ \[\]/.-]+?)\s*:\s*(.*?)\s*$")
_METRIC_KEY_CHARS = str.maketrans("", "", string.ascii_letters + string.digits + "_ []/.-")
_STARROCKS_HINTS = (
    "operatortotaltime", "operatorpeakmemoryusage", "pullrownum", "rawrowsread",
    "plan_node_id", "dop", "__max_of_",
)
_STARROCKS_HINT_RE = re.compile(
    r"\b(?:OperatorTotalTime|OperatorPeakMemoryUsage|PullRowNum|RawRowsRead|plan_node_id)\b"
    r"|\bdop\s*=|__MAX_OF_",
    re.IGNORECASE,
)


def parse_duration_ms(text: str) -> float | None:
    """Parse compound durations like `14s820ms`, `1s120ms`, `950.000ms`, `1m30s` into ms."""
    head = text.partition("(")[0] if "(" in text else text
    matches = _DURATION_TOKEN_RE.findall(head)
    if not matches and head is not text:
        matches = _DURATION_TOKEN_RE.findall(text)
    total = 0.0
    for value, unit in matches:
        total += float(value) * _DURATION_MULT[unit.lower()]
    return total if matches else None


def parse_bytes(text: str) -> float | None:
    """Parse byte quantities like `2.85 GB`, `409.60 MB`, `512.00 KB` into bytes."""
    value, _, unit = text.strip().partition(" ")
    scale = _BYTE_SCALE.get(unit.upper())
    if scale is not None and value[:1].isdecimal() and value[-1:].isdecimal() and value.replace(".", "", 1).isdecimal():
        return float(value) * scale
    match = _BYTES_RE.search(text)
    return float(match[1]) * _BYTE_SCALE[match[2].upper()] if match else None


def parse_count(text: str) -> float | None:
    """Parse row/item counts like `84.50M (84500000)`, `750.00K`, `1200`."""
    if "," in text:
        text = text.replace(",", "")
    if "(" in text and (paren := _PAREN_INT_RE.search(text)):
        return float(paren.group(1))
    text = text.strip()
    if text.isdecimal():
        return float(text)
    match = _COUNT_RE.search(text)
    if not match:
        return None
    return float(match[1]) * _COUNT_SCALE[(match[2] or "").upper()]


def parse_metric_stats(raw: str, value_parser: Callable[[str], float | None]) -> MetricStats:
    """Parse Doris (`avg ..., max ..., min ...`) or StarRocks (`val [min=..., max=...]`) stats."""
    stats = MetricStats()
    bracket_match = _BRACKET_STATS_RE.match(raw) if "[" in raw else None
    if bracket_match:
        lead_val = value_parser(bracket_match[1])
        stats.avg_val = stats.max_val = stats.min_val = lead_val
        labeled = _BRACKET_KV_RE.findall(bracket_match[2])
    else:
        lower = raw.lower()
        # A single label can also follow a prefix or leading whitespace.
        labeled = _LABELED_STAT_RE.findall(raw) if (
            "," in raw or "sum " in lower or "avg " in lower or "max " in lower or "min " in lower
            or not raw.isascii() or not raw.isprintable()
        ) else ()
    found_labeled = bracket_match is not None
    for label, value in labeled:
        parsed = value_parser(value)
        if parsed is not None:
            label = label.lower()
            if label == "sum":
                stats.sum_val = parsed
            elif label == "avg":
                stats.avg_val = parsed
            elif label == "max":
                stats.max_val = parsed
            elif label == "min":
                stats.min_val = parsed
            found_labeled = True
    if not found_labeled:
        stats.sum_val = stats.avg_val = stats.max_val = stats.min_val = value_parser(raw)
    return stats


def _extract_paren_tags(tags: list[str]) -> tuple[str, str, str]:
    """Extract `(operator_id, distribution, table_name)` from operator header parentheses."""
    op_id = ""
    distribution = ""
    table_name = ""
    for tag in tags:
        if not tag:
            continue
        for part in tag.split(","):
            item = part.strip()
            low = item.lower()
            if low.startswith(("id=", "plan_node_id=", "dest_id=")):
                if not op_id:
                    op_id = item.split("=", 1)[1].strip()
            elif low.startswith(("table=", "table_name=")):
                table_name = item.split("=", 1)[1].strip()
            elif low in {"broadcast", "shuffle", "bucket_shuffle", "colocate", "unpartitioned"}:
                distribution = item.upper()
    return op_id, distribution, table_name


def _merge_mem_stats(target: MetricStats, new_stats: MetricStats) -> None:
    """Retain the dominant memory footprint across multiple operator memory counters."""
    cur_peak = target.peak() or 0.0
    new_peak = new_stats.peak() or 0.0
    if new_peak >= cur_peak:
        target.sum_val = new_stats.sum_val if new_stats.sum_val is not None else target.sum_val
        target.avg_val = new_stats.avg_val if new_stats.avg_val is not None else target.avg_val
        target.max_val = new_stats.max_val if new_stats.max_val is not None else target.max_val
        target.min_val = new_stats.min_val if new_stats.min_val is not None else target.min_val


_MEM_METRIC_KEYS = {
    "peakmemoryusage", "operatorpeakmemoryusage", "memoryusage", "hashtablememoryusage",
    "aggmemoryusage", "joinbuildmemoryusage", "sortmemoryusage", "peakrevokablememorybytes",
    "peakmemorybytes", "memorybytes", "peakbuffermemoryusage", "bufferpoolmemoryusage",
    "peakallocatedmemorybytes", "memusage", "maxmemoryusage",
}

_KNOWN_AUX_METRIC_KEYS = {
    "operatorcputime", "cputime", "networktime", "scanbytes", "compressedbytesread",
    "uncompressedbytesread", "bytesread", "outputbytes", "inputbytes", "bytessent",
    "totalbytessent", "bytesreceived", "bytespass", "pushchunknum", "pullchunknum",
    "hashtablecapacity", "hashtablebuckets", "predicatefilteredrows", "chunkread", "chunkreturned",
}


def _is_operator_header(name: str, tags: list[str]) -> bool:
    upper = name.upper()
    if "OPERATOR" in upper or upper.startswith(_KNOWN_OP_PREFIXES):
        return True
    joined = " ".join(tags).lower()
    return any(tok in joined for tok in ("id=", "plan_node_id=", "nereids_id=", "dest_id="))


_METRIC_GROUPS = (
    ("exec_time_ms", parse_duration_ms, ("exectime", "operatortotaltime", "totaltime")),
    ("build_rows", parse_count, ("buildrows", "buildrownum", "hashtablebuildrows")),
    ("probe_rows", parse_count, ("proberows", "proberownum")),
    ("rows_read", parse_count, ("rowsread", "rawrowsread", "pushrownum")),
    ("input_rows", parse_count, ("rowsinput", "inputrownum", "aggrinputrows")),
    ("rows_returned", parse_count, ("rowsreturned", "rowsproduced", "pullrownum")),
    ("peak_mem_bytes", parse_bytes, _MEM_METRIC_KEYS),
)
_METRIC_DISPATCH = {key: (attr, parser) for attr, parser, keys in _METRIC_GROUPS for key in keys}
_SUMMARY_METRICS = {
    "query id": ("query_id", str), "sql statement": ("sql_statement", str),
    "total": ("total_time_ms", parse_duration_ms),
    "total time": ("total_time_ms", parse_duration_ms),
    "execution time": ("execution_time_ms", parse_duration_ms),
}
_SCALAR_METRICS = {
    "spilltime": ("spill_time_ms", parse_duration_ms),
    "spillwritetime": ("spill_time_ms", parse_duration_ms),
    "tabletnum": ("tablets_num", parse_count), "tabletsnum": ("tablets_num", parse_count),
}


def _metric_with_extrema(
    key: str, stats: MetricStats, extrema: dict[str, dict[str, float]], instances: int | None
) -> MetricStats:
    values = extrema.get(key)
    if values is not None:
        if "max" in values:
            stats.max_val = values["max"]
            if stats.sum_val is not None and instances is not None:
                stats.avg_val = stats.sum_val / max(instances, 1)
        if "min" in values:
            stats.min_val = values["min"]
    return stats


def _finish_operator(
    op: OperatorNode, metrics: dict[str, tuple[str, MetricStats]],
    extrema: dict[str, dict[str, float]],
) -> None:
    for key, (attr, stats) in metrics.items():
        instances = None if attr == "exec_time_ms" else op.instance_num
        stats = _metric_with_extrema(key, stats, extrema, instances)
        if attr == "peak_mem_bytes":
            _merge_mem_stats(op.peak_mem_bytes, stats)
        elif attr == "rows_read":
            if (stats.total() or 0.0) >= (op.rows_read.total() or 0.0):
                op.rows_read = stats
        else:
            setattr(op, attr, stats)

    for key, values in extrema.items():
        if key in metrics:
            continue
        attr, _ = _METRIC_DISPATCH.get(key, ("peak_mem_bytes", parse_bytes))
        target = getattr(op, attr)
        for bound, value in values.items():
            if getattr(target, f"{bound}_val") is None:
                setattr(target, f"{bound}_val", value)
    if op.probe_rows.total() is not None and op.probe_rows.total() >= (op.rows_read.total() or 0.0):
        op.rows_read = op.probe_rows


def _apply_metric(
    op: OperatorNode, key: str, raw: str, metrics: dict[str, tuple[str, MetricStats]],
    extrema: dict[str, dict[str, float]], value_parsers: dict[_ValueParser, _ValueParser],
    *,
    nested: bool,
) -> bool:
    bound, metric_key = ("", key)
    if key.startswith(("__max_of_", "__min_of_")):
        bound, metric_key = key[2:5], key[9:]
    mapping = _METRIC_DISPATCH.get(metric_key)
    if mapping is None and bound and ("memory" in metric_key or "mem" in metric_key):
        mapping = ("peak_mem_bytes", parse_bytes)
    if mapping is not None:
        attr, parser = mapping
        if attr == "exec_time_ms" and nested:
            return True
        parser = value_parsers[parser]
        if bound:
            value = parser(raw)
            if value is not None:
                extrema.setdefault(metric_key, {})[bound] = value
        else:
            metrics[metric_key] = (attr, parse_metric_stats(raw, parser))
    elif key in _KNOWN_AUX_METRIC_KEYS:
        return True
    elif key.startswith("waitfordependency") or key == "waitforruntimefilter":
        stats = parse_metric_stats(raw, parse_duration_ms)
        if (stats.peak() or 0.0) >= (op.wait_time_ms.peak() or 0.0):
            op.wait_time_ms = stats
    elif "spill" in key and "bytes" in key:
        op.spill_bytes += parse_metric_stats(raw, parse_bytes).total() or 0.0
    elif key in _SCALAR_METRICS:
        attr, parser = _SCALAR_METRICS[key]
        value = parser(raw)
        if value is not None:
            setattr(op, attr, int(value) if attr == "tablets_num" else op.spill_time_ms + value)
    elif key in {"table", "tablename", "table_name"} and not op.table_name:
        op.table_name = raw.strip('`" ')
    elif key in {"distributionmode", "joindistribution"} and not op.distribution:
        distribution = raw.upper()
        if distribution in {"BROADCAST", "SHUFFLE", "BUCKET_SHUFFLE", "COLOCATE", "PARTITIONED"}:
            op.distribution = distribution
    else:
        return bool(bound) or key.startswith(("runtimefilter", "waitfor"))
    return True


def parse_profile(text: str) -> ProfileReport:
    """Parse a Doris (including PipelineX MergedProfile) or StarRocks 3.x Query Profile."""
    lower = text.lower()
    # These characters can match ASCII letters under re.IGNORECASE.
    unicode_case = not text.isascii() and any(char in text for char in "İıſK")
    has_hints = unicode_case or any(hint in lower for hint in _STARROCKS_HINTS)
    engine = "starrocks" if has_hints and _STARROCKS_HINT_RE.search(text) else "doris"
    report = ProfileReport(engine=engine, raw_char_count=len(text))

    merged = _MERGED_SECTION_RE.search(text) if "mergedprofile" in lower or unicode_case else None
    recognized = merged is not None or bool(_RECOGNIZED_PROFILE_RE.search(text))
    if merged and (exec_section := _EXEC_SECTION_START_RE.search(text, merged.end())):
        text = text[:exec_section.start()]

    cur_fragment = ""
    cur_pipeline = ""
    cur_instances = 1
    cur_op: OperatorNode | None = None

    metrics: dict[str, tuple[str, MetricStats]] = {}
    extrema: dict[str, dict[str, float]] = {}
    # Reuse numeric conversions while keeping each operator's statistics independent.
    value_parsers = {
        parser: lru_cache(maxsize=128)(parser) for parser in (parse_duration_ms, parse_count, parse_bytes)
    }
    nested_indent: int | None = None

    def finish_operator() -> None:
        nonlocal cur_op, nested_indent
        if cur_op is not None:
            _finish_operator(cur_op, metrics, extrema)
            cur_op = None
        metrics.clear()
        extrema.clear()
        nested_indent = None

    keys: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.lstrip()
        if not stripped:
            continue
        if nested_indent is not None and len(line) - len(stripped) <= nested_indent:
            nested_indent = None
        if stripped.startswith("-"):
            key, sep, val = stripped.partition(":")
            if not sep:
                continue
            key = key[1:].strip() or "-"
            low_key = keys.get(key)
            if low_key is None:
                if key.translate(_METRIC_KEY_CHARS):
                    continue
                low_key = keys[key] = key.lower()
        else:
            first = stripped[0].lower()
            if first in ("o", "r") and _NESTED_TIMING_RE.match(stripped):
                nested_indent = len(line) - len(stripped)
                continue
            if merged and first == "m" and _MERGED_SECTION_RE.match(stripped):
                finish_operator()
                continue

            if first == "f" and (frag_m := _FRAGMENT_RE.match(stripped)):
                cur_fragment = frag_m.group(1)
                cur_pipeline = ""
                cur_instances = 1
                finish_operator()
                continue

            if first == "p" and (pipe_m := _PIPELINE_RE.match(stripped)):
                cur_pipeline = pipe_m.group(1)
                meta = pipe_m.group(2) or ""
                inst_m = _PIPELINE_INSTANCES_RE.search(meta)
                cur_instances = int(inst_m.group(1)) if inst_m else 1
                finish_operator()
                continue

            if _SECTION_SUBHEADER_RE.match(stripped):
                continue

            if op_m := _OPERATOR_HEADER_RE.match(stripped):
                raw_name, head_tags, trailing_meta = op_m.groups()
                tags = _PAREN_TAG_RE.findall(head_tags)
                if _is_operator_header(raw_name, tags):
                    finish_operator()
                    recognized = True
                    op_id, dist, tbl_name = _extract_paren_tags(tags)
                    cur_op = OperatorNode(
                        name=raw_name.upper(), operator_id=op_id,
                        fragment=cur_fragment or "Fragment 0",
                        pipeline=cur_pipeline or "Pipeline 0", instance_num=cur_instances,
                        distribution=dist, table_name=tbl_name,
                    )
                    if trailing_meta and (active_m := _ACTIVE_TIME_RE.search(trailing_meta)):
                        active_ms = parse_duration_ms(active_m[1])
                        if active_ms is not None:
                            cur_op.exec_time_ms = MetricStats(active_ms, active_ms, active_ms, active_ms)
                    report.operators.append(cur_op)
                    continue

            if ":" not in stripped or not (kv_m := _KV_METRIC_RE.match(stripped)):
                continue
            key, val = kv_m.groups()
            key = key.strip()
            low_key = key.lower()

        val = val.strip()
        if low_key in {"olapscanner", "runtimefilters"}:
            nested_indent = len(line) - len(stripped)
            continue
        if not val:
            continue

        if cur_op is None:
            summary = _SUMMARY_METRICS.get(low_key)
            if summary is not None:
                attr, parser = summary
                parsed = parser(val)
                if parsed is not None:
                    setattr(report, attr, parsed)
                recognized = True
            continue

        cur_op.raw_metrics[key] = val
        report.metric_lines_total += 1
        if _apply_metric(
            cur_op, low_key, val, metrics, extrema, value_parsers, nested=nested_indent is not None,
        ):
            report.metric_lines_parsed += 1

    finish_operator()
    report.recognized_format = recognized
    if not report.operators:
        report.parse_warnings.append(
            "No recognized Doris/StarRocks operators found in profile input."
        )
    elif report.total_time_ms == 0.0 and report.execution_time_ms == 0.0:
        report.parse_warnings.append(
            "Profile summary total/execution time missing; input may be truncated."
        )

    # Derive time shares, skew ratios, and scan selectivity
    op_times = [op.exec_time_ms.peak() or 0.0 for op in report.operators]
    total_op_ms = sum(op_times)
    if report.execution_time_ms == 0.0 and report.total_time_ms > 0.0:
        report.execution_time_ms = report.total_time_ms

    for op, op_time in zip(report.operators, op_times, strict=True):
        op.time_share_pct = (op_time / total_op_ms * 100.0) if total_op_ms > 0 else 0.0

        if op.exec_time_ms.max_val and op.exec_time_ms.avg_val and op.exec_time_ms.avg_val > 0:
            op.time_skew_ratio = op.exec_time_ms.max_val / op.exec_time_ms.avg_val

        if op.rows_read.max_val and op.rows_read.avg_val and op.rows_read.avg_val > 0:
            op.row_skew_ratio = op.rows_read.max_val / op.rows_read.avg_val
        elif op.rows_returned.max_val and op.rows_returned.avg_val and op.rows_returned.avg_val > 0:
            op.row_skew_ratio = op.rows_returned.max_val / op.rows_returned.avg_val

        read_total = op.rows_read.total()
        ret_total = op.rows_returned.total()
        if "SCAN" in op.name and read_total and read_total > 0 and ret_total is not None:
            op.scan_selectivity = ret_total / read_total

    return report


def _bottleneck_advice(op: OperatorNode) -> str:
    if "JOIN" in op.name:
        return "Consider SHUFFLE or COLOCATE join if the build side is large, or filter/pre-aggregate before joining."
    if "SCAN" in op.name:
        return "Tighten partition/range predicates, add bloom/inverted indexes, or leverage a pre-aggregated Materialized View."
    if "AGG" in op.name:
        return "Check high-cardinality GROUP BY / COUNT(DISTINCT) keys; consider two-phase aggregation or BITMAP/HLL."
    if "EXCHANGE" in op.name:
        return "Reduce shuffled columns/rows early or align table bucket keys with join/group keys (Colocate)."
    return "Inspect operator predicates, memory limits, and upstream row fan-out."


def analyze_profile(
    text: str, config: DoctorConfig | None = None,
) -> ProfileReport:
    """Parse and diagnose bottlenecks, data skew, wait stalls, and memory issues."""
    report = parse_profile(text)
    findings: list[ProfileFinding] = []
    gb = 1024.0**3
    mb = 1024.0**2

    skew_thresh = config.profile.skew_ratio_threshold if config is not None else 3.0
    max_mem_gb = config.profile.max_peak_memory_gb if config is not None else 1.5
    wait_stall_ms = config.profile.wait_stall_ms if config is not None else 3000.0
    ignored = config.audit.ignore if config is not None else set()
    sev_overrides = config.audit.severity_overrides if config is not None else {}

    for op in report.operators:
        op_label = f"{op.name} (id={op.operator_id})" if op.operator_id else op.name
        max_ms = op.exec_time_ms.peak() or 0.0
        avg_ms = op.exec_time_ms.avg_val or 0.0

        # LP001: Data skew across instances
        max_rows = op.rows_read.max_val or op.rows_returned.max_val or 0.0
        has_time_skew = op.time_skew_ratio >= skew_thresh and max_ms >= 50.0
        has_row_skew = op.row_skew_ratio >= skew_thresh and max_rows >= 10_000.0
        skew = max(
            op.time_skew_ratio if has_time_skew else 1.0,
            op.row_skew_ratio if has_row_skew else 1.0,
        )
        if has_time_skew or has_row_skew:
            sev = (
                Severity.CRITICAL
                if (
                    skew >= max(5.0, skew_thresh * 1.5)
                    or (skew >= skew_thresh and max_ms >= 2000.0)
                )
                else Severity.WARNING
            )
            findings.append(
                ProfileFinding(
                    rule_id="LP001", severity=sev, title="Severe instance data skew",
                    operator=op_label, fragment=op.fragment,
                    message=(
                        f"Operator `{op_label}` exhibits {op.time_skew_ratio:.1f}x time skew "
                        f"(max={max_ms:.0f}ms vs avg={avg_ms:.0f}ms) and {op.row_skew_ratio:.1f}x row skew."
                    ),
                    suggestion=(
                        "Check NULL or hot join/group keys; filter skewed keys before joining or salt hot keys."
                    ),
                )
            )

        # LP002: Dominant time bottleneck
        if op.time_share_pct >= 40.0 or max_ms >= 5000.0:
            sev = (
                Severity.CRITICAL
                if (op.time_share_pct >= 50.0 and max_ms >= 3000.0)
                else Severity.WARNING
            )
            findings.append(
                ProfileFinding(
                    rule_id="LP002", severity=sev, title="Dominant execution bottleneck operator",
                    operator=op_label, fragment=op.fragment,
                    message=(
                        f"Operator `{op_label}` accounts for {op.time_share_pct:.1f}% of operator max time "
                        f"(max={max_ms:.0f}ms)."
                    ),
                    suggestion=_bottleneck_advice(op),
                )
            )

        # LP003: Low scan filter efficiency
        read_total = op.rows_read.total() or 0.0
        if "SCAN" in op.name and (
            (
                read_total >= 10_000_000
                and op.scan_selectivity is not None
                and op.scan_selectivity < 0.20
            )
            or read_total >= 50_000_000
        ):
            sel_pct = (op.scan_selectivity * 100.0) if op.scan_selectivity is not None else 100.0
            tbl_hint = f" on `{op.table_name}`" if op.table_name else ""
            findings.append(
                ProfileFinding(
                    rule_id="LP003", severity=Severity.WARNING,
                    title="Heavy scan with low filter selectivity", operator=op_label,
                    fragment=op.fragment,
                    message=(
                        f"Scan{tbl_hint} read {read_total / 1e6:.1f}M rows with {sel_pct:.2f}% selectivity."
                    ),
                    suggestion=(
                        "Ensure partition pruning is active, add inverted/bloom-filter indexes on filter columns, "
                        "or align prefix/sort keys."
                    ),
                )
            )

        build_total = op.build_rows.total() or 0.0

        # LP004: Broadcast join memory / row explosion
        peak_max = op.peak_mem_bytes.peak() or 0.0
        if (
            "JOIN" in op.name
            and op.distribution == "BROADCAST"
            and (peak_max >= 512.0 * mb or build_total >= 5_000_000)
        ):
            sev = Severity.CRITICAL if peak_max >= 1.0 * gb else Severity.WARNING
            findings.append(
                ProfileFinding(
                    rule_id="LP004", severity=sev, title="Heavy BROADCAST join memory/fan-out risk",
                    operator=op_label, fragment=op.fragment,
                    message=(
                        f"BROADCAST join `{op_label}` reached {peak_max / gb:.2f} GB peak memory "
                        f"and built hash tables on {build_total / 1e6:.1f}M rows."
                    ),
                    suggestion=(
                        "Use a SHUFFLE hint (`/*+ [shuffle] */`) or align Colocate Join bucket keys to avoid "
                        "replicating the build table across every BE instance."
                    ),
                )
            )

        # LP005: High peak memory or spill
        has_spill = op.spill_bytes > 0.0 or op.spill_time_ms > 0.0
        if peak_max >= max_mem_gb * gb or has_spill:
            sev = (
                Severity.CRITICAL
                if (has_spill or peak_max >= max(4.0, max_mem_gb * 2.0) * gb)
                else Severity.WARNING
            )
            spill_parts: list[str] = []
            if op.spill_bytes > 0.0:
                spill_parts.append(f"spilled {op.spill_bytes / mb:.1f} MB to disk")
            if op.spill_time_ms > 0.0:
                spill_parts.append(f"spill write time {op.spill_time_ms:.0f}ms")
            spill_msg = f", {', '.join(spill_parts)}" if spill_parts else ""
            findings.append(
                ProfileFinding(
                    rule_id="LP005", severity=sev, title="High operator memory consumption",
                    operator=op_label, fragment=op.fragment,
                    message=(
                        f"Operator `{op_label}` peaked at {peak_max / gb:.2f} GB memory{spill_msg}."
                    ),
                    suggestion=(
                        "Prune unused columns early, switch broadcast joins to shuffle/colocate, or increase query mem_limit."
                    ),
                )
            )

        # LP006: Heavy network exchange
        is_exchange = "EXCHANGE" in op.name or "DATA_STREAM_SINK" in op.name
        bytes_sent = (
            max(
                (
                    parse_metric_stats(value, parse_bytes).total() or 0.0
                    for key, value in op.raw_metrics.items()
                    if key.lower() in {"bytessent", "totalbytessent"}
                ),
                default=0.0,
            )
            if is_exchange
            else 0.0
        )
        if is_exchange and (op.time_share_pct >= 25.0 or bytes_sent >= gb):
            findings.append(
                ProfileFinding(
                    rule_id="LP006", severity=Severity.WARNING,
                    title="Heavy network shuffle / exchange traffic", operator=op_label,
                    fragment=op.fragment,
                    message=(
                        f"Exchange `{op_label}` transferred {bytes_sent / gb:.2f} GB "
                        f"({op.time_share_pct:.1f}% time share)."
                    ),
                    suggestion=(
                        "Project only needed columns before shuffle and consider Colocate Join on aligned bucket keys."
                    ),
                )
            )

        # LP007: Pipeline dependency / runtime filter stall
        wait_max = op.wait_time_ms.peak() or 0.0
        if wait_max >= wait_stall_ms and wait_max > 2.0 * max_ms:
            sev = (
                Severity.CRITICAL
                if wait_max >= max(5000.0, wait_stall_ms * 1.5)
                else Severity.WARNING
            )
            findings.append(
                ProfileFinding(
                    rule_id="LP007", severity=sev,
                    title="High pipeline dependency / runtime filter wait", operator=op_label,
                    fragment=op.fragment,
                    message=(
                        f"Operator `{op_label}` spent max={wait_max:.0f}ms blocked waiting on upstream "
                        f"dependencies/runtime filters (vs exec max={max_ms:.0f}ms)."
                    ),
                    suggestion=(
                        "Check upstream join build/shuffle bottlenecks or disable slow runtime filters via "
                        "`SET runtime_filter_wait_time_ms` / `runtime_filter_type`."
                    ),
                )
            )

        # LP008: Inverted Hash Join build/probe side
        probe_total = op.probe_rows.total() or 0.0
        if (
            "JOIN" in op.name
            and build_total >= 500_000
            and probe_total > 0.0
            and build_total > probe_total * 2.0
        ):
            ratio = build_total / probe_total
            sev = (
                Severity.CRITICAL
                if (build_total >= 5_000_000 or build_total > probe_total * 5.0)
                else Severity.WARNING
            )
            findings.append(
                ProfileFinding(
                    rule_id="LP008", severity=sev, title="Inverted Hash Join build/probe side",
                    operator=op_label, fragment=op.fragment,
                    message=(
                        f"Hash join `{op_label}` built hash table on {build_total / 1e6:.2f}M rows "
                        f"for only {probe_total / 1e6:.2f}M probe rows ({ratio:.1f}x larger build side)."
                    ),
                    suggestion=(
                        "Swap join order so the smaller table sits on the build/right side, "
                        "run `ANALYZE TABLE` to refresh optimizer statistics, or apply a `LEADING`/`SHUFFLE` hint."
                    ),
                )
            )

        # LP009: Low pre-aggregation reduction / streaming agg bypass
        in_total = op.input_rows.total() or 0.0
        out_total = op.rows_returned.total()
        if (
            "AGG" in op.name
            and in_total >= 1_000_000
            and out_total is not None
            and (out_total / in_total) >= 0.80
        ):
            reduction = out_total / in_total
            sev = (
                Severity.CRITICAL
                if (in_total >= 10_000_000 and reduction >= 0.90)
                else Severity.WARNING
            )
            findings.append(
                ProfileFinding(
                    rule_id="LP009", severity=sev, title="Low pre-aggregation reduction ratio",
                    operator=op_label, fragment=op.fragment,
                    message=(
                        f"Aggregation `{op_label}` reduced {in_total / 1e6:.2f}M input rows to "
                        f"{out_total / 1e6:.2f}M output rows ({reduction * 100:.1f}% pass-through)."
                    ),
                    suggestion=(
                        "High-cardinality `GROUP BY` prevents effective local pre-aggregation; "
                        "review `GROUP BY` keys, check `streaming_preaggregation_mode`, or use `BITMAP`/`HLL` for `COUNT(DISTINCT)`."
                    ),
                )
            )

    if ignored:
        findings = [f for f in findings if f.rule_id.upper() not in ignored]
    if sev_overrides:
        for finding in findings:
            override = sev_overrides.get(finding.rule_id.upper())
            if override is not None:
                finding.severity = override

    findings.sort(key=lambda f: (SEVERITY_ORDER[f.severity], f.rule_id, f.operator))
    report.findings = findings
    return report


def _operator_match_keys(operators: list[OperatorNode]) -> list[tuple[str, OperatorNode]]:
    """Build stable matching keys for operators across two runs of a query."""
    seen_counts: dict[str, int] = {}
    keyed: list[tuple[str, OperatorNode]] = []
    for op in operators:
        tbl_tag = f"[{op.table_name.lower()}]" if op.table_name else ""
        if op.operator_id:
            base = f"{op.name}:{op.operator_id}{tbl_tag}"
        else:
            base = f"{op.name}@{op.fragment}{tbl_tag}"
        idx = seen_counts.get(base, 0)
        seen_counts[base] = idx + 1
        key = base if (op.operator_id and idx == 0) else f"{base}#{idx}"
        keyed.append((key, op))
    return keyed


def _profile_query_signature(sql: str) -> tuple[set[str], set[str]]:
    code = "".join(
        sql[start:end] if kind in {"code", "double", "backtick"}
        else blank_non_newlines(sql[start:end])
        for kind, start, end in iter_sql_segments(sql)
    )
    tables: set[str] = set()
    tokens: set[str] = set()
    for token in _SQL_IDENTIFIER_RE.finditer(code):
        word = token[0].lower()
        tokens.add(word.strip('`"'))
        if word in {"from", "join"} and (ref := _SQL_TABLE_REF_RE.match(code, token.end())):
            tables.add(".".join(part.strip('`"').lower() for part in _SQL_IDENTIFIER_RE.findall(ref[0])))
    return tables, tokens


def diff_profiles(
    before_text: str, after_text: str, config: DoctorConfig | None = None,
) -> ProfileDiffReport:
    """Compare two Query Profiles (before vs after tuning) at total, finding, and operator level."""
    before_rep = analyze_profile(before_text, config=config)
    after_rep = analyze_profile(after_text, config=config)

    before_total = before_rep.total_time_ms or before_rep.execution_time_ms
    after_total = after_rep.total_time_ms or after_rep.execution_time_ms
    delta_total = after_total - before_total
    speedup = round(before_total / after_total, 2) if before_total > 0 and after_total > 0 else None

    before_keyed = _operator_match_keys(before_rep.operators)
    after_keyed = _operator_match_keys(after_rep.operators)
    before_map = dict(before_keyed)
    after_map = dict(after_keyed)

    ordered_keys = [k for k, _ in before_keyed]
    for k, _ in after_keyed:
        if k not in before_map:
            ordered_keys.append(k)

    warnings: list[str] = []
    comparable = True
    if not before_rep.operators:
        comparable = False
        warnings.append("Baseline profile contains no recognized operators.")
    if not after_rep.operators:
        comparable = False
        warnings.append("Tuned profile contains no recognized operators.")
    if before_rep.operators and after_rep.operators and before_rep.engine != after_rep.engine:
        comparable = False
        warnings.append(
            f"Engine mismatch between baseline ({before_rep.engine}) and tuned ({after_rep.engine}) profiles."
        )
    matched_count = sum(1 for k in ordered_keys if k in before_map and k in after_map)
    if before_rep.operators and after_rep.operators and matched_count == 0:
        comparable = False
        warnings.append(
            "No overlapping operators matched across baseline and tuned profiles (plans/tables differ)."
        )

    before_sql = blank_sql_comments(before_rep.sql_statement or "")
    after_sql = blank_sql_comments(after_rep.sql_statement or "")
    if before_sql.strip() and after_sql.strip() and before_sql.lower().split() != after_sql.lower().split():
        before_tables, before_tokens = _profile_query_signature(before_sql)
        after_tables, after_tokens = _profile_query_signature(after_sql)
        disjoint_tables = before_tables and after_tables and before_tables.isdisjoint(after_tables)
        all_tokens = before_tokens | after_tokens
        low_similarity = all_tokens and len(before_tokens & after_tokens) / len(all_tokens) < 0.35
        if disjoint_tables or low_similarity:
            comparable = False
            reason = "reference different tables" if disjoint_tables else "have low token similarity"
            warnings.append(f"Baseline and tuned SQL statements {reason}. The profiles are incomparable.")
        else:
            warnings.append("SQL statements in baseline and tuned profiles differ. Verify query equivalence.")

    operator_diffs: list[OperatorDiff] = []
    for key in ordered_keys if comparable else ():
        b_op = before_map.get(key)
        a_op = after_map.get(key)
        ref = a_op or b_op
        assert ref is not None

        b_ms = (
            (b_op.exec_time_ms.max_val or b_op.exec_time_ms.avg_val or 0.0)
            if b_op is not None
            else None
        )
        a_ms = (
            (a_op.exec_time_ms.max_val or a_op.exec_time_ms.avg_val or 0.0)
            if a_op is not None
            else None
        )
        b_mem = (
            (b_op.peak_mem_bytes.max_val or b_op.peak_mem_bytes.avg_val)
            if b_op is not None
            else None
        )
        a_mem = (
            (a_op.peak_mem_bytes.max_val or a_op.peak_mem_bytes.avg_val)
            if a_op is not None
            else None
        )
        b_skew = max(b_op.time_skew_ratio, b_op.row_skew_ratio) if b_op is not None else None
        a_skew = max(a_op.time_skew_ratio, a_op.row_skew_ratio) if a_op is not None else None

        delta_ms: float | None = None
        delta_pct: float | None = None
        if b_ms is None:
            status = "added"
        elif a_ms is None:
            status = "removed"
        else:
            delta_ms = a_ms - b_ms
            delta_pct = (delta_ms / b_ms * 100.0) if b_ms > 0 else None
            if delta_ms <= -10.0 and delta_pct is not None and delta_pct <= -5.0:
                status = "improved"
            elif delta_ms >= 10.0 and (delta_pct is None or delta_pct >= 5.0):
                status = "regressed"
            else:
                status = "unchanged"

        operator_diffs.append(
            OperatorDiff(
                key=key, name=ref.name, operator_id=ref.operator_id, fragment=ref.fragment,
                table_name=ref.table_name, before_ms=b_ms, after_ms=a_ms, delta_ms=delta_ms,
                delta_pct=delta_pct, before_mem_bytes=b_mem, after_mem_bytes=a_mem,
                before_skew=b_skew, after_skew=a_skew, status=status,
            )
        )

    if not comparable:
        delta_total = None
        speedup = None
        resolved: list[ProfileFinding] = []
        new: list[ProfileFinding] = []
        persisting: list[ProfileFinding] = []
    else:
        before_finding_keys = {(f.rule_id, f.operator, f.fragment): f for f in before_rep.findings}
        after_finding_keys = {(f.rule_id, f.operator, f.fragment): f for f in after_rep.findings}

        resolved = [f for k, f in before_finding_keys.items() if k not in after_finding_keys]
        new = [f for k, f in after_finding_keys.items() if k not in before_finding_keys]
        persisting = [f for k, f in after_finding_keys.items() if k in before_finding_keys]

    return ProfileDiffReport(
        before_query_id=before_rep.query_id, after_query_id=after_rep.query_id,
        engine=after_rep.engine or before_rep.engine, before_total_ms=before_total,
        after_total_ms=after_total, delta_total_ms=delta_total, speedup_ratio=speedup,
        comparable=comparable, comparability_warnings=warnings,
        before_coverage=before_rep.coverage_dict(), after_coverage=after_rep.coverage_dict(),
        resolved_findings=resolved, new_findings=new, persisting_findings=persisting,
        operator_diffs=operator_diffs,
    )
