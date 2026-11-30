"""Labelled fake httpx.AsyncBaseTransport implementations for fault and hostile-reader tests."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable, Sequence

import httpx

SYLLABUS_TEXT = "CS101 Official Syllabus\nMidterm Exam on 2026-10-16 worth 35%.\n"
SYLLABUS_QUOTE = "Midterm Exam on 2026-10-16 worth 35%."


def chat_json_response(
    content: str,
    *,
    status_code: int = 200,
    finish_reason: str = "stop",
    prompt_tokens: int = 20,
    completion_tokens: int = 15,
) -> httpx.Response:
    """Build a synthetic OpenAI-compatible chat completions HTTP response."""
    return httpx.Response(
        status_code,
        json={
            "choices": [{"finish_reason": finish_reason, "message": {"content": content}}],
            "usage": {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": prompt_tokens + completion_tokens,
            },
        },
    )


def valid_syllabus_response() -> httpx.Response:
    """Return a clean fake LLM response matching ``SYLLABUS_TEXT``."""
    payload = {
        "candidates": [
            {
                "course": "CS101",
                "title": "Midterm Exam",
                "kind": "exam",
                "due_text": "2026-10-16",
                "due_iso": "2026-10-16",
                "weight_pct": 35.0,
                "quote": SYLLABUS_QUOTE,
            }
        ]
    }
    return chat_json_response(json.dumps(payload))


TransportStep = Callable[[httpx.Request], httpx.Response] | httpx.Response | BaseException


class FakeScriptedTransport(httpx.AsyncBaseTransport):
    """Fake async transport playing scripted responses or exceptions (never calls network)."""

    def __init__(
        self,
        steps: Sequence[TransportStep],
        *,
        fallback: TransportStep | None = None,
    ) -> None:
        self._steps = list(steps)
        self._fallback = fallback
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self._steps:
            step = self._steps.pop(0)
        elif self._fallback is not None:
            step = self._fallback
        else:
            return valid_syllabus_response()

        if isinstance(step, BaseException):
            raise step
        if callable(step):
            return step(request)
        return step


class FakeSlowTimeoutTransport(httpx.AsyncBaseTransport):
    """Fake async transport that sleeps past the client's configured read timeout."""

    def __init__(self, sleep_s: float = 0.5) -> None:
        self.sleep_s = sleep_s
        self.requests: list[httpx.Request] = []

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        timeout_cfg = request.extensions.get("timeout")
        read_timeout = (
            float(timeout_cfg["read"])
            if isinstance(timeout_cfg, dict) and timeout_cfg.get("read") is not None
            else 30.0
        )
        if self.sleep_s > read_timeout:
            await asyncio.sleep(read_timeout)
            raise httpx.ReadTimeout(
                "simulated read timeout after sleeping past client timeout", request=request
            )
        await asyncio.sleep(self.sleep_s)
        return valid_syllabus_response()
