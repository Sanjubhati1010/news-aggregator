"""Simple, fault-isolated RSS/Atom news collector."""

from __future__ import annotations

import argparse
import asyncio
import html
import json
import logging
import os
import re
import sys
import tempfile
import time
import unicodedata
from calendar import timegm
from collections.abc import Awaitable, Callable
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import urljoin, urlparse, urlunparse

import feedparser
import httpx

logger = logging.getLogger(__name__)

DEFAULT_SOURCES_PATH = Path(os.getenv("SOURCES_PATH", "sources.json"))
DEFAULT_OUTPUT_PATH = Path(os.getenv("OUTPUT_PATH", "output/news.json"))
DEFAULT_TIMEOUT_SECONDS = float(os.getenv("FETCH_TIMEOUT_SECONDS", "10.0"))
DEFAULT_MAX_CONCURRENCY = int(os.getenv("FETCH_MAX_CONCURRENCY", "5"))
DEFAULT_SUMMARY_MAX_LENGTH = int(os.getenv("SUMMARY_MAX_LENGTH", "280"))
DEFAULT_SITE_DELAY_SECONDS = float(os.getenv("SITE_DELAY_SECONDS", "1.0"))
DEFAULT_INTERVAL_SECONDS = int(os.getenv("RUN_INTERVAL_SECONDS", str(30 * 60)))
DEFAULT_MAX_REDIRECTS = 5
DEFAULT_USER_AGENT = os.getenv(
    "USER_AGENT",
    "news-aggregator/0.2 (+https://github.com/Sanjubhati1010/news-aggregator)",
)

_ALLOWED_URL_SCHEMES = frozenset({"http", "https"})
_TRACKING_PARAMS = frozenset({"at_medium", "at_campaign", "fbclid", "gclid"})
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
    status: str = "allowed"
    robots_note: str = "allowed"
    error: str | None = None
    links_cleaned: int = 0
    skipped_items: int = 0
    duplicates_removed: int = 0

    @property
    def ok(self) -> bool:
        """Return True when the feed was fetched and parsed without error."""
        return self.status == "allowed" and self.error is None


@dataclass(frozen=True)
class _RobotsRule:
    """Compiled Allow/Disallow rule from robots.txt."""

    allow: bool
    pattern_len: int
    regex: re.Pattern[str]


@dataclass
class _RobotsRuleset:
    """Parsed robots.txt directives for a single site."""

    rules: list[_RobotsRule] = field(default_factory=list)
    crawl_delay: float | None = None
    note: str = "allowed"
    blocked_reason: str | None = None

    def can_fetch(self, url: str) -> bool:
        """Return True if the URL path+query is permitted by longest-match robots rules."""
        if self.blocked_reason is not None:
            return False
        parsed = urlparse(url)
        target = parsed.path or "/"
        if parsed.query:
            target = f"{target}?{parsed.query}"

        best_rule: _RobotsRule | None = None
        for rule in self.rules:
            if rule.regex.match(target):
                if best_rule is None or rule.pattern_len > best_rule.pattern_len:
                    best_rule = rule
                elif (
                    rule.pattern_len == best_rule.pattern_len and rule.allow and not best_rule.allow
                ):
                    best_rule = rule

        return True if best_rule is None else best_rule.allow


def _compile_robots_pattern(pattern: str) -> re.Pattern[str]:
    """Compile a robots.txt path pattern supporting '*' wildcards and '$' end anchors."""
    anchored_end = pattern.endswith("$")
    raw = pattern[:-1] if anchored_end else pattern
    escaped_parts = [re.escape(part) for part in raw.split("*")]
    regex_body = ".*".join(escaped_parts)
    if anchored_end:
        return re.compile(f"^{regex_body}\\Z")
    return re.compile(f"^{regex_body}")


