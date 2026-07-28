"""Legacy dialog-capture helpers retained for compatibility and tests.

No current production caller invokes ``DialogCapture.capture_turn``. Mira's
active runtime uses Hermes-native memory plus the structured connector and
screen paths described in the repository-root ``ARCHITECTURE.md``. This module
still provides deterministic content normalization, importance scoring, and a
best-effort legacy capture class for compatibility tests.
"""
from __future__ import annotations

import logging
import re
import time
from typing import Any, Dict, List, Tuple

from .extractor import extract_entities, is_available as extractor_available
from .store import DialogStore, DistilledStore

logger = logging.getLogger(__name__)


# ============================================================
# Importance scoring (cheap heuristic only)
# ============================================================

# Keyword sets that bump importance
_HIGH_KEYWORDS = (
    # english
    "decide", "decision", "remember", "important", "critical", "urgent",
    "deadline", "promise", "commit", "agree", "plan to", "will do",
    # chinese
    "决定", "记住", "重要", "紧急", "deadline", "承诺", "答应", "约定",
    "我要做", "明天", "下周", "周三", "周五", "今晚",
)

_LOW_KEYWORDS = (
    "thanks", "ok", "good", "sure", "yes", "no",
    "谢谢", "好", "嗯", "对", "是的", "明白", "没问题",
)

# Words signaling commitment-like statements
_COMMITMENT_PATTERNS = [
    re.compile(r"我.{0,10}(?:答应|承诺|保证|会|要)"),
    re.compile(r"(?:周[一二三四五六日]|今[天晚]|明[天晚]|下周)前.{0,30}"),
    re.compile(r"(?:remind me|提醒我).{0,40}", re.IGNORECASE),
]


def normalize_content(content: Any) -> str:
    """Reduce hermes message content to a plain string.

    hermes messages can carry:
      - str: plain text (the common case)
      - list of OpenAI content blocks for multimodal turns:
        [{"type": "text", "text": "..."},
         {"type": "image_url", "image_url": {"url": "data:image/..."}}]
        (mac-app emits these for voice + cursor crop / screen thumb attachments)
      - None or any other shape: best-effort str()

    Image blocks are replaced with a "[image]" placeholder because this
    text-only entity-extraction path must not forward image bytes. Other
    model-backed screenshot flows have different boundaries; see the
    repository-root ``SECURITY.md``.
    """
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type", "")
            if btype == "text":
                t = block.get("text", "")
                if isinstance(t, str):
                    parts.append(t)
            elif btype in ("image_url", "image", "input_image"):
                parts.append("[image]")
            elif btype in ("audio", "input_audio"):
                parts.append("[audio]")
            # silently drop unknown block types
        return "\n".join(p for p in parts if p)
    # Last resort
    return str(content)


def score_dialog_importance(role: str, content: Any) -> float:
    """Return a 0.0-10.0 importance score using a cheap heuristic.

    Tuning notes:
    - Empty / very short / pure ack messages: 1-3
    - Normal info exchange: 3-5
    - Decisions / commitments / urgent: 6-8
    - Strong commitment + deadline + named entity: 8-9

    Defensive: accepts any content type (str / list / None / other), see
    ``normalize_content`` for the reduction rules.
    """
    text = normalize_content(content).strip()
    if not text:
        return 1.0
    n = len(text)

    # base from length (0.5 - 4.0)
    if n < 5:
        base = 1.0
    elif n < 30:
        base = 2.5
    elif n < 200:
        base = 4.0
    elif n < 1000:
        base = 5.0
    else:
        base = 6.0  # very long messages tend to carry more info

    low = text.lower()

    # ack penalty
    if any(low == k.lower() or low.strip(".!?。！？") == k.lower()
           for k in _LOW_KEYWORDS):
        return 1.5

    # high-keyword boost
    high_hits = sum(1 for k in _HIGH_KEYWORDS if k.lower() in low)
    if high_hits >= 2:
        base += 2.5
    elif high_hits == 1:
        base += 1.5

    # commitment pattern boost (user side stronger)
    if role == "user":
        for p in _COMMITMENT_PATTERNS:
            if p.search(text):
                base += 2.0
                break

    return max(1.0, min(10.0, base))


# ============================================================
# Capture pipeline
# ============================================================

