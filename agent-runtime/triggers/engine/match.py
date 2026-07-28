"""Rule matcher for the unified engine.

Source-agnostic matching. The event envelope is::

    {
      "source": "screen",                  # required
      "type":   "app_activated",           # event type — matched against when.event
      "time":   "2026-05-13T...+08:00",
      "payload": {
        "bundle_id": "com.tencent.xinWeChat",
        ...                                 # source-specific extra fields
      }
    }

一条 rule 当且仅当下列全部成立时命中:

1. ``rule.source == event["source"]``
2. ``rule.enabled is True``
3. ``rule.deleted_at is None``
4. ``rule.when`` 里每一项 clause 都被 event 满足
   (参见下面的 per-key semantics)。

Per-key semantics in ``when``:

- ``event``      → 必须等于 ``event["type"]``
- ``app`` 或
  ``bundle_id`` → 必须等于 ``event["payload"]["bundle_id"]``
- ``condition``  → legacy 字段，当前忽略。
- 任何其他 key K → 先查 ``event[K]``, 再 fallback 到 ``event["payload"][K]``;
                  必须 equality 匹配。

Generic operators (suffix-based):

为了让 rule yaml 能表达更细粒度的条件，我们在 generic fallback
之上加了一层 suffix 解析。如果 when 的某个 key 以下列 suffix
结尾, 就 strip 掉 suffix → underlying field name → 应用对应 operator:

- ``<key>_in``       → ``field_value in list`` (value 必须是 list, 否则 ValueError)
- ``<key>_contains`` → case-insensitive 子串匹配 (value 必须是 str, 否则 ValueError)
- ``<key>_gt``       → ``float(field_value) > float(N)``
- ``<key>_lt``       → ``float(field_value) < float(N)``
- ``<key>_gte``      → ``float(field_value) >= float(N)``
- ``<key>_lte``      → ``float(field_value) <= float(N)``
- ``<key>_ne``       → ``field_value != V``

设计要点:

- **Backward compat**: 现有 equality 路径完全不变。后缀解析在 fallback
  之前优先级低于 ``event`` / ``app`` / ``bundle_id`` / ``condition`` 这几个
  bespoke key, 但 underlying base key (strip suffix 之后) 在做 field lookup
  时会复用同样的 bespoke 解析 —— 例如 ``bundle_id_in: [...]`` 会从
  ``payload.bundle_id`` 拿值, ``event_in: [...]`` 会从 ``event["type"]`` 拿值。
- **类型不匹配 graceful 处理**: 数字 operator (gt/lt/gte/lte) 在非数字
  field 上不 crash, 返回 False 并 debug log。
- **明显报错**: ``_in`` 用 non-list value, ``_contains`` 用 non-str value
  会 raise ValueError —— 这是 rule yaml 配错, 不是 event 数据问题, 必须让
  用户看到。``match()`` 在 outer loop 里 catch 它 + warn log + skip 这条
  rule, 不会因为一条坏 rule brick 整个 trigger tick。
- **Suffix 顺序**: 较长的 suffix 优先匹配 (``_gte`` 在 ``_gt`` 之前, 否则
  ``minutes_until_start_gte`` 会被错切成 base key ``minutes_until_start_g`` +
  operator ``_te``)。
"""
from __future__ import annotations

import logging
from typing import Any, Callable

from .rule_store import Rule

logger = logging.getLogger(__name__)


# Keys with bespoke handling. Anything not in this set (after suffix strip)
# falls through to the generic event/payload lookup.
_KEY_EVENT = "event"
_KEY_APP = "app"
_KEY_BUNDLE_ID = "bundle_id"
_KEY_CONDITION = "condition"   # legacy — ignored


# Suffix → operator name. 顺序很关键: 较长的 suffix 必须在前, 不然
# `_gte` 会被 `_gt` 抢先匹配 (e.g. `foo_gte` 会被切成 base=`foo_g`,
# suffix=`_te` 之类乱七八糟的东西)。
_OPERATOR_SUFFIXES: tuple[tuple[str, str], ...] = (
    ("_contains", "contains"),
    ("_gte", "gte"),
    ("_lte", "lte"),
    ("_ne", "ne"),
    ("_in", "in"),
    ("_gt", "gt"),
    ("_lt", "lt"),
)


def _get_from_event(event: dict[str, Any], key: str) -> Any:
    """Look up ``key`` in ``event``, then in ``event['payload']``."""
    if key in event:
        return event[key]
    payload = event.get("payload")
    if isinstance(payload, dict) and key in payload:
        return payload[key]
    return None


