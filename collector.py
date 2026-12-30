"""Simple, fault-isolated RSS/Atom news collector."""

from __future__ import annotations

import asyncio
import html
import json
import logging
import os
import re
import sys
import unicodedata
from calendar import timegm
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse

import feedparser
import httpx

logger = logging.getLogger(__name__)

DEFAULT_SOURCES_PATH = Path(os.getenv("SOURCES_PATH", "sources.json"))
DEFAULT_OUTPUT_PATH = Path(os.getenv("OUTPUT_PATH", "output/news.json"))
DEFAULT_TIMEOUT_SECONDS = float(os.getenv("FETCH_TIMEOUT_SECONDS", "10.0"))
DEFAULT_MAX_CONCURRENCY = int(os.getenv("FETCH_MAX_CONCURRENCY", "5"))
DEFAULT_SUMMARY_MAX_LENGTH = int(os.getenv("SUMMARY_MAX_LENGTH", "280"))

_USER_AGENT = "NewsAggregator/0.2 (+https://github.com/example/news-aggregator)"
_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
_IGNORED_HTML_TAGS = frozenset({"script", "style", "noscript", "iframe", "svg", "object", "embed"})
_BLOCK_HTML_TAGS = frozenset(
    {"p", "div", "br", "li", "tr", "blockquote", "h1", "h2", "h3", "h4", "h5", "h6"}
)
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


@dataclass(frozen=True)
class FeedSource:
    """Configuration for a single RSS/Atom feed."""

    name: str
    url: str
    category: str = "general"
    enabled: bool = True


@dataclass(frozen=True)
class Article:
    """Cleaned headline and short summary collected from a feed entry."""

    title: str
    link: str
    source: str
    published_at: str | None
    summary: str


@dataclass
class FeedResult:
    """Result of fetching and parsing one feed source."""

    source_name: str
    feed_url: str
    articles: list[Article] = field(default_factory=list)
    error: str | None = None

    @property
    def ok(self) -> bool:
        """Return True when the feed was fetched and parsed without error."""
        return self.error is None


class _HTMLTextExtractor(HTMLParser):
    """Strip HTML tags and ignore script/style/iframe contents."""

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


def load_sources(sources_path: Path, *, include_disabled: bool = False) -> list[FeedSource]:
    """Load and validate RSS sources from a JSON file."""
    if not sources_path.exists():
        raise FileNotFoundError(f"Sources file not found: {sources_path}")

    raw_items = json.loads(sources_path.read_text(encoding="utf-8"))
    if not isinstance(raw_items, list):
        raise ValueError("Sources JSON must be a list of feed objects.")

    sources: list[FeedSource] = []
    for item in raw_items:
        if not isinstance(item, dict):
            raise ValueError("Each feed source must be a JSON object.")

        name = " ".join(str(item.get("name", "")).split())
        url = str(item.get("url", "")).strip()
        category = " ".join(str(item.get("category", "general")).split()).lower()
        enabled = bool(item.get("enabled", True))

        if not name:
            raise ValueError("Feed source 'name' cannot be blank.")
        parsed_url = urlparse(url)
        if parsed_url.scheme.lower() not in _ALLOWED_URL_SCHEMES or not parsed_url.netloc:
            raise ValueError(f"Invalid feed URL for '{name}': {url!r}")

        source = FeedSource(name=name, url=url, category=category or "general", enabled=enabled)
        if include_disabled or source.enabled:
            sources.append(source)

    return sources


def sanitize_text(raw_text: str | None) -> str:
    """Remove HTML tags, embedded scripts, and excess whitespace from feed text."""
    if not raw_text:
        return ""

    unescaped = html.unescape(raw_text)
    parser = _HTMLTextExtractor()
    parser.feed(unescaped)
    parser.close()

    stripped = _UNCLOSED_TAG_RE.sub("", parser.get_text())
    return " ".join(stripped.split())


def strip_boilerplate_summary(text: str) -> str:
    """Return empty string if summary contains only generic link boilerplate."""
    normalized = text.strip().rstrip(".…!:").strip().lower()
    if normalized in _BOILERPLATE_SUMMARIES:
        return ""
    return text


def truncate_summary(text: str, max_length: int = DEFAULT_SUMMARY_MAX_LENGTH) -> str:
    """Shorten text to max_length without breaking words or Unicode combining marks."""
    if max_length < 4:
        raise ValueError("max_length must be at least 4.")
    if len(text) <= max_length:
        return text

    cutoff = max_length - 3
    while cutoff > 0 and unicodedata.category(text[cutoff]).startswith("M"):
        cutoff -= 1

    trimmed = text[:cutoff].rstrip()
    last_space = trimmed.rfind(" ")
    if last_space > cutoff // 2:
        trimmed = trimmed[:last_space].rstrip()
    return f"{trimmed}..."


def normalize_article_url(raw_url: str | None, base_url: str) -> str | None:
    """Resolve relative links and allow only http/https URLs."""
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


