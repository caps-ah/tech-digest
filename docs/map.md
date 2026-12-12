# 代码地图（docs/map.md）

## 入口与主调用链
- 入口：`main.py` (`main` / `parse_args`)，支持 `--dry-run`、`--no-llm`、`--config`、`--state`、`--out`。
- 数据流（逐 topic 执行，跨模块通过 `models.py` 的 dataclass 传递）：
  1. `main.load_config` 读 `config.yaml` → `SeenState.load` 读 `seen.json`
  2. `fetch.fetch_topic_items` → 逐源调 `fetch.fetch_source` 产出 `(list[Item], list[SourceFetchStat])`
  3. `SeenState.filter_unseen` 过滤已处理链接（`main.py` 汇总未读候选待写回）
  4. `filter_llm.filter_topic_items` 产出 `list[DigestItem]`
  5. `feed.write_feed` 读取正式 `feed.xml` 增量合并、过期清理并原子写盘
  6. 仅在写盘成功且非 `--dry-run` 时执行 `SeenState.prune(30)` → `mark_seen` → `save`
  7. `main.print_topic_summary_table` 输出各源漏斗统计表

## 模块职责与关键函数
- `models.py`：跨阶段契约 `Item`（抓取项，`id == link`）、`DigestItem`（入选简报项）、`SourceFetchStat`（单源 raw/window/matched/capped/candidate/selected 与错误归因）。
- `fetch.py`：
  - `fetch_source`：默认 15s 超时（支持每源 `timeout_seconds` 覆盖并拒绝非正数），对 `502/503/504` 及超时/连接异常退避 2s 重试 1 次；非 200 或解析 0 条记失败；HTML 清洗并截断 600 字；按 `lookback_hours`、词边界 `keyword_matches`（ASCII 用 `(?<!\w)...(?!\w)`，非 ASCII 用子串）过滤后，**先按单源时间倒序截断 `max_per_source`**。
  - `fetch_topic_items`：相邻 `arxiv.org` 请求间隔 ≥3s；跨源按 `link` 去重（留更新者），最后时间倒序截断 `max_candidates_per_topic`。
- `state.py`：`SeenState` 管理 `{link: utc_iso}` 字典；`save` 用同目录临时文件 + `os.replace` 原子写；`prune` 同时清理超期与非法时间戳条目；所有送入筛选的未读候选（含未入选）均会被 `mark_seen`。
- `filter_llm.py`：
  - `resolve_llm_provider`：解析 provider 与模型；`filter_topic_items` 按 `BATCH_SIZE=40` 分批调用，单批指数退避（2s/4s/8s，最多重试 3 次），**单批失败仅该批走 `_fallback_score_batch` 局部降级**，成功批次结果保留且排序优先于降级条目。
  - `_call_gemini_batch`（`google-genai`，`response_mime_type="application/json"` + `types.Schema` 数组）与 `_call_openai_compat_batch`（`requests.post` `/chat/completions`，`timeout=180s`，`max_completion_tokens=8192`，`response_format={"type":"json_object"}`）；均不开工具。
  - `_convert_batch_llm_results` 校验返回 `id` 集合，遗漏或未知 `id` 记 `WARNING`；剔除 `< min_score` 后，由 `select_with_source_cap` 按 `max_selected_per_source` 截断（不低分补满）。
- `feed.py`：`write_feed` 用 `ElementTree` 读旧 `existing_path`（`--dry-run` 仍读正式 `public/feed.xml` 做合并预览但写到 `out_feed.xml`），按 `guid` 去重；新条目以首次写入时间作为 `pubDate`（同批按分数降序依次减 1 秒），原文发布日期（`YYYY-MM-DD`）写入 `<description>`；合并时保留旧条目原 `pubDate`，`retention_days` 自首次收录起算；剔除非法 XML 控制字符，`<description>` 用 CDATA 并转义 `]]>`；临时文件 + `os.replace` 原子写。
- `test_digest.py`：`unittest` 离线测试（13 项），分 `TestFetchLayer` / `TestFilterLayer` / `TestFeedLayer` 三类，mock `requests.get` 与 `_call_openai_compat_batch`；复用顶层辅助函数 `_make_rss_bytes`（拼装最小 RSS 2.0 字节流）和 `_fake_response`（构造 mock 响应对象）。

## 配置与环境变量流向
- `config.yaml`：
  - `settings`：`lookback_hours`(72)、`max_candidates_per_topic`(60)、`max_per_source`(8) → `main.py` → `fetch.py`。
  - `feed`：`title`/`description`/`link`/`output_path`/`retention_days`(14) → `main.py` → `feed.py`。
  - `topics[]`：`name`/`max_items`/`min_score`/`max_selected_per_source`(默认 2)/`profile`/`fallback_keywords`/`sources[]`（每源可选 `must_match`、`max_per_source`、`timeout_seconds`）→ `fetch.py` / `filter_llm.py`。
- 环境变量（全部仅在 `filter_llm.py` 读取，不落盘、不打印密钥）：
  - `LLM_PROVIDER`（`gemini` / `mimo`，未设时优先 `GEMINI_API_KEY`，否则回退 MiMo）
  - Gemini：`GEMINI_API_KEY`、`GEMINI_MODEL`（默认 `gemini-3.8-flash`）
  - MiMo：`MIMO_TOKEN_PLAN_SETTING`（支持 JSON/YAML/`KEY=VALUE`/`export KEY=VALUE` 别名解析）或独立 `MIMO_API_KEY`、`MIMO_BASE_URL`（默认 `https://api.xiaomimimo.com/v1`）、`MIMO_MODEL`（默认 `mimo-v2.6-pro`）
- CI/CD：`.github/workflows/daily.yml` 每天 `cron: "30 23 * * *"` 与手动触发；Python 3.11 跑 `python main.py`（注入 `LLM_PROVIDER`、`GEMINI_API_KEY`、`GEMINI_MODEL`、`MIMO_TOKEN_PLAN_SETTING`），有变更则提交 `seen.json`、`public/feed.xml`、`public/.nojekyll`，经官方 Pages actions 发布 `public/`。
