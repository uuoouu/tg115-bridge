"""Tests for the 115 backend: token storage, auth modes and payloads."""

from __future__ import annotations

import unittest
from pathlib import Path

from .support import TempDir
from app.core.p115 import OpenTokens, P115Service, TokenStore


class TokenStoreTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.path = Path(self._tmp.name) / "state" / "p115-token.json"

    def tearDown(self):
        self._tmp.cleanup()

    def test_roundtrip(self):
        store = TokenStore(self.path)
        tokens = OpenTokens(
            app_id=12345,
            access_token="access",
            refresh_token="refresh",
            expires_at=1700000000.0,
        )
        store.save(tokens)
        loaded = store.load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.app_id, 12345)
        self.assertEqual(loaded.access_token, "access")
        self.assertEqual(loaded.refresh_token, "refresh")
        self.assertEqual(loaded.expires_at, 1700000000.0)

    def test_roundtrip_without_app_id(self):
        store = TokenStore(self.path)
        store.save(OpenTokens(app_id=0, access_token="a", refresh_token="r"))
        loaded = store.load()
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded.app_id, 0)

    def test_missing_or_broken_file(self):
        store = TokenStore(self.path)
        self.assertIsNone(store.load())
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.path.write_text("not json", encoding="utf-8")
        self.assertIsNone(store.load())
        self.path.write_text('{"refresh_token": "r"}', encoding="utf-8")
        self.assertIsNone(store.load())


class OfflinePayloadTest(unittest.TestCase):
    def test_cookie_payload(self):
        payload = P115Service._offline_payload(["magnet:x", "https://y"], 42, "cookie")
        self.assertEqual(payload["url[0]"], "magnet:x")
        self.assertEqual(payload["url[1]"], "https://y")
        self.assertEqual(payload["wp_path_id"], 42)

    def test_open_payload(self):
        payload = P115Service._offline_payload(["magnet:x", "https://y"], 42, "open")
        self.assertEqual(payload["urls"], "magnet:x\nhttps://y")
        self.assertEqual(payload["wp_path_id"], 42)

    def test_data_id_parsing(self):
        self.assertEqual(P115Service._data_id({"data": {"file_id": "99"}}), 99)
        self.assertEqual(P115Service._data_id({"data": {"cid": 7}}), 7)
        self.assertEqual(P115Service._data_id({"cid": "8"}), 8)
        self.assertEqual(P115Service._data_id({"data": {}}), 0)


class ReadyTest(unittest.TestCase):
    def setUp(self):
        self._tmp = TempDir()
        self.base = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_cookie_mode(self):
        cookie = self.base / "cookies.txt"
        service = P115Service(cookie, auth="cookie")
        self.assertFalse(service.ready())
        cookie.write_text("UID=1; CID=2; SEID=3; KID=4", encoding="utf-8")
        self.assertTrue(service.ready())
        self.assertEqual(service.describe(), "网页 cookie")
        self.assertTrue(service.cookie_ready())

    def test_open_mode(self):
        token_file = self.base / "p115-token.json"
        service = P115Service(
            self.base / "cookies.txt",
            auth="open",
            app_id=555,
            token_file=token_file,
        )
        self.assertFalse(service.ready())
        TokenStore(token_file).save(
            OpenTokens(app_id=555, access_token="a", refresh_token="r")
        )
        self.assertTrue(service.ready())
        self.assertIn("555", service.describe())


class NormalizeItemTest(unittest.TestCase):
    def test_open_file(self):
        item = P115Service._normalize_item(
            {"fid": 7, "fn": "a.mkv", "fs": 1024, "fc": "1"}
        )
        self.assertEqual(
            item, {"id": 7, "name": "a.mkv", "is_dir": False, "size": 1024}
        )

    def test_open_directory(self):
        item = P115Service._normalize_item({"fid": 8, "fn": "电影", "fc": "0"})
        self.assertTrue(item["is_dir"])
        self.assertEqual(item["name"], "电影")

    def test_cookie_directory(self):
        item = P115Service._normalize_item({"fid": 9, "n": "电视", "fc": 0, "s": 0})
        self.assertTrue(item["is_dir"])
        self.assertEqual(item["name"], "电视")

    def test_cookie_file(self):
        item = P115Service._normalize_item({"cid": 10, "n": "b.mp4", "s": 5})
        self.assertEqual(item["id"], 10)
        self.assertFalse(item["is_dir"])

    def test_items_from_response_shapes(self):
        self.assertEqual(
            [
                item["name"]
                for item in P115Service._items_from_response(
                    [{"fid": 1, "fn": "x"}]
                )
            ],
            ["x"],
        )
        self.assertEqual(
            [
                item["name"]
                for item in P115Service._items_from_response(
                    {"data": {"items": [{"fid": 2, "fn": "y"}]}}
                )
            ],
            ["y"],
        )
        self.assertEqual(
            [
                item["name"]
                for item in P115Service._items_from_response(
                    {"data": {"files": [{"fid": 3, "n": "z"}]}}
                )
            ],
            ["z"],
        )


if __name__ == "__main__":
    unittest.main()
