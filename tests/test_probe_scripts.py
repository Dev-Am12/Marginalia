"""CLI and HTTP behavior tests use synthetic values and MockTransport fakes only."""

from __future__ import annotations

import io
import json
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

import httpx

from scripts import probe_groq, probe_hosts


def test_groq_argument_parsing_defaults_and_overrides() -> None:
    defaults = probe_groq.parse_args([])
    assert defaults.model == "openai/gpt-oss-20b"
    assert defaults.other_model == "openai/gpt-oss-120b"
    assert defaults.env_file is None

    parsed = probe_groq.parse_args(
        ["--model", "model-a", "--other-model", "model-b", "--env-file", "secrets.env"]
    )
    assert parsed.model == "model-a"
    assert parsed.other_model == "model-b"
    assert parsed.env_file == Path("secrets.env")


def test_env_file_parser_handles_simple_values_and_quoted_equals(tmp_path: Path) -> None:
    fake_value = "fake_" + "credential"
    env_file = tmp_path / "probe.env"
    env_file.write_text(
        f"# fake fixture\nGROQ_API_KEY={fake_value}\nLABEL='part=one'\nEMPTY=\n",
        encoding="utf-8",
    )

    values = probe_groq.read_env_file(env_file)

    assert values == {"GROQ_API_KEY": fake_value, "LABEL": "part=one", "EMPTY": ""}


def test_groq_output_reports_measurements_and_redacts_key_and_prompt() -> None:
    fake_key = "gsk_" + "A" * 24
    seen_authorization: list[str | None] = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        seen_authorization.append(request.headers.get("authorization"))
        body = json.loads(request.content)
        response_format = body.get("response_format", {})
        json_schema = response_format.get("json_schema", {})
        schema_name = json_schema.get("name")
        if schema_name == "nested_object":
            prompt = body["messages"][1]["content"]
            return httpx.Response(
                400,
                headers={"x-ratelimit-remaining-requests": "19"},
                json={"error": {"message": f"rejected {fake_key}; {prompt}"}},
            )
        return httpx.Response(
            200,
            headers={
                "x-ratelimit-remaining-requests": "19",
                "retry-after": "0",
            },
            json={
                "choices": [{"finish_reason": "stop", "message": {"content": '{"ok":true}'}}],
                "usage": {"completion_tokens": 2, "total_tokens": 7},
            },
        )

    output = io.StringIO()
    args = probe_groq.parse_args([])
    result = probe_groq.run_probe(
        args,
        transport=httpx.MockTransport(fake_handler),
        environ={"GROQ_API_KEY": fake_key},
        output=output,
        sleeper=lambda _seconds: None,
    )

    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert result == 0
    assert len(rows) == 12
    rejected = next(row for row in rows if row.get("schema") == "nested_object")
    assert rejected["status"] == 400
    assert "[REDACTED]" in rejected["error"]
    assert probe_groq.SCHEMA_PROMPTS["nested_object"] not in rejected["error"]
    assert all(
        row["status"] == 200
        for row in rows
        if row["measurement"] == "json_schema" and row.get("schema") != "nested_object"
    )
    limits = [row for row in rows if row["measurement"] == "completion_limit"]
    assert [row["max_completion_tokens"] for row in limits] == [256, 512, 1024, 2048]
    assert all(row["json_parsed"] and row["finish_reason"] == "stop" for row in limits)
    assert {entry["model"] for entry in rows[-3]["calls"]} == {
        "openai/gpt-oss-20b",
        "openai/gpt-oss-120b",
    }
    assert rows[-2]["tokens"] == 256
    assert rows[-1]["headers"]["x-ratelimit-remaining-requests"] == ["19"]
    assert set(seen_authorization) == {f"Bearer {fake_key}"}
    assert fake_key not in output.getvalue()
    assert "Return the JSON object" not in output.getvalue()


