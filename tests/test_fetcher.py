"""Offline unit tests for the RSS/Atom fetcher and sanitizer."""

from __future__ import annotations

import unicodedata
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest

from news_aggregator.config import FeedSource
from news_aggregator.services.fetcher import (
    _parse_published_at,
    fetch_all_feeds,
    normalize_article_url,
    parse_feed_entries,
    sanitize_text,
    truncate_summary,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _source(name: str, url: str, category: str = "tech", enabled: bool = True) -> FeedSource:
    return FeedSource(name=name, url=url, category=category, enabled=enabled)


def test_sanitize_text_strips_html_scripts_and_double_encoded_tags() -> None:
    raw = (
        "<div>Hello <b>world</b>!</div>"
        "<script>alert(1)</script>"
        "<img src=x onerror='alert(2)'>"
        "&lt;script&gt;evil()&lt;/script&gt;"
    )
    assert sanitize_text(raw) == "Hello world!"


def test_truncate_summary_enforces_max_length_at_word_boundary() -> None:
    text = "First second third fourth fifth sixth seventh eighth"
    short = truncate_summary(text, max_length=25)
    assert len(short) <= 25
    assert short.endswith("...")


def test_normalize_article_url_allows_http_https_and_rejects_unsafe_schemes() -> None:
    base = "https://example.com/feed.xml"
    assert normalize_article_url("/post/1", base) == "https://example.com/post/1"
    assert normalize_article_url("http://other.org/a", base) == "http://other.org/a"
    assert normalize_article_url("javascript:alert(1)", base) is None
    assert normalize_article_url("data:text/html,hi", base) is None
    assert normalize_article_url("   ", base) is None


def test_parse_feed_entries_rss_valid() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    src = _source("Example Tech", "https://example.com/rss.xml", category="technology")

    articles = parse_feed_entries(xml_bytes, src, summary_max_length=100)
    assert len(articles) == 2

    first = articles[0]
    assert first.title == "Python 3.13 Released"
    assert first.summary == (
        "A major release with performance improvements and cleaner error messages."
    )
    assert first.link == "https://example.com/articles/python-3-13"
    assert first.source == "Example Tech"
    assert first.category == "technology"
    assert first.published_at == datetime(2026, 12, 21, 10, 30, tzinfo=UTC)

    second = articles[1]
    assert second.link == "https://example.com/articles/relative-story"
    assert len(second.summary) <= 100
    assert second.summary.endswith("...")


def test_parse_feed_entries_atom_valid() -> None:
    xml_bytes = (FIXTURES_DIR / "atom_valid.xml").read_bytes()
    src = _source("Science Atom", "https://science.example.org/atom.xml", category="science")

    articles = parse_feed_entries(xml_bytes, src)
    assert len(articles) == 1
    assert articles[0].title == "New Exoplanet Discovered"
    assert articles[0].published_at == datetime(2026, 12, 22, 11, 45, tzinfo=UTC)


def test_parse_feed_entries_sanitizes_xss_and_skips_unsafe_entries() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_xss.xml").read_bytes()
    src = _source("Untrusted", "https://untrusted.example.com/rss.xml")

    articles = parse_feed_entries(xml_bytes, src)
    assert len(articles) == 1
    assert articles[0].title == "Alert Headline"
    assert articles[0].summary == "Safe text"
    assert "<script" not in articles[0].summary.lower()


def test_parse_feed_entries_malformed_raises_value_error() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_malformed.xml").read_bytes()
    src = _source("Broken", "https://broken.example.com/rss.xml")

    with pytest.raises(ValueError, match="Malformed feed XML"):
        parse_feed_entries(xml_bytes, src)


async def test_fetch_all_feeds_isolates_failures_and_respects_enabled() -> None:
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    malformed_xml = (FIXTURES_DIR / "rss_malformed.xml").read_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://good.example.com/rss.xml":
            return httpx.Response(200, content=valid_xml)
        if url == "https://slow.example.com/rss.xml":
            raise httpx.ReadTimeout("Simulated timeout", request=request)
        if url == "https://error.example.com/rss.xml":
            return httpx.Response(503, text="Service Unavailable")
        if url == "https://malformed.example.com/rss.xml":
            return httpx.Response(200, content=malformed_xml)
        return httpx.Response(404)

    sources = [
        _source("Good Feed", "https://good.example.com/rss.xml"),
        _source("Slow Feed", "https://slow.example.com/rss.xml"),
        _source("Error Feed", "https://error.example.com/rss.xml"),
        _source("Malformed Feed", "https://malformed.example.com/rss.xml"),
        _source("Disabled Feed", "https://disabled.example.com/rss.xml", enabled=False),
    ]

    results = await fetch_all_feeds(
        sources,
        timeout_seconds=2.0,
        max_concurrency=3,
        transport=httpx.MockTransport(handler),
    )

    assert len(results) == 4
    by_name = {result.source_name: result for result in results}

    assert by_name["Good Feed"].ok is True
    assert len(by_name["Good Feed"].articles) == 2

    assert by_name["Slow Feed"].ok is False
    assert by_name["Slow Feed"].error == "Request timed out"

    assert by_name["Error Feed"].ok is False
    assert by_name["Error Feed"].error == "HTTP 503"

    assert by_name["Malformed Feed"].ok is False
    assert by_name["Malformed Feed"].error is not None
    assert "Malformed feed XML" in by_name["Malformed Feed"].error


def test_parse_feed_entries_hindi_utf8_and_missing_date() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_hindi.xml").read_bytes()
    src = _source("Hindi News", "https://hindi.example.org/rss.xml", category="india")

    articles = parse_feed_entries(xml_bytes, src, summary_max_length=280)
    assert len(articles) == 2

    first = articles[0]
    assert first.title == "अंतरिक्ष मिशन में भारत की बड़ी सफलता"
    assert "भारतीय वैज्ञानिकों ने नए उपग्रह" in first.summary
    assert first.published_at == datetime(2026, 12, 28, 4, 24, 18, tzinfo=UTC)
    assert first.published_at.tzinfo is UTC

    second = articles[1]
    assert second.title == "लाइव अपडेट: मौसम की जानकारी"
    assert second.published_at is None


def test_truncate_summary_does_not_split_hindi_combining_marks() -> None:
    # Continuous Devanagari text without spaces so truncation hits inside a word.
    hindi_word = "जानकारी" * 10
    short = truncate_summary(hindi_word, max_length=12)
    assert len(short) <= 12
    assert short.endswith("...")
    # Last character before '...' must not be a detached half-form/base waiting on a cut matra
    # and the cut point itself must not leave a trailing combining mark orphaned.
    prefix = short[:-3]
    assert prefix
    assert not unicodedata.category(hindi_word[len(prefix)]).startswith("M")


def test_parse_published_at_fallback_normalizes_timezone_to_utc() -> None:
    ist_entry = {"published": "2026-12-28T11:00:00+05:30"}
    parsed_ist = _parse_published_at(ist_entry)
    assert parsed_ist == datetime(2026, 12, 28, 5, 30, 0, tzinfo=UTC)
    assert parsed_ist.tzinfo is UTC

    naive_entry = {"updated": "2026-12-28T05:30:00"}
    parsed_naive = _parse_published_at(naive_entry)
    assert parsed_naive == datetime(2026, 12, 28, 5, 30, 0, tzinfo=UTC)
    assert parsed_naive.tzinfo is UTC


def test_parse_feed_entries_falls_back_to_atom_content_and_truncates() -> None:
    atom_xml = """<?xml version="1.0" encoding="utf-8"?>
    <feed xmlns="http://www.w3.org/2005/Atom">
      <title>Content Only Atom</title>
      <entry>
        <title>Atom Content Fallback</title>
        <link href="https://example.org/atom-fallback" />
        <updated>2026-12-28T08:00:00+02:00</updated>
        <content type="html">
          &lt;p&gt;Full article body that should only be stored as a short snippet.&lt;/p&gt;
        </content>
      </entry>
    </feed>"""
    src = _source("Atom Feed", "https://example.org/atom.xml")

    articles = parse_feed_entries(atom_xml, src, summary_max_length=40)
    assert len(articles) == 1
    assert len(articles[0].summary) <= 40
    assert articles[0].summary.endswith("...")
    assert articles[0].published_at == datetime(2026, 12, 28, 6, 0, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "boilerplate",
    [
        "<a href='https://news.ycombinator.com/item?id=1'>Comments</a>",
        "Read more...",
        "Continue Reading",
        "comments",
    ],
)
def test_parse_feed_entries_clears_boilerplate_only_summary(boilerplate: str) -> None:
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Boilerplate Feed</title>
        <item>
          <title>Meaningful Headline</title>
          <link>https://example.org/story</link>
          <description><![CDATA[{boilerplate}]]></description>
        </item>
      </channel>
    </rss>"""
    src = _source("HN", "https://example.org/rss")

    articles = parse_feed_entries(rss_xml, src)
    assert len(articles) == 1
    assert articles[0].summary == ""


def test_parse_feed_entries_keeps_non_boilerplate_summary_mentioning_comments() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Normal Feed</title>
        <item>
          <title>Real Summary</title>
          <link>https://example.org/story2</link>
          <description>Comments from engineers highlighted faster startup times.</description>
        </item>
      </channel>
    </rss>"""
    src = _source("Tech", "https://example.org/rss")

    articles = parse_feed_entries(rss_xml, src)
    assert len(articles) == 1
    assert articles[0].summary == "Comments from engineers highlighted faster startup times."
