"""Telegram client construction."""

from __future__ import annotations

from telethon import TelegramClient

from ..config import Settings


def build_client(settings: Settings, token: str, name: str) -> TelegramClient:
    """Create a Telethon bot client with a persistent session file."""

    session_path = settings.state_dir / "sessions" / f"{name}.session"
    session_path.parent.mkdir(parents=True, exist_ok=True)
    kwargs = {
        "connection_retries": None,  # keep retrying forever, this runs on a NAS
        "retry_delay": 3,
        "auto_reconnect": True,
        "request_retries": 5,
        "flood_sleep_threshold": 0,  # raise FloodWait instead of sleeping silently
        "device_model": "tg115-bridge",
        "system_version": "Linux",
        "app_version": "1.0",
    }
    if settings.proxy is not None:
        kwargs["proxy"] = settings.proxy.to_telethon()
    return TelegramClient(
        str(session_path),
        settings.api_id,
        settings.api_hash,
        **kwargs,
    )
