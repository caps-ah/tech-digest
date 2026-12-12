"""Entrypoint for the personal tech digest pipeline (Stage 1 deterministic pipeline)."""

from __future__ import annotations

import argparse
from collections import Counter
from datetime import datetime, timezone
import logging
from pathlib import Path
import sys
from typing import Any

import yaml

from feed import write_feed
from fetch import DEFAULT_MAX_PER_SOURCE, fetch_topic_items
from filter_llm import filter_topic_items
from models import DigestItem, Item, SourceFetchStat
from state import SeenState

DEFAULT_DRY_RUN_OUT = "out_feed.xml"
SEEN_RETENTION_DAYS = 30


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="个人前沿信息简报生成器（RSS 2.0）")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：输出到 out_feed.xml（或 --out 指定路径），不覆盖正式 feed.xml，不写 seen.json",
    )
    parser.add_argument(
        "--no-llm",
        action="store_true",
        help="跳过 LLM，直接走关键词命中数降级排序",
    )
    parser.add_argument(
        "--config",
        default="config.yaml",
        help="配置文件路径（默认：config.yaml）",
    )
    parser.add_argument(
        "--state",
        default="seen.json",
        help="去重状态文件路径（默认：seen.json）",
    )
    parser.add_argument(
        "--out",
        default=None,
        help="覆盖输出 RSS 文件路径",
    )
    return parser.parse_args(argv)


def load_config(path: Path) -> dict[str, Any]:
    with path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"配置文件格式无效: {path}")
    return data


def print_topic_summary_table(topic_name: str, stats: list[SourceFetchStat]) -> None:
    """Print an observability summary table across all sources for one topic."""
    print(f"\n=== 主题 [{topic_name}] 运行汇总表（共 {len(stats)} 个源） ===")
    header = (
        f"{'信息源':<28} | {'状态':<4} | {'抓取(原/窗/筛/限)':<18} | "
        f"{'进入候选':>8} | {'最终入选':>8} | 失败原因"
    )
    print(header)
    print("-" * len(header))

    failed = 0
    total_raw = 0
    total_candidates = 0
    total_selected = 0

    for st in stats:
        status = "OK" if st.ok else "FAIL"
        if not st.ok:
            failed += 1
        total_raw += st.raw_count
        total_candidates += st.candidate_count
        total_selected += st.selected_count
        fetch_cols = f"{st.raw_count}/{st.in_window_count}/{st.matched_count}/{st.capped_count}"
        reason = st.error or "-"
        print(
            f"{st.name:<28} | {status:<4} | {fetch_cols:<18} | "
            f"{st.candidate_count:>8} | {st.selected_count:>8} | {reason}"
        )

    print("-" * len(header))
    print(
        f"总计：成功 {len(stats) - failed}/{len(stats)} 个源（失败 {failed}），"
        f"原始抓取 {total_raw} 条，进入候选 {total_candidates} 条，最终入选 {total_selected} 条"
    )


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    args = parse_args(argv)

    config_path = Path(args.config)
    state_path = Path(args.state)
    config = load_config(config_path)

    settings = config.get("settings") or {}
    feed_cfg = config.get("feed") or {}
    topics = list(config.get("topics") or [])

    lookback_hours = float(settings.get("lookback_hours", 72))
    max_candidates = int(settings.get("max_candidates_per_topic", 60))
    default_max_per_source = int(settings.get("max_per_source", DEFAULT_MAX_PER_SOURCE))

    official_feed_path = Path(str(feed_cfg.get("output_path", "public/feed.xml")))
    if args.out:
        output_path = Path(args.out)
    elif args.dry_run:
        output_path = Path(DEFAULT_DRY_RUN_OUT)
    else:
        output_path = official_feed_path

    now = datetime.now(timezone.utc)
    seen_state = SeenState.load(state_path)
    logging.info("已加载去重状态：%s（共 %d 条历史记录）", state_path, len(seen_state))

    all_selected: list[DigestItem] = []
    all_unseen_candidates: list[Item] = []
    topic_reports: list[tuple[str, list[SourceFetchStat]]] = []

    for topic_cfg in topics:
        topic_name = str(topic_cfg.get("name", "未命名主题"))
        candidates, stats = fetch_topic_items(
            topic_cfg=topic_cfg,
            lookback_hours=lookback_hours,
            max_candidates=max_candidates,
            default_max_per_source=default_max_per_source,
            now=now,
        )

        unseen = seen_state.filter_unseen(candidates)
        candidate_counts = Counter(item.source_name for item in unseen)
        for st in stats:
            st.candidate_count = candidate_counts.get(st.name, 0)

        logging.info(
            "主题 [%s] 去重汇总：候选=%d，未读=%d",
            topic_name,
            len(candidates),
            len(unseen),
        )
        all_unseen_candidates.extend(unseen)

        selected = filter_topic_items(unseen, topic_cfg=topic_cfg, no_llm=args.no_llm)
        selected_counts = Counter(item.source_name for item in selected)
        for st in stats:
            st.selected_count = selected_counts.get(st.name, 0)

        logging.info("主题 [%s] 入选条目数：%d", topic_name, len(selected))
        all_selected.extend(selected)
        topic_reports.append((topic_name, stats))

    total_written = write_feed(
        new_items=all_selected,
        feed_cfg=feed_cfg,
        output_path=output_path,
        existing_path=official_feed_path,
        now=now,
    )
    logging.info("RSS 2.0 写入成功：%s（合并后共 %d 条）", output_path, total_written)

    # 仅在 RSS 成功写出后且非 dry-run 时更新 seen.json
    if args.dry_run:
        logging.info("--dry-run 模式：跳过更新 %s，未覆盖 %s", state_path, official_feed_path)
    else:
        pruned = seen_state.prune(days=SEEN_RETENTION_DAYS, now=now)
        added = seen_state.mark_seen(all_unseen_candidates, now=now)
        seen_state.save(state_path)
        logging.info(
            "已更新 %s：清理过期 %d 条，新增 %d 条，当前总计 %d 条",
            state_path,
            pruned,
            added,
            len(seen_state),
        )

    for topic_name, stats in topic_reports:
        print_topic_summary_table(topic_name, stats)

    return 0


if __name__ == "__main__":
    sys.exit(main())
