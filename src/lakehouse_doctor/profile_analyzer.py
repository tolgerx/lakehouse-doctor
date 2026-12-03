"""Doris and StarRocks Query Profile parser, bottleneck detector, and skew analyzer."""

from __future__ import annotations

import re
from collections.abc import Callable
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

if TYPE_CHECKING:
    from .config import DoctorConfig

_DURATION_TOKEN_RE = re.compile(
    r"(\d+(?:\.\d+)?)\s*(ns|us|ms|sec|min|hr|s|m|h)(?![A-Za-z])",
    re.IGNORECASE,
)
_BYTES_RE = re.compile(r"(\d+(?:\.\d+)?)\s*(TB|GB|MB|KB|B)\b", re.IGNORECASE)
_PAREN_INT_RE = re.compile(r"\((\d+)\)")
_COUNT_RE = re.compile(r"(\d+(?:\.\d+)?)\s*([KMBT])?\b", re.IGNORECASE)

_MERGED_SECTION_RE = re.compile(r"^\s*MergedProfile\s*:", re.IGNORECASE | re.MULTILINE)
_EXEC_SECTION_START_RE = re.compile(
    r"^\s*(?:Execution\s+Profile(?:\s+\S+)?|Instance\s+[0-9a-f-]+)\s*:",
    re.IGNORECASE,
)
_SECTION_SUBHEADER_RE = re.compile(
    r"^\s*(?:Query\s+Profile|Query|Summary|MergedProfile|Execution\s+Profile(?:\s+\S+)?|Execution|"
    r"CommonCounters|CustomCounters|CommonMetrics|UniqueMetrics|RuntimeFilters|OlapScanner|WaitForDependency)\s*:?\s*$",
    re.IGNORECASE,
)
_FRAGMENT_RE = re.compile(r"^\s*(Fragment\s+\d+)\s*:?\s*$", re.IGNORECASE)
_PIPELINE_RE = re.compile(
    r"^\s*(Pipeline(?:\s+\d+)?)\s*(?:\(([^)]*)\))?\s*:?\s*$",
    re.IGNORECASE,
)
_OPERATOR_HEADER_RE = re.compile(
    r"^\s*([A-Za-z][A-Za-z0-9_]*)\s*((?:\([^)]*\)\s*)*):\s*(?:\(([^)]*)\))?\s*$"
)
_KNOWN_OP_PREFIXES = (
    "OLAP_SCAN",
    "CONNECTOR_SCAN",
    "HASH_JOIN",
    "NESTLOOP_JOIN",
    "AGGREGATION",
    "AGGREGATE",
    "STREAMING_AGGREGATION",
    "EXCHANGE",
    "SORT",
    "TOP_N",
    "ANALYTIC",
    "RESULT_SINK",
    "DATA_STREAM_SINK",
    "EXCHANGE_SINK",
    "OLAP_TABLE_SINK",
    "PROJECT",
    "LIMIT",
    "UNION",
    "ASSERT_NUM_ROWS",
    "VOLAPSCAN",
    "VHASHJOIN",
    "VAGGREGATION",
    "VEXCHANGE",
    "VSORT",
)
_KV_METRIC_RE = re.compile(r"^\s*(?:-\s*)?([A-Za-z0-9_ \[\]/.-]+?)\s*:\s*(.+?)\s*$")
_STARROCKS_HINT_RE = re.compile(
    r"\b(OperatorTotalTime|OperatorPeakMemoryUsage|PullRowNum|RawRowsRead|plan_node_id|dop=|__MAX_OF_)\b"
)


def parse_duration_ms(text: str) -> float | None:
    """Parse compound durations like `14s820ms`, `1s120ms`, `950.000ms`, `1m30s` into ms."""
    matches = _DURATION_TOKEN_RE.findall(text)
    if not matches:
        return None
    multipliers = {
        "ns": 1e-6,
        "us": 1e-3,
        "ms": 1.0,
        "s": 1000.0,
        "sec": 1000.0,
        "m": 60_000.0,
        "min": 60_000.0,
        "h": 3_600_000.0,
        "hr": 3_600_000.0,
    }
    total = 0.0
    for num_str, unit in matches:
        total += float(num_str) * multipliers[unit.lower()]
    return total


