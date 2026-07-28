"""Entity extractor — pulls people / projects / topics / documents out of
dialog text via the hermes Agent architecture.

Design:
- One HelperAgent slot 'entity_extractor' (cached, lazy-init)
- Single-shot per call: messages reset, single chat() roundtrip
- Failures return [] gracefully — capture pipeline must never crash
  on extraction failure

Entity types (matches schema CHECK):
  person, project, document, application, topic, organization
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any, Dict, List, Optional

from .helper_agent import HelperAgentFactory, default_factory, resolve_slot_api

logger = logging.getLogger(__name__)


# ============================================================
# Extraction prompt
# ============================================================

_EXTRACTION_SYSTEM_PROMPT = """你是一个专门做实体抽取的助手。从用户对话片段中识别下列实体类型并以严格 JSON 数组返回：

实体类型（必须是这 6 种之一）：
- person: 人名或明确称谓
- project: 项目名
- document: 文档名
- application: 应用名
- topic: 话题
- organization: 组织名

抽取原则：
1. 只抽显式提到的实体，不要根据语境臆测。
2. 同一实体的不同写法合并到一个 entity，写在 aliases 里。
3. 临时代词（"他"、"这个"、"它"）不抽。
4. 数字、日期、布尔值、纯抽象词（"明天"、"很好"）不抽。

输出严格 JSON 数组，不要解释，不要 markdown 代码块包裹。

如果没有任何可抽实体，返回 []。"""


# ============================================================
# Public API
# ============================================================

def is_available(factory: Optional[HelperAgentFactory] = None) -> bool:
    """True if the entity_extractor slot has resolvable API credentials.

    Doesn't actually init the agent — just checks resolution chain.
    """
    api_key, _, _ = resolve_slot_api("entity_extractor")
    return api_key is not None


def extract_entities(
    text: str,
    *,
    factory: Optional[HelperAgentFactory] = None,
    timeout: float = 60.0,  # noqa: ARG001 — kept for API compat with old call sites
) -> List[Dict[str, Any]]:
    """Extract entities from a piece of text. Returns [] on any failure.

    Caller responsibilities:
    - Pre-redact any sensitive content before passing in (privacy red line)
    - Multimodal content must already be normalized to text+placeholders
      (`[image]` / `[audio]`) by capture.normalize_content
    - Upsert returned entities into DistilledStore + create entity_event_refs
    """
    if not text or not text.strip():
        return []
    if len(text) > 8000:
        logger.debug("Truncating extractor input from %d to 8000 chars", len(text))
        text = text[:8000]

    fac = factory or default_factory()
    raw = fac.call(
        slot="entity_extractor",
        ephemeral_system_prompt=_EXTRACTION_SYSTEM_PROMPT,
        user_message=text,
        enabled_toolsets=[],          # no tools needed
        reasoning_disabled=True,
    )
    if raw is None:
        # No api key OR the call failed — both surface as None from factory.
        # Distinguish via is_available() if caller cares; here we just return [].
        return []
    return _parse_extraction(raw)


# ============================================================
# Parsing
# ============================================================

_VALID_TYPES = {"person", "project", "document", "application", "topic", "organization"}


def _strip_codeblock(text: str) -> str:
    """Strip ```json ... ``` or ``` ... ``` if model insists on code blocks."""
    text = text.strip()
    if text.startswith("```"):
        text = re.sub(r"^```[a-zA-Z0-9_-]*\n?", "", text)
        text = re.sub(r"\n?```\s*$", "", text)
    return text.strip()


def _parse_extraction(raw: str) -> List[Dict[str, Any]]:
    """Parse JSON array; tolerate code blocks; filter invalid entities."""
    if not raw:
        return []
    raw = _strip_codeblock(raw)
    if not raw.startswith("["):
        idx = raw.find("[")
        if idx >= 0:
            raw = raw[idx:]
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as e:
        logger.warning("Failed to parse extractor JSON: %s | raw=%r", e, raw[:200])
        return []
    if not isinstance(data, list):
        logger.warning("Extractor output not a list: %s", type(data).__name__)
        return []

    out: List[Dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            continue
        t = item.get("type")
        name = item.get("canonical_name") or item.get("name")
        if t not in _VALID_TYPES:
            logger.debug("skip entity with bad type: %r", t)
            continue
        if not name or not isinstance(name, str) or len(name) > 200:
            continue
        aliases = item.get("aliases") or []
        if not isinstance(aliases, list):
            aliases = []
        aliases = [a for a in aliases if isinstance(a, str) and a and len(a) <= 200]
        attrs = item.get("attributes") or {}
        if not isinstance(attrs, dict):
            attrs = {}
        out.append({
            "type": t,
            "canonical_name": name.strip(),
            "aliases": aliases,
            "attributes": attrs,
        })
    return out


# ============================================================
# Backwards-compat shim for tests + callers using old fn name
# ============================================================

def resolve_extractor_api():
    """Compat shim — old API. Returns (api_key, base_url, model) for the
    'entity_extractor' slot. Used by tests that introspect resolution
    chain without actually calling the LLM."""
    return resolve_slot_api("entity_extractor")
