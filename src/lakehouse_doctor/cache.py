"""File parse caches and diagnostic baseline helpers."""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import pickle
import sys
import tempfile
import uuid
import zlib
from collections import Counter, OrderedDict
from contextlib import suppress
from enum import Enum
from pathlib import Path
from threading import Lock
from typing import Any

import sqlglot
from sqlglot import exp, serde

from . import __version__
from .models import ColumnInfo, Diagnostic, ParsedStatement, StatementAstIndex, TableSchema
from .suppressions import SuppressionMap

_MAX_CACHED_FILES = 2048
_DISK_SLOTS = 4096
_MAX_PICKLE_BYTES = 4 * 1024 * 1024
_MAX_BUNDLE_BYTES = 16 * 1024 * 1024
_MAX_UNCOMPRESSED_BUNDLE_BYTES = 512 * 1024 * 1024
_MAX_COMPRESSED_BUNDLE_BYTES = _MAX_UNCOMPRESSED_BUNDLE_BYTES + 1024 * 1024
_MANIFEST_BYTES = 21  # Kind byte, 16-byte generation ID, and 4-byte shard count.
# Bump the revision when parse semantics change without a package release.
_PARSE_REVISION = 2
_DISK_PREFIX = "lh-parse-v1-"
_LEGACY_BUNDLE_PREFIX = "lh-bundle-v1-"
_BUNDLE_PREFIX = "lh-bundle-v2-"
_LOGGER = logging.getLogger(__name__)
_CACHE_ERRORS = (OSError, pickle.PickleError, EOFError, RecursionError, zlib.error)
_CACHE_LOCK = Lock()
_BLOCKED_DISK_READS: set[Path] = set()
_ParseKey = tuple[str, str, int, int, str, str, str]
_Bundle = dict[tuple[str, str], tuple[_ParseKey, list[ParsedStatement]]]
_PARSE_CACHE: OrderedDict[tuple[str, str], tuple[_ParseKey, list[ParsedStatement]]] = OrderedDict()
_loaded_bundle: tuple[tuple[Path, int, int, int], _Bundle] | None = None
_PICKLE_CLASSES = {
    (cls.__module__, cls.__name__): cls
    for cls in (ParsedStatement, SuppressionMap, ColumnInfo, TableSchema, StatementAstIndex)
}


def _expression_type(module: str, name: str) -> type | None:
    if module == "sqlglot.expressions" or module.startswith("sqlglot.expressions."):
        cls = sys.modules.get(module)
        for part in name.split("."):
            cls = getattr(cls, part, None)
        if isinstance(cls, type) and issubclass(cls, (exp.Expression, Enum)):
            return cls
    return None


def _load_expression(payload: list[dict[str, Any]]) -> exp.Expression:
    # SQLGlot pickles via serde.load, which resolves and calls classes by name.
    # Validate those names before handing it data from the cache directory.
    pending = [payload]
    while pending:
        for node in pending.pop():
            name = node.get("c")
            if name is not None and name != serde.DATA_TYPE:
                module, _, cls = name.rpartition(".")
                if _expression_type(module or "sqlglot.expressions", cls) is None:
                    raise pickle.UnpicklingError(f"Unsupported SQLGlot cache type: {name}")
            if nested := node.get("t"):
                pending.append(nested)
    return serde.load(payload)


class _ParseUnpickler(pickle.Unpickler):
    def find_class(self, module: str, name: str) -> Any:
        # The cache may be in a shared temp directory. Only load known parse result types.
        if cls := _PICKLE_CLASSES.get((module, name)):
            return cls
        if (module, name) == ("sqlglot.serde", "load"):
            return _load_expression
        if cls := _expression_type(module, name):
            return cls
        raise pickle.UnpicklingError(f"Unsupported parse cache type: {module}.{name}")


def parse_cache_enabled() -> bool:
    return os.environ.get("LH_DOCTOR_NO_CACHE") != "1"


