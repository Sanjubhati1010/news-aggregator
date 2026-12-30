"""Async RSS/Atom feed fetcher with strict timeouts, fault isolation, and XSS sanitization."""

from __future__ import annotations

import asyncio
import html
import logging
import re
import unicodedata
from calendar import timegm
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import httpx
from pydantic import BaseModel, Field

from news_aggregator.config import FeedSource

logger = logging.getLogger(__name__)

_USER_AGENT = "NewsAggregator/0.1 (+https://github.com/example/news-aggregator)"
_IGNORED_HTML_TAGS = frozenset({"script", "style", "noscript", "iframe", "svg", "object", "embed"})
_BLOCK_HTML_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}
)
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
_UNCLOSED_TAG_RE = re.compile(r"</?[a-zA-Z!][^>]*$")
_BOILERPLATE_SUMMARIES = frozenset(
    {
        "comments",
        "comment",
        "read more",
        "continue reading",
        "view comments",
        "discuss",
        "link",
        "more",
    }
)


class FetchedArticle(BaseModel):
    """Normalized article metadata extracted from a feed entry."""

    title: str
    summary: str
    link: str
    source: str
    category: str
    published_at: datetime | None = None


class FeedFetchResult(BaseModel):
    """Outcome of fetching and parsing a single feed source."""

    source_name: str
    feed_url: str
    articles: list[FetchedArticle] = Field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Return True when the feed was fetched and parsed without error."""
        return self.error is None


class _HTMLTextExtractor(HTMLParser):
    """Strip HTML tags and ignore dangerous/non-visible tag bodies."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._ignored_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered in _IGNORED_HTML_TAGS:
            self._ignored_depth += 1
        elif self._ignored_depth == 0 and lowered in _BLOCK_HTML_TAGS:
            self._chunks.append(" ")

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in _IGNORED_HTML_TAGS and self._ignored_depth > 0:
            self._ignored_depth -= 1
        elif self._ignored_depth == 0 and lowered in _BLOCK_HTML_TAGS:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._ignored_depth == 0:
            self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._ignored_depth == 0:
            self._chunks.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        if self._ignored_depth == 0:
            self._chunks.append(f"&#{name};")

    def get_text(self) -> str:
        return "".join(self._chunks)


def sanitize_text(raw_text: str | None) -> str:
    """Remove HTML markup, scripts, and excess whitespace from feed text."""
    if not raw_text:
        return ""

    # Unescape entities first so double-encoded markup like &lt;script&gt; is stripped cleanly.
    unescaped = html.unescape(raw_text)
    parser = _HTMLTextExtractor()
    parser.feed(unescaped)
    parser.close()

    stripped = _UNCLOSED_TAG_RE.sub("", parser.get_text())
    return " ".join(stripped.split())


def truncate_summary(text: str, max_length: int) -> str:
    """Shorten summary text to max_length without leaving full-article payloads."""
    if max_length < 4:
        raise ValueError("max_length must be at least 4.")
    if len(text) <= max_length:
        return text

    cutoff = max_length - 3
    # Never split right before a Unicode combining mark (e.g., Devanagari matras).
    while cutoff > 0 and unicodedata.category(text[cutoff]).startswith("M"):
        cutoff -= 1

    trimmed = text[:cutoff].rstrip()
    last_space = trimmed.rfind(" ")
    if last_space > cutoff // 2:
        trimmed = trimmed[:last_space].rstrip()
    return f"{trimmed}..."


def normalize_article_url(raw_url: str | None, base_url: str) -> str | None:
    """Resolve and validate an article link, permitting only http/https URLs."""
    if not raw_url:
        return None

    candidate = raw_url.strip()
    if not candidate:
        return None

    resolved = urljoin(base_url, candidate)
    parsed = urlparse(resolved)
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES or not parsed.netloc:
        return None
    return resolved


def _parse_published_at(entry: Any) -> datetime | None:
    """Extract a timezone-aware UTC publication timestamp from a feedparser entry."""
    time_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if time_struct is not None:
        try:
            timestamp = timegm(time_struct)
            return datetime.fromtimestamp(timestamp, tz=UTC)
        except (TypeError, ValueError, OverflowError):
            pass

    for field in ("published", "updated"):
        raw_date = entry.get(field)
        if not isinstance(raw_date, str) or not raw_date.strip():
            continue
        candidate = raw_date.strip()
        try:
            parsed_dt = datetime.fromisoformat(candidate.replace("Z", "+00:00"))
        except ValueError:
            try:
                parsed_dt = parsedate_to_datetime(candidate)
            except (TypeError, ValueError):
                continue

        if parsed_dt.tzinfo is None:
            return parsed_dt.replace(tzinfo=UTC)
        return parsed_dt.astimezone(UTC)

    return None


