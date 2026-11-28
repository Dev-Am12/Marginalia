"""User-run HTTP host and redirect probe; never run by project tests."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from collections.abc import Callable, Iterable, Mapping
from typing import TextIO
from urllib.parse import parse_qsl, quote, urlencode, urljoin, urlsplit, urlunsplit

import httpx

ARXIV_API_URL = (
    "https://export.arxiv.org/api/query?search_query=all%3Aelectron&start=0&max_results=1"
)
ARXIV_PDF_URL = "https://arxiv.org/pdf/2301.00001"
EUROPE_PMC_URL = (
    "https://www.ebi.ac.uk/europepmc/webservices/rest/search?query=EXT_ID%3A12345678&format=json"
)
CROSSREF_URL = "https://api.crossref.org/works?query.bibliographic=example"
USER_AGENT = "Marginalia-probe/0.0 (mailto:{contact_email})"
MAX_REDIRECTS = 5


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--url", action="append", default=[], help="additional URL to probe")
    return parser.parse_args(argv)


def default_urls(environ: Mapping[str, str]) -> list[tuple[str, str]]:
    email = environ.get("CONTACT_EMAIL", "")
    crossref_query = urlencode(
        {"query.bibliographic": "example", "mailto": email},
        quote_via=quote,
    )
    return [
        ("arxiv_export", ARXIV_API_URL),
        ("arxiv_pdf", ARXIV_PDF_URL),
        ("europe_pmc", EUROPE_PMC_URL),
        ("crossref", f"{CROSSREF_URL.split('?')[0]}?{crossref_query}"),
    ]


def _safe_location(location: str | None) -> str | None:
    if location is None:
        return None
    parts = urlsplit(location)
    host = parts.hostname or ""
    if parts.port is not None:
        host = f"{host}:{parts.port}"
    query = [
        (
            name,
            "[REDACTED]"
            if re.search(r"key|token|secret|password|authorization", name, re.I)
            else value,
        )
        for name, value in parse_qsl(parts.query, keep_blank_values=True)
    ]
    return urlunsplit((parts.scheme, host, parts.path, urlencode(query), parts.fragment))


def _emit(output: TextIO, record: dict[str, object]) -> None:
    output.write(json.dumps(record, sort_keys=True, ensure_ascii=True) + "\n")


def probe_hosts(
    named_urls: Iterable[tuple[str, str]],
    *,
    contact_email: str = "",
    transport: httpx.BaseTransport | None = None,
    output: TextIO | None = None,
    sleeper: Callable[[float], None] = time.sleep,
) -> int:
    """Stream response headers only and manually follow at most five redirects."""
    out = output or sys.stdout
    hostnames: set[str] = set()
    last_request_was_arxiv = False
    headers = {"User-Agent": USER_AGENT.format(contact_email=contact_email)}
    with httpx.Client(
        transport=transport,
        headers=headers,
        timeout=httpx.Timeout(20.0),
        follow_redirects=False,
    ) as client:
        for url_id, initial_url in named_urls:
            current_url = initial_url
            for hop_number in range(MAX_REDIRECTS + 1):
                parts = urlsplit(current_url)
                hostname = (parts.hostname or "").lower()
                if not hostname:
                    _emit(
                        out,
                        {
                            "url_id": url_id,
                            "hop": hop_number,
                            "hostname": None,
                            "status": None,
                            "location": None,
                            "error": "invalid_url_host",
                        },
                    )
                    break
                hostnames.add(hostname)
                is_arxiv = hostname in {"arxiv.org", "export.arxiv.org"}
                if is_arxiv and last_request_was_arxiv:
                    sleeper(3.0)
                try:
                    with client.stream("GET", current_url) as response:
                        status = response.status_code
                        location = response.headers.get("location")
                        _emit(
                            out,
                            {
                                "url_id": url_id,
                                "hop": hop_number,
                                "hostname": hostname,
                                "status": status,
                                "location": _safe_location(location),
                            },
                        )
                except httpx.HTTPError as error:
                    _emit(
                        out,
                        {
                            "url_id": url_id,
                            "hop": hop_number,
                            "hostname": hostname,
                            "status": None,
                            "location": None,
                            "error": type(error).__name__,
                        },
                    )
                    last_request_was_arxiv = is_arxiv
                    break
                last_request_was_arxiv = is_arxiv
                if status not in {301, 302, 303, 307, 308} or not location:
                    break
                if hop_number == MAX_REDIRECTS:
                    _emit(out, {"url_id": url_id, "redirect_limit_reached": MAX_REDIRECTS})
                    break
                current_url = urljoin(current_url, location)
    _emit(out, {"measurement": "hostnames", "hostnames": sorted(hostnames)})
    return 0


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    environ = os.environ
    urls = default_urls(environ)
    urls.extend((f"extra_{index}", url) for index, url in enumerate(args.url, start=1))
    try:
        return probe_hosts(urls, contact_email=environ.get("CONTACT_EMAIL", ""))
    except (OSError, httpx.HTTPError) as error:
        print(f"probe failed: {type(error).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