def parse_robots_txt(content: str, user_agent: str, *, note: str = "allowed") -> _RobotsRuleset:
    """Parse robots.txt supporting User-agent matching, Allow/Disallow (*, $), and Crawl-delay."""
    ua_token = user_agent.split("/", 1)[0].split("(", 1)[0].strip().lower()
    groups: list[tuple[list[str], list[tuple[bool, str]], float | None]] = []
    current_agents: list[str] = []
    current_rules: list[tuple[bool, str]] = []
    current_delay: float | None = None
    saw_directive = False

    for raw_line in content.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        field_name, value = line.split(":", 1)
        key = field_name.strip().lower()
        val = value.strip()

        if key == "user-agent":
            if saw_directive and current_agents:
                groups.append((current_agents, current_rules, current_delay))
                current_agents = []
                current_rules = []
                current_delay = None
                saw_directive = False
            if val:
                current_agents.append(val.lower())
        elif key in {"allow", "disallow"}:
            saw_directive = True
            if not current_agents:
                continue
            if val:
                current_rules.append((key == "allow", val))
        elif key == "crawl-delay":
            saw_directive = True
            if not current_agents:
                continue
            try:
                delay = float(val)
                if delay >= 0:
                    current_delay = delay
            except ValueError:
                continue

    if current_agents:
        groups.append((current_agents, current_rules, current_delay))

    specific_rules: list[tuple[bool, str]] = []
    specific_delay: float | None = None
    wildcard_rules: list[tuple[bool, str]] = []
    wildcard_delay: float | None = None

    for agents, rules, delay in groups:
        matches_specific = any(
            agent != "*" and (agent == ua_token or agent in ua_token or ua_token in agent)
            for agent in agents
        )
        if matches_specific:
            specific_rules.extend(rules)
            if delay is not None:
                specific_delay = delay
        elif "*" in agents:
            wildcard_rules.extend(rules)
            if delay is not None:
                wildcard_delay = delay

    chosen_rules = (
        specific_rules if (specific_rules or specific_delay is not None) else wildcard_rules
    )
    chosen_delay = specific_delay if specific_delay is not None else wildcard_delay

    compiled = [
        _RobotsRule(allow=allow, pattern_len=len(pat), regex=_compile_robots_pattern(pat))
        for allow, pat in chosen_rules
    ]
    return _RobotsRuleset(rules=compiled, crawl_delay=chosen_delay, note=note)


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


def _strip_tracking_query(query: str) -> str:
    """Drop tracking parameters without re-encoding remaining query pairs."""
    if not query:
        return ""

    kept_pairs: list[str] = []
    for pair in query.split("&"):
        if not pair:
            continue
        key = pair.split("=", 1)[0].strip().lower()
        if key.startswith("utm_") or key in _TRACKING_PARAMS:
            continue
        kept_pairs.append(pair)
    return "&".join(kept_pairs)


def normalize_article_url(raw_url: str | None, base_url: str) -> str | None:
    """Resolve relative links, strip tracking params/fragments, and allow http/https only."""
    if not raw_url:
        return None
    candidate = raw_url.strip()
    if not candidate or any(ch.isspace() for ch in candidate):
        return None

    try:
        resolved = urljoin(base_url, candidate)
        parsed = urlparse(resolved)
    except ValueError:
        return None

    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES or not parsed.netloc:
        return None

    cleaned_query = _strip_tracking_query(parsed.query)
    return urlunparse(
        (
            parsed.scheme.lower(),
            parsed.netloc.lower(),
            parsed.path,
            parsed.params,
            cleaned_query,
            "",
        )
    )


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


def deduplicate_articles(articles: list[Article]) -> tuple[list[Article], int]:
    """Keep first article per unique link while preserving order."""
    unique: list[Article] = []
    seen_links: set[str] = set()
    removed = 0

    for article in articles:
        if article.link in seen_links:
            removed += 1
            continue
        seen_links.add(article.link)
        unique.append(article)

    return unique, removed


def _has_tracking_or_fragment(raw_url: str, base_url: str) -> bool:
    """Return True if raw_url carried a fragment or tracking query parameter."""
    try:
        parsed = urlparse(urljoin(base_url, raw_url.strip()))
    except ValueError:
        return False
    if parsed.fragment:
        return True
    return parsed.query != _strip_tracking_query(parsed.query)


