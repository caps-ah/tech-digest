"""LLM-based scoring/summarization (Gemini & MiMo) with relative ranking, partial fallback, and source caps."""

from __future__ import annotations

from collections import defaultdict
import json
import logging
import os
import re
import time
from typing import Any

import requests
import yaml

from models import DigestItem, Item

logger = logging.getLogger(__name__)

DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
DEFAULT_MIMO_BASE_URL = "https://api.xiaomimimo.com/v1"
DEFAULT_MIMO_MODEL = "mimo-v2.6-pro"
DEFAULT_MAX_SELECTED_PER_SOURCE = 2
OPENAI_COMPAT_TIMEOUT_SECONDS = 180
OPENAI_COMPAT_MAX_COMPLETION_TOKENS = 8192
BATCH_SIZE = 40
MAX_RETRIES = 3
BASE_BACKOFF_SECONDS = 2.0

FILTER_SYSTEM_PROMPT = """你是一名资深大模型工程技术编辑，负责为专注 RAG 与智能体二次开发的工程师筛选每日技术简报。

严格规则（必须全部遵守）：
1. 事实约束：只能依据输入的标题（title）和摘要（summary）进行判断，严禁编造原文中没有出现的指标、实验数据、版本特性或结论。
2. 信息不足处理：如果条目的标题和摘要信息不足以判断其技术价值，必须给出低分（1-4 分），并在 summary 字段明确注明「仅凭标题判断」。
3. 批内相对排序与分数分布（极其重要，必须严格拉开分数差距）：
   - 必须把本批所有候选放在一起做横向相对比较，禁止批量给同类条目打相同高分。
   - 8 分及以上（8-10 分）的条目数量**严格不得超过本批候选总数的 20%**（具体上限见用户输入）。
   - 9-10 分：极其稀缺，**只给“可直接用于生产系统、并且有明确实验数据或开源代码佐证”的内容**。
   - 8 分：高价值可落地进展，明显优于同批大多数候选，具备清晰的架构/代码/版本更新或扎实评测依据。
   - 6-7 分：与关注方向相关但偏增量改进、偏理论或工程落地细节有限，须在 6 分与 7 分间拉开梯度。
   - 1-5 分：淘汰（纯营销、融资新闻、泛泛宏观评论、琐碎补丁版本、弱相关或信息不足）。
4. 输出字段要求：
   - title_zh：简洁准确的中文标题（保留 RAG、MCP、LangGraph 等专有名词）。
   - summary：2-3 句中文技术摘要（如摘要截断或缺失，诚实注明）。
   - why：1 句话，**必须具体指出与 RAG/智能体工程实践的哪个具体环节相关**（如检索、重排、评测、记忆、工具调用、编排、上下文工程、成本稳定性等），并说明相对同批其他候选的优势或局限，禁止“很有参考价值/值得关注”等空话。
5. 完整性：必须为输入的每一条候选返回一条对应结果，id 字段必须与输入的 id 完全一致，禁止遗漏或篡改 id。"""

FILTER_USER_PROMPT_TEMPLATE = """【主题】
{topic_name}

【用户关注偏好（Profile）】
{profile}

【本批相对打分上限】
本批共 {batch_size} 条候选；8 分及以上的条目数量严格不得超过 {max_high_score} 条（20% 上限），请务必在同批内横向比较并拉开 1-10 分梯度。

【候选条目列表（JSON）】
{items_json}

请严格按 JSON 数组输出每条候选的评估结果：[{{"id", "score", "title_zh", "summary", "why"}}]。"""

FILTER_USER_PROMPT_OBJECT_TEMPLATE = """【主题】
{topic_name}

【用户关注偏好（Profile）】
{profile}

【本批相对打分上限】
本批共 {batch_size} 条候选；8 分及以上的条目数量严格不得超过 {max_high_score} 条（20% 上限），请务必在同批内横向比较并拉开 1-10 分梯度。

【候选条目列表（JSON）】
{items_json}

请严格只输出一个合法 JSON 对象，不要包含任何 Markdown 代码块或额外解释，格式必须为：
{{"items": [{{"id": "...", "score": 8, "title_zh": "...", "summary": "...", "why": "..."}}]}}"""


