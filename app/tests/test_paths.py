"""Tests for filename and date handling."""

from __future__ import annotations

import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from app.paths import (
    format_bytes,
    local_download_path,
    month_parts,
    normalize_remote_dir,
    remote_join,
    sanitize_filename,
    unique_path,
)

from .support import TempDir


class FilenameTest(unittest.TestCase):
    def test_traversal_and_reserved_characters(self):
        self.assertEqual(sanitize_filename("../../etc/passwd"), "passwd")
        self.assertEqual(sanitize_filename(r"a<b>:c?.mp4"), "a_b__c_.mp4")
        self.assertEqual(sanitize_filename("  .hidden  "), "hidden")
        self.assertEqual(sanitize_filename(""), "file")

    def test_long_names_keep_extension(self):
        name = "x" * 300 + ".mkv"
        cleaned = sanitize_filename(name)
        self.assertLessEqual(len(cleaned), 180)
        self.assertTrue(cleaned.endswith(".mkv"))

    def test_cjk_names_fit_bytes_and_keep_extension(self):
        cleaned = sanitize_filename("中" * 200 + ".mkv")
        self.assertLessEqual(len(cleaned.encode("utf-8")), 240)
        self.assertTrue(cleaned.endswith(".mkv"))

    def test_trailing_dots_and_spaces(self):
        self.assertEqual(sanitize_filename("movie.mkv... "), "movie.mkv")


class RemoteDirTest(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(normalize_remote_dir(""), "/")
        self.assertEqual(normalize_remote_dir("/"), "/")
        self.assertEqual(normalize_remote_dir("a/b/"), "/a/b")
        self.assertEqual(normalize_remote_dir("//a//b"), "/a/b")
        self.assertEqual(normalize_remote_dir(" /Telegram/Movies "), "/Telegram/Movies")

    def test_rejects_parent_reference(self):
        with self.assertRaises(ValueError):
            normalize_remote_dir("../secret")
        with self.assertRaises(ValueError):
            normalize_remote_dir("/a/../../b")

    def test_remote_join(self):
        self.assertEqual(remote_join("/Telegram", "2026", "02"), "/Telegram/2026/02")
        self.assertEqual(remote_join("/", "2026", "02"), "/2026/02")
        self.assertEqual(remote_join("/Telegram/", "2026", "02"), "/Telegram/2026/02")


class DateTest(unittest.TestCase):
    def test_month_parts_in_target_timezone(self):
        moment = datetime(2026, 1, 31, 17, 30, tzinfo=timezone.utc)
        self.assertEqual(month_parts(moment, ZoneInfo("Asia/Shanghai")), ("2026", "02"))

    def test_naive_datetime_is_a_programming_error(self):
        with self.assertRaises(ValueError):
            month_parts(datetime(2026, 1, 1), ZoneInfo("Asia/Shanghai"))

    def test_local_download_path(self):
        path = local_download_path(
            Path("data/dl"),
            datetime(2026, 2, 3, 4, 5, tzinfo=timezone.utc),
            ZoneInfo("Asia/Shanghai"),
            message_id=77,
            filename="clip.mp4",
        )
        self.assertEqual(path, Path("data/dl/2026/02/77_clip.mp4"))


class MiscTest(unittest.TestCase):
    def test_unique_path(self):
        tmp = TempDir()
        try:
            target = tmp.path / "a.mp4"
            self.assertEqual(unique_path(target), target)
            target.write_text("x")
            self.assertEqual(unique_path(target), tmp.path / "a (1).mp4")
        finally:
            tmp.cleanup()

    def test_format_bytes(self):
        self.assertEqual(format_bytes(0), "0 B")
        self.assertEqual(format_bytes(1023), "1023 B")
        self.assertEqual(format_bytes(1024), "1.0 KB")
        self.assertEqual(format_bytes(2 * 1024**3), "2.0 GB")


if __name__ == "__main__":
    unittest.main()
