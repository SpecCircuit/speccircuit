"""GitHub App authentication for publication.

The App's private key signs a short-lived RS256 JWT (``iat`` 60 s in the past to absorb
clock skew, ``exp`` at most nine minutes ahead, ``iss`` the App ID). The JWT is used only to
find the repository's installation and to mint an installation access token scoped to that
one repository and to ``checks:write``, ``pull_requests:write``, ``contents:read``, and
``metadata:read``. Tokens are cached per installation until shortly before they expire.

The key file must be a regular, non-symlinked file readable only by its owner; it is read
once at construction and never logged or included in any repr or error.
"""

from __future__ import annotations

import base64
import json
import os
import re
import stat
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from speccircuit_program.ports import PublicationProviderError

from .._http import RetryingSender
from ._client import PinnedClient, segment

INSTALLATION_PERMISSIONS: dict[str, str] = {
    "checks": "write",
    "pull_requests": "write",
    "contents": "read",
    "metadata": "read",
}
_API_VERSION = "2022-11-28"
_JWT_LIFETIME_SECONDS = 540
_JWT_BACKDATE_SECONDS = 60
_REFRESH_MARGIN_SECONDS = 120
_MAX_KEY_BYTES = 16 * 1024
_APP_ID = re.compile(r"^[1-9][0-9]{0,19}$")


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def load_private_key(path: str | Path) -> rsa.RSAPrivateKey:
    """Load the App key, refusing symlinks, non-regular files, and group/world access."""

    key_path = Path(path)
    try:
        info = os.lstat(key_path)
    except OSError:
        raise PublicationProviderError(
            "configuration", "GitHub App private key file is not readable"
        ) from None
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise PublicationProviderError(
            "configuration", "GitHub App private key must be a regular file, not a symlink"
        )
    if info.st_mode & 0o077:
        raise PublicationProviderError(
            "configuration", "GitHub App private key file must not be group or world accessible"
        )
    if info.st_size > _MAX_KEY_BYTES:
        raise PublicationProviderError("configuration", "GitHub App private key file is too large")
    try:
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
    except (OSError, ValueError, TypeError):
        raise PublicationProviderError(
            "configuration", "GitHub App private key could not be loaded"
        ) from None
    if not isinstance(key, rsa.RSAPrivateKey) or key.key_size < 2048:
        raise PublicationProviderError(
            "configuration", "GitHub App private key must be an RSA key of at least 2048 bits"
        )
    return key


class GitHubAppAuth:
    """Mint and cache installation tokens for one GitHub App on one API origin."""

    def __init__(
        self,
        *,
        app_id: str,
        private_key_path: str | Path,
        api: PinnedClient,
        clock: Callable[[], float] = time.time,
    ) -> None:
        if not _APP_ID.fullmatch(str(app_id)):
            raise ValueError("GitHub App ID must be a positive integer")
        self.app_id = int(app_id)
        self._key = load_private_key(private_key_path)
        self._api = api
        self._clock = clock
        self._lock = threading.Lock()
        self._installations: dict[str, int] = {}
        self._tokens: dict[int, tuple[str, float]] = {}

    def __repr__(self) -> str:
        return f"GitHubAppAuth(app_id={self.app_id})"

    @classmethod
    def for_api(
        cls,
        *,
        app_id: str,
        private_key_path: str | Path,
        origin: str,
        base_path: str,
        client: httpx.Client,
        retry: RetryingSender | None = None,
        clock: Callable[[], float] = time.time,
    ) -> GitHubAppAuth:
        api = PinnedClient(
            origin=origin,
            base_path=base_path,
            provider="GitHub",
            client=client,
            retry=retry or RetryingSender(),
        )
        return cls(app_id=app_id, private_key_path=private_key_path, api=api, clock=clock)

    def jwt(self) -> str:
        now = int(self._clock())
        header = {"alg": "RS256", "typ": "JWT"}
        claims = {
            "iat": now - _JWT_BACKDATE_SECONDS,
            "exp": now + _JWT_LIFETIME_SECONDS,
            "iss": str(self.app_id),
        }
        signing_input = ".".join(
            _b64url(json.dumps(part, separators=(",", ":"), sort_keys=True).encode("utf-8"))
            for part in (header, claims)
        )
        signature = self._key.sign(
            signing_input.encode("ascii"), padding.PKCS1v15(), hashes.SHA256()
        )
        return f"{signing_input}.{_b64url(signature)}"

    def _jwt_headers(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.jwt()}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": _API_VERSION,
        }

    def installation_token(self, owner: str, repository: str) -> str:
        key = f"{owner}/{repository}".casefold()
        with self._lock:
            installation = self._installations.get(key)
            if installation is None:
                installation = self._find_installation(owner, repository)
                self._installations[key] = installation
            cached = self._tokens.get(installation)
            if cached is not None and cached[1] - _REFRESH_MARGIN_SECONDS > self._clock():
                return cached[0]
            token, expires_at = self._mint_token(installation, repository)
            self._tokens[installation] = (token, expires_at)
            return token

    def _find_installation(self, owner: str, repository: str) -> int:
        operation = "app_installation_lookup"
        response = self._api.request(
            "GET",
            self._api.url(f"/repos/{segment(owner)}/{segment(repository)}/installation"),
            operation,
            headers=self._jwt_headers(),
        )
        payload = self._api.mapping(self._api.json(response, operation), operation)
        installation = payload.get("id")
        if isinstance(installation, bool) or not isinstance(installation, int) or installation < 1:
            raise PublicationProviderError(
                "invalid_response", "GitHub installation lookup returned no installation ID"
            )
        return installation

    def _mint_token(self, installation: int, repository: str) -> tuple[str, float]:
        operation = "app_installation_token"
        response = self._api.request(
            "POST",
            self._api.url(f"/app/installations/{installation}/access_tokens"),
            operation,
            headers=self._jwt_headers(),
            json={"repositories": [repository], "permissions": INSTALLATION_PERMISSIONS},
        )
        payload: Any = self._api.mapping(self._api.json(response, operation), operation)
        token = payload.get("token")
        expires = payload.get("expires_at")
        if not isinstance(token, str) or not token or not isinstance(expires, str):
            raise PublicationProviderError(
                "invalid_response", "GitHub installation token response is incomplete"
            )
        try:
            expires_at = datetime.fromisoformat(expires.replace("Z", "+00:00")).timestamp()
        except ValueError:
            raise PublicationProviderError(
                "invalid_response", "GitHub installation token expiry is not a timestamp"
            ) from None
        return token, expires_at


__all__ = ["INSTALLATION_PERMISSIONS", "GitHubAppAuth", "load_private_key"]