def _match_keywords(text: str, keywords: list[str]) -> list[str]:
    """Return distinct keywords matched in text (word-boundary aware for ASCII)."""
    matched: list[str] = []
    seen_lower: set[str] = set()
    for kw in keywords:
        kw_clean = kw.strip()
        if not kw_clean or kw_clean.lower() in seen_lower:
            continue
        if kw_clean.isascii():
            pattern = rf"(?i)(?<!\w){re.escape(kw_clean)}(?!\w)"
            hit = bool(re.search(pattern, text))
        else:
            hit = kw_clean.lower() in text.lower()
        if hit:
            matched.append(kw_clean)
            seen_lower.add(kw_clean.lower())
    return matched


def _collect_fallback_keywords(topic_cfg: dict[str, Any]) -> list[str]:
    """Collect fallback keywords from topic config (or union of source must_match)."""
    keywords = [str(k) for k in (topic_cfg.get("fallback_keywords") or [])]
    if keywords:
        return keywords
    derived: list[str] = []
    for src in topic_cfg.get("sources") or []:
        for kw in src.get("must_match") or []:
            derived.append(str(kw))
    return derived


def _resolve_max_selected_per_source(topic_cfg: dict[str, Any]) -> int:
    raw = topic_cfg.get("max_selected_per_source")
    if raw is None:
        return DEFAULT_MAX_SELECTED_PER_SOURCE
    val = int(raw)
    if val <= 0:
        raise ValueError(f"max_selected_per_source 必须为正整数，当前值: {raw!r}")
    return val


def select_with_source_cap(
    items: list[DigestItem],
    max_items: int,
    max_selected_per_source: int = DEFAULT_MAX_SELECTED_PER_SOURCE,
) -> list[DigestItem]:
    """Select up to max_items from pre-sorted eligible items, capping each source."""
    selected: list[DigestItem] = []
    source_counts: dict[str, int] = defaultdict(int)
    for item in items:
        if source_counts[item.source_name] >= max_selected_per_source:
            continue
        selected.append(item)
        source_counts[item.source_name] += 1
        if len(selected) >= max_items:
            break
    return selected


def _fallback_score_batch(
    items: list[Item],
    topic_cfg: dict[str, Any],
) -> list[DigestItem]:
    """Convert a batch of candidate Items to keyword-ranked DigestItems without truncating."""
    topic_name = str(topic_cfg["name"])
    keywords = _collect_fallback_keywords(topic_cfg)

    scored: list[tuple[int, list[str], Item]] = []
    for item in items:
        matched = _match_keywords(f"{item.title}\n{item.summary}", keywords)
        scored.append((len(matched), matched, item))

    scored.sort(key=lambda row: (row[0], row[2].published), reverse=True)

    results: list[DigestItem] = []
    for hit_count, matched, item in scored:
        summary = item.summary if item.summary else "仅凭标题判断（原文无摘要）"
        if hit_count > 0:
            preview = ", ".join(matched[:5])
            why = f"降级模式：命中 {hit_count} 个工程关键词（{preview}）"
        else:
            why = "降级模式：按发布时间排序（未命中预设关键词）"

        results.append(
            DigestItem(
                id=item.id,
                title_zh=item.title,
                link=item.link,
                summary=summary,
                why=why,
                score=min(10, hit_count),
                published=item.published,
                source_name=item.source_name,
                topic=topic_name,
            )
        )
    return results


def fallback_filter_items(
    items: list[Item],
    topic_cfg: dict[str, Any],
) -> list[DigestItem]:
    """Deterministic fallback: rank by keyword hits + recency, honoring max_selected_per_source."""
    max_items = int(topic_cfg.get("max_items", 5))
    max_per_src = _resolve_max_selected_per_source(topic_cfg)
    ranked = _fallback_score_batch(items, topic_cfg)
    return select_with_source_cap(ranked, max_items=max_items, max_selected_per_source=max_per_src)


