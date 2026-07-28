"""Write lightweight screen timeline summaries into L2 semantic memory.

Screen memory is intentionally source-referenced and sparse: screenshot/frame
refs are raw evidence, while L2 stores only bounded window summaries. This
module never creates people/thread/document/commitment graph facts from
screen-only input.
"""
from __future__ import annotations

import hashlib
import base64
import json
import mimetypes
import os
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional

from .memory import MemoryStore, SemanticRecord


Summarizer = Callable[[List[Dict[str, Any]]], Dict[str, Any]]

_DOUBAO_LITE_MODEL = "doubao-seed-2-0-lite-260428"
_VOLC_RESPONSES_BASE_URL = "https://ark.cn-beijing.volces.com/api/v3"
_VOLC_RESPONSES_API_MODE = "codex_responses"
_PRODUCT_KIMI_MODEL = "kimi-k2.7-code"
_STALE_KIMI_PRODUCT_MODELS = {"kimi-for-coding", "kimi-k2.6"}


class ScreenSummaryUnavailable(RuntimeError):
    """Raised by VLM summarizers when screen summary should fail closed."""

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = str(reason or "vlm_unavailable")


@dataclass
class ScreenSummaryResult:
    written: int = 0
    skipped: int = 0
    record_ids: List[str] = field(default_factory=list)
    unavailable_reason: Optional[str] = None


def run_once(
    *,
    data_root: Optional[Path] = None,
    screen_adapter: Optional[Any] = None,
    memory_store: Optional[MemoryStore] = None,
    minutes_back: int = 60,
    max_results: int = 80,
    summarizer: Optional[Summarizer] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    use_vlm: bool = True,
    now_ms: Optional[int] = None,
) -> ScreenSummaryResult:
    """One-shot screen summary worker for preset memory cron jobs.

    This is deterministic at the storage boundary: it reads screenshots through
    ``ScreenAdapter``, writes only one L2 ``screen_summary`` record, and closes
    its own MemoryStore. Tests can inject both the adapter and summarizer so the
    VLM path stays fakeable without touching the runtime contract.
    """
    root = data_root or _default_data_root()
    store = memory_store or MemoryStore(
        db_path=root / "memory" / "db" / "memory.sqlite",
    )
    owns_store = memory_store is None
    adapter = screen_adapter
    if adapter is None:
        from .screen_adapter import ScreenAdapter

        adapter = ScreenAdapter()
    if summarizer is None and use_vlm:
        runtime = _resolve_screen_vlm_runtime(
            data_root=root,
            provider=provider,
            model=model,
        )
        summarizer = build_vlm_screen_summarizer(**runtime)
    result: Optional[ScreenSummaryResult] = None
    try:
        result = summarize_screen_window(
            screen_adapter=adapter,
            memory_store=store,
            minutes_back=minutes_back,
            max_results=max_results,
            summarizer=summarizer,
            now_ms=now_ms,
        )
        _write_last_run(root, result, now_ms=now_ms)
        return result
    except Exception as exc:
        result = ScreenSummaryResult(
            skipped=1,
            unavailable_reason=(
                f"screen_worker_error:{type(exc).__name__}:{exc}"
            ),
        )
        _write_last_run(root, result, now_ms=now_ms)
        return result
    finally:
        if owns_store:
            store.close()