def _cache_dir() -> Path:
    configured = os.environ.get("LH_DOCTOR_CACHE_DIR")
    return Path(configured) if configured else Path(tempfile.gettempdir()) / "lakehouse-doctor-cache"


def _parse_key(
    path: Path, rel_path: str, dialect: str, stat_sig: tuple[int, int] | None
) -> _ParseKey:
    if stat_sig is None:
        st = path.stat()
        stat_sig = (st.st_mtime_ns, st.st_size)
    abs_path = os.path.abspath(path).replace("\\", "/")
    return (abs_path, rel_path, *stat_sig, dialect, __version__, sqlglot.__version__)


def _disk_entry(key: _ParseKey, file_key: tuple[str, str]) -> tuple[Path, bytes]:
    # Fixed slots bound disk usage without a directory scan on writes. A collision evicts
    # the previous entry, and the full key digest distinguishes a hit from a collision.
    group_hash = hashlib.sha256(repr(file_key).encode()).digest()
    slot = int.from_bytes(group_hash[:4], "big") % _DISK_SLOTS
    digest = hashlib.sha256(repr((_PARSE_REVISION, key)).encode()).digest()
    return _cache_dir() / f"{_DISK_PREFIX}{slot:04x}.pkl", digest


def _read_entry_data(entry: Path, digest: bytes, limit: int) -> bytes | None:
    if entry.parent in _BLOCKED_DISK_READS:
        return None
    with entry.open("rb") as stream:
        if stream.read(32) != digest:
            return None
        checksum = stream.read(32)
        data = stream.read(limit + 1)
    if len(data) <= limit and hashlib.sha256(data).digest() == checksum:
        return data
    return None


def _write_entry_data(entry: Path, digest: bytes, data: bytes) -> None:
    entry.parent.mkdir(parents=True, exist_ok=True)
    temp_path = None
    try:
        with tempfile.NamedTemporaryFile(dir=entry.parent, suffix=".tmp", delete=False) as stream:
            temp_path = Path(stream.name)
            stream.write(digest + hashlib.sha256(data).digest())
            stream.write(data)
        temp_path.replace(entry)
        temp_path = None
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _valid_statements(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(s, ParsedStatement) for s in value)


def _remember(
    file_key: tuple[str, str], key: _ParseKey, statements: list[ParsedStatement]
) -> None:
    _PARSE_CACHE[file_key] = (key, statements)
    _PARSE_CACHE.move_to_end(file_key)
    if len(_PARSE_CACHE) > _MAX_CACHED_FILES:
        _PARSE_CACHE.popitem(last=False)


def get_cached_file_statements(
    path: Path, rel_path: str, dialect: str, *,
    stat_sig: tuple[int, int] | None = None, persist_disk: bool = True,
) -> list[ParsedStatement] | None:
    """Return cached parsed statements for a matching file signature and parser version."""
    if not parse_cache_enabled():
        return None
    try:
        with _CACHE_LOCK:
            key = _parse_key(path, rel_path, dialect, stat_sig)
            file_key = (key[0], dialect)
            cached = _PARSE_CACHE.get(file_key)
            if cached is not None and cached[0] == key:
                _PARSE_CACHE.move_to_end(file_key)
                return cached[1]
            if persist_disk:
                entry, digest = _disk_entry(key, file_key)
                if data := _read_entry_data(entry, digest, _MAX_PICKLE_BYTES):
                    statements = _ParseUnpickler(io.BytesIO(data)).load()
                    if _valid_statements(statements):
                        _remember(file_key, key, statements)
                        return statements
    except _CACHE_ERRORS:
        return None
    except Exception:
        _LOGGER.warning("Could not read parse cache for %s", path, exc_info=True)
    return None