def _extract_raw_summary(entry: Any) -> str:
    """Return raw summary/description text, falling back to content snippet if missing."""
    summary = entry.get("summary") or entry.get("description")
    if isinstance(summary, str) and summary.strip():
        return summary

    content_blocks = entry.get("content")
    if isinstance(content_blocks, list):
        for block in content_blocks:
            if isinstance(block, dict):
                value = block.get("value")
                if isinstance(value, str) and value.strip():
                    return value
    return ""


def _strip_boilerplate_summary(text: str) -> str:
    """Return empty string when a summary contains only generic link boilerplate."""
    normalized = text.strip().rstrip(".…!:").strip().lower()
    if normalized in _BOILERPLATE_SUMMARIES:
        return ""
    return text


def parse_feed_entries(
    raw_content: str | bytes,
    source: FeedSource,
    *,
    summary_max_length: int = 280,
) -> list[FetchedArticle]:
    """Parse RSS/Atom payload into sanitized, truncated FetchedArticle objects."""
    parsed = feedparser.parse(raw_content)
    entries = parsed.get("entries", [])

    if parsed.get("bozo") and not entries:
        bozo_exc = parsed.get("bozo_exception")
        raise ValueError(f"Malformed feed XML: {bozo_exc}")

    articles: list[FetchedArticle] = []
    base_url = str(source.url)

    for entry in entries:
        title = sanitize_text(entry.get("title"))
        link = normalize_article_url(entry.get("link"), base_url)
        if not title or not link:
            continue

        raw_summary = _extract_raw_summary(entry)
        cleaned_summary = _strip_boilerplate_summary(sanitize_text(raw_summary))
        short_summary = truncate_summary(cleaned_summary, summary_max_length)

        articles.append(
            FetchedArticle(
                title=title,
                summary=short_summary,
                link=link,
                source=source.name,
                category=source.category,
                published_at=_parse_published_at(entry),
            )
        )

    return articles


async def fetch_feed(
    client: httpx.AsyncClient,
    source: FeedSource,
    *,
    summary_max_length: int = 280,
) -> FeedFetchResult:
    """Fetch and parse a single RSS/Atom feed, isolating network and parse errors."""
    feed_url = str(source.url)
    try:
        response = await client.get(feed_url)
        response.raise_for_status()
        articles = parse_feed_entries(
            response.content,
            source,
            summary_max_length=summary_max_length,
        )
        return FeedFetchResult(
            source_name=source.name,
            feed_url=feed_url,
            articles=articles,
        )
    except httpx.TimeoutException:
        logger.warning("Timed out fetching feed '%s' (%s)", source.name, feed_url)
        return FeedFetchResult(
            source_name=source.name,
            feed_url=feed_url,
            error="Request timed out",
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("HTTP %s fetching feed '%s' (%s)", status, source.name, feed_url)
        return FeedFetchResult(
            source_name=source.name,
            feed_url=feed_url,
            error=f"HTTP {status}",
        )
    except httpx.HTTPError as exc:
        logger.warning("Network error fetching feed '%s' (%s): %s", source.name, feed_url, exc)
        return FeedFetchResult(
            source_name=source.name,
            feed_url=feed_url,
            error=f"Network error: {exc}",
        )
    except Exception as exc:
        logger.warning("Failed to parse feed '%s' (%s): %s", source.name, feed_url, exc)
        return FeedFetchResult(
            source_name=source.name,
            feed_url=feed_url,
            error=str(exc),
        )


async def fetch_all_feeds(
    sources: list[FeedSource],
    *,
    timeout_seconds: float = 10.0,
    max_concurrency: int = 5,
    summary_max_length: int = 280,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[FeedFetchResult]:
    """Fetch all enabled feeds concurrently while keeping individual feed failures isolated."""
    enabled_sources = [source for source in sources if source.enabled]
    if not enabled_sources:
        return []

    timeout = httpx.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds))
    semaphore = asyncio.Semaphore(max_concurrency)

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=True,
        max_redirects=5,
        headers={"User-Agent": _USER_AGENT},
        transport=transport,
    ) as client:

        async def _bounded_fetch(source: FeedSource) -> FeedFetchResult:
            async with semaphore:
                return await fetch_feed(
                    client,
                    source,
                    summary_max_length=summary_max_length,
                )

        return list(await asyncio.gather(*(_bounded_fetch(src) for src in enabled_sources)))
