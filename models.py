"""Unified data models shared across fetch, state, filter, and feed modules."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime


@dataclass
class Item:
    """Normalized candidate item produced by fetch.py."""

    id: str
    title: str
    link: str
    summary: str
    published: datetime
    source_name: str


@dataclass
class DigestItem:
    """Scored and summarized item produced by filter_llm.py for feed.py."""

    id: str
    title_zh: str
    link: str
    summary: str
    why: str
    score: int
    published: datetime
    source_name: str
    topic: str


@dataclass
class SourceFetchStat:
    """Per-source fetch and funnel report for observability and future health checks."""

    name: str
    url: str
    ok: bool
    raw_count: int = 0
    in_window_count: int = 0
    matched_count: int = 0
    capped_count: int = 0
    candidate_count: int = 0
    selected_count: int = 0
    error: str | None = None