def parse_feed_with_stats(
    raw_content: str | bytes,
    source: FeedSource,
    *,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
) -> tuple[list[Article], int, int, int]:
    """Parse feed and return (articles, links_cleaned, skipped_items, duplicates_removed)."""
    parsed = feedparser.parse(raw_content)
    entries = parsed.get("entries", [])

    if parsed.get("bozo") and not entries:
        raise ValueError(f"Malformed feed XML: {parsed.get('bozo_exception')}")

    raw_articles: list[Article] = []
    links_cleaned = 0
    skipped_items = 0

    for entry in entries:
        title = sanitize_text(entry.get("title"))
        raw_link = entry.get("link")
        link = normalize_article_url(raw_link, source.url)
        if not title or not link:
            skipped_items += 1
            continue

        if isinstance(raw_link, str) and _has_tracking_or_fragment(raw_link, source.url):
            links_cleaned += 1

        cleaned_summary = strip_boilerplate_summary(sanitize_text(_extract_raw_summary(entry)))
        short_summary = truncate_summary(cleaned_summary, summary_max_length)

        raw_articles.append(
            Article(
                title=title,
                link=link,
                source=source.name,
                published_at=parse_published_at(entry),
                summary=short_summary,
            )
        )

    articles, duplicates_removed = deduplicate_articles(raw_articles)
    return articles, links_cleaned, skipped_items, duplicates_removed


def parse_feed(
    raw_content: str | bytes,
    source: FeedSource,
    *,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
) -> list[Article]:
    """Parse RSS/Atom bytes or text into sanitized, deduplicated Article objects."""
    articles, _, _, _ = parse_feed_with_stats(
        raw_content,
        source,
        summary_max_length=summary_max_length,
    )
    return articles


def _site_origin(url: str) -> str:
    """Return normalized scheme://netloc for a URL."""
    parsed = urlparse(url)
    return f"{parsed.scheme.lower()}://{parsed.netloc.lower()}"


