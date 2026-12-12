"""LLM-based scoring/summarization (google-genai) with retry and keyword fallback."""

from __future__ import annotations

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
OPENAI_COMPAT_TIMEOUT_SECONDS = 180
OPENAI_COMPAT_MAX_COMPLETION_TOKENS = 8192
BATCH_SIZE = 40
MAX_RETRIES = 3
BASE_BACKOFF_SECONDS = 2.0

FILTER_SYSTEM_PROMPT = """你是一名资深大模型工程技术编辑，负责为专注 RAG 与智能体二次开发的工程师筛选每日技术简报。

严格规则（必须遵守）：
1. 只能依据输入的标题（title）和摘要（summary）进行判断，严禁编造原文中没有出现的指标、实验数据、版本特性或结论。
2. 如果条目的标题和摘要信息不足以判断其技术价值，必须给出低分（1-4 分），并在 summary 字段明确注明「仅凭标题判断」。
3. 评分范围为 1-10 的整数，严格对照用户的关注偏好（profile）打分：
   - 8-10 分：高度契合工程落地，包含明确的技术方案、代码/开源项目、实验数据或重要框架更新。
   - 6-7 分：与关注方向相关且有一定参考价值。
   - 1-5 分：偏营销、融资、泛泛宏观评论、与关注方向弱相关，或信息不足。
4. title_zh 为简洁准确的中文标题（保留专有名词如 RAG、MCP、LangGraph 等）；summary 为 2-3 句中文技术摘要；why 用 1 句话说明为什么值得工程师看。
5. 必须为输入的每一条候选返回一条对应结果，id 字段必须与输入的 id 完全一致，禁止遗漏或篡改 id。"""

FILTER_USER_PROMPT_TEMPLATE = """【主题】
{topic_name}

【用户关注偏好（Profile）】
{profile}

【候选条目列表（JSON）】
{items_json}

请严格按 JSON 数组输出每条候选的评估结果：[{{"id", "score", "title_zh", "summary", "why"}}]。"""

FILTER_USER_PROMPT_OBJECT_TEMPLATE = """【主题】
{topic_name}

【用户关注偏好（Profile）】
{profile}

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


def fallback_filter_items(
    items: list[Item],
    topic_cfg: dict[str, Any],
) -> list[DigestItem]:
    """Deterministic fallback: rank candidates by keyword hit count, then recency."""
    topic_name = str(topic_cfg["name"])
    max_items = int(topic_cfg.get("max_items", 5))
    keywords = _collect_fallback_keywords(topic_cfg)

    scored: list[tuple[int, list[str], Item]] = []
    for item in items:
        matched = _match_keywords(f"{item.title}\n{item.summary}", keywords)
        scored.append((len(matched), matched, item))

    scored.sort(key=lambda row: (row[0], row[2].published), reverse=True)

    results: list[DigestItem] = []
    for hit_count, matched, item in scored[:max_items]:
        summary = item.summary if item.summary else "仅凭标题判断（原文无摘要）"
        if hit_count > 0:
            preview = ", ".join(matched[:5])
            why = f"降级模式：命中 {hit_count} 个关键词（{preview}）"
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
    """Parse and validate JSON list (or {"items": [...]}) returned by the LLM."""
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


def filter_topic_items(
    items: list[Item],
    topic_cfg: dict[str, Any],
    no_llm: bool = False,
) -> list[DigestItem]:
    """Score and filter candidate items for a topic using Gemini, with keyword fallback."""
    if not items:
        return []

    topic_name = str(topic_cfg["name"])
    max_items = int(topic_cfg.get("max_items", 5))
    min_score = int(topic_cfg.get("min_score", 6))
    profile = str(topic_cfg.get("profile") or "")

    if no_llm:
        logger.info("主题 [%s] 启用 --no-llm，直接使用关键词降级排序", topic_name)
        return fallback_filter_items(items, topic_cfg)

    gemini_api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    mimo_cfg = None if gemini_api_key else _parse_mimo_settings()

    if not gemini_api_key and mimo_cfg is None:
        logger.warning(
            "未检测到 GEMINI_API_KEY 或 MIMO_TOKEN_PLAN_SETTING，主题 [%s] 自动降级为关键词排序",
            topic_name,
        )
        return fallback_filter_items(items, topic_cfg)

    try:
        all_scores: list[dict[str, Any]] = []
        if gemini_api_key:
            from google import genai

            model_name = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_GEMINI_MODEL
            client = genai.Client(api_key=gemini_api_key)
            for start in range(0, len(items), BATCH_SIZE):
                batch = items[start : start + BATCH_SIZE]
                logger.info(
                    "主题 [%s] 调用 Gemini (%s) 评估第 %d-%d 条（共 %d 条）",
                    topic_name,
                    model_name,
                    start + 1,
                    start + len(batch),
                    len(items),
                )
                batch_results = _call_gemini_batch(
                    client=client,
                    model_name=model_name,
                    topic_name=topic_name,
                    profile=profile,
                    batch=batch,
                )
                all_scores.extend(batch_results)
        else:
            assert mimo_cfg is not None
            mimo_api_key, mimo_base_url, mimo_model = mimo_cfg
            for start in range(0, len(items), BATCH_SIZE):
                batch = items[start : start + BATCH_SIZE]
                logger.info(
                    "主题 [%s] 调用 OpenAI 兼容接口 (%s @ %s) 评估第 %d-%d 条（共 %d 条）",
                    topic_name,
                    mimo_model,
                    mimo_base_url,
                    start + 1,
                    start + len(batch),
                    len(items),
                )
                batch_results = _call_openai_compat_batch(
                    api_key=mimo_api_key,
                    base_url=mimo_base_url,
                    model_name=mimo_model,
                    topic_name=topic_name,
                    profile=profile,
                    batch=batch,
                )
                all_scores.extend(batch_results)
    except Exception as exc:
        logger.warning("主题 [%s] LLM 筛选失败，降级为关键词排序: %s", topic_name, exc)
        return fallback_filter_items(items, topic_cfg)

    item_by_id = {item.id: item for item in items}
    digest_items: list[DigestItem] = []
    seen_ids: set[str] = set()

    for row in all_scores:
        item_id = row["id"]
        if item_id in seen_ids or item_id not in item_by_id:
            continue
        score = max(1, min(10, int(row["score"])))
        if score < min_score:
            continue
        seen_ids.add(item_id)
        src_item = item_by_id[item_id]
        digest_items.append(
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

    digest_items.sort(key=lambda d: (d.score, d.published), reverse=True)
    return digest_items[:max_items]


__all__ = [
    "BATCH_SIZE",
    "DEFAULT_GEMINI_MODEL",
    "DigestItem",
    "FILTER_SYSTEM_PROMPT",
    "FILTER_USER_PROMPT_TEMPLATE",
    "fallback_filter_items",
    "filter_topic_items",
]
