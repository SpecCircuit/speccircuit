"""Neutralize what a reviewer writes before anyone can paste or publish it.

A pull request can carry text aimed at the reviewer, and the reviewer's own prose is
built from that text, so finding text is treated as untrusted output. Two things in it
act on people the moment it lands in a pull request or chat: an ``@`` mention notifies
someone, and a markdown image or link to an outside host loads or hides a URL. A word
joiner (U+2060) breaks both without changing what a reader sees. Code spans and fences
are left alone, because a decorator or an npm scope inside them mentions nobody and must
stay copyable.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from urllib.parse import urlsplit

from speccircuit_core.runtime import FileVerdict, ReviewFinding, ReviewResult, WithheldFinding

WORD_JOINER = "⁠"

_CODE = re.compile(r"```.*?(?:```|\Z)|`[^`\n]*`", re.DOTALL)
_MENTION = re.compile(r"@(?=[\w\"'{\[])")
_LINK = re.compile(r"(!?\[[^\]\n]*\])(\(\s*<?([a-z][a-z0-9+.-]*:[^)\s>]*)>?[^)]*\))", re.I)
_TAG = re.compile(r"<(?=(?:img|a|iframe|script|svg|video|audio)\b)", re.I)

_PROSE_FIELDS = (
    "summary",
    "explanation",
    "suggested_question",
    "suggested_change",
    "reproduction",
)


def _host_allowed(target: str, allowed_hosts: frozenset[str]) -> bool:
    try:
        host = urlsplit(target).hostname
    except ValueError:
        return False
    return host is not None and host.casefold() in allowed_hosts


def _sanitize_prose(text: str, allowed_hosts: frozenset[str]) -> str:
    def link(match: re.Match[str]) -> str:
        label, rest, target = match.group(1), match.group(2), match.group(3)
        if not label.startswith("!") and _host_allowed(target, allowed_hosts):
            return match.group(0)
        return f"{label}{WORD_JOINER}{rest}"

    text = _MENTION.sub(f"@{WORD_JOINER}", text)
    text = _LINK.sub(link, text)
    return _TAG.sub(f"<{WORD_JOINER}", text)


def sanitize_text(text: str | None, allowed_hosts: Iterable[str] = ()) -> str | None:
    """``text`` with mentions, outside links, images, and HTML tags neutralized.

    Links to ``allowed_hosts`` (the pull request's own host) keep working; images never
    do, since loading one is itself a request to whoever controls the URL. Running it
    twice changes nothing more.
    """

    if not text:
        return text
    hosts = frozenset(host.casefold() for host in allowed_hosts if host)
    parts: list[str] = []
    position = 0
    for match in _CODE.finditer(text):
        parts.append(_sanitize_prose(text[position : match.start()], hosts))
        parts.append(match.group(0))
        position = match.end()
    parts.append(_sanitize_prose(text[position:], hosts))
    return "".join(parts)


def _sanitize_finding(finding: ReviewFinding, hosts: frozenset[str]) -> ReviewFinding:
    update: dict[str, object] = {
        field: sanitize_text(getattr(finding, field), hosts) for field in _PROSE_FIELDS
    }
    update["unverified"] = tuple(
        sanitize_text(item, hosts) or item for item in finding.unverified
    )
    return finding.model_copy(update=update)


def _sanitize_verdict(verdict: FileVerdict, hosts: frozenset[str]) -> FileVerdict:
    return verdict.model_copy(update={"note": sanitize_text(verdict.note, hosts)})


def sanitize_result(result: ReviewResult, allowed_hosts: Iterable[str] = ()) -> ReviewResult:
    """Every model-written string in ``result`` passed through ``sanitize_text``.

    Citation quotes are left as they are: product code has matched each one against
    the reviewed source, so they are the repository's text, not the model's.
    """

    hosts = frozenset(host.casefold() for host in allowed_hosts if host)
    return result.model_copy(
        update={
            "summary": sanitize_text(result.summary, hosts) or result.summary,
            "findings": tuple(_sanitize_finding(item, hosts) for item in result.findings),
            "file_verdicts": tuple(
                _sanitize_verdict(item, hosts) for item in result.file_verdicts
            ),
            "withheld": tuple(
                WithheldFinding(reason=item.reason, finding=_sanitize_finding(item.finding, hosts))
                for item in result.withheld
            ),
        }
    )


def pull_request_host(pr_url: str) -> str | None:
    """The host a pull request lives on, whose links a finding may keep."""

    try:
        return urlsplit(pr_url.strip()).hostname
    except ValueError:
        return None


__all__ = ["WORD_JOINER", "pull_request_host", "sanitize_result", "sanitize_text"]
