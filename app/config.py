"""Configuration loaded from environment variables.

Everything is validated once at startup so that the container fails fast with a
readable error instead of crashing in the middle of an upload.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlparse
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError


class ConfigError(RuntimeError):
    """Raised when the environment cannot produce a usable configuration."""


@dataclass(frozen=True)
class ProxyConfig:
    """Outbound proxy used by Telethon to reach Telegram."""

    scheme: str
    host: str
    port: int
    username: str | None = None
    password: str | None = None

    @classmethod
    def parse(cls, raw: str) -> "ProxyConfig":
        raw = raw.strip()
        if not raw:
            raise ValueError("proxy URL is empty")
        if "://" not in raw:
            raw = "socks5://" + raw
        parsed = urlparse(raw)
        scheme = parsed.scheme.lower()
        if scheme not in {"socks5", "socks5h", "socks4", "http", "https"}:
            raise ValueError(
                f"unsupported proxy scheme {scheme!r}, use socks5://, socks5h://, "
                "socks4:// or http://"
            )
        if not parsed.hostname:
            raise ValueError("proxy URL has no host")
        try:
            port = parsed.port or (1080 if scheme.startswith("socks") else 8080)
        except ValueError as exc:  # invalid port
            raise ValueError(f"invalid proxy port: {exc}") from exc
        return cls(
            scheme=scheme,
            host=parsed.hostname,
            port=port,
            username=parsed.username or None,
            password=parsed.password or None,
        )

    def to_telethon(self) -> dict:
        if self.scheme in {"http", "https"}:
            proxy_type = "http"
        else:
            # Telethon only knows socks5/socks4/http; socks5h just means remote DNS.
            proxy_type = "socks5" if self.scheme == "socks5h" else self.scheme
        proxy: dict = {
            "proxy_type": proxy_type,
            "addr": self.host,
            "port": self.port,
        }
        if proxy_type.startswith("socks"):
            proxy["rdns"] = True
        if self.username:
            proxy["username"] = self.username
        if self.password:
            proxy["password"] = self.password
        return proxy

    def describe(self) -> str:
        """Human-readable endpoint for logs, with credentials masked."""
        auth = "***@" if self.username else ""
        return f"{self.scheme}://{auth}{self.host}:{self.port}"


@dataclass(frozen=True)
class Settings:
    api_id: int
    api_hash: str
    ingest_token: str
    offline_token: str
    allowed_user_ids: frozenset[int]
    allow_any_user: bool
    proxy: ProxyConfig | None
    timezone: str
    tz: ZoneInfo
    download_dir: Path
    state_dir: Path
    p115_auth: str
    p115_cookie_file: Path
    p115_app_id: int | None
    p115_token_file: Path
    p115_upload_base: str
    p115_offline_dir: str
    keep_local: bool
    workers: int
    max_file_bytes: int
    max_offline_urls: int
    skip_photos: bool
    health_port: int
    log_level: str
    admin_password: str = ""
    offline_quality_preference: tuple[str, ...] = (
        "1080p",
        "2160p",
        "720p",
        "480p",
    )
    session_ping_interval: int = 0


def _get(
    environ: Mapping[str, str],
    name: str,
    *,
    default: str | None = None,
    required: bool = False,
) -> str | None:
    value = environ.get(name)
    if value is None or not value.strip():
        if required:
            raise ConfigError(f"missing required environment variable {name}")
        return default
    return value.strip()


def _get_int(
    environ: Mapping[str, str],
    name: str,
    *,
    default: int | None = None,
    required: bool = False,
    minimum: int | None = None,
    maximum: int | None = None,
) -> int | None:
    raw = _get(environ, name, required=required)
    if raw is None:
        return default
    try:
        value = int(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    if maximum is not None and value > maximum:
        raise ConfigError(f"{name} must be <= {maximum}, got {value}")
    return value


def _get_bool(environ: Mapping[str, str], name: str, *, default: bool = False) -> bool:
    raw = environ.get(name)
    if raw is None or not raw.strip():
        return default
    value = raw.strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    raise ConfigError(f"{name} must be a boolean (true/false), got {raw!r}")


def _parse_user_ids(raw: str | None) -> frozenset[int]:
    if not raw:
        return frozenset()
    ids: set[int] = set()
    for chunk in raw.replace(";", ",").split(","):
        for part in chunk.split():
            if not part:
                continue
            try:
                ids.add(int(part))
            except ValueError as exc:
                raise ConfigError(
                    f"TG_ALLOWED_USER_IDS contains a non-numeric id: {part!r}"
                ) from exc
    return frozenset(ids)


def _parse_quality_preference(raw: str | None) -> tuple[str, ...]:
    default = ("1080p", "2160p", "720p", "480p")
    if not raw:
        return default
    normalized: list[str] = []
    for chunk in raw.replace(";", ",").split(","):
        token = chunk.strip().lower()
        if not token:
            continue
        if token == "4k":
            token = "2160p"
        if token not in {"1080p", "2160p", "720p", "480p"}:
            raise ConfigError(
                "OFFLINE_QUALITY_PREFERENCE supports 1080p, 2160p/4k, 720p, 480p"
            )
        if token not in normalized:
            normalized.append(token)
    return tuple(normalized) or default


def load_settings(environ: Mapping[str, str] | None = None) -> Settings:
    """Build and validate :class:`Settings` from the process environment."""

    env = os.environ if environ is None else environ
    errors: list[str] = []

    api_id_raw = _get(env, "TG_API_ID", required=True)
    api_hash = _get(env, "TG_API_HASH", required=True) or ""
    ingest_token = _get(env, "TG_BOT_INGEST_TOKEN", required=True) or ""
    offline_token = _get(env, "TG_BOT_OFFLINE_TOKEN", required=True) or ""

    try:
        api_id = int(api_id_raw or "0")
        if api_id <= 0:
            raise ValueError
    except ValueError:
        raise ConfigError("TG_API_ID must be a positive integer") from None

    if len(api_hash) < 16:
        errors.append("TG_API_HASH looks too short")
    for name, token in (
        ("TG_BOT_INGEST_TOKEN", ingest_token),
        ("TG_BOT_OFFLINE_TOKEN", offline_token),
    ):
        if ":" not in token:
            errors.append(f"{name} does not look like a bot token (expected 123456:ABC...)")
    if ingest_token and ingest_token == offline_token:
        errors.append("TG_BOT_INGEST_TOKEN and TG_BOT_OFFLINE_TOKEN must be different bots")

    if errors:
        raise ConfigError("; ".join(errors))

    timezone = _get(env, "TIMEZONE", default="Asia/Shanghai") or "Asia/Shanghai"
    try:
        tz = ZoneInfo(timezone)
    except ZoneInfoNotFoundError as exc:
        raise ConfigError(f"unknown TIMEZONE {timezone!r}") from exc

    proxy_raw = _get(env, "TG_PROXY")
    proxy: ProxyConfig | None
    if proxy_raw:
        try:
            proxy = ProxyConfig.parse(proxy_raw)
        except ValueError as exc:
            raise ConfigError(f"TG_PROXY is invalid: {exc}") from exc
    else:
        proxy = None

    state_dir = Path(_get(env, "STATE_DIR", default="/data/state") or "/data/state").expanduser()
    download_dir = Path(
        _get(env, "DOWNLOAD_DIR", default="/data/downloads") or "/data/downloads"
    ).expanduser()
    cookie_raw = _get(env, "P115_COOKIE_FILE")
    cookie_file = (
        Path(cookie_raw).expanduser() if cookie_raw else state_dir / "115-cookies.txt"
    )

    p115_auth = (_get(env, "P115_AUTH", default="cookie") or "cookie").lower()
    if p115_auth not in {"cookie", "open"}:
        raise ConfigError("P115_AUTH must be 'cookie' or 'open'")
    app_id_raw = _get(env, "P115_APP_ID")
    app_id: int | None = None
    if app_id_raw:
        try:
            app_id = int(app_id_raw)
        except ValueError as exc:
            raise ConfigError(f"P115_APP_ID must be an integer, got {app_id_raw!r}") from exc
        if app_id <= 0:
            raise ConfigError("P115_APP_ID must be a positive integer")
    # P115_APP_ID 仅用于扫码登录/换 token；若使用 api.oplist.org 生成的
    # access_token + refresh_token，则无需填写（刷新接口只需要 refresh_token）。
    token_raw = _get(env, "P115_TOKEN_FILE")
    token_file = (
        Path(token_raw).expanduser() if token_raw else state_dir / "p115-token.json"
    )

    max_file_gb = _get_int(env, "MAX_FILE_GB", default=2, minimum=1, maximum=1024)
    assert max_file_gb is not None
    workers = _get_int(env, "WORKERS", default=2, minimum=1, maximum=16) or 2
    health_port = _get_int(env, "HEALTH_PORT", default=8099, minimum=0, maximum=65535)
    assert health_port is not None
    max_offline_urls = (
        _get_int(env, "MAX_OFFLINE_URLS", default=10, minimum=1, maximum=100) or 10
    )
    ping_interval = (
        _get_int(env, "SESSION_PING_INTERVAL", default=0, minimum=0, maximum=86400) or 0
    )

    admin_password = _get(env, "ADMIN_PASSWORD", default="") or ""
    quality_preference = _parse_quality_preference(
        _get(env, "OFFLINE_QUALITY_PREFERENCE")
    )

    log_level = (_get(env, "LOG_LEVEL", default="INFO") or "INFO").upper()
    if log_level not in {"DEBUG", "INFO", "WARNING", "ERROR"}:
        raise ConfigError("LOG_LEVEL must be DEBUG, INFO, WARNING or ERROR")

    return Settings(
        api_id=api_id,
        api_hash=api_hash,
        ingest_token=ingest_token,
        offline_token=offline_token,
        allowed_user_ids=_parse_user_ids(_get(env, "TG_ALLOWED_USER_IDS")),
        allow_any_user=_get_bool(env, "ALLOW_ANY_USER", default=False),
        proxy=proxy,
        timezone=timezone,
        tz=tz,
        download_dir=download_dir,
        state_dir=state_dir,
        p115_auth=p115_auth,
        p115_cookie_file=cookie_file,
        p115_app_id=app_id,
        p115_token_file=token_file,
        p115_upload_base=_get(env, "P115_UPLOAD_BASE", default="/Telegram") or "/Telegram",
        p115_offline_dir=(
            _get(env, "P115_OFFLINE_DIR", default="/Telegram/Offline") or "/Telegram/Offline"
        ),
        keep_local=_get_bool(env, "KEEP_LOCAL", default=False),
        workers=workers,
        max_file_bytes=max_file_gb * 1024**3,
        max_offline_urls=max_offline_urls,
        skip_photos=_get_bool(env, "SKIP_PHOTOS", default=True),
        health_port=health_port,
        log_level=log_level,
        admin_password=admin_password,
        offline_quality_preference=quality_preference,
        session_ping_interval=ping_interval,
    )


def ensure_runtime_dirs(settings: Settings) -> None:
    """Create the directories the service writes to."""

    for path in (
        settings.download_dir,
        settings.state_dir,
        settings.state_dir / "sessions",
        settings.p115_cookie_file.parent,
        settings.p115_token_file.parent,
    ):
        path.mkdir(parents=True, exist_ok=True)


def is_user_allowed(settings: Settings, user_id: int | None) -> bool:
    if user_id is None:
        return False
    if settings.allow_any_user:
        return True
    return user_id in settings.allowed_user_ids
