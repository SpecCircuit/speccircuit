"""Shared validation for externally supplied pull-request URLs."""

from __future__ import annotations

import re
from collections.abc import Collection
from urllib.parse import urlsplit

_HOSTNAME = re.compile(
    r"(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)(?:\."
    r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)*"
)


def normalize_pr_host(value: str) -> str:
    """Normalize one exact hostname; wildcards, URLs, and ports are invalid."""

    normalized = value.strip().casefold().rstrip(".")
    if not normalized or len(normalized) > 253 or _HOSTNAME.fullmatch(normalized) is None:
        raise ValueError("allowed PR hosts must contain exact hostnames only")
    return normalized


def validate_pr_url(
    value: str, *, allowed_hosts: Collection[str] | None = None
) -> str:
    """Validate a PR URL and optionally enforce an exact default-deny host allowlist."""

    normalized = value.strip()
    parsed = urlsplit(normalized)
    if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
        raise ValueError("pr_url must be an absolute HTTP(S) URL with a host")
    try:
        _ = parsed.port
    except ValueError as error:
        raise ValueError("pr_url contains an invalid port") from error
    if (
        parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("pr_url must not contain credentials, query, or fragment")
    host = normalize_pr_host(parsed.hostname)
    if allowed_hosts is not None:
        approved = {normalize_pr_host(item) for item in allowed_hosts}
        if host not in approved:
            raise ValueError("pr_url host is not allowed")
    return normalized


__all__ = ["normalize_pr_host", "validate_pr_url"]
