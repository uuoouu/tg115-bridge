"""Extraction of 115 offline-download links from Telegram text."""

from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlparse

MAGNET_RE = re.compile(r"magnet:\?[^\s<>'\"]+", re.IGNORECASE)
ED2K_RE = re.compile(r"ed2k://\|file\|[^|\r\n]+\|\d+\|[0-9A-Fa-f]{32}\|/", re.IGNORECASE)
URL_RE = re.compile(r"(?:https?|ftp)://[^\s<>'\"]+", re.IGNORECASE)

_TRAILING = ".,;:!?)]}'\">。，、；：！？）》】」』"


@dataclass(frozen=True)
class Link:
    kind: str
    url: str


def _trim_url_tail(url: str) -> str:
    """Drop punctuation that belongs to the sentence, not the URL."""

    # 中文排版中链接后常紧跟标点或汉字、中间不空格，因此在标点处直接截断。
    for index, char in enumerate(url):
        if char in "。，、；：！？）》】」』":
            url = url[:index]
            break
    while url and url[-1] in _TRAILING:
        # Keep a closing parenthesis if the URL also opened one (Wikipedia-style).
        if url[-1] == ")" and url.count("(") >= url.count(")"):
            break
        url = url[:-1]
    return url


def _magnet_is_valid(url: str) -> bool:
    query = urlparse(url).query
    for key, value in parse_qsl(query):
        if key.lower() == "xt" and value.lower().startswith(("urn:btih:", "urn:btmh:")):
            return True
    return False


def _url_is_valid(url: str) -> bool:
    parsed = urlparse(url)
    if parsed.scheme.lower() not in {"http", "https", "ftp"}:
        return False
    return bool(parsed.hostname)


def extract_links(text: str, *, max_links: int | None = None) -> list[Link]:
    """Extract magnet, ed2k and http(s)/ftp links in the order they appear.

    Invalid or duplicate links are dropped. ``max_links`` caps the result and is
    enforced by callers as a user-facing limit.
    """

    text = text or ""
    found: list[tuple[int, Link]] = []

    for match in MAGNET_RE.finditer(text):
        url = _trim_url_tail(match.group(0))
        if _magnet_is_valid(url):
            found.append((match.start(), Link("magnet", url)))

    for match in ED2K_RE.finditer(text):
        found.append((match.start(), Link("ed2k", match.group(0))))

    for match in URL_RE.finditer(text):
        url = _trim_url_tail(match.group(0))
        if _url_is_valid(url):
            found.append((match.start(), Link(urlparse(url).scheme.lower(), url)))

    found.sort(key=lambda item: item[0])
    seen: set[str] = set()
    result: list[Link] = []
    for _, link in found:
        if link.url in seen:
            continue
        seen.add(link.url)
        result.append(link)
        if max_links is not None and len(result) >= max_links:
            break
    return result


def joined_links(links: list[Link]) -> str:
    return "\n".join(link.url for link in links)


_QUALITY_RE = re.compile(r"(?i)\b(2160p|4k|1080p|720p|480p)\b")
_QUALITY_ALIASES = {"4k": "2160p"}


def _quality_near(text: str, position: int) -> str | None:
    window = text[max(0, position - 140) : position]
    found = _QUALITY_RE.findall(window)
    if not found:
        return None
    value = found[-1].lower()
    return _QUALITY_ALIASES.get(value, value)


def prefer_high_definition(
    text: str,
    links: list[Link],
    preference: tuple[str, ...] = ("1080p", "2160p", "720p", "480p"),
) -> list[Link]:
    """When one message carries several quality variants, keep the preferred one.

    Only applies when *every* link has a nearby quality tag (e.g. "4K:" /
    "1080P:"); otherwise the original list is returned untouched.
    """

    if len(links) < 2:
        return links
    tagged: list[tuple[Link, str | None]] = []
    cursor = 0
    for link in links:
        position = text.find(link.url, cursor)
        if position < 0:
            position = text.find(link.url)
        tagged.append((link, _quality_near(text, max(0, position))))
        if position >= 0:
            cursor = position + len(link.url)
    if not all(quality for _, quality in tagged):
        return links
    ranks = {quality: index for index, quality in enumerate(preference)}
    best = min(
        enumerate(tagged),
        key=lambda item: (ranks.get(item[1][1] or "", len(preference)), item[0]),
    )[1][0]
    return [best]
