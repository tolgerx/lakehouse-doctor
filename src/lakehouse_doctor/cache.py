"""In-memory file parse cache and diagnostic baseline helpers."""

from __future__ import annotations

import hashlib
import json
from collections import Counter, OrderedDict
from pathlib import Path
from typing import Any

from .models import Diagnostic, ParsedStatement

_MAX_CACHED_FILES = 2048
_PARSE_CACHE: OrderedDict[tuple[str, str, int, int, str], list[ParsedStatement]] = OrderedDict()


def get_cached_file_statements(
    path: Path,
    rel_path: str,
    dialect: str,
) -> list[ParsedStatement] | None:
    """Return cached parsed statements for `path` if `(rel_path, mtime_ns, size, dialect)` match."""
    try:
        st = path.stat()
    except OSError:
        return None
    key = (path.resolve().as_posix(), rel_path, st.st_mtime_ns, st.st_size, dialect)
    cached = _PARSE_CACHE.get(key)
    if cached is not None:
        _PARSE_CACHE.move_to_end(key)
    return cached


def put_cached_file_statements(
    path: Path,
    rel_path: str,
    dialect: str,
    statements: list[ParsedStatement],
) -> None:
    """Store parsed statements for `path` in the bounded in-memory LRU cache."""
    try:
        st = path.stat()
    except OSError:
        return
    key = (path.resolve().as_posix(), rel_path, st.st_mtime_ns, st.st_size, dialect)
    _PARSE_CACHE[key] = statements
    _PARSE_CACHE.move_to_end(key)
    while len(_PARSE_CACHE) > _MAX_CACHED_FILES:
        _PARSE_CACHE.popitem(last=False)


def clear_parse_cache() -> None:
    """Clear the process-wide SQL file parse cache (used primarily in tests)."""
    _PARSE_CACHE.clear()


def diagnostic_fingerprint(diag: Diagnostic) -> str:
    """Return a stable line-number-independent fingerprint for baseline comparisons."""
    norm_snippet = " ".join(diag.sql_snippet.split())
    raw = json.dumps(
        (
            diag.rule_id.upper(),
            diag.file_path,
            norm_snippet,
            " ".join(diag.message.split()),
            *(" ".join(part.split()) for part in diag.baseline_context),
        ),
        ensure_ascii=False,
    ).encode()
    return hashlib.sha256(raw).hexdigest()[:16]


def load_baseline(path: Path) -> tuple[int, Counter[str]]:
    """Load baseline diagnostic fingerprint multiset from JSON file."""
    data: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    version = data.get("version", 1) if isinstance(data, dict) else None
    fps = data.get("fingerprints") if isinstance(data, dict) else None
    if (
        version not in (1, 2)
        or not isinstance(fps, list)
        or not all(isinstance(item, str) for item in fps)
    ):
        raise ValueError(f"Invalid baseline file format: '{path}'")
    return version, Counter(fps)


def write_baseline(path: Path, diagnostics: list[Diagnostic]) -> None:
    """Write baseline diagnostic fingerprints deterministically to `path`."""
    fps = sorted(diagnostic_fingerprint(d) for d in diagnostics)
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 2,
        "count": len(fps),
        "fingerprints": fps,
    }
    path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


def filter_with_baseline(
    diagnostics: list[Diagnostic],
    baseline: Counter[str] | set[str],
) -> tuple[list[Diagnostic], int]:
    """Filter out diagnostics matching `baseline` by multiset count, returning `(remaining, filtered_count)`."""
    budget: Counter[str] = Counter(baseline)
    remaining: list[Diagnostic] = []
    filtered_count = 0
    for diag in diagnostics:
        fp = diagnostic_fingerprint(diag)
        if budget[fp] > 0:
            budget[fp] -= 1
            filtered_count += 1
        else:
            remaining.append(diag)
    return remaining, filtered_count
