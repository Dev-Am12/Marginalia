"""Groq's OpenAI-compatible HTTP transport with mandate-pinned endpoint selection."""

from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit, urlunsplit

import httpx

from marginalia.policy.mandate import Mandate

# UNVERIFIED operator defaults: provider and endpoint were not independently probed here.
DEFAULT_PROVIDER = "groq"
DEFAULT_ENDPOINT = "https://api.groq.com/openai/v1/chat/completions"
# UNVERIFIED configured model defaults; only the user's 20b schema probe is measured.
DEFAULT_FINAL_MODEL = "openai/gpt-oss-120b"
DEFAULT_DEVELOPMENT_MODEL = "openai/gpt-oss-20b"
DEFAULT_ALTERNATE_MODEL = "qwen/qwen3.8-27b"


class EndpointError(ValueError):
    """Raised when a model endpoint is not authorized by the effective mandate."""


def _loopback(host: str) -> bool:
    if host.casefold() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def endpoint_for_mandate(mandate: Mandate, base_url: str | None = None) -> str:
    """Return a chat-completions URL only for a host pinned in the effective mandate."""
    selected = base_url or DEFAULT_ENDPOINT
    try:
        parsed = urlsplit(selected)
        _ = parsed.port
    except ValueError as error:
        raise EndpointError("invalid LLM endpoint") from error
    host = parsed.hostname
    if (
        host is None
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise EndpointError("LLM endpoint must not contain credentials, query, or fragment")
    if host.casefold() not in {item.casefold() for item in mandate.llm.endpoints}:
        raise EndpointError("LLM endpoint host is not authorized by the effective mandate")
    if parsed.scheme != "https" and not (
        parsed.scheme == "http" and mandate.llm.allow_insecure_loopback and _loopback(host)
    ):
        raise EndpointError("LLM endpoint must use HTTPS")
    path = parsed.path.rstrip("/")
    if not path.endswith("/chat/completions"):
        path = f"{path}/chat/completions"
    return urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))


class GroqClient:
    """Small async HTTP wrapper; the Authorization value never enters cache/cassettes."""

    def __init__(
        self,
        mandate: Mandate,
        api_key: str,
        *,
        base_url: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not api_key:
            raise ValueError("Groq API key is required")
        self.endpoint = endpoint_for_mandate(mandate, base_url)
        self._api_key = api_key
        self._client = httpx.AsyncClient(
            transport=transport,
            timeout=httpx.Timeout(30.0),
            follow_redirects=False,
        )

    async def post(self, payload: dict[str, object]) -> httpx.Response:
        return await self._client.post(
            self.endpoint,
            json=payload,
            headers={"Authorization": f"Bearer {self._api_key}"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()
