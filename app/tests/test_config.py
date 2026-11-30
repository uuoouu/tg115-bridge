"""Tests for environment parsing."""

from __future__ import annotations

import unittest

from app.config import ConfigError, ProxyConfig, is_user_allowed, load_settings

BASE = {
    "TG_API_ID": "123456",
    "TG_API_HASH": "0123456789abcdef0123456789abcdef",
    "TG_BOT_INGEST_TOKEN": "111:ingest-token",
    "TG_BOT_OFFLINE_TOKEN": "222:offline-token",
}


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        settings = load_settings(dict(BASE))
        self.assertEqual(settings.api_id, 123456)
        self.assertEqual(settings.timezone, "Asia/Shanghai")
        self.assertEqual(settings.workers, 2)
        self.assertEqual(settings.health_port, 8099)
        self.assertEqual(settings.max_file_bytes, 2 * 1024**3)
        self.assertEqual(settings.p115_upload_base, "/Telegram")
        self.assertEqual(settings.p115_offline_dir, "/Telegram/Offline")
        self.assertFalse(settings.keep_local)
        self.assertIsNone(settings.proxy)
        self.assertEqual(settings.p115_cookie_file.name, "115-cookies.txt")
        self.assertEqual(settings.p115_auth, "cookie")
        self.assertIsNone(settings.p115_app_id)
        self.assertEqual(settings.p115_token_file, settings.state_dir / "p115-token.json")
        self.assertEqual(settings.admin_password, "")
        self.assertTrue(settings.skip_photos)

    def test_skip_photos_can_be_disabled(self):
        self.assertFalse(load_settings(dict(BASE, SKIP_PHOTOS="false")).skip_photos)
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, SKIP_PHOTOS="maybe"))

    def test_admin_password(self):
        settings = load_settings(dict(BASE, ADMIN_PASSWORD="  secret  "))
        self.assertEqual(settings.admin_password, "secret")

    def test_quality_preference_default_and_override(self):
        settings = load_settings(BASE)
        self.assertEqual(settings.offline_quality_preference, ("1080p", "2160p", "720p", "480p"))
        settings = load_settings(dict(BASE, OFFLINE_QUALITY_PREFERENCE=" 4K, 720p ,1080P "))
        self.assertEqual(settings.offline_quality_preference, ("2160p", "720p", "1080p"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, OFFLINE_QUALITY_PREFERENCE="1080p,8k"))

    def test_open_platform_auth(self):
        env = dict(BASE, P115_AUTH="OPEN", P115_APP_ID="1234567")
        settings = load_settings(env)
        self.assertEqual(settings.p115_auth, "open")
        self.assertEqual(settings.p115_app_id, 1234567)

        settings = load_settings(dict(BASE, P115_AUTH="open"))
        self.assertIsNone(settings.p115_app_id)
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, P115_AUTH="token"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, P115_AUTH="open", P115_APP_ID="abc"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, P115_AUTH="open", P115_APP_ID="-3"))

    def test_allowed_user_ids_are_parsed(self):
        env = dict(BASE, TG_ALLOWED_USER_IDS="111, 222;333\n444")
        settings = load_settings(env)
        self.assertEqual(settings.allowed_user_ids, frozenset({111, 222, 333, 444}))
        self.assertTrue(is_user_allowed(settings, 222))
        self.assertFalse(is_user_allowed(settings, 999))
        self.assertFalse(is_user_allowed(settings, None))

    def test_allow_any_user(self):
        settings = load_settings(dict(BASE, ALLOW_ANY_USER="yes"))
        self.assertTrue(is_user_allowed(settings, 42))

    def test_proxy_forms(self):
        proxy = ProxyConfig.parse("socks5://u:p@10.0.0.2:1080")
        self.assertEqual(proxy.scheme, "socks5")
        self.assertEqual(proxy.host, "10.0.0.2")
        self.assertEqual(proxy.port, 1080)
        self.assertEqual(proxy.username, "u")
        telethon = proxy.to_telethon()
        self.assertEqual(telethon["proxy_type"], "socks5")
        self.assertTrue(telethon["rdns"])

        bare = ProxyConfig.parse("192.168.1.5:1080")
        self.assertEqual(bare.scheme, "socks5")
        self.assertEqual(bare.port, 1080)

        http = ProxyConfig.parse("http://192.168.1.5:8080")
        self.assertEqual(http.to_telethon()["proxy_type"], "http")
        self.assertNotIn("rdns", http.to_telethon())

        # socks5h is just SOCKS5 with remote DNS; Telethon only accepts "socks5".
        socks5h = ProxyConfig.parse("socks5h://192.168.1.5:1080")
        self.assertEqual(socks5h.to_telethon()["proxy_type"], "socks5")
        self.assertTrue(socks5h.to_telethon()["rdns"])

        self.assertEqual(
            ProxyConfig.parse("socks5://u:secret@10.0.0.2:1080").describe(),
            "socks5://***@10.0.0.2:1080",
        )
        self.assertEqual(
            ProxyConfig.parse("http://10.0.0.2:8080").describe(),
            "http://10.0.0.2:8080",
        )

    def test_proxy_rejections(self):
        with self.assertRaises(ValueError):
            ProxyConfig.parse("")
        with self.assertRaises(ValueError):
            ProxyConfig.parse("ftp://host:21")
        with self.assertRaises(ValueError):
            ProxyConfig.parse("socks5://:1080")

    def test_config_errors(self):
        with self.assertRaises(ConfigError):
            load_settings({"TG_API_HASH": BASE["TG_API_HASH"]})
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, TG_API_ID="abc"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, TG_BOT_OFFLINE_TOKEN=BASE["TG_BOT_INGEST_TOKEN"]))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, TG_BOT_INGEST_TOKEN="not-a-token"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, TG_PROXY="ftp://x:1"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, LOG_LEVEL="LOUD"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, WORKERS="0"))
        with self.assertRaises(ConfigError):
            load_settings(dict(BASE, TIMEZONE="Mars/Olympus"))

    def test_custom_paths_and_limits(self):
        env = dict(
            BASE,
            DOWNLOAD_DIR="data/dl",
            STATE_DIR="data/state",
            MAX_FILE_GB="4",
            MAX_OFFLINE_URLS="3",
            HEALTH_PORT="9000",
            SESSION_PING_INTERVAL="1800",
        )
        settings = load_settings(env)
        self.assertEqual(settings.max_file_bytes, 4 * 1024**3)
        self.assertEqual(settings.max_offline_urls, 3)
        self.assertEqual(settings.health_port, 9000)
        self.assertEqual(settings.session_ping_interval, 1800)
        self.assertEqual(settings.p115_cookie_file.parent, settings.state_dir)


if __name__ == "__main__":
    unittest.main()
