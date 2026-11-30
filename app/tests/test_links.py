"""Tests for link extraction."""

from __future__ import annotations

import unittest

from app.links import Link, extract_links, joined_links, prefer_high_definition

MAGNET = "magnet:?xt=urn:btih:0123456789abcdef0123456789abcdef01234567&dn=movie"
ED2K = "ed2k://|file|movie.mkv|734003200|0123456789ABCDEF0123456789ABCDEF|/"


class LinkTest(unittest.TestCase):
    def test_magnet_ed2k_and_http_in_order(self):
        text = (
            "first https://example.com/a.zip\n"
            f"{MAGNET}\n"
            f"{ED2K}\n"
            "ftp://example.com/f.mp4"
        )
        links = extract_links(text)
        self.assertEqual(
            [link.kind for link in links], ["https", "magnet", "ed2k", "ftp"]
        )
        self.assertEqual(links[0].url, "https://example.com/a.zip")
        self.assertEqual(links[1].url, MAGNET)

    def test_deduplicates(self):
        links = extract_links(f"{MAGNET} {MAGNET} https://x.test/a https://x.test/a")
        self.assertEqual(len(links), 2)

    def test_trailing_punctuation_and_chinese_text(self):
        links = extract_links("请看 https://example.com/file.mkv，或者 https://b.test/x).")
        self.assertEqual(links[0].url, "https://example.com/file.mkv")
        self.assertEqual(links[1].url, "https://b.test/x")

    def test_balanced_parentheses_are_kept(self):
        links = extract_links("https://en.wikipedia.org/wiki/Foo_(bar)")
        self.assertEqual(links[0].url, "https://en.wikipedia.org/wiki/Foo_(bar)")

    def test_invalid_links_are_dropped(self):
        links = extract_links(
            "magnet:?dn=no-info-hash\n"
            "ed2k://|file|x|1|NOTAHASH|/\n"
            "not-a-link\n"
            "https://"
        )
        self.assertEqual(links, [])

    def test_cap_and_joined(self):
        text = "\n".join(f"https://x.test/{i}" for i in range(5))
        links = extract_links(text, max_links=2)
        self.assertEqual(len(links), 2)
        self.assertEqual(joined_links(links), "https://x.test/0\nhttps://x.test/1")

    def test_link_dataclass_is_frozen(self):
        link = Link("https", "https://x.test")
        with self.assertRaises(Exception):
            link.url = "y"  # type: ignore[misc]


class QualityPreferenceTests(unittest.TestCase):
    TEXT = (
        "4K:\n"
        "magnet:?xt=urn:btih:" + "1" * 40 + "&dn=movie-2160p\n"
        "1080P:\n"
        "magnet:?xt=urn:btih:" + "2" * 40 + "&dn=movie-1080p\n"
    )

    def test_default_prefers_1080p(self):
        links = extract_links(self.TEXT)
        chosen = prefer_high_definition(self.TEXT, links)
        self.assertEqual(len(chosen), 1)
        self.assertIn("2" * 40, chosen[0].url)

    def test_custom_preference_can_pick_4k(self):
        links = extract_links(self.TEXT)
        chosen = prefer_high_definition(self.TEXT, links, ("2160p", "1080p"))
        self.assertIn("1" * 40, chosen[0].url)

    def test_untagged_links_are_all_kept(self):
        text = (
            "magnet:?xt=urn:btih:" + "3" * 40 + "\n"
            "magnet:?xt=urn:btih:" + "4" * 40 + "\n"
        )
        links = extract_links(text)
        self.assertEqual(prefer_high_definition(text, links), links)

    def test_single_link_untouched(self):
        links = extract_links(MAGNET)
        self.assertEqual(prefer_high_definition(MAGNET, links), links)


if __name__ == "__main__":
    unittest.main()
