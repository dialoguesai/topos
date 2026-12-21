from __future__ import annotations

import logging
from typing import Any, Dict, Optional

import httpx

from .config.settings import settings

logger = logging.getLogger(__name__)


class OpenAIError(Exception):
    """Wrapper for upstream OpenAI errors."""


class OpenAIClient:
    """Minimal OpenAI chat completions client."""

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        self.api_key = api_key or settings.openai_api_key
        self.base_url = base_url or settings.openai_base_url
        self.timeout = settings.openai_timeout_seconds

    async def generate(
        self,
        prompt: str,
        max_tokens: Optional[int],
        temperature: Optional[float],
        model: Optional[str] = None,
        effort: Optional[str] = None,
    ) -> Dict[str, Any]:
        url = f"{self.base_url.rstrip('/')}/chat/completions"
        headers = {"Authorization": f"Bearer {self.api_key}"}
        selected = model or settings.openai_model
        gpt5 = selected.startswith("gpt-5")
        payload: Dict[str, Any] = {
            "model": selected,
            "messages": [
                {"role": "system", "content": "You are a concise assistant."},
                {"role": "user", "content": prompt},
            ],
        }
        if max_tokens is not None:
            payload["max_completion_tokens" if gpt5 else "max_tokens"] = max_tokens
        if temperature is not None and not gpt5:
            payload["temperature"] = temperature
        if gpt5 and effort is not None:
            payload["reasoning_effort"] = effort

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                resp = await client.post(url, headers=headers, json=payload)
        except Exception as exc:  # noqa: BLE001
            logger.error("OpenAI request failed: %s", exc)
            raise OpenAIError(f"request failed: {exc}") from exc

        if resp.status_code == 429:
            raise OpenAIError("rate_limited")

        if resp.status_code >= 400:
            try:
                detail = resp.json()
            except Exception:
                detail = resp.text
            raise OpenAIError(f"upstream_error: {resp.status_code}: {detail}")

        data = resp.json()
        try:
            message = data["choices"][0]["message"]["content"]
            usage = data.get("usage", {})
            served_model = data["model"]
            if not isinstance(served_model, str) or not served_model.strip():
                raise ValueError("missing response model")
        except Exception as exc:  # noqa: BLE001
            raise OpenAIError("invalid_response") from exc

        return {"output": message, "model": served_model, "usage": usage}