def summarize_screen_window(
    *,
    screen_adapter: Any,
    memory_store: MemoryStore,
    minutes_back: int = 60,
    max_results: int = 80,
    summarizer: Optional[Summarizer] = None,
    now_ms: Optional[int] = None,
) -> ScreenSummaryResult:
    """Summarize a recent screen window into one L2 ``screen_summary`` row.

    The default summarizer is deliberately shallow and deterministic. Product
    wiring can inject a local VLM summarizer later without changing the storage
    contract or letting raw OCR/AX text become the primary memory context.
    """
    result = ScreenSummaryResult()
    rows = list(screen_adapter.query_recent(
        minutes_back=minutes_back,
        max_results=max_results,
    ))
    rows = [r for r in rows if isinstance(r, dict)]
    if not rows:
        result.skipped += 1
        result.unavailable_reason = "no_recent_frames"
        return result

    ts = int(now_ms if now_ms is not None else time.time() * 1000)
    summary_rows = [_summary_safe_row(row) for row in rows]
    frame_refs = _frame_refs(summary_rows)
    if not frame_refs:
        result.skipped += 1
        result.unavailable_reason = "no_readable_screenshot_frames"
        return result
    apps = _unique_nonempty(str(r.get("app_name") or "") for r in summary_rows)
    windows = _unique_nonempty(str(r.get("window_title") or "") for r in summary_rows)
    try:
        summary_payload = (summarizer or _deterministic_summary)(summary_rows)
    except ScreenSummaryUnavailable as exc:
        result.skipped += 1
        result.unavailable_reason = exc.reason
        return result
    body = str(summary_payload.get("summary") or "").strip()
    if not body:
        result.skipped += 1
        result.unavailable_reason = "empty_summary"
        return result

    confidence = _coerce_confidence(summary_payload.get("confidence"), default=0.65)
    record_id = _record_id(minutes_back=minutes_back, rows=rows)
    memory_store.upsert_semantic_record(SemanticRecord(
        id=record_id,
        record_type="screen_summary",
        title=f"Screen summary: last {minutes_back} minutes",
        body=body,
        source="screen",
        writer_type="vlm" if summarizer is not None else "deterministic",
        confidence=confidence,
        subject_type="screen_window",
        subject_id=f"last_{minutes_back}m",
        raw_path=frame_refs[0] if frame_refs else None,
        observed_at=ts,
        created_at=ts,
        updated_at=ts,
        meta={
            "minutes_back": minutes_back,
            "frame_refs": frame_refs,
            "apps": apps,
            "windows": windows[:12],
            "row_count": len(rows),
        },
    ))
    result.written += 1
    result.record_ids.append(record_id)
    return result


def _default_data_root() -> Path:
    explicit = os.environ.get("FG_DATA_ROOT")
    if explicit:
        return Path(explicit).expanduser()
    return Path.home() / ".focusguardian"


