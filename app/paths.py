"""Filesystem and 115-path helpers.

Keeping these pure functions separate makes the naming rules testable without
Telegram or a 115 account.
"""

from __future__ import annotations

import re
import unicodedata
from datetime import datetime
from pathlib import Path, PurePath

# Characters rejected by Windows, 115 and most NAS filesystems.
_INVALID_CHARS = re.compile(r'[\x00-\x1f\x7f<>:"/\\|?*]')
_WHITESPACE = re.compile(r"\s+")
_MAX_FILENAME_BYTES = 240


def sanitize_filename(name: str, *, fallback: str = "file", max_length: int = 180) -> str:
    """Return a safe single-component filename.

    * path separators are removed (only the last component is kept),
    * forbidden characters become ``_``,
    * leading/trailing dots and spaces are stripped,
    * a long name is truncated but keeps its extension.
    """

    text = unicodedata.normalize("NFC", str(name or ""))
    text = text.replace("\\", "/").rsplit("/", 1)[-1]
    text = _INVALID_CHARS.sub("_", text)
    text = _WHITESPACE.sub(" ", text).strip().strip(".")
    if text in {"", ".", ".."}:
        text = fallback

    if len(text) > max_length:
        suffix = PurePath(text).suffix
        if len(suffix) >= max_length:
            text = text[:max_length]
        else:
            stem = text[: max_length - len(suffix)].rstrip(" .")
            text = (stem or fallback) + suffix

    # 115 rejects names over 255 bytes; a 180-character Chinese name is already
    # 540 bytes, so cap by UTF-8 length as well.
    if len(text.encode("utf-8")) > _MAX_FILENAME_BYTES:
        suffix = PurePath(text).suffix
        stem = text[: len(text) - len(suffix)] if suffix else text
        if len(suffix.encode("utf-8")) >= _MAX_FILENAME_BYTES:
            text = _cut_to_bytes(text, _MAX_FILENAME_BYTES)
        else:
            stem = _cut_to_bytes(stem, _MAX_FILENAME_BYTES - len(suffix.encode("utf-8"))).rstrip(" .")
            text = (stem or fallback) + suffix
    return text


def _cut_to_bytes(text: str, limit: int) -> str:
    """Trim ``text`` so that its UTF-8 encoding fits in ``limit`` bytes."""

    encoded = text.encode("utf-8")
    if len(encoded) <= limit:
        return text
    return encoded[:limit].decode("utf-8", "ignore")


def normalize_remote_dir(path: str) -> str:
    """Normalize a 115 directory path to ``/a/b`` form.

    ``..`` is rejected instead of silently resolved: a typo in ``/dir`` should
    never move uploads outside the configured tree.
    """

    raw = str(path or "/").strip().lstrip("\ufeff").replace("\\", "/")
    if not raw.startswith("/"):
        raw = "/" + raw
    parts: list[str] = []
    for part in raw.split("/"):
        part = part.strip()
        if not part or part == ".":
            continue
        if part == "..":
            raise ValueError("remote directory must not contain '..'")
        parts.append(part)
    return "/" + "/".join(parts)


def remote_join(base: str, *parts: str) -> str:
    return normalize_remote_dir("/".join((base, *parts)))


def month_parts(moment: datetime, tz) -> tuple[str, str]:
    """Return ``(year, month)`` for a timezone-aware datetime in ``tz``."""

    if moment.tzinfo is None:
        raise ValueError("datetime must be timezone-aware")
    local = moment.astimezone(tz)
    return f"{local.year:04d}", f"{local.month:02d}"


def local_download_path(
    download_dir: Path, moment: datetime, tz, message_id: int, filename: str
) -> Path:
    year, month = month_parts(moment, tz)
    safe = sanitize_filename(filename)
    return download_dir / year / month / f"{message_id}_{safe}"


def unique_path(path: Path) -> Path:
    """Return ``path`` or ``name (1).ext`` style alternative if it exists."""

    if not path.exists():
        return path
    stem, suffix = path.stem, path.suffix
    for index in range(1, 10_000):
        candidate = path.with_name(f"{stem} ({index}){suffix}")
        if not candidate.exists():
            return candidate
    raise FileExistsError(f"cannot find a free name for {path}")


def format_bytes(size: int | float | None) -> str:
    if size is None or size < 0:
        return "未知"
    value = float(size)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"
