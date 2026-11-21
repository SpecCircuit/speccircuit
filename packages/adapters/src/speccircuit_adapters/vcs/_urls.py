"""URL and repository-path safety checks shared by every VCS adapter.

Both adapters build request paths out of externally supplied text: the pull
request URL a user pastes and the paths a provider echoes back. One audited
implementation of these checks keeps a traversal segment from reaching a URL
through whichever adapter happens to be configured.
"""

from __future__ import annotations

from urllib.parse import quote, unquote

_UNSAFE_SEGMENTS = {"", ".", ".."}


def safe_url_segments(path: str) -> tuple[str, ...]:
    """Split a URL path into decoded segments, rejecting traversal and separators.

    Decoding first is what makes the check meaningful: ``%2e%2e`` is a traversal
    segment that only looks safe while it stays percent-encoded.
    """

    if not path or path == "/":
        return ()
    segments: list[str] = []
    for raw in path.strip("/").split("/"):
        value = unquote(raw)
        if value in _UNSAFE_SEGMENTS or "/" in value or "\\" in value or "\x00" in value:
            raise ValueError("URL path contains an unsafe segment")
        segments.append(value)
    return tuple(segments)


def encoded_repository_path(path: str) -> str:
    """Return a repository-relative path with every segment percent-encoded.

    Encoding each segment separately keeps a literal ``/`` inside a filename from
    widening into an extra path segment.
    """

    if path.startswith(("/", "\\")) or "\\" in path or "\x00" in path:
        raise ValueError("source path must be repository-relative")
    segments = path.split("/")
    if not segments or any(part in _UNSAFE_SEGMENTS for part in segments):
        raise ValueError("source path contains an unsafe segment")
    return "/".join(quote(part, safe="") for part in segments)


_DEFAULT_PORTS = {"http": 80, "https": 443}


def effective_port(scheme: str, port: int | None) -> int | None:
    """Return ``port`` with the scheme's default port normalized to ``None``.

    ``https://host:443/...`` and ``https://host/...`` address the same origin, so they
    must compare equal when a pasted URL is matched against the configured base.
    """

    if port is not None and _DEFAULT_PORTS.get(scheme.lower()) == port:
        return None
    return port


def authority(scheme: str, hostname: str, port: int | None) -> str:
    """Return a lowercase ``host[:port]`` with the default port omitted."""

    normalized = effective_port(scheme, port)
    host = hostname.casefold()
    return host if normalized is None else f"{host}:{normalized}"


__all__ = ["authority", "effective_port", "encoded_repository_path", "safe_url_segments"]
