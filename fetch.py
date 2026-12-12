"""Fetch RSS/Atom feeds via requests + feedparser and normalize into Item objects."""

from __future__ import annotations

import calendar
import html
from html.parser import HTMLParser
import logging
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any
from urllib.parse import urlparse

import feedparser
import requests

from models import Item, SourceFetchStat

logger = logging.getLogger(__name__)

USER_AGENT = "PersonalTechDigest/1.0 (+https://github.com/; Python requests)"
REQUEST_TIMEOUT_SECONDS = 15
FETCH_MAX_RETRIES = 1
FETCH_RETRY_BACKOFF_SECONDS = 2.0
RETRYABLE_STATUS_CODES = {502, 503, 504}
SUMMARY_MAX_CHARS = 600
ARXIV_MIN_INTERVAL_SECONDS = 3.0


class _HTMLStripper(HTMLParser):
    """Minimal stdlib HTML tag stripper."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_data(self, data: str) -> None:
        if data:
            self._parts.append(data)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag in {"p", "br", "div", "li", "tr", "h1", "h2", "h3", "h4"}:
            self._parts.append(" ")

    def get_text(self) -> str:
        return "".join(self._parts)


def strip_html(raw: str, max_chars: int = SUMMARY_MAX_CHARS) -> str:
    """Strip HTML tags, normalize whitespace, and truncate cleanly."""
    if not raw:
        return ""
    stripper = _HTMLStripper()
    try:
        stripper.feed(raw)
        stripper.close()
        text = stripper.get_text()
    except Exception:
        text = re.sub(r"<[^>]+>", " ", raw)
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) > max_chars:
        text = text[: max_chars - 3].rstrip() + "..."
    return text


def _extract_raw_summary(entry: Any) -> str:
    """Extract the best available summary/content field from a feedparser entry."""
    for key in ("summary", "description"):
        val = entry.get(key)
        if isinstance(val, str) and val.strip():
            return val
    content = entry.get("content")
    if isinstance(content, list) and content:
        first = content[0]
        if isinstance(first, dict) and isinstance(first.get("value"), str):
            return first["value"]
    return ""


def _parse_published(entry: Any, fallback: datetime) -> datetime:
    """Parse entry timestamp into UTC datetime, falling back to fetch time."""
    for key in ("published_parsed", "updated_parsed", "created_parsed"):
        ts = entry.get(key)
        if ts is not None:
            try:
                epoch = calendar.timegm(ts)
                return datetime.fromtimestamp(epoch, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                continue
    return fallback


def keyword_matches(text: str, keywords: list[str]) -> bool:
    """Check whether text matches any keyword (word-boundary aware for ASCII terms)."""
    if not keywords:
        return True
    for kw in keywords:
        kw_clean = kw.strip()
        if not kw_clean:
            continue
        if kw_clean.isascii():
            pattern = rf"(?i)(?<!\w){re.escape(kw_clean)}(?!\w)"
            if re.search(pattern, text):
                return True
        else:
            if kw_clean.lower() in text.lower():
                return True
    return False


def fetch_source(
    source_cfg: dict[str, Any],
    lookback_hours: float,
    now: datetime | None = None,
) -> tuple[list[Item], SourceFetchStat]:
    """Fetch a single RSS/Atom source and apply time-window & must_match filters."""
    name = str(source_cfg["name"])
    url = str(source_cfg["url"])
    must_match = [str(k) for k in (source_cfg.get("must_match") or [])]
    fetch_time = now or datetime.now(timezone.utc)
    cutoff = fetch_time - timedelta(hours=lookback_hours)

    headers = {
        "User-Agent": USER_AGENT,
        "Accept": "application/atom+xml, application/rss+xml, application/xml, text/xml;q=0.9, */*;q=0.8",
    }
    resp: requests.Response | None = None
    last_exc: requests.RequestException | None = None

    for attempt in range(FETCH_MAX_RETRIES + 1):
        try:
            resp = requests.get(url, headers=headers, timeout=REQUEST_TIMEOUT_SECONDS)
            if resp.status_code in RETRYABLE_STATUS_CODES and attempt < FETCH_MAX_RETRIES:
                logger.warning(
                    "抓取源 [%s] 返回 HTTP %d，%.1fs 后重试 (%d/%d)",
                    name,
                    resp.status_code,
                    FETCH_RETRY_BACKOFF_SECONDS,
                    attempt + 1,
                    FETCH_MAX_RETRIES,
                )
                time.sleep(FETCH_RETRY_BACKOFF_SECONDS)
                continue
            resp.raise_for_status()
            last_exc = None
            break
        except (requests.Timeout, requests.ConnectionError) as exc:
            last_exc = exc
            if attempt < FETCH_MAX_RETRIES:
                logger.warning(
                    "抓取源 [%s] 网络异常（%s），%.1fs 后重试 (%d/%d)",
                    name,
                    exc,
                    FETCH_RETRY_BACKOFF_SECONDS,
                    attempt + 1,
                    FETCH_MAX_RETRIES,
                )
                time.sleep(FETCH_RETRY_BACKOFF_SECONDS)
                continue
        except requests.RequestException as exc:
            last_exc = exc
            break

    if last_exc is not None or resp is None:
        logger.warning("抓取源 [%s] 失败 (%s): %s", name, url, last_exc)
        return [], SourceFetchStat(name=name, url=url, ok=False, error=str(last_exc))

    parsed = feedparser.parse(resp.content)
    entries = list(parsed.entries or [])
    if getattr(parsed, "bozo", False) and not entries:
        bozo_err = str(getattr(parsed, "bozo_exception", "Unknown feed parse error"))
        logger.warning("解析源 [%s] 失败 (%s): %s", name, url, bozo_err)
        return [], SourceFetchStat(name=name, url=url, ok=False, error=bozo_err)

    in_window: list[Item] = []
    matched: list[Item] = []

    for entry in entries:
        link = str(entry.get("link") or "").strip()
        if not link:
            continue
        title = re.sub(r"\s+", " ", str(entry.get("title") or "").strip())
        if not title:
            title = "(无标题)"
        summary = strip_html(_extract_raw_summary(entry))
        published = _parse_published(entry, fallback=fetch_time)

        if published < cutoff:
            continue

        item = Item(
            id=link,
            title=title,
            link=link,
            summary=summary,
            published=published,
            source_name=name,
        )
        in_window.append(item)

        if not must_match or keyword_matches(f"{item.title}\n{item.summary}", must_match):
            matched.append(item)

    stat = SourceFetchStat(
        name=name,
        url=url,
        ok=True,
        raw_count=len(entries),
        in_window_count=len(in_window),
        matched_count=len(matched),
    )
    return matched, stat


def fetch_topic_items(
    topic_cfg: dict[str, Any],
    lookback_hours: float,
    max_candidates: int,
    now: datetime | None = None,
) -> tuple[list[Item], list[SourceFetchStat]]:
    """Fetch all sources for one topic, deduplicate by link, sort newest-first, and cap."""
    fetch_time = now or datetime.now(timezone.utc)
    sources = list(topic_cfg.get("sources") or [])
    stats: list[SourceFetchStat] = []
    dedup: dict[str, Item] = {}
    last_arxiv_ts: float | None = None

    for source_cfg in sources:
        url = str(source_cfg.get("url", ""))
        host = urlparse(url).netloc.lower()
        if host.endswith("arxiv.org") and last_arxiv_ts is not None:
            elapsed = time.monotonic() - last_arxiv_ts
            if elapsed < ARXIV_MIN_INTERVAL_SECONDS:
                time.sleep(ARXIV_MIN_INTERVAL_SECONDS - elapsed)

        items, stat = fetch_source(source_cfg, lookback_hours=lookback_hours, now=fetch_time)
        if host.endswith("arxiv.org"):
            last_arxiv_ts = time.monotonic()

        stats.append(stat)
        for item in items:
            existing = dedup.get(item.link)
            if existing is None or item.published > existing.published:
                dedup[item.link] = item

    candidates = sorted(dedup.values(), key=lambda x: x.published, reverse=True)
    return candidates[:max_candidates], stats


__all__ = ["Item", "SourceFetchStat", "fetch_source", "fetch_topic_items", "keyword_matches", "strip_html"]
