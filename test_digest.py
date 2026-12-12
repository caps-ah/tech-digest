"""Offline unit tests for fetch caps, source selection limits, ID warnings, and partial fallback."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime, parsedate_to_datetime
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import feedparser
import requests

import feed
import fetch
import filter_llm
from models import DigestItem, Item


def _make_rss_bytes(entries: list[tuple[str, str, str, datetime]]) -> bytes:
    """Build a minimal valid RSS 2.0 XML payload for offline feed tests."""
    items_xml = []
    for title, link, desc, pub_dt in entries:
        pub = format_datetime(pub_dt.astimezone(timezone.utc), usegmt=True)
        items_xml.append(
            f"<item><title>{title}</title><link>{link}</link>"
            f"<description>{desc}</description><pubDate>{pub}</pubDate></item>"
        )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<rss version='2.0'><channel><title>Fake</title>"
        + "".join(items_xml)
        + "</channel></rss>"
    )
    return xml.encode("utf-8")


def _fake_response(status_code: int = 200, content: bytes = b"") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    return resp


class TestFetchLayer(unittest.TestCase):
    def test_max_per_source_truncation_order(self) -> None:
        """Per-source cap runs first (newest N), then merge/dedup, then global sort & cap."""
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

        # Source A has 6 newer items (1..6h ago) but max_per_source=2 -> only A1, A2 survive.
        source_a_entries = [
            (f"A{i}", f"https://a.example/{i}", "rag agent", now - timedelta(hours=i))
            for i in range(1, 7)
        ]
        # Source B has 1 duplicate of A1 (slightly older) + 3 older unique items (10..12h ago).
        source_b_entries = [
            ("A1-dup", "https://a.example/1", "rag agent", now - timedelta(hours=8)),
            ("B1", "https://b.example/1", "rag agent", now - timedelta(hours=10)),
            ("B2", "https://b.example/2", "rag agent", now - timedelta(hours=11)),
            ("B3", "https://b.example/3", "rag agent", now - timedelta(hours=12)),
        ]

        url_map = {
            "https://feed.a/rss": _fake_response(200, _make_rss_bytes(source_a_entries)),
            "https://feed.b/rss": _fake_response(200, _make_rss_bytes(source_b_entries)),
        }

        topic_cfg = {
            "name": "TestTopic",
            "sources": [
                {"name": "SourceA", "url": "https://feed.a/rss", "max_per_source": 2},
                {"name": "SourceB", "url": "https://feed.b/rss"},
            ],
        }

        with patch("fetch.requests.get", side_effect=lambda url, **kw: url_map[url]):
            candidates, stats = fetch.fetch_topic_items(
                topic_cfg=topic_cfg,
                lookback_hours=72,
                max_candidates=4,
                default_max_per_source=8,
                now=now,
            )

        # Without per-source cap first, SourceA's 6 newer items would occupy all 4 slots.
        # With per-source cap first: A keeps {A1, A2}, B keeps {A1-dup, B1, B2, B3};
        # dedup merges A1-dup into newer A1 -> 5 unique items -> top 4 newest are A1, A2, B1, B2.
        self.assertEqual(
            [c.link for c in candidates],
            [
                "https://a.example/1",
                "https://a.example/2",
                "https://b.example/1",
                "https://b.example/2",
            ],
        )
        self.assertEqual(stats[0].matched_count, 6)
        self.assertEqual(stats[0].capped_count, 2)
        self.assertEqual(stats[1].capped_count, 4)

    def test_invalid_max_per_source_raises(self) -> None:
        with self.assertRaises(ValueError):
            fetch.fetch_source(
                {"name": "Bad", "url": "https://example.com/rss", "max_per_source": 0},
                lookback_hours=72,
            )

    def test_per_source_timeout_seconds_default_and_override(self) -> None:
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        rss = _make_rss_bytes([("Item1", "https://ex/1", "rag", now - timedelta(hours=1))])
        seen_timeouts: list[float] = []

        def fake_get(url: str, **kwargs: object) -> MagicMock:
            seen_timeouts.append(float(kwargs["timeout"]))  # type: ignore[arg-type]
            return _fake_response(200, rss)

        with patch("fetch.requests.get", side_effect=fake_get):
            fetch.fetch_source({"name": "DefaultSrc", "url": "https://ex/default"}, 72, now=now)
            fetch.fetch_source(
                {"name": "SlowSrc", "url": "https://ex/slow", "timeout_seconds": 30},
                72,
                now=now,
            )
            fetch.fetch_source(
                {"name": "FloatSrc", "url": "https://ex/float", "timeout_seconds": 2.5},
                72,
                now=now,
            )

        self.assertEqual(seen_timeouts, [15.0, 30.0, 2.5])

    def test_invalid_timeout_seconds_raises(self) -> None:
        for bad_val in (0, -5, True, False, "abc", float("nan"), float("inf")):
            with self.subTest(timeout_seconds=bad_val):
                with self.assertRaises(ValueError):
                    fetch.fetch_source(
                        {"name": "BadTimeout", "url": "https://ex/bad", "timeout_seconds": bad_val},
                        lookback_hours=72,
                    )

    def test_fetch_failure_reasons(self) -> None:
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)

        with patch("fetch.requests.get", return_value=_fake_response(500, b"err")):
            items, stat = fetch.fetch_source({"name": "S500", "url": "https://ex/500"}, 72, now=now)
        self.assertFalse(stat.ok)
        self.assertEqual(items, [])
        self.assertIn("HTTP 非 200", stat.error or "")

        empty_rss = _make_rss_bytes([])
        with patch("fetch.requests.get", return_value=_fake_response(200, empty_rss)):
            items, stat = fetch.fetch_source({"name": "SEmpty", "url": "https://ex/empty"}, 72, now=now)
        self.assertFalse(stat.ok)
        self.assertEqual(items, [])
        self.assertIn("解析 0 条", stat.error or "")

        with (
            patch("fetch.time.sleep"),
            patch("fetch.requests.get", side_effect=requests.ReadTimeout("read timed out")),
        ):
            items, stat = fetch.fetch_source({"name": "STimeout", "url": "https://ex/to"}, 72, now=now)
        self.assertFalse(stat.ok)
        self.assertEqual(items, [])
        self.assertIn("超时", stat.error or "")


class TestFilterLayer(unittest.TestCase):
    def _make_item(self, idx: int, source: str, hours_ago: int, text: str = "rag agent") -> Item:
        now = datetime(2026, 12, 12, 12, 0, tzinfo=timezone.utc)
        link = f"https://example.com/{source.lower()}/{idx}"
        return Item(
            id=link,
            title=f"Title {idx} {text}",
            link=link,
            summary=f"Summary {idx} {text}",
            published=now - timedelta(hours=hours_ago),
            source_name=source,
        )

    def test_max_selected_per_source_and_no_low_score_backfill(self) -> None:
        """At most 2 items per source; do NOT pad up to max_items with < min_score items."""
        items = [
            self._make_item(1, "arXiv Agent", 1),
            self._make_item(2, "arXiv Agent", 2),
            self._make_item(3, "arXiv Agent", 3),
            self._make_item(4, "arXiv Agent", 4),
            self._make_item(5, "Simon Willison", 2),
            self._make_item(6, "Simon Willison", 3),
        ]
        mock_scores = [
            {"id": items[0].id, "score": 9, "title_zh": "A1", "summary": "S1", "why": "检索环节"},
            {"id": items[1].id, "score": 8, "title_zh": "A2", "summary": "S2", "why": "编排环节"},
            {"id": items[2].id, "score": 7, "title_zh": "A3", "summary": "S3", "why": "记忆环节"},
            {"id": items[3].id, "score": 6, "title_zh": "A4", "summary": "S4", "why": "评测环节"},
            {"id": items[4].id, "score": 7, "title_zh": "B1", "summary": "S5", "why": "工具调用环节"},
            {"id": items[5].id, "score": 4, "title_zh": "B2-low", "summary": "S6", "why": "偏泛"},
        ]

        topic_cfg = {
            "name": "RAG 与智能体",
            "max_items": 5,
            "min_score": 6,
            "max_selected_per_source": 2,
            "profile": "test",
        }

        with (
            patch.dict(os.environ, {"LLM_PROVIDER": "mimo", "MIMO_API_KEY": "sk-test"}, clear=True),
            patch("filter_llm._call_openai_compat_batch", return_value=mock_scores),
        ):
            selected = filter_llm.filter_topic_items(items, topic_cfg, no_llm=False)

        # Only A1(9), A2(8), B1(7) survive: A3/A4 capped by max_selected_per_source=2,
        # B2(4) rejected by min_score=6 and must NOT backfill to reach max_items=5.
        self.assertEqual([d.title_zh for d in selected], ["A1", "A2", "B1"])
        self.assertEqual([d.score for d in selected], [9, 8, 7])

    def test_missing_id_logs_warning(self) -> None:
        """Missing IDs from LLM response must emit a WARNING log, never silently dropped."""
        items = [
            self._make_item(1, "SourceA", 1),
            self._make_item(2, "SourceA", 2),
            self._make_item(3, "SourceB", 3),
        ]
        # Omit items[1].id on purpose
        mock_scores = [
            {"id": items[0].id, "score": 8, "title_zh": "T1", "summary": "S1", "why": "检索"},
            {"id": items[2].id, "score": 7, "title_zh": "T3", "summary": "S3", "why": "记忆"},
        ]
        topic_cfg = {
            "name": "RAG 与智能体",
            "max_items": 5,
            "min_score": 6,
            "max_selected_per_source": 2,
            "profile": "test",
        }

        with (
            patch.dict(os.environ, {"LLM_PROVIDER": "mimo", "MIMO_API_KEY": "sk-test"}, clear=True),
            patch("filter_llm._call_openai_compat_batch", return_value=mock_scores),
            self.assertLogs("filter_llm", level="WARNING") as cm,
        ):
            selected = filter_llm.filter_topic_items(items, topic_cfg, no_llm=False)

        self.assertEqual(len(selected), 2)
        joined_logs = "\n".join(cm.output)
        self.assertIn("缺失 1 个 id", joined_logs)
        self.assertIn(items[1].id, joined_logs)

    def test_partial_batch_failure_local_fallback(self) -> None:
        """When batch 2 fails, batch 1 LLM results are preserved and only batch 2 degrades."""
        # 45 items -> Batch 1 (40 items), Batch 2 (5 items)
        batch1_items = [self._make_item(i, f"SrcB1_{i % 3}", i) for i in range(1, 41)]
        batch2_items = [
            self._make_item(41 + j, "SrcB2", 50 + j, text="rag rerank mcp agent")
            for j in range(5)
        ]
        all_items = batch1_items + batch2_items

        # Batch 1 returns 2 items >= min_score (8, 7) and 38 items scored 3
        batch1_scores = [
            {
                "id": item.id,
                "score": 8 if idx == 0 else (7 if idx == 1 else 3),
                "title_zh": f"LLM-Keep-{idx}",
                "summary": "LLM 摘要",
                "why": "检索与工具调用环节",
            }
            for idx, item in enumerate(batch1_items)
        ]

        call_count = 0

        def fake_call(**kwargs: object) -> list[dict[str, object]]:
            nonlocal call_count
            call_count += 1
            if call_count == 1:
                return batch1_scores
            raise RuntimeError("simulated batch 2 failure")

        topic_cfg = {
            "name": "RAG 与智能体",
            "max_items": 4,
            "min_score": 6,
            "max_selected_per_source": 2,
            "profile": "test",
            "fallback_keywords": ["rag", "rerank", "mcp", "agent"],
        }

        with (
            patch.dict(os.environ, {"LLM_PROVIDER": "mimo", "MIMO_API_KEY": "sk-test"}, clear=True),
            patch("filter_llm._call_openai_compat_batch", side_effect=fake_call),
            self.assertLogs("filter_llm", level="WARNING") as cm,
        ):
            selected = filter_llm.filter_topic_items(all_items, topic_cfg, no_llm=False)

        self.assertEqual(call_count, 2)
        # First 2 items must be the preserved LLM winners from batch 1;
        # Next 2 items come from batch 2's local fallback (capped at 2 by max_selected_per_source).
        self.assertEqual(len(selected), 4)
        self.assertEqual([d.title_zh for d in selected[:2]], ["LLM-Keep-0", "LLM-Keep-1"])
        self.assertTrue(all(d.why.startswith("降级模式：") for d in selected[2:]))
        self.assertTrue(all(d.source_name == "SrcB2" for d in selected[2:]))
        self.assertTrue(any("仅对该批次做关键词降级" in line for line in cm.output))

    def test_llm_provider_selection(self) -> None:
        with patch.dict(
            os.environ,
            {"GEMINI_API_KEY": "g-key", "MIMO_API_KEY": "m-key"},
            clear=True,
        ):
            provider, cfg = filter_llm.resolve_llm_provider()  # type: ignore[misc]
            self.assertEqual(provider, "gemini")
            self.assertEqual(cfg["model"], filter_llm.DEFAULT_GEMINI_MODEL)

        with patch.dict(
            os.environ,
            {"LLM_PROVIDER": "mimo", "GEMINI_API_KEY": "g-key", "MIMO_API_KEY": "m-key"},
            clear=True,
        ):
            provider, cfg = filter_llm.resolve_llm_provider()  # type: ignore[misc]
            self.assertEqual(provider, "mimo")
            self.assertEqual(cfg["model"], filter_llm.DEFAULT_MIMO_MODEL)

        with patch.dict(
            os.environ,
            {"MIMO_TOKEN_PLAN_SETTING": "MIMO_API_KEY=m-key\nMIMO_MODEL=mimo-v2.6-flash"},
            clear=True,
        ):
            provider, cfg = filter_llm.resolve_llm_provider()  # type: ignore[misc]
            self.assertEqual(provider, "mimo")
            self.assertEqual(cfg["model"], "mimo-v2.6-flash")

        with patch.dict(os.environ, {"LLM_PROVIDER": "gemini"}, clear=True):
            self.assertIsNone(filter_llm.resolve_llm_provider())


class TestFeedLayer(unittest.TestCase):
    def _feed_cfg(self, retention_days: int = 14) -> dict[str, object]:
        return {
            "title": "Test Digest",
            "description": "Test",
            "link": "https://example.com/",
            "retention_days": retention_days,
        }

    def _make_digest(
        self,
        slug: str,
        score: int,
        published: datetime,
        title_zh: str | None = None,
    ) -> DigestItem:
        link = f"https://example.com/{slug}"
        return DigestItem(
            id=link,
            title_zh=title_zh or f"标题-{slug}",
            link=link,
            summary=f"摘要-{slug}",
            why=f"检索环节-{slug}",
            score=score,
            published=published,
            source_name="arXiv RAG",
            topic="RAG 与智能体",
        )

    def test_new_item_uses_build_time_and_includes_orig_date(self) -> None:
        """a) New item pubDate equals build_time (not original publish time) and description includes 原文发布：YYYY-MM-DD."""
        orig_pub = datetime(2026, 12, 9, 15, 30, 0, tzinfo=timezone.utc)
        build_time = datetime(2026, 12, 12, 8, 0, 0, tzinfo=timezone.utc)
        item = self._make_digest("new-1", score=8, published=orig_pub)

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "feed.xml"
            total = feed.write_feed([item], self._feed_cfg(), out_path, now=build_time)
            self.assertEqual(total, 1)

            parsed = feedparser.parse(out_path.read_bytes())
            self.assertFalse(parsed.bozo)
            self.assertEqual(len(parsed.entries), 1)
            entry = parsed.entries[0]
            self.assertEqual(parsedate_to_datetime(entry.published), build_time)
            self.assertIn("<strong>原文发布：</strong>2026-12-09", entry.summary)
            self.assertIn("原文发布：2026-12-09", fetch.strip_html(entry.summary))

    def test_merge_preserves_existing_pubdate(self) -> None:
        """b) Merging an already-existing guid preserves its original feed pubDate."""
        orig_pub = datetime(2026, 12, 9, 10, 0, 0, tzinfo=timezone.utc)
        first_write = datetime(2026, 12, 10, 8, 0, 0, tzinfo=timezone.utc)
        second_write = datetime(2026, 12, 12, 8, 0, 0, tzinfo=timezone.utc)
        item = self._make_digest("same-guid", score=8, published=orig_pub)

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "feed.xml"
            feed.write_feed([item], self._feed_cfg(), out_path, now=first_write)
            feed.write_feed([item], self._feed_cfg(), out_path, now=second_write)

            parsed = feedparser.parse(out_path.read_bytes())
            self.assertFalse(parsed.bozo)
            self.assertEqual(len(parsed.entries), 1)
            self.assertEqual(parsedate_to_datetime(parsed.entries[0].published), first_write)

    def test_retention_days_prunes_old_entries(self) -> None:
        """c) Entries older than retention_days since first inclusion are pruned."""
        day0 = datetime(2026, 11, 20, 8, 0, 0, tzinfo=timezone.utc)
        day15 = day0 + timedelta(days=15)
        old_item = self._make_digest("old-1", score=7, published=day0 - timedelta(days=1))
        fresh_item = self._make_digest("fresh-1", score=8, published=day15 - timedelta(days=2))

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "feed.xml"
            feed.write_feed([old_item], self._feed_cfg(retention_days=14), out_path, now=day0)
            total = feed.write_feed([fresh_item], self._feed_cfg(retention_days=14), out_path, now=day15)
            self.assertEqual(total, 1)

            parsed = feedparser.parse(out_path.read_bytes())
            self.assertFalse(parsed.bozo)
            self.assertEqual([e.link for e in parsed.entries], [fresh_item.link])

    def test_batch_new_items_pubdate_decreases_by_score(self) -> None:
        """d) Multiple new items in one batch get pubDate strictly decreasing by score (1s step)."""
        orig_pub = datetime(2026, 12, 10, 12, 0, 0, tzinfo=timezone.utc)
        build_time = datetime(2026, 12, 12, 8, 0, 10, tzinfo=timezone.utc)
        # Intentionally pass unsorted scores to verify feed.py sorts by score desc
        items = [
            self._make_digest("score-6", score=6, published=orig_pub, title_zh="S6"),
            self._make_digest("score-9", score=9, published=orig_pub, title_zh="S9"),
            self._make_digest("score-7", score=7, published=orig_pub, title_zh="S7"),
        ]

        with tempfile.TemporaryDirectory() as td:
            out_path = Path(td) / "feed.xml"
            feed.write_feed(items, self._feed_cfg(), out_path, now=build_time)

            parsed = feedparser.parse(out_path.read_bytes())
            self.assertFalse(parsed.bozo)
            self.assertEqual([e.title for e in parsed.entries], ["S9", "S7", "S6"])
            pub_times = [parsedate_to_datetime(e.published) for e in parsed.entries]
            self.assertEqual(
                pub_times,
                [
                    build_time,
                    build_time - timedelta(seconds=1),
                    build_time - timedelta(seconds=2),
                ],
            )


if __name__ == "__main__":
    unittest.main()
