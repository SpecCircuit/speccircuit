"""Origin-pinned HTTP for publication adapters.

Every request goes to one configured API origin and base path; a pagination link that
points anywhere else is refused, redirects are never followed, and credentials are added
per request (never stored as client defaults), so they reach only that origin. Reads go
through ``RetryingSender``; writes (POST, PATCH, PUT) are sent exactly once. Failures map
to ``PublicationProviderError`` categories with messages that never contain a response
body, a credential, or payload text.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from speccircuit_program.ports import PublicationProviderError

from .._http import RetryExhausted, RetryingSender, is_rate_limited
from .._urls import effective_port, safe_url_segments

IDENTIFIER = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$")
REVISION = re.compile(r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
_MAX_PAGES = 100


def require_identifier(value: str, what: str) -> str:
    if not isinstance(value, str) or not IDENTIFIER.fullmatch(value):
        raise PublicationProviderError("destination_refused", f"{what} is not an identifier")
    return value


def require_revision(value: object, what: str = "revision") -> str:
    if not isinstance(value, str) or not REVISION.fullmatch(value):
        raise PublicationProviderError("invalid_response", f"{what} is not a full commit SHA")
    return value


def segment(value: str) -> str:
    """Percent-encode one URL path segment after rejecting traversal."""

    if not value or value in {".", ".."} or "/" in value or "\\" in value or "\x00" in value:
        raise PublicationProviderError("destination_refused", "unsafe repository coordinate")
    return quote(value, safe="")


def status_category(response: httpx.Response) -> str:
    status = response.status_code
    if is_rate_limited(response):
        return "rate_limited"
    if status == 401:
        return "unauthenticated"
    if status == 403:
        return "forbidden"
    if status == 404:
        return "not_found"
    if status == 409:
        return "conflict"
    if status == 413:
        return "payload_too_large"
    if status >= 500:
        return "unavailable"
    return "destination_refused"


class PinnedClient:
    """Requests against exactly one API origin with per-request credentials."""

    def __init__(
        self,
        *,
        origin: str,
        base_path: str,
        provider: str,
        client: httpx.Client,
        retry: RetryingSender,
    ) -> None:
        self.origin = origin
        self.base_path = base_path
        self._provider = provider
        self._client = client
        self._retry = retry

    def url(self, endpoint: str) -> str:
        return f"{self.origin}{self.base_path}{endpoint}"

    def _check_url(self, url: str) -> None:
        parsed = urlsplit(url)
        origin = f"{parsed.scheme}://{parsed.netloc}"
        if (
            origin.casefold() != self.origin.casefold()
            or parsed.username
            or parsed.password
            or parsed.fragment
            or not parsed.path.startswith(f"{self.base_path}/")
        ):
            raise PublicationProviderError(
                "destination_refused", f"{self._provider} link left the configured API origin"
            )
        try:
            safe_url_segments(parsed.path)
        except ValueError:
            raise PublicationProviderError(
                "destination_refused", f"{self._provider} link has an unsafe path"
            ) from None

    def request(
        self,
        method: str,
        url: str,
        operation: str,
        *,
        headers: Mapping[str, str],
        json: Any = None,
        params: Mapping[str, str | int] | None = None,
        accept_status: tuple[int, ...] = (),
    ) -> httpx.Response:
        self._check_url(url)

        def send() -> httpx.Response:
            return self._client.request(
                method,
                url,
                headers=dict(headers),
                json=json,
                params=params,
                follow_redirects=False,
            )

        try:
            response = self._retry.send(method, send)
        except RetryExhausted as exc:
            category = "rate_limited" if exc.reason == "rate_limited" else "unavailable"
            raise PublicationProviderError(
                category, f"{self._provider} {operation} retries exhausted"
            ) from None
        except httpx.HTTPError as exc:
            raise PublicationProviderError(
                "unavailable", f"{self._provider} {operation} failed ({type(exc).__name__})"
            ) from None
        if response.is_redirect:
            raise PublicationProviderError(
                "destination_refused", f"{self._provider} {operation} refused an HTTP redirect"
            )
        if response.status_code in accept_status:
            return response
        if response.is_error:
            raise PublicationProviderError(
                status_category(response),
                f"{self._provider} {operation} failed with HTTP {response.status_code}",
            )
        return response

    def json(self, response: httpx.Response, operation: str) -> Any:
        try:
            return response.json()
        except ValueError:
            raise PublicationProviderError(
                "invalid_response", f"{self._provider} {operation} returned invalid JSON"
            ) from None

    def mapping(self, value: Any, operation: str) -> Mapping[str, Any]:
        if not isinstance(value, Mapping):
            raise PublicationProviderError(
                "invalid_response", f"{self._provider} {operation} returned an unexpected shape"
            )
        return value

    def pages(
        self,
        url: str,
        operation: str,
        *,
        headers: Callable[[], Mapping[str, str]],
        params: Mapping[str, str | int] | None,
        next_url: Callable[[httpx.Response, Any], tuple[str | None, Mapping[str, Any] | None]],
    ):
        """Yield decoded pages until ``next_url`` returns no next request."""

        current_url: str | None = url
        current_params = params
        for _ in range(_MAX_PAGES):
            if current_url is None:
                return
            response = self.request(
                "GET", current_url, operation, headers=headers(), params=current_params
            )
            payload = self.json(response, operation)
            yield payload
            current_url, current_params = next_url(response, payload)
        raise PublicationProviderError(
            "invalid_response", f"{self._provider} {operation} exceeded the page bound"
        )


def api_location(base_url: str, provider: str) -> tuple[str, str, str, str]:
    """Return (scheme, netloc, normalized authority host, decoded-safe base path)."""

    parsed = urlsplit(base_url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"{provider} base_url must be an absolute HTTP(S) URL")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError(f"{provider} base_url must not contain credentials, query, or fragment")
    segments = safe_url_segments(parsed.path)
    base_path = "".join(f"/{quote(part, safe='')}" for part in segments)
    scheme = parsed.scheme.lower()
    port = effective_port(scheme, parsed.port)
    host = parsed.hostname.casefold() if port is None else f"{parsed.hostname.casefold()}:{port}"
    return scheme, parsed.netloc, host, base_path


__all__ = [
    "IDENTIFIER",
    "PinnedClient",
    "api_location",
    "require_identifier",
    "require_revision",
    "segment",
    "status_category",
]