def parse_bytes(text: str) -> float | None:
    """Parse byte quantities like `2.85 GB`, `409.60 MB`, `512.00 KB` into bytes."""
    match = _BYTES_RE.search(text)
    if not match:
        return None
    val = float(match.group(1))
    unit = match.group(2).upper()
    scale = {
        "B": 1.0,
        "KB": 1024.0,
        "MB": 1024.0**2,
        "GB": 1024.0**3,
        "TB": 1024.0**4,
    }[unit]
    return val * scale


def parse_count(text: str) -> float | None:
    """Parse row/item counts like `84.50M (84500000)`, `750.00K`, `1200`."""
    paren = _PAREN_INT_RE.search(text)
    if paren:
        return float(paren.group(1))
    match = _COUNT_RE.search(text.strip())
    if not match:
        return None
    val = float(match.group(1))
    suffix = (match.group(2) or "").upper()
    scale = {"": 1.0, "K": 1e3, "M": 1e6, "B": 1e9, "T": 1e12}[suffix]
    return val * scale


def parse_metric_stats(raw: str, value_parser: Callable[[str], float | None]) -> MetricStats:
    """Parse Doris (`avg ..., max ..., min ...`) or StarRocks (`val [min=..., max=...]`) stats."""
    stats = MetricStats()
    bracket_match = re.match(r"^\s*([^\[]+?)\s*\[([^\]]+)\]\s*$", raw)
    if bracket_match:
        lead_val = value_parser(bracket_match.group(1))
        stats.avg_val = lead_val
        inner = bracket_match.group(2)
        for key_name in ("min", "max", "avg", "sum"):
            m = re.search(rf"\b{key_name}\s*=\s*([^,\]]+)", inner, re.IGNORECASE)
            if m:
                parsed = value_parser(m.group(1))
                setattr(stats, f"{key_name}_val" if key_name != "sum" else "sum_val", parsed)
        if stats.max_val is None:
            stats.max_val = lead_val
        if stats.min_val is None:
            stats.min_val = lead_val
        return stats

    found_labeled = False
    for label, attr in (
        ("sum", "sum_val"),
        ("avg", "avg_val"),
        ("max", "max_val"),
        ("min", "min_val"),
    ):
        m = re.search(rf"\b{label}\s+([^,]+)", raw, re.IGNORECASE)
        if m:
            parsed = value_parser(m.group(1))
            if parsed is not None:
                setattr(stats, attr, parsed)
                found_labeled = True

    if found_labeled:
        return stats

    single = value_parser(raw)
    if single is not None:
        stats.sum_val = single
        stats.avg_val = single
        stats.max_val = single
        stats.min_val = single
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
    cur_peak = target.max_val or target.avg_val or target.sum_val or 0.0
    new_peak = new_stats.max_val or new_stats.avg_val or new_stats.sum_val or 0.0
    if new_peak >= cur_peak:
        target.sum_val = new_stats.sum_val if new_stats.sum_val is not None else target.sum_val
        target.avg_val = new_stats.avg_val if new_stats.avg_val is not None else target.avg_val
        target.max_val = new_stats.max_val if new_stats.max_val is not None else target.max_val
        target.min_val = new_stats.min_val if new_stats.min_val is not None else target.min_val


_MEM_METRIC_KEYS = {
    "peakmemoryusage",
    "operatorpeakmemoryusage",
    "memoryusage",
    "hashtablememoryusage",
    "aggmemoryusage",
    "joinbuildmemoryusage",
    "sortmemoryusage",
    "peakrevokablememorybytes",
    "peakmemorybytes",
    "memorybytes",
    "peakbuffermemoryusage",
    "bufferpoolmemoryusage",
    "peakallocatedmemorybytes",
    "memusage",
    "maxmemoryusage",
}

_KNOWN_AUX_METRIC_KEYS = {
    "operatorcputime",
    "cputime",
    "networktime",
    "scanbytes",
    "compressedbytesread",
    "uncompressedbytesread",
    "bytesread",
    "outputbytes",
    "inputbytes",
    "bytessent",
    "bytesreceived",
    "bytespass",
    "pushchunknum",
    "pullchunknum",
    "hashtablecapacity",
    "hashtablebuckets",
    "predicatefilteredrows",
    "chunkread",
    "chunkreturned",
}


def _is_operator_header(name: str, tags: list[str]) -> bool:
    upper = name.upper()
    if "OPERATOR" in upper:
        return True
    if any(upper.startswith(p) for p in _KNOWN_OP_PREFIXES):
        return True
    joined = " ".join(tags).lower()
    return any(tok in joined for tok in ("id=", "plan_node_id=", "nereids_id=", "dest_id="))