def _bundle_id_from_event(event: dict[str, Any]) -> Any:
    """Where the bundle_id lives by convention: ``payload.bundle_id``.
    Also tolerates a top-level ``bundle_id`` for callers that flatten."""
    payload = event.get("payload")
    if isinstance(payload, dict) and "bundle_id" in payload:
        return payload["bundle_id"]
    return event.get("bundle_id")


def _field_value_for_base_key(base_key: str, event: dict[str, Any]) -> Any:
    """从 event 里取 base_key 对应的 field value, 复用 bespoke 解析。

    用于 suffix operator (e.g. ``bundle_id_in``): strip suffix 拿到
    base_key ``bundle_id``, 然后用同样的"先看 bespoke key, 再 fallback
    generic"逻辑去取实际 field value。

    bespoke mapping:
      - ``event``                  → ``event["type"]``
      - ``app`` / ``bundle_id``    → ``payload.bundle_id`` (或顶层 bundle_id)
      - 其他                        → ``event[K]`` 优先, fallback ``payload[K]``
    """
    if base_key == _KEY_EVENT:
        return event.get("type")
    if base_key in (_KEY_APP, _KEY_BUNDLE_ID):
        return _bundle_id_from_event(event)
    return _get_from_event(event, base_key)


# ─────────────────────────────────────────────────────────────────────────────
# Operator implementations
# ─────────────────────────────────────────────────────────────────────────────

def _op_in(actual: Any, expected: Any, *, base_key: str, rule_id: str | None) -> bool:
    """``actual in expected_list``. expected 必须是 list/tuple/set, 否则
    ValueError (rule yaml 写错)。"""
    if not isinstance(expected, (list, tuple, set)):
        raise ValueError(
            f"rule {rule_id!r}: when.{base_key}_in expects a list, "
            f"got {type(expected).__name__}: {expected!r}"
        )
    # actual 为 None 时 (event 里没这个字段) 永远不命中
    if actual is None:
        return False
    try:
        return actual in expected
    except TypeError:
        # actual 是 unhashable + expected 是 set 的边角情况, 退化成线性扫
        return any(actual == item for item in expected)


def _op_contains(actual: Any, expected: Any, *, base_key: str, rule_id: str | None) -> bool:
    """Case-insensitive substring match. expected 必须是 str, 否则 ValueError。

    actual 非 str 时返回 False (e.g. payload 里这个字段是 int) —— graceful,
    不 crash。
    """
    if isinstance(expected, (list, tuple, set, dict)):
        raise ValueError(
            f"rule {rule_id!r}: when.{base_key}_contains expects a string, "
            f"got {type(expected).__name__}: {expected!r}"
        )
    if not isinstance(expected, str):
        raise ValueError(
            f"rule {rule_id!r}: when.{base_key}_contains expects a string, "
            f"got {type(expected).__name__}: {expected!r}"
        )
    if actual is None:
        return False
    try:
        return expected.lower() in str(actual).lower()
    except Exception as exc:
        logger.debug(
            "rule %r when.%s_contains: str() failed on actual value: %s",
            rule_id, base_key, exc,
        )
        return False


def _op_numeric(
    actual: Any,
    expected: Any,
    *,
    cmp: Callable[[float, float], bool],
    base_key: str,
    op_name: str,
    rule_id: str | None,
) -> bool:
    """共用 numeric 比较入口。actual / expected 都 cast 成 float;
    任意一边 cast 失败 → False + debug log。"""
    if actual is None:
        return False
    try:
        a = float(actual)
    except (TypeError, ValueError):
        logger.debug(
            "rule %r when.%s_%s: actual %r not numeric, skipping",
            rule_id, base_key, op_name, actual,
        )
        return False
    try:
        e = float(expected)
    except (TypeError, ValueError):
        # expected 不是数字 — 这是 rule yaml 写错, raise 报错
        raise ValueError(
            f"rule {rule_id!r}: when.{base_key}_{op_name} expects a numeric value, "
            f"got {type(expected).__name__}: {expected!r}"
        )
    return cmp(a, e)


def _op_ne(actual: Any, expected: Any, *, base_key: str, rule_id: str | None) -> bool:
    """``actual != expected``. 注意: actual=None vs expected=非None 也算
    not-equal (即 field 不存在的 rule 也会命中, 与直觉一致 —— "这个字段
    不等于 X" 包含"这个字段没出现"的情形)。"""
    return actual != expected


