"""Offline unit tests for collector.py."""

from __future__ import annotations

import json
import unicodedata
from pathlib import Path

import httpx
import pytest

from collector import (
    FeedSource,
    collect_feeds,
    deduplicate_articles,
    load_sources,
    normalize_article_url,
    parse_feed,
    parse_feed_with_stats,
    parse_published_at,
    run_collector,
    sanitize_text,
    truncate_summary,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


def _source(name: str, url: str, category: str = "tech", enabled: bool = True) -> FeedSource:
    return FeedSource(name=name, url=url, category=category, enabled=enabled)


def test_load_sources_filters_disabled_and_validates(tmp_path: Path) -> None:
    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps(
            [
                {
                    "name": "  Tech   Daily ",
                    "url": "https://example.com/rss.xml",
                    "category": "  TECH ",
                    "enabled": True,
                },
                {
                    "name": "Disabled Feed",
                    "url": "https://example.com/disabled.xml",
                    "category": "world",
                    "enabled": False,
                },
            ]
        ),
        encoding="utf-8",
    )

    enabled = load_sources(sources_file)
    assert len(enabled) == 1
    assert enabled[0].name == "Tech Daily"
    assert enabled[0].category == "tech"

    all_sources = load_sources(sources_file, include_disabled=True)
    assert len(all_sources) == 2


def test_load_sources_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_sources(tmp_path / "missing.json")


def test_load_sources_rejects_invalid_url(tmp_path: Path) -> None:
    sources_file = tmp_path / "sources.json"
    sources_file.write_text(
        json.dumps([{"name": "Bad", "url": "ftp://example.com/feed.xml"}]),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="Invalid feed URL"):
        load_sources(sources_file)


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


def test_truncate_summary_does_not_split_hindi_combining_marks() -> None:
    hindi_word = "जानकारी" * 10
    short = truncate_summary(hindi_word, max_length=12)
    assert len(short) <= 12
    assert short.endswith("...")
    prefix = short[:-3]
    assert prefix
    assert not unicodedata.category(hindi_word[len(prefix)]).startswith("M")


def test_normalize_article_url_allows_http_https_and_rejects_unsafe_schemes() -> None:
    base = "https://example.com/feed.xml"
    assert normalize_article_url("/post/1", base) == "https://example.com/post/1"
    assert normalize_article_url("http://other.org/a", base) == "http://other.org/a"
    assert normalize_article_url("javascript:alert(1)", base) is None
    assert normalize_article_url("data:text/html,hi", base) is None
    assert normalize_article_url("https://example.com/bad space", base) is None
    assert normalize_article_url("https://[invalid-host/post", base) is None
    assert normalize_article_url("   ", base) is None


def test_normalize_article_url_strips_tracking_and_fragment_without_reencoding() -> None:
    base = "https://news.example.com/rss.xml"
    raw = (
        "https://NEWS.Example.COM/article?"
        "id=42&utm_source=newsletter&slug=hello%20world&tag=a+b"
        "&at_medium=RSS&at_campaign=rss&fbclid=fb123&gclid=g456#section-2"
    )
    cleaned = normalize_article_url(raw, base)
    assert cleaned == "https://news.example.com/article?id=42&slug=hello%20world&tag=a+b"

    bbc_raw = "https://www.bbc.co.uk/news/world-123?at_medium=RSS&at_campaign=rss"
    assert normalize_article_url(bbc_raw, base) == "https://www.bbc.co.uk/news/world-123"


def test_parse_feed_with_stats_cleans_html_links_skips_bad_items_and_deduplicates() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_cleanup_and_dupes.xml").read_bytes()
    src = _source("Sample Feed", "https://news.example.com/rss.xml")

    articles, links_cleaned, skipped_items, duplicates_removed = parse_feed_with_stats(
        xml_bytes,
        src,
    )

    assert len(articles) == 2
    assert links_cleaned == 3
    assert skipped_items == 4
    assert duplicates_removed == 1

    assert articles[0].title == "Startup Raises Series A Funding"
    assert articles[0].summary == "First clean summary."
    assert articles[0].link == "https://news.example.com/story?id=42&slug=hello%20world"
    assert articles[1].link == "https://www.bbc.co.uk/news/world-123"


def test_deduplicate_articles_preserves_first_seen_order() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    articles = parse_feed(xml_bytes, _source("A", "https://example.com/rss.xml"))
    duplicated = articles + [articles[0]]
    unique, removed = deduplicate_articles(duplicated)
    assert removed == 1
    assert len(unique) == 2


async def test_run_collector_deduplicates_across_saved_sample_feeds(tmp_path: Path) -> None:
    sample_xml = (FIXTURES_DIR / "rss_cleanup_and_dupes.xml").read_bytes()
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps(
            [
                {"name": "Feed One", "url": "https://one.example.com/rss.xml", "enabled": True},
                {"name": "Feed Two", "url": "https://two.example.com/rss.xml", "enabled": True},
            ]
        ),
        encoding="utf-8",
    )
    output_path = tmp_path / "output" / "news.json"

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=sample_xml)

    results = await run_collector(
        sources_path=sources_path,
        output_path=output_path,
        transport=httpx.MockTransport(handler),
    )

    assert len(results) == 2
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    # Both feeds have the same 2 cleaned URLs, so cross-feed deduplication keeps only 2 items.
    assert len(saved) == 2
    assert saved[0]["source"] == "Feed One"


