"""Helpers for keeping trace JSON image-safe.

Trace JSONL should be complete enough to audit model calls, but it should not
inline base64 screenshots. The image bytes already live on disk in the capture
buffer/runtime folder; trace events store a small, verifiable reference instead.
"""
from __future__ import annotations

import base64
import copy
import hashlib
from typing import Any, Dict, List, Optional


def _decode_data_url(value: str) -> tuple[Optional[str], Optional[bytes]]:
    header, sep, data = str(value or "").partition(",")
    if not sep or not header.startswith("data:") or ";base64" not in header:
        return None, None
    media_type = header[len("data:"):].split(";", 1)[0] or "application/octet-stream"
    try:
        return media_type, base64.b64decode(data, validate=True)
    except Exception:
        return media_type, None


def _image_ref_for(
    value: str,
    *,
    refs_by_sha: Dict[str, Dict[str, Any]],
) -> Optional[Dict[str, Any]]:
    if not isinstance(value, str) or not value.startswith("data:image/"):
        return None
    media_type, raw = _decode_data_url(value)
    if raw is not None:
        sha = hashlib.sha256(raw).hexdigest()
        return refs_by_sha.get(sha) or {
            "path": None,
            "media_type": media_type,
            "bytes": len(raw),
            "sha256": sha,
        }
    return {
        "path": None,
        "media_type": media_type,
        "bytes": None,
        "sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
    }


def scrub_inline_image_data_urls(
    payload: Any,
    *,
    image_refs: Optional[List[Dict[str, Any]]] = None,
) -> Any:
    """Return a deep-copied payload with inline image data URLs replaced.

    Replacement contract:
    - ``{"url": "data:image/..."}`` becomes ``{"url": "[image omitted...]",
      "image_ref": {...}}``.
    - string image URL fields become the same object shape.
    - non-image data URLs and all other payload fields are preserved.
    """
    refs_by_sha = {
        str(ref.get("sha256")): dict(ref)
        for ref in (image_refs or [])
        if isinstance(ref, dict) and ref.get("sha256")
    }

    def scrub(obj: Any) -> Any:
        if isinstance(obj, dict):
            out: Dict[str, Any] = {}
            for key, value in obj.items():
                ref = (
                    _image_ref_for(value, refs_by_sha=refs_by_sha)
                    if isinstance(value, str)
                    else None
                )
                if ref is not None and key == "url":
                    out[key] = "[image omitted: see image_ref]"
                    out["image_ref"] = ref
                elif ref is not None:
                    out[key] = {
                        "url": "[image omitted: see image_ref]",
                        "image_ref": ref,
                    }
                else:
                    out[key] = scrub(value)
            return out
        if isinstance(obj, list):
            return [scrub(item) for item in obj]
        if isinstance(obj, tuple):
            return [scrub(item) for item in obj]
        return obj

    return scrub(copy.deepcopy(payload))