class DialogCapture:
    """Wires DialogStore (L1) + entity_extractor + DistilledStore (L2)."""

    # Cap at this importance — below it, we DON'T call entity LLM (cost guard)
    ENTITY_EXTRACTION_THRESHOLD = 4.0

    def __init__(self, dialog_store: DialogStore, distilled_store: DistilledStore):
        self.dialog = dialog_store
        self.distilled = distilled_store
        self._extractor_available = extractor_available()
        if not self._extractor_available:
            logger.warning(
                "Entity extractor unavailable (no Kimi Open Platform API key). "
                "Dialog will be captured but no entities extracted."
            )

    # ---------- public API ----------

    def capture_turn(
        self,
        session_id: str,
        user_content: Any,
        assistant_content: Any,
    ) -> Tuple[str, str, List[Dict[str, Any]]]:
        """Capture a complete user → assistant turn.

        Accepts any content shape (str / multimodal list / None) — see
        ``normalize_content``. Returns (user_event_id, assistant_event_id,
        extracted_entities).
        """
        # Normalize once, reuse everywhere downstream. Original content is
        # preserved in jsonl as-is so we don't lose multimodal structure.
        user_text = normalize_content(user_content)
        ast_text = normalize_content(assistant_content)

        # 1. Score + persist user event (jsonl keeps original content, so
        #    multimodal turns are recoverable later if we want to look at
        #    the image attachments).
        user_imp = score_dialog_importance("user", user_content)
        user_event = {
            "type": "user_message",
            "role": "user",
            "content": user_content if isinstance(user_content, str) else user_text,
            "importance": user_imp,
            "entities": [],
            "redacted": False,
            "multimodal": isinstance(user_content, list),
        }
        user_eid = self.dialog.append(session_id, user_event)

        # 2. Score + persist assistant event
        ast_imp = score_dialog_importance("assistant", assistant_content)
        ast_event = {
            "type": "assistant_message",
            "role": "assistant",
            "content": assistant_content if isinstance(assistant_content, str) else ast_text,
            "importance": ast_imp,
            "entities": [],
            "redacted": False,
            "multimodal": isinstance(assistant_content, list),
        }
        ast_eid = self.dialog.append(session_id, ast_event)

        # 3. Decide whether to run entity extraction
        max_imp = max(user_imp, ast_imp)
        entities: List[Dict[str, Any]] = []

        if not self._extractor_available:
            logger.debug("entity extraction skipped (no API key)")
        elif max_imp < self.ENTITY_EXTRACTION_THRESHOLD:
            logger.debug("entity extraction skipped (importance %.1f < %.1f)",
                         max_imp, self.ENTITY_EXTRACTION_THRESHOLD)
        else:
            # Use NORMALIZED text only — never pass image/audio bytes
            # to a remote LLM (privacy red line).
            text_blob = f"User: {user_text}\n\nAssistant: {ast_text}"
            try:
                # 60s timeout kept for API compatibility with older extractor
                # call sites; HelperAgentFactory owns the actual runtime path.
                entities = extract_entities(text_blob, timeout=60.0)
            except Exception as e:
                logger.warning("entity extraction crashed: %s", e)
                entities = []

        # 4. Upsert entities + reverse refs
        ts = int(time.time() * 1000)
        # 收集每个 distilled.upsert 成功 entity, 在 loop 完后批量 mirror
        # 到 semantic memory。lazy import 防 capture ↔ memory
        # 子包之间 init cycle (memory.ingest_bridge import 了 store.DistilledStore
        # 间接走 store.py, 而 capture.py 也 import store.py)。
        r5_mirror_queue: List[Dict[str, Any]] = []
        for ent in entities:
            try:
                eid = self.distilled.upsert_entity(
                    type_=ent["type"],
                    canonical_name=ent["canonical_name"],
                    aliases=ent.get("aliases"),
                    attributes=ent.get("attributes"),
                    importance_delta=max_imp / 5.0,  # 1.0 * (max_imp/5)
                    source="dialog",
                )
                # Reverse ref to BOTH the user and assistant events
                self.distilled.add_entity_event_ref(eid, user_eid, "dialog", ts)
                self.distilled.add_entity_event_ref(eid, ast_eid, "dialog", ts)
                self.distilled.audit(
                    actor="capture",
                    action="add",
                    target_table="entities",
                    target_id=eid,
                    detail=f"type={ent['type']} name={ent['canonical_name']}",
                )
                r5_mirror_queue.append({
                    "type": ent["type"],
                    "canonical_name": ent["canonical_name"],
                    "distilled_entity_id": eid,
                    "aliases": ent.get("aliases") or [],
                    "attributes": ent.get("attributes") or {},
                })
            except Exception as e:
                logger.warning("upsert_entity failed for %r: %s", ent, e)
                continue

        # ── Entity mirror, best-effort ───────────────────────────────
        if r5_mirror_queue:
            try:
                from .memory.ingest_bridge import mirror_entity_to_r5
            except Exception as e:
                logger.debug(
                    "capture: ingest_bridge import failed (%s); skip mirror", e,
                )
            else:
                for item in r5_mirror_queue:
                    mirror_entity_to_r5(
                        entity_type=item["type"],
                        canonical_name=item["canonical_name"],
                        distilled_entity_id=item["distilled_entity_id"],
                        aliases=item["aliases"],
                        attributes=item["attributes"],
                        source="dialog",
                        timestamp_ms=ts,
                    )

        return user_eid, ast_eid, entities
