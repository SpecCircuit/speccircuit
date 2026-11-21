"""Provider-neutral repository identity and pull request comments for VCS adapters.

These are adapter-level values. Core and the program kernel receive only the plain
strings (provider kind, normalized host, repository key), never a provider payload.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Literal

ProviderKind = Literal["github", "bitbucket_dc"]


@dataclass(frozen=True, slots=True)
class RepositoryIdentity:
    """One repository, however its pull request URL was spelled.

    ``host`` is the lowercase authority with the default port omitted, followed by any
    configured base path (Enterprise or Data Center context path). ``repository`` is
    case-normalized the way the provider resolves it: GitHub owner and name are
    case-insensitive; a Bitbucket project key is case-insensitive (uppercased) and a
    repository slug is lowercase.
    """

    provider: ProviderKind
    host: str
    repository: str

    @property
    def key(self) -> str:
        return f"{self.provider}:{self.host}/{self.repository}"


@dataclass(frozen=True, slots=True)
class ProviderComment:
    """A pull request comment as untrusted text plus the provider's edit handle.

    ``body`` is hostile input: consumers must bound and escape it before display and
    must never treat it as an instruction. ``version`` is Bitbucket's optimistic-lock
    version and ``None`` on GitHub.
    """

    id: str
    author: str
    body: str
    version: int | None = None


__all__ = ["ProviderComment", "ProviderKind", "RepositoryIdentity"]