def test_groq_retries_429_at_most_twice_and_honors_retry_after() -> None:
    request_count = 0

    def fake_handler(_request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        if request_count <= 2:
            return httpx.Response(429, headers={"retry-after": "2.5"})
        return httpx.Response(200)

    waits: list[float] = []
    rate_headers: dict[str, set[str]] = {}
    with httpx.Client(transport=httpx.MockTransport(fake_handler)) as client:
        response = probe_groq._post_with_retries(
            client,
            {"model": "fake-model"},
            rate_headers,
            waits.append,
            (),
        )

    assert response.status_code == 200
    assert request_count == 3
    assert waits == [2.5, 2.5]
    assert rate_headers["retry-after"] == {"2.5"}


def test_probe_hosts_parsing_and_default_crossref_mailto() -> None:
    assert probe_hosts.parse_args(["--url", "https://extra.example.test/"]).url == [
        "https://extra.example.test/"
    ]
    defaults = probe_hosts.default_urls({"CONTACT_EMAIL": "researcher@example.test"})
    crossref_url = next(url for name, url in defaults if name == "crossref")
    assert parse_qs(urlsplit(crossref_url).query)["mailto"] == ["researcher@example.test"]


def test_probe_hosts_streams_headers_only_and_prints_redirect_hosts() -> None:
    class BodyStream(httpx.SyncByteStream):
        def __init__(self) -> None:
            self.iterated = False
            self.closed = False

        def __iter__(self):
            self.iterated = True
            yield b"fake response body must not be read"

        def close(self) -> None:
            self.closed = True

    first_body = BodyStream()
    second_body = BodyStream()
    requests: list[httpx.Request] = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.host == "export.arxiv.org":
            return httpx.Response(
                302,
                headers={"location": "https://papers.example.test/final?api_key=fake"},
                stream=first_body,
            )
        return httpx.Response(200, stream=second_body)

    output = io.StringIO()
    sleeps: list[float] = []
    result = probe_hosts.probe_hosts(
        [("fake_url", "https://export.arxiv.org/start")],
        contact_email="researcher@example.test",
        transport=httpx.MockTransport(fake_handler),
        output=output,
        sleeper=sleeps.append,
    )

    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert result == 0
    assert [row["hostname"] for row in rows[:2]] == [
        "export.arxiv.org",
        "papers.example.test",
    ]
    assert rows[0]["status"] == 302
    assert rows[0]["location"] == "https://papers.example.test/final?api_key=%5BREDACTED%5D"
    assert rows[-1] == {
        "hostnames": ["export.arxiv.org", "papers.example.test"],
        "measurement": "hostnames",
    }
    assert all(request.method == "GET" for request in requests)
    assert all(
        request.headers["user-agent"] == "Marginalia-probe/0.0 (mailto:researcher@example.test)"
        for request in requests
    )
    assert not first_body.iterated and not second_body.iterated
    assert first_body.closed and second_body.closed
    assert "fake response body" not in output.getvalue()


def test_probe_hosts_waits_between_arxiv_requests() -> None:
    waits: list[float] = []

    def fake_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, request=request)

    result = probe_hosts.probe_hosts(
        [
            ("export", "https://export.arxiv.org/api"),
            ("pdf", "https://arxiv.org/pdf/2301.00001"),
        ],
        transport=httpx.MockTransport(fake_handler),
        output=io.StringIO(),
        sleeper=waits.append,
    )

    assert result == 0
    assert waits == [3.0]


def test_probe_hosts_stops_after_five_manual_redirects() -> None:
    request_count = 0

    def fake_handler(request: httpx.Request) -> httpx.Response:
        nonlocal request_count
        request_count += 1
        return httpx.Response(
            302,
            request=request,
            headers={"location": "/next"},
        )

    output = io.StringIO()
    result = probe_hosts.probe_hosts(
        [("redirect_loop", "https://redirect.example.test/start")],
        transport=httpx.MockTransport(fake_handler),
        output=output,
        sleeper=lambda _seconds: None,
    )

    rows = [json.loads(line) for line in output.getvalue().splitlines()]
    assert result == 0
    assert request_count == 6
    assert [row["hop"] for row in rows if "hop" in row] == [0, 1, 2, 3, 4, 5]
    assert rows[-2] == {"redirect_limit_reached": 5, "url_id": "redirect_loop"}