def test_parse_feed_rss_valid() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    src = _source("Example Tech", "https://example.com/rss.xml", category="technology")

    articles = parse_feed(xml_bytes, src, summary_max_length=100)
    assert len(articles) == 2

    first = articles[0]
    assert first.title == "Python 3.13 Released"
    assert first.summary == (
        "A major release with performance improvements and cleaner error messages."
    )
    assert first.link == "https://example.com/articles/python-3-13"
    assert first.source == "Example Tech"
    assert first.published_at == "2026-12-21T10:30:00Z"

    second = articles[1]
    assert second.link == "https://example.com/articles/relative-story"
    assert len(second.summary) <= 100
    assert second.summary.endswith("...")


def test_parse_feed_atom_valid() -> None:
    xml_bytes = (FIXTURES_DIR / "atom_valid.xml").read_bytes()
    src = _source("Science Atom", "https://science.example.org/atom.xml")

    articles = parse_feed(xml_bytes, src)
    assert len(articles) == 1
    assert articles[0].title == "New Exoplanet Discovered"
    assert articles[0].published_at == "2026-12-22T11:45:00Z"


def test_parse_feed_sanitizes_xss_and_skips_unsafe_entries() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_xss.xml").read_bytes()
    src = _source("Untrusted", "https://untrusted.example.com/rss.xml")

    articles = parse_feed(xml_bytes, src)
    assert len(articles) == 1
    assert articles[0].title == "Alert Headline"
    assert articles[0].summary == "Safe text"


def test_parse_feed_malformed_raises_value_error() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_malformed.xml").read_bytes()
    src = _source("Broken", "https://broken.example.com/rss.xml")

    with pytest.raises(ValueError, match="Malformed feed XML"):
        parse_feed(xml_bytes, src)


def test_parse_feed_hindi_utf8_and_missing_date() -> None:
    xml_bytes = (FIXTURES_DIR / "rss_hindi.xml").read_bytes()
    src = _source("Hindi News", "https://hindi.example.org/rss.xml")

    articles = parse_feed(xml_bytes, src)
    assert len(articles) == 2
    assert articles[0].title == "अंतरिक्ष मिशन में भारत की बड़ी सफलता"
    assert articles[0].published_at == "2026-12-28T04:24:18Z"
    assert articles[1].title == "लाइव अपडेट: मौसम की जानकारी"
    assert articles[1].published_at is None


def test_parse_published_at_normalizes_timezone_to_utc_iso() -> None:
    assert parse_published_at({"published": "2026-12-28T11:00:00+05:30"}) == "2026-12-28T05:30:00Z"
    assert parse_published_at({"updated": "2026-12-28T05:30:00"}) == "2026-12-28T05:30:00Z"
    assert parse_published_at({}) is None


@pytest.mark.parametrize(
    "boilerplate",
    [
        "<a href='https://news.ycombinator.com/item?id=1'>Comments</a>",
        "Read more...",
        "Continue Reading",
    ],
)
def test_parse_feed_clears_boilerplate_only_summary(boilerplate: str) -> None:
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
    articles = parse_feed(rss_xml, _source("HN", "https://example.org/rss"))
    assert len(articles) == 1
    assert articles[0].summary == ""


def test_parse_feed_missing_summary_becomes_empty_string() -> None:
    rss_xml = """<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>No Summary Feed</title>
        <item>
          <title>Headline Only</title>
          <link>https://example.org/only-title</link>
        </item>
      </channel>
    </rss>"""
    articles = parse_feed(rss_xml, _source("Minimal", "https://example.org/rss"))
    assert len(articles) == 1
    assert articles[0].summary == ""


async def test_collect_feeds_isolates_failures_and_respects_enabled() -> None:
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

    results = await collect_feeds(
        sources,
        timeout_seconds=2.0,
        max_concurrency=3,
        transport=httpx.MockTransport(handler),
    )

    assert len(results) == 4
    by_name = {result.source_name: result for result in results}
    assert by_name["Good Feed"].ok is True
    assert len(by_name["Good Feed"].articles) == 2
    assert by_name["Slow Feed"].error == "Request timed out"
    assert by_name["Error Feed"].error == "HTTP 503"
    assert by_name["Malformed Feed"].error is not None
    assert "Malformed feed XML" in by_name["Malformed Feed"].error


async def test_run_collector_writes_utf8_news_json(tmp_path: Path) -> None:
    hindi_xml = (FIXTURES_DIR / "rss_hindi.xml").read_bytes()
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()

    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps(
            [
                {"name": "Hindi", "url": "https://hindi.example.org/rss.xml", "enabled": True},
                {"name": "Tech", "url": "https://good.example.com/rss.xml", "enabled": True},
                {"name": "Broken", "url": "https://broken.example.com/rss.xml", "enabled": True},
            ]
        ),
        encoding="utf-8",
    )
    output_path = tmp_path / "output" / "news.json"

    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url) == "https://hindi.example.org/rss.xml":
            return httpx.Response(200, content=hindi_xml)
        if str(request.url) == "https://good.example.com/rss.xml":
            return httpx.Response(200, content=valid_xml)
        return httpx.Response(500)

    results = await run_collector(
        sources_path=sources_path,
        output_path=output_path,
        transport=httpx.MockTransport(handler),
    )

    assert len(results) == 3
    assert output_path.exists()

    raw_text = output_path.read_text(encoding="utf-8")
    assert "अंतरिक्ष मिशन" in raw_text

    saved = json.loads(raw_text)
    assert len(saved) == 4
    assert set(saved[0].keys()) == {"title", "link", "source", "published_at", "summary"}
    assert saved[1]["published_at"] is None
