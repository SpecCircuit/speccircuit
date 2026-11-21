"""Read published npm package archives so a reviewer can see library internals."""

from __future__ import annotations

import gzip
import io
import tarfile
from collections import OrderedDict
from collections.abc import Mapping
from urllib.parse import quote, urlsplit

import httpx

from speccircuit_core.events import Recorder
from speccircuit_core.models import OperationContext
from speccircuit_core.ports import BinaryContentError

from ..observability import AdapterObserver, content_fingerprint
from ..vcs._content import decode_text_content
from ..vcs._http import RetryExhausted, RetryingSender

_DEFAULT_MAX_ARCHIVE_BYTES = 30 * 1024 * 1024
_DEFAULT_MAX_FILE_BYTES = 2 * 1024 * 1024
_CACHED_PACKAGES = 8
_PACKAGE_PREFIX = "package/"


class NpmRegistryError(RuntimeError):
    """The registry refused, failed, or returned an archive outside the bounds."""


class NpmRegistry:
    """Fetch one exact ``name@version`` tarball and expose its text files.

    The registry's own metadata names the tarball URL, so private registries that lay
    archives out differently still work; the tarball must stay on the registry origin.
    No credential is sent: this client must never share the VCS client's headers.
    """

    def __init__(
        self,
        *,
        base_url: str,
        recorder: Recorder,
        client: httpx.Client | None = None,
        retry: RetryingSender | None = None,
        max_archive_bytes: int = _DEFAULT_MAX_ARCHIVE_BYTES,
        max_file_bytes: int = _DEFAULT_MAX_FILE_BYTES,
    ) -> None:
        parsed = urlsplit(base_url)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("npm registry base_url must be an absolute HTTP(S) URL")
        if parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("npm registry base_url must not contain credentials or a query")
        self._base = base_url.rstrip("/")
        self._origin = f"{parsed.scheme}://{parsed.netloc}".casefold()
        self._observer = AdapterObserver(recorder, "npm_registry", parsed.hostname)
        self._client = client or httpx.Client(timeout=30.0)
        self._retry = retry or RetryingSender()
        self._max_archive_bytes = max_archive_bytes
        self._max_file_bytes = max_file_bytes
        self._cache: OrderedDict[tuple[str, str], Mapping[str, str]] = OrderedDict()

    def package_files(
        self, name: str, version: str, context: OperationContext
    ) -> Mapping[str, str]:
        del context
        key = (name, version)
        if key in self._cache:
            self._cache.move_to_end(key)
            return self._cache[key]
        with self._observer.action("package_files"):
            metadata = self._get(f"{self._base}/{quote(name, safe='@')}/{quote(version)}")
            try:
                payload = metadata.json()
            except ValueError:
                raise NpmRegistryError("npm registry returned invalid metadata") from None
            dist = payload.get("dist") if isinstance(payload, Mapping) else None
            tarball = dist.get("tarball") if isinstance(dist, Mapping) else None
            if not isinstance(tarball, str):
                raise LookupError(f"{name}@{version} has no published tarball")
            tarball_parts = urlsplit(tarball)
            if f"{tarball_parts.scheme}://{tarball_parts.netloc}".casefold() != self._origin:
                raise NpmRegistryError("npm tarball is hosted outside the configured registry")
            files = self._extract(self._get(tarball).content)
        self._cache[key] = files
        while len(self._cache) > _CACHED_PACKAGES:
            self._cache.popitem(last=False)
        return files

    def _get(self, url: str) -> httpx.Response:
        byte_count, digest = content_fingerprint(url)
        self._observer.data_egress(
            "package_files",
            data_categories=("package_identifiers",),
            byte_count=byte_count,
            content_hash=digest,
        )
        try:
            response = self._retry.send(
                "GET", lambda: self._client.get(url, follow_redirects=False)
            )
        except RetryExhausted:
            raise NpmRegistryError("npm registry request exhausted its retries") from None
        except httpx.HTTPError as exc:
            raise NpmRegistryError(f"npm registry request failed ({type(exc).__name__})") from None
        if response.status_code == 404:
            raise LookupError("package or version not found in the npm registry")
        if response.is_redirect or response.is_error:
            raise NpmRegistryError(f"npm registry answered HTTP {response.status_code}")
        if len(response.content) > self._max_archive_bytes:
            raise NpmRegistryError("npm package archive exceeds the size bound")
        return response

    def _extract(self, archive: bytes) -> dict[str, str]:
        try:
            raw = gzip.decompress(archive)
        except OSError:
            raise NpmRegistryError("npm package archive is not gzip data") from None
        if len(raw) > self._max_archive_bytes * 4:
            raise NpmRegistryError("npm package archive expands beyond the size bound")
        files: dict[str, str] = {}
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as bundle:
            for member in bundle.getmembers():
                if not member.isfile() or member.size > self._max_file_bytes:
                    continue
                name = member.name.removeprefix("./")
                # Most packages nest under package/, a few under their own name.
                path = name.split("/", 1)[1] if "/" in name else name
                if not path or ".." in path.split("/") or path.startswith("/"):
                    continue
                extracted = bundle.extractfile(member)
                if extracted is None:
                    continue
                try:
                    files[path] = decode_text_content(extracted.read())
                except BinaryContentError:
                    continue
        if not files:
            raise NpmRegistryError("npm package archive holds no readable text files")
        return dict(sorted(files.items()))


__all__ = ["NpmRegistry", "NpmRegistryError"]
