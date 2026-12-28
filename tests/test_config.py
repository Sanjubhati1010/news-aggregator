"""Tests for application settings and feed configuration loading."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from news_aggregator.config import load_feed_sources


def test_load_feed_sources_filters_disabled_and_normalizes(tmp_path: Path) -> None:
    config_file = tmp_path / "feeds.json"
    config_file.write_text(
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

    enabled = load_feed_sources(config_file)
    assert len(enabled) == 1
    assert enabled[0].name == "Tech Daily"
    assert enabled[0].category == "tech"

    all_sources = load_feed_sources(config_file, include_disabled=True)
    assert len(all_sources) == 2


def test_load_feed_sources_missing_file_raises(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        load_feed_sources(tmp_path / "missing.json")


def test_load_feed_sources_rejects_invalid_url(tmp_path: Path) -> None:
    config_file = tmp_path / "feeds.json"
    config_file.write_text(
        json.dumps(
            [
                {
                    "name": "Bad Feed",
                    "url": "ftp://example.com/feed.xml",
                    "category": "news",
                }
            ]
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValidationError):
        load_feed_sources(config_file)