def put_cached_file_statements(
    path: Path, rel_path: str, dialect: str, statements: list[ParsedStatement], *,
    stat_sig: tuple[int, int] | None = None, persist_disk: bool = True,
) -> None:
    """Replace any cached parse for this absolute path and dialect."""
    if not parse_cache_enabled():
        return
    try:
        with _CACHE_LOCK:
            key = _parse_key(path, rel_path, dialect, stat_sig)
            file_key = (key[0], dialect)
            _remember(file_key, key, statements)
            if persist_disk:
                entry, digest = _disk_entry(key, file_key)
                data = pickle.dumps(statements, protocol=pickle.HIGHEST_PROTOCOL)
                if len(data) <= _MAX_PICKLE_BYTES:
                    _write_entry_data(entry, digest, data)
    except _CACHE_ERRORS:
        pass
    except Exception:
        _LOGGER.warning("Could not write parse cache for %s", path, exc_info=True)


def _bundle_entry(root: Path, dialect: str) -> tuple[Path, bytes]:
    group = (os.path.abspath(root).replace("\\", "/"), dialect)
    name = hashlib.sha256(repr(group).encode()).hexdigest()[:16]
    versioned_group = (*group, _PARSE_REVISION, __version__, sqlglot.__version__)
    digest = hashlib.sha256(repr(versioned_group).encode()).digest()
    return _cache_dir() / f"{_BUNDLE_PREFIX}{name}.pkl", digest


def _bundle_shards(manifest: bytes) -> range:
    if not manifest.startswith(b"S") or len(manifest) != _MANIFEST_BYTES:
        return range(0)
    count = int.from_bytes(manifest[17:], "big")
    if count < 2 or (count - 1) * _MAX_BUNDLE_BYTES >= _MAX_COMPRESSED_BUNDLE_BYTES:
        return range(0)
    return range(count)


def _shard_path(entry: Path, generation: bytes, index: int) -> Path:
    return entry.with_name(f"{_BUNDLE_PREFIX}{generation.hex()}-{index}.pkl")


def _read_bundle_data(entry: Path, digest: bytes) -> bytes | bytearray | None:
    data = _read_entry_data(entry, digest, max(_MAX_BUNDLE_BYTES, _MANIFEST_BYTES))
    if not data or not data.startswith(b"S"):
        return data
    indexes = _bundle_shards(data)
    if not indexes:
        return None
    generation = data[1:17]
    assembled = bytearray()
    for idx in indexes:
        shard = _read_entry_data(_shard_path(entry, generation, idx), digest, _MAX_BUNDLE_BYTES)
        if not shard or (idx < indexes.stop - 1 and len(shard) != _MAX_BUNDLE_BYTES):
            return None
        assembled.extend(shard)
    return assembled


def _write_bundle_data(entry: Path, digest: bytes, data: bytes) -> None:
    old_manifest = None
    with suppress(FileNotFoundError):
        old_manifest = _read_entry_data(entry, digest, _MANIFEST_BYTES)
    old_indexes = _bundle_shards(old_manifest) if old_manifest else range(0)
    if len(data) <= _MAX_BUNDLE_BYTES:
        _write_entry_data(entry, digest, data)
    else:
        # Publish the manifest only once every shard is on disk. Each writer gets its own generation.
        generation = uuid.uuid4().bytes
        count = (len(data) + _MAX_BUNDLE_BYTES - 1) // _MAX_BUNDLE_BYTES
        written: list[Path] = []
        try:
            for idx in range(count):
                shard = _shard_path(entry, generation, idx)
                start = idx * _MAX_BUNDLE_BYTES
                _write_entry_data(shard, digest, data[start : start + _MAX_BUNDLE_BYTES])
                written.append(shard)
            _write_entry_data(entry, digest, b"S" + generation + count.to_bytes(4, "big"))
        except Exception:
            for shard in written:
                with suppress(OSError):
                    shard.unlink(missing_ok=True)
            raise
    if old_manifest:
        for idx in old_indexes:
            with suppress(OSError):
                _shard_path(entry, old_manifest[1:17], idx).unlink(missing_ok=True)


