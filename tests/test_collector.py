"""Offline unit tests for collector.py."""

from __future__ import annotations

import asyncio
import json
import unicodedata
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from collector import (
    DEFAULT_INTERVAL_SECONDS,
    DEFAULT_USER_AGENT,
    Article,
    FeedSource,
    collect_feeds,
    deduplicate_articles,
    load_sources,
    main,
    normalize_article_url,
    parse_args,
    parse_feed,
    parse_feed_with_stats,
    parse_published_at,
    parse_robots_txt,
    run_collector,
    run_loop,
    sanitize_text,
    save_news,
    sort_articles,
    truncate_summary,
)

FIXTURES_DIR = Path(__file__).parent / "fixtures"


class _FakeClock:
    """Deterministic monotonic clock + async sleep recorder for zero-sleep tests."""

    def __init__(self) -> None:
        self.now = 100.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    async def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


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
    fake_clock = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, content=sample_xml)

    results = await run_collector(
        sources_path=sources_path,
        output_path=output_path,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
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
    fake_clock = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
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
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    assert len(results) == 4
    by_name = {result.source_name: result for result in results}
    assert by_name["Good Feed"].ok is True
    assert by_name["Good Feed"].status == "allowed"
    assert len(by_name["Good Feed"].articles) == 2
    assert by_name["Slow Feed"].status == "failed"
    assert by_name["Slow Feed"].error == "Request timed out"
    assert by_name["Error Feed"].status == "failed"
    assert by_name["Error Feed"].error == "HTTP 503"
    assert by_name["Malformed Feed"].status == "failed"
    assert by_name["Malformed Feed"].error is not None
    assert "Malformed feed XML" in by_name["Malformed Feed"].error


async def test_run_collector_writes_utf8_news_json(tmp_path: Path) -> None:
    hindi_xml = (FIXTURES_DIR / "rss_hindi.xml").read_bytes()
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    fake_clock = _FakeClock()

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
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        if str(request.url) == "https://hindi.example.org/rss.xml":
            return httpx.Response(200, content=hindi_xml)
        if str(request.url) == "https://good.example.com/rss.xml":
            return httpx.Response(200, content=valid_xml)
        return httpx.Response(500)

    results = await run_collector(
        sources_path=sources_path,
        output_path=output_path,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    assert len(results) == 3
    assert output_path.exists()

    raw_text = output_path.read_text(encoding="utf-8")
    assert "अंतरिक्ष मिशन" in raw_text

    saved = json.loads(raw_text)
    assert len(saved) == 4
    assert set(saved[0].keys()) == {"title", "link", "source", "published_at", "summary"}
    assert [item["published_at"] for item in saved] == [
        "2026-12-28T04:24:18Z",
        "2026-12-21T10:30:00Z",
        "2026-12-20T08:00:00Z",
        None,
    ]


def test_parse_robots_txt_supports_wildcards_and_end_anchors() -> None:
    content = (
        "User-agent: *\n"
        "Allow: /feed$\n"
        "Disallow: /private/*\n"
        "Disallow: /*?*\n"
        "Disallow: /the-highlight$\n"
        "Crawl-delay: 2\n"
    )
    ruleset = parse_robots_txt(content, DEFAULT_USER_AGENT)
    assert ruleset.crawl_delay == 2.0
    assert ruleset.can_fetch("https://example.com/feed") is True
    assert ruleset.can_fetch("https://example.com/feed?utm_source=x") is False
    assert ruleset.can_fetch("https://example.com/private/rss.xml") is False
    assert ruleset.can_fetch("https://example.com/the-highlight") is False
    assert ruleset.can_fetch("https://example.com/the-highlight/rss") is True


async def test_robots_txt_rules_404_5xx_timeout_disallow_and_user_agent() -> None:
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    fake_clock = _FakeClock()
    seen_requests: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append((str(request.url), request.headers.get("user-agent", "")))
        host = request.url.host
        path = request.url.path

        if host == "disallowed.example.com":
            if path == "/robots.txt":
                return httpx.Response(200, text="User-agent: *\nDisallow: /rss.xml\n")
            raise AssertionError("Disallowed feed should never be requested")

        if host == "missingrobots.example.com":
            if path == "/robots.txt":
                return httpx.Response(404)
            return httpx.Response(200, content=valid_xml)

        if host == "servererr.example.com":
            if path == "/robots.txt":
                return httpx.Response(503)
            raise AssertionError("Feed should be skipped when robots.txt returns 5xx")

        if host == "timeoutrobots.example.com":
            if path == "/robots.txt":
                raise httpx.ReadTimeout("robots timeout", request=request)
            raise AssertionError("Feed should be skipped when robots.txt times out")

        return httpx.Response(404)

    sources = [
        _source("Disallowed", "https://disallowed.example.com/rss.xml"),
        _source("Missing Robots", "https://missingrobots.example.com/rss.xml"),
        _source("Server Err Robots", "https://servererr.example.com/rss.xml"),
        _source("Timeout Robots", "https://timeoutrobots.example.com/rss.xml"),
    ]

    results = await collect_feeds(
        sources,
        site_delay_seconds=1.5,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    by_name = {r.source_name: r for r in results}
    assert by_name["Disallowed"].status == "skipped"
    assert by_name["Disallowed"].error == "Disallowed by robots.txt"

    assert by_name["Missing Robots"].status == "allowed"
    assert by_name["Missing Robots"].robots_note == "robots.txt 404 (allowed)"
    assert len(by_name["Missing Robots"].articles) == 2

    assert by_name["Server Err Robots"].status == "skipped"
    assert "HTTP 503" in (by_name["Server Err Robots"].error or "")

    assert by_name["Timeout Robots"].status == "skipped"
    assert by_name["Timeout Robots"].error == "robots.txt check timed out"

    assert seen_requests
    assert all("news-aggregator" in ua for _, ua in seen_requests)
    assert all(ua == DEFAULT_USER_AGENT for _, ua in seen_requests)


async def test_robots_cached_per_site_and_pauses_respect_crawl_delay() -> None:
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    fake_clock = _FakeClock()
    request_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        request_urls.append(str(request.url))
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nCrawl-delay: 4\nAllow: /\n")
        return httpx.Response(200, content=valid_xml)

    sources = [
        _source("Feed 1", "https://shared.example.com/feed1.xml"),
        _source("Feed 2", "https://shared.example.com/feed2.xml"),
    ]

    results = await collect_feeds(
        sources,
        site_delay_seconds=1.0,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    assert all(r.status == "allowed" for r in results)
    # Only ONE robots.txt fetch for both feeds on the same site.
    assert request_urls.count("https://shared.example.com/robots.txt") == 1
    assert len(request_urls) == 3
    # Pause after robots.txt (uses Crawl-delay=4) and pause between feed1 and feed2 (4s).
    assert fake_clock.sleeps == [4.0, 4.0]


async def test_configurable_site_delay_used_when_no_crawl_delay() -> None:
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    fake_clock = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        return httpx.Response(200, content=valid_xml)

    results = await collect_feeds(
        [_source("Single", "https://delay.example.com/rss.xml")],
        site_delay_seconds=2.5,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    assert results[0].status == "allowed"
    assert fake_clock.sleeps == [2.5]


async def test_redirects_for_robots_and_cross_host_feeds_check_target_robots() -> None:
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    fake_clock = _FakeClock()
    requested: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested.append(url)
        host = request.url.host
        path = request.url.path

        # 1. robots.txt redirect (1 hop) on origin-a.example.com
        if url == "https://origin-a.example.com/robots.txt":
            return httpx.Response(
                301,
                headers={"Location": "https://origin-a.example.com/static/robots.txt"},
            )
        if url == "https://origin-a.example.com/static/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")

        # 2. Allowed feed redirects cross-host -> allowed-target.example.com
        if url == "https://origin-a.example.com/feed-ok":
            return httpx.Response(
                302,
                headers={"Location": "https://allowed-target.example.com/rss.xml"},
            )
        if host == "allowed-target.example.com" and path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nAllow: /\n")
        if url == "https://allowed-target.example.com/rss.xml":
            return httpx.Response(200, content=valid_xml)

        # 3. Cross-host redirect to disallowed target -> must NOT fetch target feed!
        if url == "https://origin-a.example.com/feed-blocked":
            return httpx.Response(
                302,
                headers={"Location": "https://blocked-target.example.com/private.xml"},
            )
        if host == "blocked-target.example.com" and path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /private.xml\n")
        if url == "https://blocked-target.example.com/private.xml":
            raise AssertionError("Must check target host robots.txt before requesting feed")

        # 4. Feed exceeding redirect limit (>5) fails cleanly
        if host == "loop.example.com" and path == "/robots.txt":
            return httpx.Response(404)
        if host == "loop.example.com" and path.startswith("/hop"):
            step = int(path.removeprefix("/hop"))
            next_hop = f"https://loop.example.com/hop{step + 1}"
            return httpx.Response(302, headers={"Location": next_hop})

        return httpx.Response(404)

    sources = [
        _source("Redirect Allowed", "https://origin-a.example.com/feed-ok"),
        _source("Redirect Blocked", "https://origin-a.example.com/feed-blocked"),
        _source("Redirect Loop", "https://loop.example.com/hop0"),
    ]

    results = await collect_feeds(
        sources,
        site_delay_seconds=0.5,
        max_redirects=5,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    by_name = {r.source_name: r for r in results}
    assert by_name["Redirect Allowed"].status == "allowed"
    assert len(by_name["Redirect Allowed"].articles) == 2
    assert "https://allowed-target.example.com/robots.txt" in requested
    assert requested.index("https://allowed-target.example.com/robots.txt") < requested.index(
        "https://allowed-target.example.com/rss.xml"
    )

    assert by_name["Redirect Blocked"].status == "skipped"
    assert by_name["Redirect Blocked"].error == "Disallowed by robots.txt"
    assert "https://blocked-target.example.com/robots.txt" in requested
    assert "https://blocked-target.example.com/private.xml" not in requested

    assert by_name["Redirect Loop"].status == "failed"
    assert "Exceeded 5 redirects" in (by_name["Redirect Loop"].error or "")


def test_sort_articles_newest_first_with_undated_last() -> None:
    hindi_articles = parse_feed(
        (FIXTURES_DIR / "rss_hindi.xml").read_bytes(),
        _source("Hindi", "https://hindi.example.org/rss.xml"),
    )
    rss_articles = parse_feed(
        (FIXTURES_DIR / "rss_valid.xml").read_bytes(),
        _source("Tech", "https://example.com/rss.xml"),
    )
    atom_articles = parse_feed(
        (FIXTURES_DIR / "atom_valid.xml").read_bytes(),
        _source("Science", "https://science.example.org/atom.xml"),
    )
    extra_undated = Article(
        title="Second Undated",
        link="https://example.com/undated-2",
        source="Tech",
        published_at=None,
        summary="",
    )

    # Mix undated and older articles ahead of newer ones.
    mixed = [rss_articles[1], hindi_articles[1], atom_articles[0], extra_undated, hindi_articles[0]]
    ordered = sort_articles(mixed)

    assert [a.published_at for a in ordered] == [
        "2026-12-28T04:24:18Z",
        "2026-12-22T11:45:00Z",
        "2026-12-20T08:00:00Z",
        None,
        None,
    ]
    assert ordered[3].title == "लाइव अपडेट: मौसम की जानकारी"
    assert ordered[4].title == "Second Undated"


def test_save_news_atomic_replace_leaves_no_temp_files(tmp_path: Path) -> None:
    out_file = tmp_path / "output" / "news.json"
    first = [
        Article(
            title="Old",
            link="https://example.com/old",
            source="S",
            published_at=None,
            summary="",
        )
    ]
    second = [
        Article(
            title="नई खबर",
            link="https://example.com/new",
            source="S",
            published_at="2026-12-30T10:00:00Z",
            summary="Summary",
        )
    ]

    save_news(first, out_file)
    save_news(second, out_file)

    leftover_files = [p.name for p in out_file.parent.iterdir()]
    assert leftover_files == ["news.json"]
    loaded = json.loads(out_file.read_text(encoding="utf-8"))
    assert len(loaded) == 1
    assert loaded[0]["title"] == "नई खबर"


async def test_run_collector_keeps_existing_file_when_all_feeds_fail_or_skipped(
    tmp_path: Path,
) -> None:
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps(
            [
                {"name": "Blocked", "url": "https://blocked.example.com/rss.xml", "enabled": True},
                {"name": "Down", "url": "https://down.example.com/rss.xml", "enabled": True},
            ]
        ),
        encoding="utf-8",
    )
    output_path = tmp_path / "output" / "news.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    previous_content = '[{"title": "Previous Item"}]\n'
    output_path.write_text(previous_content, encoding="utf-8")

    fake_clock = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "blocked.example.com" and request.url.path == "/robots.txt":
            return httpx.Response(200, text="User-agent: *\nDisallow: /\n")
        return httpx.Response(500)

    results = await run_collector(
        sources_path=sources_path,
        output_path=output_path,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    assert [r.status for r in results] == ["skipped", "skipped"]
    assert output_path.read_text(encoding="utf-8") == previous_content


async def test_run_collector_keeps_existing_file_when_feeds_succeed_but_empty(
    tmp_path: Path,
) -> None:
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps(
            [{"name": "Empty", "url": "https://empty.example.com/rss.xml", "enabled": True}]
        ),
        encoding="utf-8",
    )
    output_path = tmp_path / "output" / "news.json"
    output_path.parent.mkdir(parents=True, exist_ok=True)
    previous_content = '[{"title": "Keep Me"}]\n'
    output_path.write_text(previous_content, encoding="utf-8")

    empty_rss = (
        b'<?xml version="1.0" encoding="UTF-8"?><rss version="2.0"><channel></channel></rss>'
    )
    fake_clock = _FakeClock()

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/robots.txt":
            return httpx.Response(404)
        return httpx.Response(200, content=empty_rss)

    results = await run_collector(
        sources_path=sources_path,
        output_path=output_path,
        transport=httpx.MockTransport(handler),
        clock=fake_clock.clock,
        sleep_fn=fake_clock.sleep,
    )

    assert results[0].status == "allowed"
    assert results[0].articles == []
    assert output_path.read_text(encoding="utf-8") == previous_content


async def test_run_loop_survives_failed_run_waits_interval_and_rechecks_robots(
    tmp_path: Path,
) -> None:
    valid_xml = (FIXTURES_DIR / "rss_valid.xml").read_bytes()
    sources_path = tmp_path / "sources.json"
    sources_path.write_text(
        json.dumps([{"name": "Tech", "url": "https://site.example.com/rss.xml", "enabled": True}]),
        encoding="utf-8",
    )
    output_path = tmp_path / "output" / "news.json"

    fake_clock = _FakeClock()
    loop_sleeps: list[float] = []
    robots_calls = 0
    attempt = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal robots_calls
        if request.url.path == "/robots.txt":
            robots_calls += 1
            if robots_calls == 1:
                return httpx.Response(200, text="User-agent: *\nAllow: /\n")
            # Robots policy changed by the next 30-minute run; must be obeyed, not cached.
            return httpx.Response(200, text="User-agent: *\nDisallow: /rss.xml\n")
        return httpx.Response(200, content=valid_xml)

    async def fake_run():
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            raise RuntimeError("Transient error on first run")
        return await run_collector(
            sources_path=sources_path,
            output_path=output_path,
            site_delay_seconds=0.0,
            transport=httpx.MockTransport(handler),
            clock=fake_clock.clock,
            sleep_fn=fake_clock.sleep,
        )

    async def fake_loop_sleep(seconds: float) -> None:
        loop_sleeps.append(seconds)

    completed = await run_loop(
        interval_seconds=DEFAULT_INTERVAL_SECONDS,
        max_runs=3,
        run_fn=fake_run,
        sleep_fn=fake_loop_sleep,
        output_path=output_path,
    )

    assert completed == 3
    assert loop_sleeps == [1800, 1800]
    assert robots_calls == 2
    saved = json.loads(output_path.read_text(encoding="utf-8"))
    # Run 2 wrote 2 sorted items; Run 3 saw Disallow in fresh robots.txt and kept Run 2's file.
    assert len(saved) == 2
    assert saved[0]["published_at"] == "2026-12-21T10:30:00Z"


async def test_run_loop_once_and_clean_cancellation() -> None:
    loop_sleeps: list[float] = []
    calls = 0

    async def fake_run():
        nonlocal calls
        calls += 1
        return []

    async def fake_sleep(seconds: float) -> None:
        loop_sleeps.append(seconds)

    runs = await run_loop(once=True, run_fn=fake_run, sleep_fn=fake_sleep)
    assert runs == 1
    assert calls == 1
    assert loop_sleeps == []

    async def cancelling_sleep(seconds: float) -> None:
        raise asyncio.CancelledError

    runs_cancelled = await run_loop(once=False, run_fn=fake_run, sleep_fn=cancelling_sleep)
    assert runs_cancelled == 1
    assert calls == 2


def test_parse_args_and_ctrl_c_clean_exit() -> None:
    default_args = parse_args([])
    assert default_args.once is False
    assert default_args.interval == 1800

    once_args = parse_args(["--once", "--interval", "60"])
    assert once_args.once is True
    assert once_args.interval == 60

    def _raise_ctrl_c(coro):
        coro.close()
        raise KeyboardInterrupt

    with patch("collector.asyncio.run", side_effect=_raise_ctrl_c):
        assert main([]) == 0