def _write_last_run(
    data_root: Path,
    result: Optional[ScreenSummaryResult],
    *,
    now_ms: Optional[int],
) -> None:
    if result is None:
        return
    captured_at = int(now_ms if now_ms is not None else time.time() * 1000)
    reason = result.unavailable_reason
    ok = reason is None or reason == "no_recent_frames"
    errors: List[Dict[str, Any]] = []
    if not ok:
        errors.append({
            "domain": "summary",
            "error_kind": "SCREEN_SUMMARY_UNAVAILABLE",
            "error": reason,
            "remediation": (
                "Check Screen Recording permission, screenshot availability, "
                "and Kimi Coding vision capability diagnostics."
            ),
        })
    sync_dir = data_root / "memory" / "screen" / "_sync"
    sync_dir.mkdir(parents=True, exist_ok=True)
    (sync_dir / "last_run.json").write_text(
        json.dumps({
            "ok": ok,
            "captured_at": captured_at,
            "domains": {"summary": result.written},
            "written": result.written,
            "skipped": result.skipped,
            "record_ids": result.record_ids,
            "unavailable_reason": reason,
            "errors": errors,
            "l1_root": str(data_root / "index.db"),
        }, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _deterministic_summary(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    apps = _unique_nonempty(str(r.get("app_name") or "") for r in rows)
    windows = _unique_nonempty(str(r.get("window_title") or "") for r in rows)
    app_text = ", ".join(apps[:6]) if apps else "unknown apps"
    window_text = "; ".join(windows[:4]) if windows else "no window titles"
    return {
        "summary": (
            f"Recent screen context covered {len(rows)} captured frames across "
            f"{app_text}. Visible windows included: {window_text}."
        ),
        "confidence": 0.65,
    }


def build_vlm_screen_summarizer(
    *,
    llm_call: Optional[Callable[..., Any]] = None,
    provider: Optional[str] = None,
    model: Optional[str] = None,
    base_url: Optional[str] = None,
    api_key: Optional[str] = None,
    api_mode: Optional[str] = None,
    max_frames: int = 4,
) -> Summarizer:
    """Build the production VLM summarizer for screen memory.

    This stays outside the Agent loop: screenshots plus a tight screen-summary
    prompt go straight to the auxiliary vision route. Stale Kimi Coding or
    OpenRouter metadata is normalized to Kimi Open Platform; if the configured
    vision route cannot accept image input, ``agent.auxiliary_client`` fails
    closed instead of falling back to another provider, and we persist that
    diagnostic on ``ScreenSummaryResult``.
    """
    def _summarize(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
        frames = _read_frame_data_urls(rows, max_frames=max_frames)
        if not frames:
            raise ScreenSummaryUnavailable("no_readable_screenshot_frames")
        call = llm_call or _default_vision_call
        content: List[Dict[str, Any]] = [
            {"type": "text", "text": _screen_summary_prompt(rows)},
        ]
        content.extend(
            {"type": "image_url", "image_url": {"url": frame}}
            for frame in frames
        )
        try:
            call_provider = provider
            call_model = model
            call_base_url = base_url
            call_provider_l = str(call_provider or "").strip().lower()
            call_model_l = str(call_model or "").strip().lower()
            call_base_url_l = str(call_base_url or "").strip().rstrip("/").lower()
            if (
                call_provider_l in {"kimi", "moonshot", "kimi-coding"}
                or call_model_l in _STALE_KIMI_PRODUCT_MODELS
                or call_base_url_l in {
                    "https://api.kimi.com/coding",
                    "https://api.kimi.com/coding/v1",
                }
            ):
                call_provider = "kimi-coding-cn"
                call_model = _PRODUCT_KIMI_MODEL
                if "api.kimi.com/coding" in call_base_url_l:
                    call_base_url = "https://api.moonshot.cn/v1"
            kwargs: Dict[str, Any] = {
                "task": "vision",
                "provider": call_provider,
                "model": call_model,
                "messages": [{"role": "user", "content": content}],
                "temperature": 0,
                "max_tokens": 1200,
            }
            if (
                str(call_provider or "").strip().lower() == "kimi-coding-cn"
                and str(call_model or "").strip().lower() != _PRODUCT_KIMI_MODEL
            ):
                # Screen memory needs a concise visible summary, not a long
                # thinking trace. Kimi thinking mode can spend the whole
                # output budget in reasoning_content and leave content empty.
                kwargs["extra_body"] = {"enable_thinking": False}
            if call_base_url:
                kwargs["base_url"] = call_base_url
            if api_key:
                kwargs["api_key"] = api_key
            if api_mode:
                kwargs["api_mode"] = api_mode
            response = call(
                **kwargs,
            )
        except Exception as exc:
            raise ScreenSummaryUnavailable(
                f"vlm_unavailable:{type(exc).__name__}:{exc}"
            ) from exc
        summary = _extract_llm_text(response).strip()
        if not summary:
            raise ScreenSummaryUnavailable("empty_vlm_response")
        return {"summary": summary, "confidence": 0.78}

    return _summarize


def _resolve_screen_vlm_runtime(
    *,
    data_root: Path,
    provider: Optional[str],
    model: Optional[str],
) -> Dict[str, Optional[str]]:
    cfg = _load_fg_config(data_root)
    explicit_runtime = _first_nonempty(provider, model)
    if not explicit_runtime:
        volc_runtime = _resolve_volc_doubao_runtime(cfg)
        if volc_runtime.get("api_key"):
            return volc_runtime

    hermes = cfg.get("hermes") if isinstance(cfg.get("hermes"), dict) else {}
    llm = cfg.get("llm") if isinstance(cfg.get("llm"), dict) else {}
    models = hermes.get("models") if isinstance(hermes.get("models"), dict) else {}

    resolved_provider = _first_nonempty(
        provider,
        os.environ.get("FG_LLM_PROVIDER"),
        hermes.get("provider"),
        "kimi-coding-cn",
    )
    provider_l = (resolved_provider or "").strip().lower()
    if provider_l in {
        "kimi",
        "moonshot",
        "kimi-coding",
        "kimi-cn",
        "moonshot-cn",
        "kimi-platform",
        "kimi-open-platform",
    }:
        resolved_provider = "kimi-coding-cn"
        provider_l = "kimi-coding-cn"
    resolved_model = _first_nonempty(
        model,
        os.environ.get("FG_LLM_MODEL"),
        models.get("screen_event"),
        hermes.get("model"),
        _PRODUCT_KIMI_MODEL if provider_l == "kimi-coding-cn" else "kimi-for-coding",
    )
    if provider_l == "kimi-coding-cn" and (
        resolved_model or ""
    ).strip().lower() in _STALE_KIMI_PRODUCT_MODELS:
        resolved_model = _PRODUCT_KIMI_MODEL
    resolved_base_url = _first_nonempty(
        os.environ.get("FG_LLM_BASE_URL"),
        hermes.get("base_url"),
    )
    base_l = (resolved_base_url or "").strip().rstrip("/").lower()
    if provider_l == "kimi-coding-cn" and (
        not resolved_base_url
        or "openrouter.ai" in base_l
        or base_l in {"https://api.kimi.com/coding", "https://api.kimi.com/coding/v1"}
    ):
        resolved_base_url = "https://api.moonshot.cn/v1"
    resolved_api_key: Optional[str] = None
    def _open_platform_key(value: Any) -> Optional[str]:
        cleaned = (value or "").strip()
        lowered = cleaned.lower()
        if not lowered.startswith("sk-"):
            return None
        if lowered.startswith("sk-kimi-") or lowered.startswith("sk-or-"):
            return None
        return cleaned

    if provider_l == "kimi-coding-cn":
        keychain_key = _read_macos_keychain_password("MiraKimiAPIKey")
        resolved_api_key = _first_nonempty(
            _open_platform_key(os.environ.get("MOONSHOT_API_KEY")),
            _open_platform_key(os.environ.get("KIMI_CN_API_KEY")),
            _open_platform_key(os.environ.get("FG_API_KEY")),
            _open_platform_key(hermes.get("moonshot_api_key")),
            _open_platform_key(hermes.get("kimi_cn_api_key")),
            _open_platform_key(hermes.get("kimi_api_key")),
            _open_platform_key(hermes.get("api_key")),
            # Foreground chat resolves product Kimi from llm.api_key. Screen
            # summary must use the same source or the L2 screen pipeline can
            # fail while chat remains healthy.
            _open_platform_key(llm.get("api_key")),
            _open_platform_key(keychain_key),
            _open_platform_key(hermes.get("openrouter_api_key")),
        )
    elif provider_l in {"kimi", "moonshot", "kimi-coding"}:
        resolved_api_key = _first_nonempty(
            os.environ.get("KIMI_API_KEY"),
            os.environ.get("KIMI_CODING_API_KEY"),
            os.environ.get("FG_API_KEY"),
            _read_macos_keychain_password("MiraKimiAPIKey"),
        )

    return {
        "provider": resolved_provider,
        "model": resolved_model,
        "base_url": resolved_base_url,
        "api_key": resolved_api_key,
    }


def _resolve_volc_doubao_runtime(cfg: Dict[str, Any]) -> Dict[str, Optional[str]]:
    volc = cfg.get("volc") if isinstance(cfg.get("volc"), dict) else {}
    vision = volc.get("vision") if isinstance(volc.get("vision"), dict) else {}
    api_key = _first_nonempty(
        os.environ.get("FG_DOUBAO_API_KEY"),
        os.environ.get("VOLC_VISION_API_KEY"),
        os.environ.get("VOLC_ARK_API_KEY"),
        os.environ.get("ARK_API_KEY"),
        vision.get("api_key"),
        volc.get("api_key"),
        _read_macos_keychain_password("MiraVolcVisionAPIKey"),
        _read_macos_keychain_password("MiraVolcArkAPIKey"),
    )
    base_url = _first_nonempty(
        os.environ.get("FG_DOUBAO_BASE_URL"),
        os.environ.get("VOLC_VISION_BASE_URL"),
        vision.get("base_url"),
        volc.get("base_url"),
        _VOLC_RESPONSES_BASE_URL,
    )
    model_name = _first_nonempty(
        os.environ.get("FG_DOUBAO_MODEL"),
        os.environ.get("VOLC_VISION_MODEL"),
        vision.get("model"),
        volc.get("model"),
        _DOUBAO_LITE_MODEL,
    )
    return {
        "provider": "custom",
        "model": model_name,
        "base_url": base_url,
        "api_key": api_key,
        "api_mode": _VOLC_RESPONSES_API_MODE,
    }


def _load_fg_config(data_root: Path) -> Dict[str, Any]:
    try:
        payload = json.loads((data_root / "config.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {}
    return payload if isinstance(payload, dict) else {}


def _read_macos_keychain_password(service: str) -> Optional[str]:
    try:
        from hermes_cli.auth import _read_macos_keychain_password as _read
    except Exception:
        return None
    return _read(service)


def _first_nonempty(*values: Any) -> Optional[str]:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _default_vision_call(**kwargs: Any) -> Any:
    from agent.auxiliary_client import call_llm

    return call_llm(**kwargs)


def _screen_summary_prompt(rows: List[Dict[str, Any]]) -> str:
    evidence = []
    for row in rows[:12]:
        bits = []
        for key in ("ts", "app_name", "bundle_id", "window_title", "url"):
            value = str(row.get(key) or "").strip()
            if value:
                bits.append(f"{key}={value}")
        if bits:
            evidence.append("- " + "; ".join(bits))
    evidence_text = "\n".join(evidence) if evidence else "- no metadata"
    return (
        "You are writing Mira screen memory. Summarize the user's recent "
        "visible work context from screenshots and the safe metadata below.\n"
        "Rules:\n"
        "- Mention concrete projects, documents, people, apps, and goals only "
        "when they are visible or strongly implied by the screenshots.\n"
        "- Do not invent tasks, commitments, relationships, or graph facts.\n"
        "- Do not quote passwords, tokens, private identifiers, or raw OCR dumps.\n"
        "- Output 1 concise paragraph in the user's likely working language.\n\n"
        f"Safe metadata:\n{evidence_text}"
    )


def _read_frame_data_urls(rows: List[Dict[str, Any]], *, max_frames: int) -> List[str]:
    urls: List[str] = []
    for path_text in _frame_refs(rows):
        path = Path(path_text).expanduser()
        if not path.is_file():
            continue
        try:
            data = path.read_bytes()
        except OSError:
            continue
        mime = mimetypes.guess_type(str(path))[0] or "image/png"
        encoded = base64.b64encode(data).decode("ascii")
        urls.append(f"data:{mime};base64,{encoded}")
        if len(urls) >= max(1, max_frames):
            break
    return urls


def _extract_llm_text(response: Any) -> str:
    if isinstance(response, str):
        return response
    try:
        from agent.auxiliary_client import extract_content_or_reasoning

        text = extract_content_or_reasoning(response)
        if text:
            return text
    except Exception:
        pass
    choices = getattr(response, "choices", None)
    if choices:
        first = choices[0]
        message = getattr(first, "message", None)
        content = getattr(message, "content", None)
        if isinstance(content, list):
            parts: List[str] = []
            for item in content:
                if isinstance(item, dict):
                    value = item.get("text") or item.get("content")
                else:
                    value = getattr(item, "text", None) or getattr(item, "content", None)
                if value:
                    parts.append(str(value))
            if parts:
                return "\n".join(parts)
        elif content is not None:
            return str(content)
    return str(response or "")


def _frame_refs(rows: List[Dict[str, Any]]) -> List[str]:
    refs: List[str] = []
    seen = set()
    for row in rows:
        ref = str(row.get("screenshot_path") or "").strip()
        if not ref or ref in seen:
            continue
        seen.add(ref)
        refs.append(ref)
    return refs


def _summary_safe_row(row: Dict[str, Any]) -> Dict[str, Any]:
    """Project a screen row into screenshot-first context for summarization.

    AX/OCR/web text can remain in the capture database for computer-use/debug
    paths, but the memory summary path must not pass it as primary context.
    """
    allowed_keys = (
        "ts",
        "app_name",
        "bundle_id",
        "window_title",
        "url",
        "screenshot_path",
    )
    return {
        key: row.get(key)
        for key in allowed_keys
        if row.get(key) is not None and str(row.get(key)).strip()
    }


def _record_id(*, minutes_back: int, rows: List[Dict[str, Any]]) -> str:
    first_ts = str(rows[-1].get("ts") or "")
    last_ts = str(rows[0].get("ts") or "")
    frames = "|".join(_frame_refs(rows)[:12])
    stable = f"screen:{minutes_back}:{first_ts}:{last_ts}:{frames}"
    return "sem_" + hashlib.sha256(stable.encode("utf-8")).hexdigest()[:16]


def _unique_nonempty(values: Iterable[str]) -> List[str]:
    out: List[str] = []
    seen = set()
    for value in values:
        v = value.strip()
        if not v or v in seen:
            continue
        seen.add(v)
        out.append(v)
    return out


def _coerce_confidence(value: Any, *, default: float) -> float:
    try:
        confidence = float(value)
    except (TypeError, ValueError):
        confidence = default
    return max(0.0, min(1.0, confidence))


__all__ = [
    "ScreenSummaryResult",
    "ScreenSummaryUnavailable",
    "build_vlm_screen_summarizer",
    "run_once",
    "summarize_screen_window",
]