def _read_bundle(entry: Path, digest: bytes, dialect: str) -> _Bundle:
    global _loaded_bundle
    if entry.parent in _BLOCKED_DISK_READS:
        return {}
    try:
        st = entry.stat()
        stamp = (entry, st.st_ino, st.st_mtime_ns, st.st_size)
        if _loaded_bundle is not None and _loaded_bundle[0] == stamp:
            return _loaded_bundle[1]
        data = _read_bundle_data(entry, digest)
        if not data:
            return {}
        decompressor = zlib.decompressobj()
        raw = decompressor.decompress(data, _MAX_UNCOMPRESSED_BUNDLE_BYTES + 1)
        if not decompressor.eof or decompressor.unused_data or len(raw) > _MAX_UNCOMPRESSED_BUNDLE_BYTES:
            return {}
        payload = _ParseUnpickler(io.BytesIO(raw)).load()
        if isinstance(payload, dict):
            bundle = {
                (key[0], dialect): (key, statements)
                for key, statements in payload.values()
                if isinstance(key, tuple) and len(key) == 7 and isinstance(key[0], str)
                and key[4:] == (dialect, __version__, sqlglot.__version__)
                and _valid_statements(statements)
            }
            _loaded_bundle = stamp, bundle
            return bundle
    except _CACHE_ERRORS:
        return {}
    except Exception:
        _LOGGER.warning("Could not read parse bundle %s", entry, exc_info=True)
    return {}


def load_parse_cache_bundle(root: Path, dialect: str) -> None:
    """Prime the in-memory cache from a directory bundle."""
    if parse_cache_enabled():
        entry, digest = _bundle_entry(root, dialect)
        with _CACHE_LOCK:
            for file_key, (key, statements) in _read_bundle(entry, digest, dialect).items():
                _remember(file_key, key, statements)


def save_parse_cache_bundle(
    root: Path, dialect: str, entries: list[tuple[Path, str, tuple[int, int] | None, list[ParsedStatement]]],
) -> None:
    """Merge newly parsed files into the atomic directory bundle."""
    if not entries or not parse_cache_enabled():
        return
    try:
        with _CACHE_LOCK:
            entry, digest = _bundle_entry(root, dialect)
            bundle = _read_bundle(entry, digest, dialect).copy()
            for path, rel_path, stat_sig, statements in entries:
                key = _parse_key(path, rel_path, dialect, stat_sig)
                bundle[key[0], dialect] = (key, statements)
            data = pickle.dumps(bundle, protocol=pickle.HIGHEST_PROTOCOL)
            if len(data) > _MAX_UNCOMPRESSED_BUNDLE_BYTES:
                _LOGGER.warning("Parse bundle for %s exceeds the uncompressed cache size limit", root)
                return
            _write_bundle_data(entry, digest, zlib.compress(data, level=1))
    except _CACHE_ERRORS:
        pass
    except Exception:
        _LOGGER.warning("Could not write parse bundle for %s", root, exc_info=True)


def clear_parse_cache() -> None:
    """Clear both levels of the SQL parse cache in the configured directory."""
    global _loaded_bundle
    with _CACHE_LOCK:
        _PARSE_CACHE.clear()
        _loaded_bundle = None
        directory = _cache_dir()
        _BLOCKED_DISK_READS.discard(directory)
        prefixes = (_DISK_PREFIX, _LEGACY_BUNDLE_PREFIX, _BUNDLE_PREFIX)
        try:
            with os.scandir(directory) as entries:
                for entry in entries:
                    if entry.name.startswith(prefixes) and entry.name.endswith(".pkl"):
                        try:
                            Path(entry.path).unlink(missing_ok=True)
                        except OSError:
                            _BLOCKED_DISK_READS.add(directory)
        except FileNotFoundError:
            pass
        except OSError:
            _BLOCKED_DISK_READS.add(directory)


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