def parse_published_at(entry: Any) -> str | None:
    """Extract publication date as an ISO 8601 UTC string, or None if unavailable."""
    dt_utc: datetime | None = None

    time_struct = entry.get("published_parsed") or entry.get("updated_parsed")
    if time_struct is not None:
        try:
            dt_utc = datetime.fromtimestamp(timegm(time_struct), tz=UTC)
        except (TypeError, ValueError, OverflowError):
            dt_utc = None

    if dt_utc is None:
        for field_name in ("published", "updated"):
            raw_date = entry.get(field_name)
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

            dt_utc = (
                parsed_dt.replace(tzinfo=UTC)
                if parsed_dt.tzinfo is None
                else parsed_dt.astimezone(UTC)
            )
            break

    if dt_utc is None:
        return None
    return dt_utc.isoformat().replace("+00:00", "Z")


def _extract_raw_summary(entry: Any) -> str:
    """Read summary/description, falling back to content snippet if missing."""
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


def parse_feed(
    raw_content: str | bytes,
    source: FeedSource,
    *,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
) -> list[Article]:
    """Parse RSS/Atom bytes or text into sanitized Article objects."""
    parsed = feedparser.parse(raw_content)
    entries = parsed.get("entries", [])

    if parsed.get("bozo") and not entries:
        raise ValueError(f"Malformed feed XML: {parsed.get('bozo_exception')}")

    articles: list[Article] = []
    for entry in entries:
        title = sanitize_text(entry.get("title"))
        link = normalize_article_url(entry.get("link"), source.url)
        if not title or not link:
            continue

        cleaned_summary = strip_boilerplate_summary(sanitize_text(_extract_raw_summary(entry)))
        short_summary = truncate_summary(cleaned_summary, summary_max_length)

        articles.append(
            Article(
                title=title,
                link=link,
                source=source.name,
                published_at=parse_published_at(entry),
                summary=short_summary,
            )
        )

    return articles


async def fetch_feed(
    client: httpx.AsyncClient,
    source: FeedSource,
    *,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
) -> FeedResult:
    """Fetch and parse one feed, capturing any network or XML errors cleanly."""
    try:
        response = await client.get(source.url)
        response.raise_for_status()
        articles = parse_feed(
            response.content,
            source,
            summary_max_length=summary_max_length,
        )
        return FeedResult(source_name=source.name, feed_url=source.url, articles=articles)
    except httpx.TimeoutException:
        logger.warning("Timed out fetching %s (%s)", source.name, source.url)
        return FeedResult(source_name=source.name, feed_url=source.url, error="Request timed out")
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("HTTP %s fetching %s (%s)", status, source.name, source.url)
        return FeedResult(source_name=source.name, feed_url=source.url, error=f"HTTP {status}")
    except httpx.HTTPError as exc:
        logger.warning("Network error fetching %s (%s): %s", source.name, source.url, exc)
        return FeedResult(
            source_name=source.name,
            feed_url=source.url,
            error=f"Network error: {exc}",
        )
    except Exception as exc:
        logger.warning("Failed parsing %s (%s): %s", source.name, source.url, exc)
        return FeedResult(source_name=source.name, feed_url=source.url, error=str(exc))


async def collect_feeds(
    sources: list[FeedSource],
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[FeedResult]:
    """Fetch all enabled feeds concurrently while isolating per-feed failures."""
    enabled = [source for source in sources if source.enabled]
    if not enabled:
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

        async def _run_one(source: FeedSource) -> FeedResult:
            async with semaphore:
                return await fetch_feed(
                    client,
                    source,
                    summary_max_length=summary_max_length,
                )

        return list(await asyncio.gather(*(_run_one(source) for source in enabled)))


def save_news(articles: list[Article], output_path: Path) -> None:
    """Write collected articles to a UTF-8 JSON file."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = [asdict(article) for article in articles]
    output_path.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )


async def run_collector(
    sources_path: Path = DEFAULT_SOURCES_PATH,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
    transport: httpx.AsyncBaseTransport | None = None,
) -> list[FeedResult]:
    """Load sources, collect feeds, and save all articles to output_path."""
    sources = load_sources(sources_path)
    results = await collect_feeds(
        sources,
        timeout_seconds=timeout_seconds,
        max_concurrency=max_concurrency,
        summary_max_length=summary_max_length,
        transport=transport,
    )
    all_articles = [article for result in results for article in result.articles]
    save_news(all_articles, output_path)
    return results


def main() -> None:
    """CLI entrypoint for collecting feeds and printing a summary."""
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s: %(message)s",
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    results = asyncio.run(run_collector())
    total = 0
    for result in results:
        count = len(result.articles)
        total += count
        status = "OK" if result.ok else f"ERROR ({result.error})"
        print(f"- {result.source_name}: {count} items [{status}]")

    print(f"\nSaved {total} total articles to {DEFAULT_OUTPUT_PATH.as_posix()}")


if __name__ == "__main__":
    main()
