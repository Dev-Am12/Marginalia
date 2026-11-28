"""User-run Groq capability and token-usage probe; never run by project tests."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import TextIO

import httpx

API_URL = "https://api.groq.com/openai/v1/chat/completions"
DEFAULT_MODEL = "openai/gpt-oss-20b"
DEFAULT_OTHER_MODEL = "openai/gpt-oss-120b"
SYSTEM_PROMPT = "Return only the small JSON value requested by the user."
TINY_PROMPT = 'Return exactly the JSON object {"ok":true}.'
MAX_RETRIES = 2
SCHEMA_PROMPTS = {
    "flat_object": 'Return the JSON object {"ok":true}.',
    "nested_object": 'Return the JSON object {"result":{"count":1}}.',
    "enum_array_objects": 'Return the JSON object {"items":[{"kind":"a","value":"x"}]}.',
    "nullable_anyof": 'Return the JSON object {"label":null}.',
}

SCHEMAS: tuple[tuple[str, dict[str, object]], ...] = (
    (
        "flat_object",
        {
            "type": "object",
            "properties": {"ok": {"type": "boolean"}},
            "required": ["ok"],
            "additionalProperties": False,
        },
    ),
    (
        "nested_object",
        {
            "type": "object",
            "properties": {
                "result": {
                    "type": "object",
                    "properties": {"count": {"type": "integer"}},
                    "required": ["count"],
                    "additionalProperties": False,
                }
            },
            "required": ["result"],
            "additionalProperties": False,
        },
    ),
    (
        "enum_array_objects",
        {
            "type": "object",
            "properties": {
                "items": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "kind": {"type": "string", "enum": ["a", "b"]},
                            "value": {"type": "string"},
                        },
                        "required": ["kind", "value"],
                        "additionalProperties": False,
                    },
                }
            },
            "required": ["items"],
            "additionalProperties": False,
        },
    ),
    (
        "nullable_anyof",
        {
            "type": "object",
            "properties": {"label": {"anyOf": [{"type": "string"}, {"type": "null"}]}},
            "required": ["label"],
            "additionalProperties": False,
        },
    ),
)


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--other-model", default=DEFAULT_OTHER_MODEL)
    parser.add_argument("--env-file", type=Path)
    return parser.parse_args(argv)


def read_env_file(path: Path) -> dict[str, str]:
    """Read simple KEY=VALUE lines without shell expansion or printing values."""
    values: dict[str, str] = {}
    for line_number, raw_line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        name, separator, value = line.partition("=")
        name = name.strip()
        if not separator or not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name):
            raise ValueError(f"invalid env-file assignment on line {line_number}")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in {"'", '"'}:
            value = value[1:-1]
        values[name] = value
    return values


def _retry_delay(value: str | None) -> float | None:
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
        except (TypeError, ValueError, OverflowError):
            return None
        if retry_at.tzinfo is None:
            retry_at = retry_at.replace(tzinfo=UTC)
        return max(0.0, (retry_at - datetime.now(UTC)).total_seconds())


def _redact(text: str, secrets: tuple[str, ...]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "[REDACTED]")
    return text


def _error_message(response: httpx.Response, secrets: tuple[str, ...]) -> str:
    try:
        payload = response.json()
    except ValueError:
        return ""
    error = payload.get("error") if isinstance(payload, dict) else None
    message = error.get("message") if isinstance(error, dict) else None
    if not isinstance(message, str):
        return ""
    return _redact(message[:1000], secrets)


def _rate_headers(
    response: httpx.Response,
    seen: dict[str, set[str]],
    secrets: tuple[str, ...],
) -> None:
    for name, value in response.headers.items():
        normalized = _redact(name.lower(), secrets)
        if normalized.startswith("x-ratelimit-") or normalized == "retry-after":
            seen.setdefault(normalized, set()).add(_redact(value, secrets))


def _post_with_retries(
    client: httpx.Client,
    payload: dict[str, object],
    rate_headers: dict[str, set[str]],
    sleeper: Callable[[float], None],
    redactions: tuple[str, ...],
) -> httpx.Response:
    for attempt in range(MAX_RETRIES + 1):
        response = client.post(API_URL, json=payload)
        _rate_headers(response, rate_headers, redactions)
        if response.status_code != 429 or attempt == MAX_RETRIES:
            return response
        delay = _retry_delay(response.headers.get("retry-after"))
        if delay is not None:
            sleeper(delay)
    raise RuntimeError("unreachable retry state")


def _base_payload(model: str, max_completion_tokens: int) -> dict[str, object]:
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": SYSTEM_PROMPT},
            {"role": "user", "content": TINY_PROMPT},
        ],
        "max_completion_tokens": max_completion_tokens,
        "reasoning_effort": "low",
        "include_reasoning": False,
    }


def _usage(response: httpx.Response) -> dict[str, int] | None:
    try:
        body = response.json()
    except ValueError:
        return None
    usage = body.get("usage") if isinstance(body, dict) else None
    if not isinstance(usage, dict):
        return None
    result: dict[str, int] = {}
    for name in ("completion_tokens", "total_tokens"):
        value = usage.get(name)
        if isinstance(value, int) and not isinstance(value, bool):
            result[name] = value
    return result


def _parsed_json(response: httpx.Response) -> bool:
    try:
        body = response.json()
        choices = body.get("choices") if isinstance(body, dict) else None
        message = choices[0].get("message") if isinstance(choices, list) and choices else None
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, str):
            return False
        json.loads(content)
        return True
    except (IndexError, TypeError, ValueError):
        return False


def _finish_reason(response: httpx.Response) -> str | None:
    try:
        body = response.json()
        choices = body.get("choices") if isinstance(body, dict) else None
        choice = choices[0] if isinstance(choices, list) and choices else None
        value = choice.get("finish_reason") if isinstance(choice, dict) else None
        allowed = {"stop", "length", "tool_calls", "function_call", "content_filter"}
        return value if isinstance(value, str) and value in allowed else None
    except (IndexError, TypeError, ValueError):
        return None


def _emit(output: TextIO, measurement: dict[str, object]) -> None:
    output.write(json.dumps(measurement, sort_keys=True, ensure_ascii=True) + "\n")


def run_probe(
    args: argparse.Namespace,
    *,
    transport: httpx.BaseTransport | None = None,
    environ: Mapping[str, str] | None = None,
    output: TextIO | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> int:
    """Run measurements with an injectable transport; the CLI is intended for the user."""
    selected_env = os.environ if environ is None else environ
    file_values = read_env_file(args.env_file) if args.env_file is not None else {}
    api_key = selected_env.get("GROQ_API_KEY") or file_values.get("GROQ_API_KEY", "")
    if not api_key:
        raise ValueError("GROQ_API_KEY is required in the environment or env file")
    stream = output or sys.stdout
    redactions = (api_key, SYSTEM_PROMPT, TINY_PROMPT, *SCHEMA_PROMPTS.values())
    rate_headers: dict[str, set[str]] = {}
    usage_calls: list[dict[str, object]] = []
    safe_limits: list[int] = []

    with httpx.Client(
        transport=transport,
        timeout=httpx.Timeout(20.0),
        headers={"Authorization": f"Bearer {api_key}"},
    ) as client:
        for name, schema in SCHEMAS:
            payload = _base_payload(args.model, 128)
            payload["messages"] = [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": SCHEMA_PROMPTS[name]},
            ]
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {"name": name, "strict": True, "schema": schema},
            }
            response = _post_with_retries(client, payload, rate_headers, sleeper, redactions)
            usage = _usage(response)
            if usage is not None and "total_tokens" in usage:
                usage_calls.append({"model": args.model, "total_tokens": usage["total_tokens"]})
            record: dict[str, object] = {
                "measurement": "json_schema",
                "schema": name,
                "model": args.model,
                "status": response.status_code,
                "usage": usage,
            }
            if response.status_code >= 400:
                record["error"] = _error_message(response, redactions)
            _emit(stream, record)

        for token_limit in (256, 512, 1024, 2048):
            payload = _base_payload(args.model, token_limit)
            payload["response_format"] = {"type": "json_object"}
            response = _post_with_retries(client, payload, rate_headers, sleeper, redactions)
            usage = _usage(response)
            if usage is not None and "total_tokens" in usage:
                usage_calls.append({"model": args.model, "total_tokens": usage["total_tokens"]})
            completion_tokens = usage.get("completion_tokens") if usage is not None else None
            parsed = _parsed_json(response)
            if response.status_code < 400 and parsed:
                safe_limits.append(token_limit)
            _emit(
                stream,
                {
                    "measurement": "completion_limit",
                    "model": args.model,
                    "max_completion_tokens": token_limit,
                    "status": response.status_code,
                    "finish_reason": _finish_reason(response),
                    "usage_completion_tokens": completion_tokens,
                    "json_parsed": parsed,
                },
            )

        other_payload = _base_payload(args.other_model, 128)
        other_payload["response_format"] = {"type": "json_object"}
        other_response = _post_with_retries(
            client,
            other_payload,
            rate_headers,
            sleeper,
            redactions,
        )
        other_usage = _usage(other_response)
        if other_usage is not None and "total_tokens" in other_usage:
            usage_calls.append(
                {"model": args.other_model, "total_tokens": other_usage["total_tokens"]}
            )
        _emit(
            stream,
            {
                "measurement": "other_model_usage",
                "model": args.other_model,
                "status": other_response.status_code,
                "usage_total_tokens": (
                    other_usage.get("total_tokens") if other_usage is not None else None
                ),
            },
        )

    _emit(stream, {"measurement": "usage_comparison_calls", "calls": usage_calls})
    _emit(
        stream,
        {
            "measurement": "minimum_safe_completion_limit",
            "tokens": min(safe_limits) if safe_limits else None,
        },
    )
    _emit(
        stream,
        {
            "measurement": "rate_limit_headers",
            "headers": {name: sorted(values) for name, values in sorted(rate_headers.items())},
        },
    )
    return 0


def main(argv: list[str] | None = None) -> int:
    try:
        return run_probe(parse_args(argv))
    except (OSError, ValueError, httpx.HTTPError) as error:
        print(f"probe failed: {type(error).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
