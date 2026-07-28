"""Volcengine Seedream image generation backend."""

from __future__ import annotations

import logging
from typing import Any, Dict, List, Optional

import httpx

from agent.image_gen_provider import (
    DEFAULT_ASPECT_RATIO,
    ImageGenProvider,
    error_response,
    resolve_aspect_ratio,
    success_response,
)
from tools.external_provider_credentials import resolve_external_provider_secret

logger = logging.getLogger(__name__)


ARK_IMAGE_GENERATIONS_URL = "https://ark.cn-beijing.volces.com/api/v3/images/generations"
DEFAULT_MODEL = "doubao-seedream-5-0-260128"

_SIZES = {
    "landscape": "2848x1600",
    "square": "2048x2048",
    "portrait": "1600x2848",
}


class VolcanoSeedreamProvider(ImageGenProvider):
    @property
    def name(self) -> str:
        return "volcano"

    @property
    def display_name(self) -> str:
        return "Volcengine Seedream"

    def is_available(self) -> bool:
        return resolve_external_provider_secret("seedream").key_present

    def list_models(self) -> List[Dict[str, Any]]:
        return [
            {
                "id": DEFAULT_MODEL,
                "display": "Seedream 5.0",
                "speed": "~10-60s",
                "strengths": "Bilingual text-to-image, strong Chinese prompting",
                "price": "Volcengine Ark billing",
            }
        ]

    def default_model(self) -> Optional[str]:
        return DEFAULT_MODEL

    def get_setup_schema(self) -> Dict[str, Any]:
        return {
            "name": "Volcengine Seedream",
            "badge": "paid",
            "tag": "Seedream 5.0 via Volcengine Ark",
            "env_vars": [
                {
                    "key": "SEEDREAM_API_KEY",
                    "prompt": "Volcengine Ark API key",
                    "url": "https://console.volcengine.com/ark/region:ark+cn-beijing/apiKey",
                },
            ],
        }

    def generate(
        self,
        prompt: str,
        aspect_ratio: str = DEFAULT_ASPECT_RATIO,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        prompt = (prompt or "").strip()
        aspect = resolve_aspect_ratio(aspect_ratio)
        if not prompt:
            return error_response(
                error="Prompt is required and must be a non-empty string",
                error_type="invalid_argument",
                provider=self.name,
                model=DEFAULT_MODEL,
                aspect_ratio=aspect,
            )

        secret = resolve_external_provider_secret("seedream")
        if not secret.secret:
            return error_response(
                error="SEEDREAM_API_KEY is not configured",
                error_type="auth_required",
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )

        payload = {
            "model": DEFAULT_MODEL,
            "prompt": prompt,
            "sequential_image_generation": "disabled",
            "response_format": "url",
            "size": _SIZES.get(aspect, _SIZES["landscape"]),
            "stream": False,
            "watermark": True,
        }

        try:
            response = httpx.post(
                ARK_IMAGE_GENERATIONS_URL,
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {secret.secret}",
                },
                json=payload,
                timeout=120,
            )
            response.raise_for_status()
            raw = response.json()
        except Exception as exc:
            logger.debug("Volcengine Seedream generation failed", exc_info=True)
            return error_response(
                error=f"Volcengine Seedream generation failed: {exc}",
                error_type="api_error",
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )

        error = raw.get("error") if isinstance(raw, dict) else None
        if isinstance(error, dict):
            return error_response(
                error=str(error.get("message") or "Volcengine Seedream API error"),
                error_type=str(error.get("code") or "api_error"),
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )

        data = raw.get("data") if isinstance(raw, dict) else None
        if not isinstance(data, list) or not data:
            return error_response(
                error="Volcengine Seedream returned no image data",
                error_type="empty_response",
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )

        first = data[0]
        if not isinstance(first, dict):
            return error_response(
                error="Volcengine Seedream returned an invalid image item",
                error_type="empty_response",
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )
        item_error = first.get("error")
        if isinstance(item_error, dict):
            return error_response(
                error=str(item_error.get("message") or "Volcengine Seedream image error"),
                error_type=str(item_error.get("code") or "api_error"),
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )
        image_url = str(first.get("url") or "").strip()
        if not image_url:
            return error_response(
                error="Volcengine Seedream response did not include an image URL",
                error_type="empty_response",
                provider=self.name,
                model=DEFAULT_MODEL,
                prompt=prompt,
                aspect_ratio=aspect,
            )

        extra: Dict[str, Any] = {
            "size": first.get("size") or payload["size"],
        }
        usage = raw.get("usage") if isinstance(raw, dict) else None
        if isinstance(usage, dict):
            extra["usage"] = usage

        return success_response(
            image=image_url,
            model=DEFAULT_MODEL,
            prompt=prompt,
            aspect_ratio=aspect,
            provider=self.name,
            extra=extra,
        )


def register(ctx) -> None:
    ctx.register_image_gen_provider(VolcanoSeedreamProvider())