class _SiteRateLimiter:
    """Serialize and pause HTTP requests per site origin without blocking other sites."""

    def __init__(
        self,
        default_delay: float,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        self.default_delay = max(0.0, default_delay)
        self._clock = clock
        self._sleep_fn = sleep_fn
        self._locks: dict[str, asyncio.Lock] = {}
        self._last_request_at: dict[str, float] = {}

    def lock_for(self, origin: str) -> asyncio.Lock:
        """Return a per-site lock so requests to the same site do not overlap."""
        if origin not in self._locks:
            self._locks[origin] = asyncio.Lock()
        return self._locks[origin]

    async def wait_if_needed(self, origin: str, crawl_delay: float | None = None) -> None:
        """Pause before the next request to origin, respecting Crawl-delay."""
        required_delay = max(self.default_delay, crawl_delay or 0.0)
        last_ts = self._last_request_at.get(origin)
        if last_ts is not None and required_delay > 0:
            elapsed = self._clock() - last_ts
            remaining = required_delay - elapsed
            if remaining > 0:
                await self._sleep_fn(remaining)
        self._last_request_at[origin] = self._clock()


class _RobotsManager:
    """Fetch, cache, and evaluate robots.txt rules per site during a single run."""

    def __init__(
        self,
        client: httpx.AsyncClient,
        user_agent: str,
        rate_limiter: _SiteRateLimiter,
    ) -> None:
        self._client = client
        self._user_agent = user_agent
        self._rate_limiter = rate_limiter
        self._cache: dict[str, _RobotsRuleset] = {}
        self._fetch_locks: dict[str, asyncio.Lock] = {}

    def _fetch_lock_for(self, origin: str) -> asyncio.Lock:
        if origin not in self._fetch_locks:
            self._fetch_locks[origin] = asyncio.Lock()
        return self._fetch_locks[origin]

    async def get_ruleset(self, url: str) -> _RobotsRuleset:
        """Return cached robots.txt ruleset for url's origin, fetching once per run."""
        origin = _site_origin(url)
        if origin in self._cache:
            return self._cache[origin]

        async with self._fetch_lock_for(origin):
            if origin in self._cache:
                return self._cache[origin]

            robots_url = f"{origin}/robots.txt"
            ruleset = await self._fetch_robots(origin, robots_url)
            self._cache[origin] = ruleset
            return ruleset

    async def _fetch_robots(self, origin: str, robots_url: str) -> _RobotsRuleset:
        async with self._rate_limiter.lock_for(origin):
            await self._rate_limiter.wait_if_needed(origin)
            try:
                response = await self._client.get(robots_url, follow_redirects=True)
            except httpx.TimeoutException:
                logger.warning("Timed out checking %s; skipping site", robots_url)
                return _RobotsRuleset(
                    note="robots.txt timeout",
                    blocked_reason="robots.txt check timed out",
                )
            except httpx.TooManyRedirects:
                logger.warning("Too many redirects checking %s; skipping site", robots_url)
                return _RobotsRuleset(
                    note="robots.txt too many redirects",
                    blocked_reason="robots.txt redirect limit exceeded",
                )
            except httpx.HTTPError as exc:
                logger.warning("Error checking %s (%s); skipping site", robots_url, exc)
                return _RobotsRuleset(
                    note="robots.txt error",
                    blocked_reason=f"robots.txt check failed ({exc})",
                )

        if response.status_code == 404:
            return _RobotsRuleset(note="robots.txt 404 (allowed)")
        if 200 <= response.status_code < 300:
            return parse_robots_txt(response.text, self._user_agent, note="robots.txt allowed")

        logger.warning("HTTP %s checking %s; skipping site", response.status_code, robots_url)
        return _RobotsRuleset(
            note=f"robots.txt HTTP {response.status_code}",
            blocked_reason=f"robots.txt check returned HTTP {response.status_code}",
        )


def _resolve_redirect_url(current_url: str, location: str | None) -> str | None:
    """Resolve and validate an HTTP redirect Location header."""
    if not location:
        return None
    candidate = location.strip()
    if not candidate:
        return None
    try:
        resolved = urljoin(current_url, candidate)
        parsed = urlparse(resolved)
    except ValueError:
        return None
    if parsed.scheme.lower() not in _ALLOWED_URL_SCHEMES or not parsed.netloc:
        return None
    return resolved


async def fetch_feed(
    client: httpx.AsyncClient,
    source: FeedSource,
    *,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
    robots_manager: _RobotsManager | None = None,
    rate_limiter: _SiteRateLimiter | None = None,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
) -> FeedResult:
    """Fetch and parse one feed, obeying robots.txt, redirects, and per-site pauses."""
    current_url = source.url
    redirects = 0
    robots_note = "not checked"

    try:
        while True:
            origin = _site_origin(current_url)
            crawl_delay: float | None = None

            if robots_manager is not None:
                ruleset = await robots_manager.get_ruleset(current_url)
                robots_note = ruleset.note
                if ruleset.blocked_reason is not None:
                    return FeedResult(
                        source_name=source.name,
                        feed_url=source.url,
                        status="skipped",
                        robots_note=robots_note,
                        error=ruleset.blocked_reason,
                    )
                if not ruleset.can_fetch(current_url):
                    logger.info(
                        "Skipping %s: disallowed by robots.txt (%s)",
                        source.name,
                        current_url,
                    )
                    return FeedResult(
                        source_name=source.name,
                        feed_url=source.url,
                        status="skipped",
                        robots_note="disallowed by robots.txt",
                        error="Disallowed by robots.txt",
                    )
                crawl_delay = ruleset.crawl_delay

            if rate_limiter is not None:
                async with rate_limiter.lock_for(origin):
                    await rate_limiter.wait_if_needed(origin, crawl_delay)
                    response = await client.get(current_url, follow_redirects=False)
            else:
                response = await client.get(current_url, follow_redirects=False)

            if response.is_redirect:
                redirects += 1
                if redirects > max_redirects:
                    logger.warning("Too many redirects fetching %s (%s)", source.name, source.url)
                    return FeedResult(
                        source_name=source.name,
                        feed_url=source.url,
                        status="failed",
                        robots_note=robots_note,
                        error=f"Exceeded {max_redirects} redirects",
                    )
                next_url = _resolve_redirect_url(current_url, response.headers.get("location"))
                if next_url is None:
                    return FeedResult(
                        source_name=source.name,
                        feed_url=source.url,
                        status="failed",
                        robots_note=robots_note,
                        error="Invalid redirect location",
                    )
                current_url = next_url
                continue

            response.raise_for_status()
            effective_source = FeedSource(
                name=source.name,
                url=current_url,
                category=source.category,
                enabled=source.enabled,
            )
            articles, links_cleaned, skipped_items, duplicates_removed = parse_feed_with_stats(
                response.content,
                effective_source,
                summary_max_length=summary_max_length,
            )
            return FeedResult(
                source_name=source.name,
                feed_url=source.url,
                articles=articles,
                status="allowed",
                robots_note=robots_note,
                links_cleaned=links_cleaned,
                skipped_items=skipped_items,
                duplicates_removed=duplicates_removed,
            )
    except httpx.TimeoutException:
        logger.warning("Timed out fetching %s (%s)", source.name, current_url)
        return FeedResult(
            source_name=source.name,
            feed_url=source.url,
            status="failed",
            robots_note=robots_note,
            error="Request timed out",
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        logger.warning("HTTP %s fetching %s (%s)", status, source.name, current_url)
        return FeedResult(
            source_name=source.name,
            feed_url=source.url,
            status="failed",
            robots_note=robots_note,
            error=f"HTTP {status}",
        )
    except httpx.HTTPError as exc:
        logger.warning("Network error fetching %s (%s): %s", source.name, current_url, exc)
        return FeedResult(
            source_name=source.name,
            feed_url=source.url,
            status="failed",
            robots_note=robots_note,
            error=f"Network error: {exc}",
        )
    except Exception as exc:
        logger.warning("Failed parsing %s (%s): %s", source.name, current_url, exc)
        return FeedResult(
            source_name=source.name,
            feed_url=source.url,
            status="failed",
            robots_note=robots_note,
            error=str(exc),
        )


async def collect_feeds(
    sources: list[FeedSource],
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
    site_delay_seconds: float = DEFAULT_SITE_DELAY_SECONDS,
    user_agent: str = DEFAULT_USER_AGENT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> list[FeedResult]:
    """Fetch all enabled feeds concurrently while obeying robots.txt and rate limits."""
    enabled = [source for source in sources if source.enabled]
    if not enabled:
        return []

    timeout = httpx.Timeout(timeout_seconds, connect=min(5.0, timeout_seconds))
    semaphore = asyncio.Semaphore(max_concurrency)
    rate_limiter = _SiteRateLimiter(site_delay_seconds, clock=clock, sleep_fn=sleep_fn)

    async with httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=False,
        max_redirects=max_redirects,
        headers={"User-Agent": user_agent},
        transport=transport,
    ) as client:
        robots_manager = _RobotsManager(client, user_agent, rate_limiter)

        async def _run_one(source: FeedSource) -> FeedResult:
            async with semaphore:
                return await fetch_feed(
                    client,
                    source,
                    summary_max_length=summary_max_length,
                    robots_manager=robots_manager,
                    rate_limiter=rate_limiter,
                    max_redirects=max_redirects,
                )

        return list(await asyncio.gather(*(_run_one(source) for source in enabled)))


def sort_articles(articles: list[Article]) -> list[Article]:
    """Sort articles newest-first by published_at, placing undated items last."""

    def _sort_key(item: tuple[int, Article]) -> tuple[int, float, int]:
        index, article = item
        if article.published_at is None:
            return (1, 0.0, index)
        try:
            dt = datetime.fromisoformat(article.published_at.replace("Z", "+00:00"))
            return (0, -dt.timestamp(), index)
        except ValueError:
            return (1, 0.0, index)

    return [article for _, article in sorted(enumerate(articles), key=_sort_key)]


def save_news(articles: list[Article], output_path: Path) -> None:
    """Write collected articles to a temp file and atomically replace output_path."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps([asdict(article) for article in articles], ensure_ascii=False, indent=2)
    tmp_path: Path | None = None

    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=output_path.parent,
            prefix=f".{output_path.stem}-",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(payload + "\n")
            tmp_file.flush()
        os.replace(tmp_path, output_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _prepare_output_articles(results: list[FeedResult]) -> tuple[list[Article], int]:
    """Combine, deduplicate, and sort articles from allowed feeds."""
    all_articles = [article for result in results for article in result.articles]
    unique_articles, cross_feed_dupes = deduplicate_articles(all_articles)
    return sort_articles(unique_articles), cross_feed_dupes


async def run_collector(
    sources_path: Path = DEFAULT_SOURCES_PATH,
    output_path: Path = DEFAULT_OUTPUT_PATH,
    *,
    timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS,
    max_concurrency: int = DEFAULT_MAX_CONCURRENCY,
    summary_max_length: int = DEFAULT_SUMMARY_MAX_LENGTH,
    site_delay_seconds: float = DEFAULT_SITE_DELAY_SECONDS,
    user_agent: str = DEFAULT_USER_AGENT,
    max_redirects: int = DEFAULT_MAX_REDIRECTS,
    transport: httpx.AsyncBaseTransport | None = None,
    clock: Callable[[], float] = time.monotonic,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
) -> list[FeedResult]:
    """Load sources, check fresh robots.txt, collect feeds, and safely save output_path."""
    sources = load_sources(sources_path)
    results = await collect_feeds(
        sources,
        timeout_seconds=timeout_seconds,
        max_concurrency=max_concurrency,
        summary_max_length=summary_max_length,
        site_delay_seconds=site_delay_seconds,
        user_agent=user_agent,
        max_redirects=max_redirects,
        transport=transport,
        clock=clock,
        sleep_fn=sleep_fn,
    )
    sorted_articles, _ = _prepare_output_articles(results)
    has_successful_feed = any(result.ok for result in results)

    if not has_successful_feed or not sorted_articles:
        logger.warning(
            "No articles saved (successful_feeds=%s, articles=%d); keeping existing %s",
            has_successful_feed,
            len(sorted_articles),
            output_path.as_posix(),
        )
        return results

    save_news(sorted_articles, output_path)
    return results


def print_summary(results: list[FeedResult], output_path: Path = DEFAULT_OUTPUT_PATH) -> None:
    """Print per-feed status and overall article counts."""
    sorted_articles, cross_feed_dupes = _prepare_output_articles(results)
    total_cleaned = sum(result.links_cleaned for result in results)
    total_skipped = sum(result.skipped_items for result in results)
    total_feed_dupes = sum(result.duplicates_removed for result in results)

    for result in results:
        count = len(result.articles)
        detail = f" - {result.error}" if result.error else ""
        print(
            f"- {result.source_name}: {count} items [{result.status.upper()} | "
            f"{result.robots_note}{detail}] "
            f"(cleaned={result.links_cleaned}, skipped={result.skipped_items}, "
            f"dupes={result.duplicates_removed})"
        )

    allowed_count = sum(1 for result in results if result.status == "allowed")
    skipped_count = sum(1 for result in results if result.status == "skipped")
    failed_count = sum(1 for result in results if result.status == "failed")
    print(f"\nFeeds: allowed={allowed_count}, skipped={skipped_count}, failed={failed_count}")

    if any(result.ok for result in results) and sorted_articles:
        print(
            f"Saved {len(sorted_articles)} unique articles to {output_path.as_posix()} "
            f"(links_cleaned={total_cleaned}, skipped={total_skipped}, "
            f"duplicates_removed={total_feed_dupes + cross_feed_dupes})"
        )
    else:
        print(f"Kept existing {output_path.as_posix()} (no articles collected from allowed feeds).")


async def run_loop(
    *,
    interval_seconds: float = DEFAULT_INTERVAL_SECONDS,
    once: bool = False,
    max_runs: int | None = None,
    run_fn: Callable[[], Awaitable[list[FeedResult]]] | None = None,
    sleep_fn: Callable[[float], Awaitable[None]] = asyncio.sleep,
    output_path: Path = DEFAULT_OUTPUT_PATH,
) -> int:
    """Run the collector once or every interval_seconds until cancelled or max_runs."""
    execute = run_fn if run_fn is not None else (lambda: run_collector(output_path=output_path))
    runs_completed = 0

    try:
        while True:
            runs_completed += 1
            try:
                results = await execute()
                print_summary(results, output_path=output_path)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Collection run %d failed: %s", runs_completed, exc)
                print(f"Run {runs_completed} failed: {exc}")

            if once or (max_runs is not None and runs_completed >= max_runs):
                break

            logger.info("Sleeping %.0f seconds before next collection run", interval_seconds)
            await sleep_fn(max(0.0, interval_seconds))
    except asyncio.CancelledError:
        logger.info("Collector loop cancelled; exiting cleanly.")

    return runs_completed


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse command-line options for the collector."""
    parser = argparse.ArgumentParser(description="RSS/Atom news collector")
    parser.add_argument(
        "--once",
        action="store_true",
        help="Run a single collection pass and exit.",
    )
    parser.add_argument(
        "--interval",
        type=float,
        default=DEFAULT_INTERVAL_SECONDS,
        help="Seconds to wait between loop runs (default: 1800 / 30 minutes).",
    )
    args = parser.parse_args(argv)
    if args.interval < 0:
        parser.error("--interval must be non-negative")
    return args


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint for single or recurring feed collection."""
    args = parse_args(argv)
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO").upper(),
        format="%(levelname)s: %(message)s",
    )
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    try:
        asyncio.run(run_loop(interval_seconds=args.interval, once=args.once))
    except KeyboardInterrupt:
        print("\nCollector stopped cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
