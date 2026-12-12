"""Generate and incrementally update a standard RSS 2.0 feed (public/feed.xml)."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
import html
import logging
import os
from pathlib import Path
import re
import tempfile
from typing import Any
import xml.etree.ElementTree as ET
from xml.sax.saxutils import escape as xml_escape

from models import DigestItem

logger = logging.getLogger(__name__)

# Illegal XML 1.0 control characters (except tab, LF, CR)
_ILLEGAL_XML_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


@dataclass
class _FeedRecord:
    title: str
    link: str
    guid: str
    pub_dt: datetime
    category: str
    description_html: str


def _clean_xml_text(text: str) -> str:
    return _ILLEGAL_XML_RE.sub("", text or "")


def _escape_cdata(text: str) -> str:
    """Safely wrap text inside CDATA by splitting any literal ']]>' sequences."""
    cleaned = _clean_xml_text(text)
    return cleaned.replace("]]>", "]]]]><![CDATA[>")


def _to_utc(dt: datetime) -> datetime:
    return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _format_rfc822(dt: datetime) -> str:
    return format_datetime(_to_utc(dt), usegmt=True)


def _render_description_html(item: DigestItem) -> str:
    summary = html.escape(_clean_xml_text(item.summary))
    why = html.escape(_clean_xml_text(item.why))
    source = html.escape(_clean_xml_text(item.source_name))
    orig_date = _to_utc(item.published).strftime("%Y-%m-%d")
    return (
        f"<p>{summary}</p>\n"
        f"<p><strong>为什么值得看：</strong>{why}</p>\n"
        f"<p><strong>评分：</strong>{item.score}/10 ｜ <strong>来源：</strong>{source} ｜ <strong>原文发布：</strong>{orig_date}</p>"
    )


def _load_existing_records(existing_path: Path, now: datetime) -> list[_FeedRecord]:
    """Read existing RSS 2.0 <item> entries if the file exists and parses cleanly."""
    if not existing_path.exists():
        return []
    try:
        tree = ET.parse(existing_path)
        root = tree.getroot()
    except (ET.ParseError, OSError) as exc:
        logger.warning("读取已有 RSS 失败 (%s)，将重新生成: %s", existing_path, exc)
        return []

    channel = root.find("channel")
    if channel is None:
        return []

    records: list[_FeedRecord] = []
    for elem in channel.findall("item"):
        title = (elem.findtext("title") or "").strip()
        link = (elem.findtext("link") or "").strip()
        guid = (elem.findtext("guid") or link).strip()
        category = (elem.findtext("category") or "").strip()
        description_html = elem.findtext("description") or ""
        pub_raw = (elem.findtext("pubDate") or "").strip()
        if not guid or not link:
            continue

        pub_dt = now
        if pub_raw:
            try:
                parsed_dt = parsedate_to_datetime(pub_raw)
                if parsed_dt.tzinfo is None:
                    parsed_dt = parsed_dt.replace(tzinfo=timezone.utc)
                pub_dt = parsed_dt.astimezone(timezone.utc)
            except (TypeError, ValueError):
                pub_dt = now

        records.append(
            _FeedRecord(
                title=title,
                link=link,
                guid=guid,
                pub_dt=pub_dt,
                category=category,
                description_html=description_html,
            )
        )
    return records


def _serialize_rss(
    feed_cfg: dict[str, Any],
    records: list[_FeedRecord],
    now: datetime,
) -> str:
    title = xml_escape(_clean_xml_text(str(feed_cfg.get("title", "个人前沿信息简报"))))
    link = xml_escape(_clean_xml_text(str(feed_cfg.get("link", "https://example.com/"))))
    description = xml_escape(_clean_xml_text(str(feed_cfg.get("description", ""))))
    last_build = _format_rfc822(now)

    lines = [
        '<?xml version="1.0" encoding="UTF-8"?>',
        '<rss version="2.0">',
        "  <channel>",
        f"    <title>{title}</title>",
        f"    <link>{link}</link>",
        f"    <description>{description}</description>",
        "    <language>zh-CN</language>",
        f"    <lastBuildDate>{last_build}</lastBuildDate>",
    ]

    for rec in records:
        item_title = xml_escape(_clean_xml_text(rec.title))
        item_link = xml_escape(_clean_xml_text(rec.link))
        item_guid = xml_escape(_clean_xml_text(rec.guid))
        item_pub = _format_rfc822(rec.pub_dt)
        item_cat = xml_escape(_clean_xml_text(rec.category))
        item_desc = _escape_cdata(rec.description_html)

        lines.extend(
            [
                "    <item>",
                f"      <title>{item_title}</title>",
                f"      <link>{item_link}</link>",
                f'      <guid isPermaLink="true">{item_guid}</guid>',
                f"      <pubDate>{item_pub}</pubDate>",
                f"      <category>{item_cat}</category>",
                f"      <description><![CDATA[{item_desc}]]></description>",
                "    </item>",
            ]
        )

    lines.extend(["  </channel>", "</rss>", ""])
    return "\n".join(lines)


def write_feed(
    new_items: list[DigestItem],
    feed_cfg: dict[str, Any],
    output_path: Path,
    existing_path: Path | None = None,
    now: datetime | None = None,
) -> int:
    """Merge new DigestItems with existing RSS entries, prune expired items, and write atomically.

    Returns the total number of items written to the RSS feed.
    """
    build_time = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    retention_days = int(feed_cfg.get("retention_days", 14))
    cutoff = build_time - timedelta(days=retention_days)

    source_feed_path = existing_path if existing_path is not None else output_path
    merged: dict[str, _FeedRecord] = {}

    for rec in _load_existing_records(source_feed_path, now=build_time):
        if rec.pub_dt >= cutoff:
            merged[rec.guid] = rec

    ordered_new = sorted(
        new_items,
        key=lambda item: (item.score, _to_utc(item.published)),
        reverse=True,
    )
    new_offset = 0
    for item in ordered_new:
        existing = merged.get(item.link)
        if existing is not None:
            pub_dt = existing.pub_dt
        else:
            pub_dt = build_time - timedelta(seconds=new_offset)
            new_offset += 1
        merged[item.link] = _FeedRecord(
            title=item.title_zh,
            link=item.link,
            guid=item.link,
            pub_dt=pub_dt,
            category=item.topic,
            description_html=_render_description_html(item),
        )

    sorted_records = sorted(merged.values(), key=lambda r: r.pub_dt, reverse=True)
    xml_content = _serialize_rss(feed_cfg, sorted_records, now=build_time)

    output_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".feed_", suffix=".tmp", dir=str(output_path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(xml_content)
        os.replace(tmp_name, output_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise

    return len(sorted_records)
