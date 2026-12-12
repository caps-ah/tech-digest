"""Fetch RSS/Atom feeds via requests + feedparser and normalize into Item objects."""

from __future__ import annotations

import calendar
import html
from html.parser import HTMLParser
import logging
import math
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
DEFAULT_MAX_PER_SOURCE = 8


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


def _resolve_positive_int(value: Any, default: int, field_name: str) -> int:
    if value is None:
        return default
    parsed = int(value)
    if parsed <= 0:
        raise ValueError(f"{field_name} 必须为正整数，当前值: {value!r}")
    return parsed


def _resolve_positive_float(value: Any, default: float, field_name: str) -> float:
    if value is None:
        return float(default)
    if isinstance(value, bool):
        raise ValueError(f"{field_name} 必须为正数，当前值: {value!r}")
    try:
        parsed = float(value)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{field_name} 必须为正数，当前值: {value!r}") from exc
    if not math.isfinite(parsed) or parsed <= 0:
        raise ValueError(f"{field_name} 必须为正数，当前值: {value!r}")
    return parsed


def _classify_request_error(exc: requests.RequestException) -> str:
    if isinstance(exc, requests.Timeout):
        return f"超时 ({exc})"
    if isinstance(exc, requests.HTTPError):
        code = exc.response.status_code if exc.response is not None else "unknown"
        return f"HTTP 非 200 (HTTP {code})"
    return f"网络异常 ({exc})"


def fetch_source(
    source_cfg: dict[str, Any],
    lookback_hours: float,
    max_per_source: int | None = None,
    now: datetime | None = None,
) -> tuple[list[Item], SourceFetchStat]:
    """Fetch a single RSS/Atom source, apply time-window, must_match, and per-source cap."""
    name = str(source_cfg["name"])
    url = str(source_cfg["url"])
    must_match = [str(k) for k in (source_cfg.get("must_match") or [])]
    effective_cap = _resolve_positive_int(
        source_cfg.get("max_per_source"),
        default=max_per_source if max_per_source is not None else DEFAULT_MAX_PER_SOURCE,
        field_name=f"source[{name}].max_per_source",
    )
    timeout_seconds = _resolve_positive_float(
        source_cfg.get("timeout_seconds"),
        default=REQUEST_TIMEOUT_SECONDS,
        field_name=f"source[{name}].timeout_seconds",
    )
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
            resp = requests.get(url, headers=headers, timeout=timeout_seconds)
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
            if resp.status_code != 200:
                reason = f"HTTP 非 200 (HTTP {resp.status_code})"
                logger.warning("抓取源 [%s] 失败 (%s): %s", name, url, reason)
                return [], SourceFetchStat(name=name, url=url, ok=False, error=reason)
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
        reason = _classify_request_error(last_exc) if last_exc is not None else "网络异常 (empty response)"
        logger.warning("抓取源 [%s] 失败 (%s): %s", name, url, reason)
        return [], SourceFetchStat(name=name, url=url, ok=False, error=reason)

    parsed = feedparser.parse(resp.content)
    entries = list(parsed.entries or [])
    if not entries:
        if getattr(parsed, "bozo", False):
            bozo_err = str(getattr(parsed, "bozo_exception", "Unknown feed parse error"))
            reason = f"解析 0 条 ({bozo_err})"
        else:
            reason = "解析 0 条"
        logger.warning("解析源 [%s] 失败 (%s): %s", name, url, reason)
        return [], SourceFetchStat(name=name, url=url, ok=False, error=reason)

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

    # 先按单源时间倒序截断，再进入跨源合并去重
    matched.sort(key=lambda x: x.published, reverse=True)
    capped = matched[:effective_cap]

    stat = SourceFetchStat(
        name=name,
        url=url,
        ok=True,
        raw_count=len(entries),
        in_window_count=len(in_window),
        matched_count=len(matched),
        capped_count=len(capped),
    )
    return capped, stat


def fetch_topic_items(
    topic_cfg: dict[str, Any],
    lookback_hours: float,
    max_candidates: int,
    default_max_per_source: int = DEFAULT_MAX_PER_SOURCE,
    now: datetime | None = None,
) -> tuple[list[Item], list[SourceFetchStat]]:
    """Fetch all sources for one topic: per-source cap -> merge & dedup -> sort newest -> topic cap."""
    fetch_time = now or datetime.now(timezone.utc)
    default_cap = _resolve_positive_int(
        default_max_per_source,
        default=DEFAULT_MAX_PER_SOURCE,
        field_name="settings.max_per_source",
    )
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

        items, stat = fetch_source(
            source_cfg,
            lookback_hours=lookback_hours,
            max_per_source=default_cap,
            now=fetch_time,
        )
        if host.endswith("arxiv.org"):
            last_arxiv_ts = time.monotonic()

        stats.append(stat)
        for item in items:
            existing = dedup.get(item.link)
            if existing is None or item.published > existing.published:
                dedup[item.link] = item

    candidates = sorted(dedup.values(), key=lambda x: x.published, reverse=True)[:max_candidates]
    return candidates, stats


__all__ = [
    "DEFAULT_MAX_PER_SOURCE",
    "Item",
    "SourceFetchStat",
    "fetch_source",
    "fetch_topic_items",
    "keyword_matches",
    "strip_html",
]