def parse_profile(text: str) -> ProfileReport:
    """Parse a Doris (including PipelineX MergedProfile) or StarRocks 3.x Query Profile."""
    engine = "starrocks" if _STARROCKS_HINT_RE.search(text) else "doris"
    report = ProfileReport(engine=engine, raw_char_count=len(text))

    has_merged = bool(_MERGED_SECTION_RE.search(text))
    recognized = bool(
        has_merged
        or re.search(
            r"^\s*(?:Query\s+Profile|Summary|Execution\s+Profile)\s*:",
            text,
            re.IGNORECASE | re.MULTILINE,
        )
    )
    in_merged = False

    cur_fragment = ""
    cur_pipeline = ""
    cur_instances = 1
    cur_op: OperatorNode | None = None

    for line in text.splitlines():
        if has_merged:
            if _MERGED_SECTION_RE.match(line):
                in_merged = True
                cur_op = None
                continue
            if in_merged and _EXEC_SECTION_START_RE.match(line):
                break

        frag_m = _FRAGMENT_RE.match(line)
        if frag_m:
            cur_fragment = frag_m.group(1)
            cur_pipeline = ""
            cur_instances = 1
            cur_op = None
            continue

        pipe_m = _PIPELINE_RE.match(line)
        if pipe_m:
            cur_pipeline = pipe_m.group(1)
            meta = pipe_m.group(2) or ""
            inst_m = re.search(r"(?:instance_num|dop)\s*=\s*(\d+)", meta, re.IGNORECASE)
            cur_instances = int(inst_m.group(1)) if inst_m else 1
            cur_op = None
            continue

        if _SECTION_SUBHEADER_RE.match(line):
            continue

        op_m = _OPERATOR_HEADER_RE.match(line)
        if op_m:
            raw_name = op_m.group(1)
            tags = re.findall(r"\(([^)]*)\)", op_m.group(2) or "")
            trailing_meta = op_m.group(3) or ""
            if _is_operator_header(raw_name, tags):
                recognized = True
                op_id, dist, tbl_name = _extract_paren_tags(tags)
                cur_op = OperatorNode(
                    name=raw_name.upper(),
                    operator_id=op_id,
                    fragment=cur_fragment or "Fragment 0",
                    pipeline=cur_pipeline or "Pipeline 0",
                    instance_num=cur_instances,
                    distribution=dist,
                    table_name=tbl_name,
                )
                if trailing_meta:
                    active_m = re.search(r"\bActive\s*:\s*([^,)]+)", trailing_meta, re.IGNORECASE)
                    if active_m:
                        active_ms = parse_duration_ms(active_m.group(1))
                        if active_ms is not None:
                            cur_op.exec_time_ms = MetricStats(
                                sum_val=active_ms,
                                avg_val=active_ms,
                                max_val=active_ms,
                                min_val=active_ms,
                            )
                report.operators.append(cur_op)
                continue

        kv_m = _KV_METRIC_RE.match(line)
        if not kv_m:
            continue

        key = kv_m.group(1).strip()
        val = kv_m.group(2).strip()
        low_key = key.lower()

        if cur_op is None:
            if low_key == "query id":
                report.query_id = val
                recognized = True
            elif low_key in {"total", "total time"}:
                report.total_time_ms = parse_duration_ms(val) or 0.0
                recognized = True
            elif low_key == "execution time":
                report.execution_time_ms = parse_duration_ms(val) or 0.0
                recognized = True
            elif low_key == "sql statement":
                report.sql_statement = val
                recognized = True
            continue

        cur_op.raw_metrics[key] = val
        report.metric_lines_total += 1
        matched_metric = True

        # Timing counters
        if low_key in {"exectime", "operatortotaltime", "totaltime"}:
            cur_op.exec_time_ms = parse_metric_stats(val, parse_duration_ms)
        elif low_key in {"__max_of_operatortotaltime", "__max_of_exectime"}:
            parsed = parse_duration_ms(val)
            if parsed is not None:
                cur_op.exec_time_ms.max_val = parsed
        elif low_key in {"__min_of_operatortotaltime", "__min_of_exectime"}:
            parsed = parse_duration_ms(val)
            if parsed is not None:
                cur_op.exec_time_ms.min_val = parsed
        elif low_key.startswith("waitfordependency") or low_key == "waitforruntimefilter":
            wait_stats = parse_metric_stats(val, parse_duration_ms)
            cur_w = cur_op.wait_time_ms.max_val or cur_op.wait_time_ms.avg_val or 0.0
            new_w = wait_stats.max_val or wait_stats.avg_val or 0.0
            if new_w >= cur_w:
                cur_op.wait_time_ms = wait_stats

        # Row counters
        elif low_key in {"buildrows", "buildrownum", "hashtablebuildrows"}:
            cur_op.build_rows = parse_metric_stats(val, parse_count)
        elif low_key in {"proberows", "proberownum"}:
            stats = parse_metric_stats(val, parse_count)
            cur_op.probe_rows = stats
            cur_val = cur_op.rows_read.sum_val or cur_op.rows_read.max_val or 0.0
            new_val = stats.sum_val or stats.max_val or 0.0
            if new_val >= cur_val:
                cur_op.rows_read = stats
        elif low_key in {"rowsread", "rawrowsread", "pushrownum"}:
            stats = parse_metric_stats(val, parse_count)
            cur_val = cur_op.rows_read.sum_val or cur_op.rows_read.max_val or 0.0
            new_val = stats.sum_val or stats.max_val or 0.0
            if new_val >= cur_val:
                cur_op.rows_read = stats
        elif low_key in {"rowsinput", "inputrownum", "aggrinputrows"}:
            cur_op.input_rows = parse_metric_stats(val, parse_count)
        elif low_key in {"__max_of_rawrowsread", "__max_of_rowsread", "__max_of_pushrownum"}:
            parsed = parse_count(val)
            if parsed is not None:
                cur_op.rows_read.max_val = max(cur_op.rows_read.max_val or 0.0, parsed)
        elif low_key in {"__min_of_rawrowsread", "__min_of_rowsread", "__min_of_pushrownum"}:
            parsed = parse_count(val)
            if parsed is not None:
                cur_op.rows_read.min_val = parsed
        elif low_key in {"rowsreturned", "rowsproduced", "pullrownum"}:
            cur_op.rows_returned = parse_metric_stats(val, parse_count)
        elif low_key in {"__max_of_pullrownum", "__max_of_rowsproduced"}:
            parsed = parse_count(val)
            if parsed is not None:
                cur_op.rows_returned.max_val = max(cur_op.rows_returned.max_val or 0.0, parsed)
        elif low_key in {"__min_of_pullrownum", "__min_of_rowsproduced"}:
            parsed = parse_count(val)
            if parsed is not None:
                cur_op.rows_returned.min_val = parsed

        # Memory & spill counters
        elif low_key in _MEM_METRIC_KEYS:
            _merge_mem_stats(cur_op.peak_mem_bytes, parse_metric_stats(val, parse_bytes))
        elif low_key.startswith("__max_of_") and ("memory" in low_key or "mem" in low_key):
            parsed = parse_bytes(val)
            if parsed is not None:
                cur_op.peak_mem_bytes.max_val = max(cur_op.peak_mem_bytes.max_val or 0.0, parsed)
        elif low_key.startswith("__min_of_") and ("memory" in low_key or "mem" in low_key):
            parsed = parse_bytes(val)
            if parsed is not None:
                cur_op.peak_mem_bytes.min_val = parsed
        elif "spill" in low_key and "bytes" in low_key:
            sp = parse_bytes(val)
            if sp:
                cur_op.spill_bytes += sp
        elif low_key in {"spillwritetime", "spilltime"}:
            st = parse_duration_ms(val)
            if st:
                cur_op.spill_time_ms += st
        elif low_key in {"tabletnum", "tabletsnum"}:
            cnt = parse_count(val)
            if cnt is not None:
                cur_op.tablets_num = int(cnt)

        # Auxiliary StarRocks 3.x / Doris runtime counters (tracked for metric coverage ratio)
        elif low_key in _KNOWN_AUX_METRIC_KEYS or low_key.startswith(
            ("__max_of_", "__min_of_", "runtimefilter", "waitfor")
        ):
            pass

        # Metadata enrichment from UniqueMetrics / CustomCounters
        elif low_key in {"table", "tablename", "table_name"} and not cur_op.table_name:
            cur_op.table_name = val.strip('`" ')
        elif low_key in {"distributionmode", "joindistribution"} and not cur_op.distribution:
            upper_val = val.strip().upper()
            if upper_val in {"BROADCAST", "SHUFFLE", "BUCKET_SHUFFLE", "COLOCATE", "PARTITIONED"}:
                cur_op.distribution = upper_val
        else:
            matched_metric = False

        if matched_metric:
            report.metric_lines_parsed += 1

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
    total_op_ms = sum(
        (op.exec_time_ms.max_val or op.exec_time_ms.avg_val or 0.0) for op in report.operators
    )
    if report.execution_time_ms == 0.0 and report.total_time_ms > 0.0:
        report.execution_time_ms = report.total_time_ms

    for op in report.operators:
        op_time = op.exec_time_ms.max_val or op.exec_time_ms.avg_val or 0.0
        op.time_share_pct = (op_time / total_op_ms * 100.0) if total_op_ms > 0 else 0.0

        if op.exec_time_ms.max_val and op.exec_time_ms.avg_val and op.exec_time_ms.avg_val > 0:
            op.time_skew_ratio = op.exec_time_ms.max_val / op.exec_time_ms.avg_val

        if op.rows_read.max_val and op.rows_read.avg_val and op.rows_read.avg_val > 0:
            op.row_skew_ratio = op.rows_read.max_val / op.rows_read.avg_val
        elif op.rows_returned.max_val and op.rows_returned.avg_val and op.rows_returned.avg_val > 0:
            op.row_skew_ratio = op.rows_returned.max_val / op.rows_returned.avg_val

        read_total = op.rows_read.sum_val or op.rows_read.avg_val
        ret_total = op.rows_returned.sum_val or op.rows_returned.avg_val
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
    text: str,
    config: DoctorConfig | None = None,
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
        max_ms = op.exec_time_ms.max_val or op.exec_time_ms.avg_val or 0.0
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
                    rule_id="LP001",
                    severity=sev,
                    title="Severe instance data skew",
                    operator=op_label,
                    fragment=op.fragment,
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
                    rule_id="LP002",
                    severity=sev,
                    title="Dominant execution bottleneck operator",
                    operator=op_label,
                    fragment=op.fragment,
                    message=(
                        f"Operator `{op_label}` accounts for {op.time_share_pct:.1f}% of operator max time "
                        f"(max={max_ms:.0f}ms)."
                    ),
                    suggestion=_bottleneck_advice(op),
                )
            )

        # LP003: Low scan filter efficiency
        read_total = op.rows_read.sum_val or op.rows_read.avg_val or 0.0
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
                    rule_id="LP003",
                    severity=Severity.WARNING,
                    title="Heavy scan with low filter selectivity",
                    operator=op_label,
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

        # LP004: Broadcast join memory / row explosion
        peak_max = op.peak_mem_bytes.max_val or op.peak_mem_bytes.avg_val or 0.0
        if (
            "JOIN" in op.name
            and op.distribution == "BROADCAST"
            and (peak_max >= 512.0 * mb or read_total >= 5_000_000)
        ):
            sev = Severity.CRITICAL if peak_max >= 1.0 * gb else Severity.WARNING
            findings.append(
                ProfileFinding(
                    rule_id="LP004",
                    severity=sev,
                    title="Heavy BROADCAST join memory/fan-out risk",
                    operator=op_label,
                    fragment=op.fragment,
                    message=(
                        f"BROADCAST join `{op_label}` reached {peak_max / gb:.2f} GB peak memory "
                        f"and processed {read_total / 1e6:.1f}M probe/read rows."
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
                    rule_id="LP005",
                    severity=sev,
                    title="High operator memory consumption",
                    operator=op_label,
                    fragment=op.fragment,
                    message=(
                        f"Operator `{op_label}` peaked at {peak_max / gb:.2f} GB memory{spill_msg}."
                    ),
                    suggestion=(
                        "Prune unused columns early, switch broadcast joins to shuffle/colocate, or increase query mem_limit."
                    ),
                )
            )

        # LP006: Heavy network exchange
        bytes_sent = (
            parse_bytes(op.raw_metrics.get("BytesSent", ""))
            or parse_bytes(op.raw_metrics.get("TotalBytesSent", ""))
            or 0.0
        )
        if "EXCHANGE" in op.name and (op.time_share_pct >= 25.0 or bytes_sent >= 1.0 * gb):
            findings.append(
                ProfileFinding(
                    rule_id="LP006",
                    severity=Severity.WARNING,
                    title="Heavy network shuffle / exchange traffic",
                    operator=op_label,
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
        wait_max = op.wait_time_ms.max_val or op.wait_time_ms.avg_val or 0.0
        if wait_max >= wait_stall_ms and wait_max > 2.0 * max_ms:
            sev = (
                Severity.CRITICAL
                if wait_max >= max(5000.0, wait_stall_ms * 1.5)
                else Severity.WARNING
            )
            findings.append(
                ProfileFinding(
                    rule_id="LP007",
                    severity=sev,
                    title="High pipeline dependency / runtime filter wait",
                    operator=op_label,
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
        build_total = op.build_rows.sum_val or op.build_rows.avg_val or 0.0
        probe_total = op.probe_rows.sum_val or op.probe_rows.avg_val or 0.0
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
                    rule_id="LP008",
                    severity=sev,
                    title="Inverted Hash Join build/probe side",
                    operator=op_label,
                    fragment=op.fragment,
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
        in_total = op.input_rows.sum_val or op.input_rows.avg_val or 0.0
        out_total = op.rows_returned.sum_val or op.rows_returned.avg_val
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
                    rule_id="LP009",
                    severity=sev,
                    title="Low pre-aggregation reduction ratio",
                    operator=op_label,
                    fragment=op.fragment,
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


def diff_profiles(
    before_text: str,
    after_text: str,
    config: DoctorConfig | None = None,
) -> ProfileDiffReport:
    """Compare two Query Profiles (before vs after tuning) at total, finding, and operator level."""
    before_rep = analyze_profile(before_text, config=config)
    after_rep = analyze_profile(after_text, config=config)

    before_total = before_rep.total_time_ms or before_rep.execution_time_ms
    after_total = after_rep.total_time_ms or after_rep.execution_time_ms
    delta_total = after_total - before_total
    speedup = round(before_total / after_total, 2) if after_total > 0 else None

    before_keyed = _operator_match_keys(before_rep.operators)
    after_keyed = _operator_match_keys(after_rep.operators)
    before_map = dict(before_keyed)
    after_map = dict(after_keyed)

    ordered_keys = [k for k, _ in before_keyed]
    for k, _ in after_keyed:
        if k not in before_map:
            ordered_keys.append(k)

    operator_diffs: list[OperatorDiff] = []
    for key in ordered_keys:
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
            elif delta_ms >= 10.0 and delta_pct is not None and delta_pct >= 5.0:
                status = "regressed"
            else:
                status = "unchanged"

        operator_diffs.append(
            OperatorDiff(
                key=key,
                name=ref.name,
                operator_id=ref.operator_id,
                fragment=ref.fragment,
                table_name=ref.table_name,
                before_ms=b_ms,
                after_ms=a_ms,
                delta_ms=delta_ms,
                delta_pct=delta_pct,
                before_mem_bytes=b_mem,
                after_mem_bytes=a_mem,
                before_skew=b_skew,
                after_skew=a_skew,
                status=status,
            )
        )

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

    b_sql = " ".join(before_rep.sql_statement.split()).lower() if before_rep.sql_statement else ""
    a_sql = " ".join(after_rep.sql_statement.split()).lower() if after_rep.sql_statement else ""
    if b_sql and a_sql and b_sql != a_sql:
        warnings.append(
            "SQL statements in baseline and tuned profiles differ; verify queries are comparable."
        )

    if not comparable:
        delta_total = None
        speedup = None
        operator_diffs = []
        resolved: list[ProfileFinding] = []
        new: list[ProfileFinding] = []
        persisting: list[ProfileFinding] = []
    else:
        before_finding_keys = {(f.rule_id, f.operator): f for f in before_rep.findings}
        after_finding_keys = {(f.rule_id, f.operator): f for f in after_rep.findings}

        resolved = [f for k, f in before_finding_keys.items() if k not in after_finding_keys]
        new = [f for k, f in after_finding_keys.items() if k not in before_finding_keys]
        persisting = [f for k, f in after_finding_keys.items() if k in before_finding_keys]

    return ProfileDiffReport(
        before_query_id=before_rep.query_id,
        after_query_id=after_rep.query_id,
        engine=after_rep.engine or before_rep.engine,
        before_total_ms=before_total,
        after_total_ms=after_total,
        delta_total_ms=delta_total,
        speedup_ratio=speedup,
        comparable=comparable,
        comparability_warnings=warnings,
        before_coverage=before_rep.coverage_dict(),
        after_coverage=after_rep.coverage_dict(),
        resolved_findings=resolved,
        new_findings=new,
        persisting_findings=persisting,
        operator_diffs=operator_diffs,
    )