# 操作子表: name → (callable, 是否 short-name 用于报错)
_OPS: dict[str, Callable[..., bool]] = {
    "in": _op_in,
    "contains": _op_contains,
    "ne": _op_ne,
    "gt": lambda actual, expected, *, base_key, rule_id: _op_numeric(
        actual, expected,
        cmp=lambda a, e: a > e,
        base_key=base_key, op_name="gt", rule_id=rule_id,
    ),
    "lt": lambda actual, expected, *, base_key, rule_id: _op_numeric(
        actual, expected,
        cmp=lambda a, e: a < e,
        base_key=base_key, op_name="lt", rule_id=rule_id,
    ),
    "gte": lambda actual, expected, *, base_key, rule_id: _op_numeric(
        actual, expected,
        cmp=lambda a, e: a >= e,
        base_key=base_key, op_name="gte", rule_id=rule_id,
    ),
    "lte": lambda actual, expected, *, base_key, rule_id: _op_numeric(
        actual, expected,
        cmp=lambda a, e: a <= e,
        base_key=base_key, op_name="lte", rule_id=rule_id,
    ),
}


def _split_operator_suffix(key: str) -> tuple[str, str] | None:
    """Try to parse ``key`` as ``<base>_<op>``. Returns (base, op_name) or
    None if no known suffix matches.

    Edge case: key 等于 suffix 本身 (e.g. key == "_in") 不算 operator —
    base 必须非空。
    """
    for suffix, op_name in _OPERATOR_SUFFIXES:
        if key.endswith(suffix) and len(key) > len(suffix):
            base = key[: -len(suffix)]
            return base, op_name
    return None


def _when_key_matches(
    key: str,
    expected: Any,
    event: dict[str, Any],
    *,
    rule_id: str | None = None,
) -> bool:
    """Evaluate one ``when`` clause against ``event``. Returns True iff
    the event satisfies this single condition.

    Raises ``ValueError`` 当 rule yaml 用错 operator value (例如 ``_in``
    给了 string 而不是 list)。Outer ``match()`` loop catch 它并 skip 该 rule。
    """
    if key == _KEY_CONDITION:
        # Legacy v0 field; ignored entirely. Treat as "always pass"
        # so old rules don't break, but don't try to interpret it.
        return True

    if key == _KEY_EVENT:
        return event.get("type") == expected

    if key in (_KEY_APP, _KEY_BUNDLE_ID):
        return _bundle_id_from_event(event) == expected

    # 尝试 suffix operator 解析。bespoke key (event/app/bundle_id) 已经在
    # 上面拦截了, 所以这里走 generic + operator 路径。
    suffix_split = _split_operator_suffix(key)
    if suffix_split is not None:
        base_key, op_name = suffix_split
        actual = _field_value_for_base_key(base_key, event)
        op_fn = _OPS[op_name]
        return op_fn(actual, expected, base_key=base_key, rule_id=rule_id)

    # Generic fallback: pull from event top-level, falling back to payload.
    actual = _get_from_event(event, key)
    return actual == expected


def match(event: dict[str, Any], rules: list[Rule]) -> list[Rule]:
    """Return every rule whose source + when match ``event``.

    Order in the returned list mirrors order in the input ``rules`` —
    callers that care about precedence should sort their rule list
    upstream.

    一条 rule 抛 ValueError (yaml 写错, e.g. ``foo_in: "not a list"``) 不会
    crash 整个 tick: warn log + skip 该 rule, 继续看其他 rule。这样一条
    坏 rule 不能 brick 整个 trigger engine。
    """
    if not isinstance(event, dict):
        return []
    source = event.get("source")
    if not source:
        return []

    matched: list[Rule] = []
    for rule in rules:
        if rule.source != source:
            continue
        if not rule.enabled:
            continue
        if rule.deleted_at is not None:
            continue
        when = rule.when or {}
        if not isinstance(when, dict):
            continue

        try:
            ok = True
            for k, v in when.items():
                if not _when_key_matches(k, v, event, rule_id=rule.id):
                    ok = False
                    break
            if ok:
                matched.append(rule)
        except ValueError as exc:
            # Rule yaml 写错 (operator value 类型不对) — 不该 crash 整个
            # tick, warn log + skip 该 rule。
            logger.warning(
                "rule %r skipped due to malformed when clause: %s",
                rule.id, exc,
            )
            continue

    return matched


__all__ = ["match"]