def _build_response_schema() -> Any:
    """Build strict JSON array response_schema for google-genai."""
    from google.genai import types

    return types.Schema(
        type=types.Type.ARRAY,
        items=types.Schema(
            type=types.Type.OBJECT,
            properties={
                "id": types.Schema(type=types.Type.STRING),
                "score": types.Schema(type=types.Type.INTEGER),
                "title_zh": types.Schema(type=types.Type.STRING),
                "summary": types.Schema(type=types.Type.STRING),
                "why": types.Schema(type=types.Type.STRING),
            },
            required=["id", "score", "title_zh", "summary", "why"],
        ),
    )


def _strip_code_fence(raw_text: str) -> str:
    """Strip optional ```json ... ``` wrapper if a model returns fenced JSON."""
    text = raw_text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    return text.strip()


def _parse_llm_json(raw_text: str) -> list[dict[str, Any]]:
    """Parse and validate JSON list (or {'items': [...]}) returned by the LLM."""
    data = json.loads(_strip_code_fence(raw_text))
    if isinstance(data, dict) and isinstance(data.get("items"), list):
        data = data["items"]
    if not isinstance(data, list):
        raise ValueError("LLM response JSON is not a list or {'items': [...]}")
    validated: list[dict[str, Any]] = []
    for entry in data:
        if not isinstance(entry, dict):
            raise ValueError("LLM response element is not an object")
        for key in ("id", "score", "title_zh", "summary", "why"):
            if key not in entry:
                raise ValueError(f"Missing required field '{key}' in LLM response")
        validated.append(
            {
                "id": str(entry["id"]),
                "score": int(round(float(entry["score"]))),
                "title_zh": str(entry["title_zh"]).strip(),
                "summary": str(entry["summary"]).strip(),
                "why": str(entry["why"]).strip(),
            }
        )
    return validated


def _parse_mimo_settings() -> tuple[str, str, str] | None:
    """Parse OpenAI-compatible MiMo config from MIMO_TOKEN_PLAN_SETTING or MIMO_* env vars.

    Returns (api_key, base_url, model) if an API key is configured, otherwise None.
    """
    raw = os.environ.get("MIMO_TOKEN_PLAN_SETTING", "").strip()
    parsed: dict[str, str] = {}

    if raw:
        loaded: Any = None
        try:
            loaded = json.loads(raw)
        except json.JSONDecodeError:
            try:
                loaded = yaml.safe_load(raw)
            except yaml.YAMLError:
                loaded = None

        if isinstance(loaded, dict):
            for k, v in loaded.items():
                if v is not None:
                    parsed[str(k).strip().lower()] = str(v).strip()
        else:
            for line in raw.splitlines():
                stripped = line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                if stripped.startswith("export "):
                    stripped = stripped[7:].strip()
                if "=" in stripped:
                    k, v = stripped.split("=", 1)
                elif ":" in stripped:
                    k, v = stripped.split(":", 1)
                else:
                    continue
                parsed[k.strip().lower()] = v.strip().strip('"').strip("'")

    def _pick(*keys: str) -> str:
        for key in keys:
            val = parsed.get(key, "").strip()
            if val:
                return val
        return ""

    api_key = _pick("api_key", "mimo_api_key", "api", "key", "token") or os.environ.get(
        "MIMO_API_KEY", ""
    ).strip()
    if not api_key:
        return None

    base_url = (
        _pick("base_url", "mimo_base_url", "url", "endpoint", "api_base")
        or os.environ.get("MIMO_BASE_URL", "").strip()
        or DEFAULT_MIMO_BASE_URL
    )
    model = (
        _pick("model", "mimo_model", "model_name")
        or os.environ.get("MIMO_MODEL", "").strip()
        or DEFAULT_MIMO_MODEL
    )
    return api_key, base_url, model


