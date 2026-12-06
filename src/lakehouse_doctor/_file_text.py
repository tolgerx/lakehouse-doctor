"""Shared text decoding for SQL and query profiles."""

from pathlib import Path


def _decode_sql_text(data: bytes) -> str:
    for encoding in ("utf-8-sig", "gb18030"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def read_profile_text(path: str | Path, label: str = "Profile") -> str:
    file = Path(path)
    if not file.is_file():
        raise FileNotFoundError(f"{label} file not found: '{path}'")
    return _decode_sql_text(file.read_bytes())