def resolve_llm_provider() -> tuple[str, dict[str, str]] | None:
    """Resolve active LLM provider from LLM_PROVIDER env var and available credentials."""
    explicit = os.environ.get("LLM_PROVIDER", "").strip().lower()
    gemini_key = os.environ.get("GEMINI_API_KEY", "").strip()
    gemini_model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
    mimo_cfg = _parse_mimo_settings()

    if explicit:
        if explicit == "gemini":
            if gemini_key:
                return "gemini", {"api_key": gemini_key, "model": gemini_model}
            logger.warning("LLM_PROVIDER=gemini 但未检测到 GEMINI_API_KEY，将降级为关键词排序")
            return None
        if explicit == "mimo":
            if mimo_cfg is not None:
                api_key, base_url, model = mimo_cfg
                return "mimo", {"api_key": api_key, "base_url": base_url, "model": model}
            logger.warning("LLM_PROVIDER=mimo 但未检测到 MIMO_TOKEN_PLAN_SETTING 或 MIMO_API_KEY，将降级为关键词排序")
            return None
        logger.warning("未知 LLM_PROVIDER=%r（仅支持 gemini / mimo），将降级为关键词排序", explicit)
        return None

    if gemini_key:
        return "gemini", {"api_key": gemini_key, "model": gemini_model}
    if mimo_cfg is not None:
        api_key, base_url, model = mimo_cfg
        return "mimo", {"api_key": api_key, "base_url": base_url, "model": model}
    return None


def _max_high_score_count(batch_size: int) -> int:
    return max(1, int(batch_size * 0.2))


def _call_openai_compat_batch(
    api_key: str,
    base_url: str,
    model_name: str,
    topic_name: str,
    profile: str,
    batch: list[Item],
) -> list[dict[str, Any]]:
    """Call OpenAI-compatible /chat/completions endpoint via requests (pure text-in, JSON-out)."""
    endpoint = base_url.rstrip("/")
    if not endpoint.endswith("/chat/completions"):
        endpoint = f"{endpoint}/chat/completions"

    payload_items = [
        {
            "id": item.id,
            "source": item.source_name,
            "title": item.title,
            "summary": item.summary,
        }
        for item in batch
    ]
    user_prompt = FILTER_USER_PROMPT_OBJECT_TEMPLATE.format(
        topic_name=topic_name,
        profile=profile.strip(),
        batch_size=len(batch),
        max_high_score=_max_high_score_count(len(batch)),
        items_json=json.dumps(payload_items, ensure_ascii=False, indent=2),
    )

    body = {
        "model": model_name,
        "messages": [
            {"role": "system", "content": FILTER_SYSTEM_PROMPT},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.2,
        "max_completion_tokens": OPENAI_COMPAT_MAX_COMPLETION_TOKENS,
        "stream": False,
        "response_format": {"type": "json_object"},
    }
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }

    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            resp = requests.post(
                endpoint,
                headers=headers,
                json=body,
                timeout=OPENAI_COMPAT_TIMEOUT_SECONDS,
            )
            resp.raise_for_status()
            data = resp.json()
            choices = data.get("choices") or []
            if not choices:
                raise ValueError("Empty choices in OpenAI-compatible LLM response")
            content = str((choices[0].get("message") or {}).get("content") or "").strip()
            if not content:
                raise ValueError("Empty message content from OpenAI-compatible LLM")
            return _parse_llm_json(content)
        except Exception as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                delay = BASE_BACKOFF_SECONDS * (2**attempt)
                logger.warning(
                    "LLM 调用失败（第 %d/%d 次重试前等待 %.1fs）: %s",
                    attempt + 1,
                    MAX_RETRIES,
                    delay,
                    exc,
                )
                time.sleep(delay)

    assert last_error is not None
    raise last_error


def _call_gemini_batch(
    client: Any,
    model_name: str,
    topic_name: str,
    profile: str,
    batch: list[Item],
) -> list[dict[str, Any]]:
    """Call Gemini once (with up to MAX_RETRIES exponential backoff) for a batch of items."""
    from google.genai import types

    payload = [
        {
            "id": item.id,
            "source": item.source_name,
            "title": item.title,
            "summary": item.summary,
        }
        for item in batch
    ]
    user_prompt = FILTER_USER_PROMPT_TEMPLATE.format(
        topic_name=topic_name,
        profile=profile.strip(),
        batch_size=len(batch),
        max_high_score=_max_high_score_count(len(batch)),
        items_json=json.dumps(payload, ensure_ascii=False, indent=2),
    )

    config = types.GenerateContentConfig(
        system_instruction=FILTER_SYSTEM_PROMPT,
        temperature=0.2,
        response_mime_type="application/json",
        response_schema=_build_response_schema(),
    )

    last_error: Exception | None = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            response = client.models.generate_content(
                model=model_name,
                contents=user_prompt,
                config=config,
            )
            raw_text = (response.text or "").strip()
            if not raw_text:
                raise ValueError("Empty response text from Gemini")
            return _parse_llm_json(raw_text)
        except Exception as exc:
            last_error = exc
            if attempt < MAX_RETRIES:
                delay = BASE_BACKOFF_SECONDS * (2**attempt)
                logger.warning(
                    "LLM 调用失败（第 %d/%d 次重试前等待 %.1fs）: %s",
                    attempt + 1,
                    MAX_RETRIES,
                    delay,
                    exc,
                )
                time.sleep(delay)

    assert last_error is not None
    raise last_error


def _convert_batch_llm_results(
    batch: list[Item],
    batch_results: list[dict[str, Any]],
    topic_name: str,
    min_score: int,
    batch_index: int,
) -> list[DigestItem]:
    """Validate returned IDs against the input batch, warn on omissions, and build DigestItems."""
    item_by_id = {item.id: item for item in batch}
    returned_ids = {row["id"] for row in batch_results}
    missing_ids = [item.id for item in batch if item.id not in returned_ids]
    if missing_ids:
        logger.warning(
            "主题 [%s] 第 %d 批 LLM 返回缺失 %d 个 id（未静默丢弃，请检查）: %s",
            topic_name,
            batch_index,
            len(missing_ids),
            ", ".join(missing_ids),
        )

    extra_ids = sorted(returned_ids - set(item_by_id))
    if extra_ids:
        logger.warning(
            "主题 [%s] 第 %d 批 LLM 返回了 %d 个未知 id（已忽略）: %s",
            topic_name,
            batch_index,
            len(extra_ids),
            ", ".join(extra_ids),
        )

    converted: list[DigestItem] = []
    seen_ids: set[str] = set()
    for row in batch_results:
        item_id = row["id"]
        if item_id in seen_ids or item_id not in item_by_id:
            continue
        seen_ids.add(item_id)
        score = max(1, min(10, int(row["score"])))
        if score < min_score:
            continue
        src_item = item_by_id[item_id]
        converted.append(
            DigestItem(
                id=src_item.id,
                title_zh=row["title_zh"] or src_item.title,
                link=src_item.link,
                summary=row["summary"] or src_item.summary or "仅凭标题判断",
                why=row["why"] or "符合关注偏好",
                score=score,
                published=src_item.published,
                source_name=src_item.source_name,
                topic=topic_name,
            )
        )
    return converted


def filter_topic_items(
    items: list[Item],
    topic_cfg: dict[str, Any],
    no_llm: bool = False,
) -> list[DigestItem]:
    """Score and filter candidate items for a topic using Gemini/MiMo with partial batch fallback."""
    if not items:
        return []

    topic_name = str(topic_cfg["name"])
    max_items = int(topic_cfg.get("max_items", 5))
    min_score = int(topic_cfg.get("min_score", 6))
    max_per_src = _resolve_max_selected_per_source(topic_cfg)
    profile = str(topic_cfg.get("profile") or "")

    if no_llm:
        logger.info("主题 [%s] provider=fallback (model=none, --no-llm)", topic_name)
        return fallback_filter_items(items, topic_cfg)

    resolved = resolve_llm_provider()
    if resolved is None:
        logger.warning(
            "主题 [%s] 未配置可用 LLM 凭据，provider=fallback (model=none) 降级为关键词排序",
            topic_name,
        )
        return fallback_filter_items(items, topic_cfg)

    provider_name, provider_cfg = resolved
    model_name = provider_cfg["model"]
    logger.info("主题 [%s] 本次使用 provider=%s, model=%s", topic_name, provider_name, model_name)

    gemini_client: Any = None
    if provider_name == "gemini":
        try:
            from google import genai

            gemini_client = genai.Client(api_key=provider_cfg["api_key"])
        except Exception as exc:
            logger.warning(
                "主题 [%s] 初始化 Gemini 客户端失败，降级为关键词排序: %s",
                topic_name,
                exc,
            )
            return fallback_filter_items(items, topic_cfg)

    # (is_llm_result, DigestItem) — LLM-verified items rank ahead of locally degraded fallback items
    scored_pool: list[tuple[bool, DigestItem]] = []
    total_batches = (len(items) + BATCH_SIZE - 1) // BATCH_SIZE

    for batch_idx, start in enumerate(range(0, len(items), BATCH_SIZE), start=1):
        batch = items[start : start + BATCH_SIZE]
        logger.info(
            "主题 [%s] [%s / %s] 评估第 %d/%d 批（第 %d-%d 条，共 %d 条）",
            topic_name,
            provider_name,
            model_name,
            batch_idx,
            total_batches,
            start + 1,
            start + len(batch),
            len(items),
        )
        try:
            if provider_name == "gemini":
                batch_results = _call_gemini_batch(
                    client=gemini_client,
                    model_name=model_name,
                    topic_name=topic_name,
                    profile=profile,
                    batch=batch,
                )
            else:
                batch_results = _call_openai_compat_batch(
                    api_key=provider_cfg["api_key"],
                    base_url=provider_cfg["base_url"],
                    model_name=model_name,
                    topic_name=topic_name,
                    profile=profile,
                    batch=batch,
                )
            batch_items = _convert_batch_llm_results(
                batch=batch,
                batch_results=batch_results,
                topic_name=topic_name,
                min_score=min_score,
                batch_index=batch_idx,
            )
            scored_pool.extend((True, d) for d in batch_items)
        except Exception as exc:
            logger.warning(
                "主题 [%s] 第 %d/%d 批 LLM 失败，仅对该批次做关键词降级（已成功批次保留）: %s",
                topic_name,
                batch_idx,
                total_batches,
                exc,
            )
            degraded = _fallback_score_batch(batch, topic_cfg)
            scored_pool.extend((False, d) for d in degraded)

    scored_pool.sort(key=lambda pair: (pair[0], pair[1].score, pair[1].published), reverse=True)
    ordered_items = [pair[1] for pair in scored_pool]
    return select_with_source_cap(
        ordered_items,
        max_items=max_items,
        max_selected_per_source=max_per_src,
    )


__all__ = [
    "BATCH_SIZE",
    "DEFAULT_GEMINI_MODEL",
    "DEFAULT_MAX_SELECTED_PER_SOURCE",
    "DEFAULT_MIMO_BASE_URL",
    "DEFAULT_MIMO_MODEL",
    "DigestItem",
    "FILTER_SYSTEM_PROMPT",
    "FILTER_USER_PROMPT_OBJECT_TEMPLATE",
    "FILTER_USER_PROMPT_TEMPLATE",
    "fallback_filter_items",
    "filter_topic_items",
    "resolve_llm_provider",
    "select_with_source_cap",
]
