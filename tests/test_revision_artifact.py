"""Complete immutable revision materialization (VK5)."""

from __future__ import annotations

import io
import os
import subprocess
import tarfile
from pathlib import Path

import httpx
import pytest

from speccircuit_adapters.vcs import (
    ARCHIVE_MEDIA_TYPE,
    ArchiveBounds,
    ArchiveEntry,
    ArchivePolicyError,
    BitbucketRevisionArtifactProvider,
    GitHubRevisionArtifactProvider,
    LocalGitRepository,
    LocalGitRevisionArtifactProvider,
    RevisionArtifactError,
    RevisionArtifactUnsupported,
    build_deterministic_tar,
    expansion_ratio_exceeded,
    validate_tar_members,
)
from speccircuit_adapters.vcs.archive_policy import PREFIXED_ARCHIVE_MEDIA_TYPE, validate_entries
from speccircuit_core.events import Recorder, SQLiteEventStore
from speccircuit_core.execution import RevisionArtifactProvider, SourceRevision
from speccircuit_core.ports import ProviderAuthenticationError, ProviderPermissionError
from support.db import migrated_url
from support.execution_fakes import InMemoryArtifactStore

_BINARY = bytes(range(256)) * 4 + b"\x00\xff\xfe"
_SHA = "a" * 40


def _git(root: Path, *arguments: str, stdin: bytes | None = None) -> str:
    environment = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Fixture",
        "GIT_AUTHOR_EMAIL": "fixture@example.test",
        "GIT_COMMITTER_NAME": "Fixture",
        "GIT_COMMITTER_EMAIL": "fixture@example.test",
        "GIT_AUTHOR_DATE": "2026-01-01T00:00:00+00:00",
        "GIT_COMMITTER_DATE": "2026-01-01T00:00:00+00:00",
        "HOME": str(root.parent),
    }
    result = subprocess.run(
        ("git", "-C", str(root), *arguments),
        check=True,
        capture_output=True,
        env=environment,
        input=stdin,
    )
    return result.stdout.decode("utf-8").strip()


def _fixture_repository(root: Path) -> tuple[str, str]:
    """Return (base_sha, head_sha) for a repo with binary, executable, symlink, nesting."""

    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    _git(root, "config", "core.symlinks", "true")
    (root / "README.md").write_text("base\n", encoding="utf-8")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "base")
    base = _git(root, "rev-parse", "HEAD")
    (root / "nested" / "deeper").mkdir(parents=True)
    (root / "nested" / "deeper" / "data.bin").write_bytes(_BINARY)
    (root / "nested" / "notes.txt").write_text("ünïcode\n", encoding="utf-8")
    script = root / "run.sh"
    script.write_text("#!/bin/sh\necho hi\n", encoding="utf-8")
    script.chmod(0o755)
    (root / "link-to-readme").symlink_to("README.md")
    (root / "nested" / "link-up").symlink_to("../README.md")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "head")
    head = _git(root, "rev-parse", "HEAD")
    return base, head


def _source(repository: str, base: str, head: str) -> SourceRevision:
    return SourceRevision(repository=repository, base_sha=base, head_sha=head)


def _members(archive: bytes) -> dict[str, tarfile.TarInfo]:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        return {member.name: member for member in tar.getmembers()}


def _content(archive: bytes, name: str) -> bytes:
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        extracted = tar.extractfile(name)
        assert extracted is not None
        return extracted.read()


def test_local_git_materialization_is_complete_deterministic_and_read_only(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, head = _fixture_repository(root)
    # A dirty working tree and a checked-out branch must be left alone and never leak.
    _git(root, "checkout", "-q", "-b", "feature")
    (root / "untracked-secret.txt").write_text("must not appear\n", encoding="utf-8")
    (root / "README.md").write_text("dirty working tree edit\n", encoding="utf-8")
    before_status = _git(root, "status", "--porcelain")

    provider = LocalGitRevisionArtifactProvider(root, approved_roots=(tmp_path,))
    assert isinstance(provider, RevisionArtifactProvider)
    store = InMemoryArtifactStore()
    first = provider.materialize_revision(_source("local/repo", base, head), store)
    second = provider.materialize_revision(_source("local/repo", base, head), store)

    assert first.revision_artifact is not None
    assert first.revision_artifact == second.revision_artifact
    assert first.revision_artifact.classification == "revision_archive"
    assert first.revision_artifact.media_type == ARCHIVE_MEDIA_TYPE
    assert first.head_sha == head and first.base_sha == base
    archive = store.read(first.revision_artifact)
    assert store.read(second.revision_artifact) == archive
    assert _git(root, "status", "--porcelain") == before_status
    assert _git(root, "rev-parse", "--abbrev-ref", "HEAD") == "feature"
    assert (root / "README.md").read_text(encoding="utf-8") == "dirty working tree edit\n"

    members = _members(archive)
    assert list(members) == sorted(members)
    assert set(members) == {
        "README.md",
        "link-to-readme",
        "nested/deeper/data.bin",
        "nested/link-up",
        "nested/notes.txt",
        "run.sh",
    }
    assert "untracked-secret.txt" not in members
    assert _content(archive, "README.md") == b"base\n"
    assert _content(archive, "nested/deeper/data.bin") == _BINARY
    assert members["run.sh"].mode == 0o755 and members["README.md"].mode == 0o644
    assert members["link-to-readme"].issym()
    assert members["link-to-readme"].linkname == "README.md"
    assert members["nested/link-up"].linkname == "../README.md"
    for member in members.values():
        assert (member.uid, member.gid, member.uname, member.gname, member.mtime) == (
            0,
            0,
            "",
            "",
            0,
        )
        assert not member.isdir()

    clone = tmp_path / "clone"
    _git(tmp_path, "clone", "-q", "--no-local", str(root), str(clone))
    cloned = LocalGitRevisionArtifactProvider(clone, approved_roots=(tmp_path,))
    recloned = cloned.materialize_revision(_source("local/repo", base, head), store)
    assert recloned.revision_artifact == first.revision_artifact

    existing = LocalGitRepository(root, approved_roots=(tmp_path,))
    via_repository = LocalGitRevisionArtifactProvider(existing)
    assert via_repository.root == root
    assert (
        via_repository.materialize_revision(
            _source("local/repo", base, head), store
        ).revision_artifact
        == first.revision_artifact
    )


def test_local_git_refuses_unapproved_roots_non_commits_and_reresolution(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, head = _fixture_repository(root)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    with pytest.raises(RevisionArtifactError, match="not approved"):
        LocalGitRevisionArtifactProvider(root, approved_roots=(elsewhere,))
    with pytest.raises(RevisionArtifactError, match="denied"):
        LocalGitRevisionArtifactProvider(root)
    provider = LocalGitRevisionArtifactProvider(root, approved_roots=(tmp_path,))
    store = InMemoryArtifactStore()
    tree = _git(root, "rev-parse", f"{head}^{{tree}}")
    with pytest.raises(RevisionArtifactError, match="commit"):
        provider.materialize_revision(_source("local/repo", base, tree), store)
    with pytest.raises(RevisionArtifactError):
        provider.materialize_revision(_source("local/repo", base, "f" * 40), store)
    assert store.refs == []


def test_submodule_is_reported_unsupported_not_failed(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, _ = _fixture_repository(root)
    _git(
        root,
        "update-index",
        "--add",
        "--cacheinfo",
        f"160000,{'1' * 40},vendor/module",
    )
    _git(root, "commit", "-q", "-m", "gitlink")
    head = _git(root, "rev-parse", "HEAD")
    provider = LocalGitRevisionArtifactProvider(root, approved_roots=(tmp_path,))
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactUnsupported, match="submodules"):
        provider.materialize_revision(_source("local/repo", base, head), store)
    assert isinstance(RevisionArtifactUnsupported("x"), RevisionArtifactError)
    assert store.refs == []


def test_bounds_are_enforced_before_any_store_call(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, head = _fixture_repository(root)
    store = InMemoryArtifactStore()
    too_few_entries = LocalGitRevisionArtifactProvider(
        root, approved_roots=(tmp_path,), bounds=ArchiveBounds(max_entries=2)
    )
    with pytest.raises(RevisionArtifactError, match="entry-count"):
        too_few_entries.materialize_revision(_source("local/repo", base, head), store)
    small_entry = LocalGitRevisionArtifactProvider(
        root, approved_roots=(tmp_path,), bounds=ArchiveBounds(max_entry_bytes=16)
    )
    with pytest.raises(RevisionArtifactError, match="per-entry"):
        small_entry.materialize_revision(_source("local/repo", base, head), store)
    small_total = LocalGitRevisionArtifactProvider(
        root, approved_roots=(tmp_path,), bounds=ArchiveBounds(max_total_bytes=1_030)
    )
    with pytest.raises(RevisionArtifactError, match="total byte"):
        small_total.materialize_revision(_source("local/repo", base, head), store)
    assert store.refs == []
    with pytest.raises(ArchivePolicyError):
        ArchiveBounds(max_entries=0)


def test_escaping_symlink_in_repository_is_rejected(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    base, _ = _fixture_repository(root)
    (root / "escape").symlink_to("../../outside")
    _git(root, "add", "-A")
    _git(root, "commit", "-q", "-m", "escape")
    head = _git(root, "rev-parse", "HEAD")
    provider = LocalGitRevisionArtifactProvider(root, approved_roots=(tmp_path,))
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactError, match="escapes"):
        provider.materialize_revision(_source("local/repo", base, head), store)
    assert store.refs == []


def _hostile_tar(*infos: tuple[tarfile.TarInfo, bytes | None]) -> bytes:
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for info, content in infos:
            if content is None:
                tar.addfile(info)
            else:
                info.size = len(content)
                tar.addfile(info, io.BytesIO(content))
    return buffer.getvalue()


def _info(name: str, kind: bytes = tarfile.REGTYPE, *, linkname: str = "") -> tarfile.TarInfo:
    info = tarfile.TarInfo(name)
    info.type = kind
    info.linkname = linkname
    return info


def _validate(archive: bytes, **bounds: int) -> tuple[str, ...]:
    limits = {"max_entries": 100, "max_entry_bytes": 1_024, "max_total_bytes": 4_096}
    limits.update(bounds)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        return validate_tar_members(tar.getmembers(), **limits)


@pytest.mark.parametrize(
    ("archive", "message"),
    [
        (_hostile_tar((_info("/etc/passwd"), b"root")), "relative"),
        (_hostile_tar((_info("../escape.txt"), b"x")), "parent"),
        (_hostile_tar((_info("a/../b.txt"), b"x")), "parent"),
        (_hostile_tar((_info("a//b.txt"), b"x")), "empty"),
        (_hostile_tar((_info("a\\b.txt"), b"x")), "forbidden"),
        (_hostile_tar((_info("dup.txt"), b"1"), (_info("dup.txt"), b"2")), "duplicate"),
        (
            _hostile_tar(
                (_info("dir/", tarfile.DIRTYPE), None), (_info("dir", tarfile.DIRTYPE), None)
            ),
            "duplicate",
        ),
        (
            _hostile_tar(
                (_info("a.txt"), b"x"), (_info("hard", tarfile.LNKTYPE, linkname="a.txt"), None)
            ),
            "unsupported member",
        ),
        (_hostile_tar((_info("dev", tarfile.CHRTYPE), None)), "unsupported member"),
        (_hostile_tar((_info("blk", tarfile.BLKTYPE), None)), "unsupported member"),
        (_hostile_tar((_info("fifo", tarfile.FIFOTYPE), None)), "unsupported member"),
        (
            _hostile_tar((_info("link", tarfile.SYMTYPE, linkname="/etc/passwd"), None)),
            "relative",
        ),
        (
            _hostile_tar((_info("sub/link", tarfile.SYMTYPE, linkname="../../escape"), None)),
            "escapes",
        ),
        (
            _hostile_tar((_info("link", tarfile.SYMTYPE, linkname="../escape"), None)),
            "escapes",
        ),
        (_hostile_tar((_info("big.bin"), b"x" * 2_000)), "per-entry"),
    ],
    ids=[
        "absolute",
        "parent",
        "inner-parent",
        "empty-segment",
        "backslash",
        "duplicate-file",
        "duplicate-dir",
        "hardlink",
        "char-device",
        "block-device",
        "fifo",
        "absolute-symlink",
        "nested-escaping-symlink",
        "escaping-symlink",
        "oversize",
    ],
)
def test_hostile_tar_members_are_rejected_before_extraction(archive: bytes, message: str) -> None:
    with pytest.raises(ArchivePolicyError, match=message):
        _validate(archive)


def test_tar_validator_accepts_safe_members_and_bounds_totals_and_counts() -> None:
    safe = _hostile_tar(
        (_info("dir", tarfile.DIRTYPE), None),
        (_info("dir/a.txt"), b"a" * 600),
        (_info("dir/b.txt"), b"b" * 600),
        (_info("dir/link", tarfile.SYMTYPE, linkname="a.txt"), None),
    )
    assert _validate(safe) == ("dir", "dir/a.txt", "dir/b.txt", "dir/link")
    with pytest.raises(ArchivePolicyError, match="total byte"):
        _validate(safe, max_total_bytes=1_000)
    with pytest.raises(ArchivePolicyError, match="entry-count"):
        _validate(safe, max_entries=3)


def test_expansion_ratio_and_absolute_bounds() -> None:
    bounds = ArchiveBounds(
        max_compressed_bytes=1_000, max_total_bytes=50_000, max_expansion_ratio=10
    )
    assert not expansion_ratio_exceeded(100, 1_000, bounds)
    assert expansion_ratio_exceeded(100, 1_001, bounds)
    assert expansion_ratio_exceeded(1_001, 1_001, bounds)
    assert expansion_ratio_exceeded(900, 50_001, bounds)
    assert expansion_ratio_exceeded(0, 1, bounds)
    assert not expansion_ratio_exceeded(0, 0, bounds)
    with pytest.raises(ArchivePolicyError):
        expansion_ratio_exceeded(-1, 0, bounds)


def test_deterministic_tar_builder_sorts_and_normalizes_metadata() -> None:
    bounds = ArchiveBounds()
    members = [
        (ArchiveEntry("z.txt", "file", 0o644, 1), b"z"),
        (ArchiveEntry("a/b.sh", "file", 0o755, 2), b"#!"),
        (ArchiveEntry("a/link", "symlink", 0o777, 0, "b.sh"), b""),
    ]
    archive = build_deterministic_tar(members, bounds)
    assert archive == build_deterministic_tar(list(reversed(members)), bounds)
    names = list(_members(archive))
    assert names == ["a/b.sh", "a/link", "z.txt"]
    with pytest.raises(ArchivePolicyError, match="0644 or 0755"):
        validate_entries([ArchiveEntry("x", "file", 0o600, 0)], bounds)
    with pytest.raises(ArchivePolicyError, match="does not match"):
        build_deterministic_tar([(ArchiveEntry("x", "file", 0o644, 5), b"ab")], bounds)
    with pytest.raises(ArchivePolicyError, match="duplicate"):
        validate_entries(
            [ArchiveEntry("x", "file", 0o644, 0), ArchiveEntry("x", "file", 0o755, 0)], bounds
        )


_GITHUB_HEAD = "b" * 40
_CODELOAD = f"https://codeload.github.com/octo/repo/legacy.tar.gz/{_GITHUB_HEAD}?token=SHORTLIVED"


def _github(
    handler, tmp_path: Path, *, base_url: str = "https://github.com", **kwargs
) -> tuple[GitHubRevisionArtifactProvider, SQLiteEventStore]:
    events = SQLiteEventStore(migrated_url(tmp_path / 'gh-events.sqlite'))
    recorder = Recorder(events, "run-gh", "test")
    client = httpx.Client(
        transport=httpx.MockTransport(handler),
        headers={"Authorization": "Bearer read-token"},
    )
    provider = GitHubRevisionArtifactProvider(
        base_url=base_url, recorder=recorder, client=client, **kwargs
    )
    return provider, events


def _tarball_response() -> httpx.Response:
    return httpx.Response(
        200,
        content=b"\x1f\x8bgzip-bytes-never-parsed-on-host",
        headers={
            "content-type": "application/x-gzip",
            "content-disposition": "attachment; filename=octo-repo-bbbbbbb.tar.gz",
        },
    )


def test_github_tarball_follows_one_codeload_redirect_without_the_token(
    tmp_path: Path,
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.host == "api.github.com":
            assert request.url.path == f"/repos/octo/repo/tarball/{_GITHUB_HEAD}"
            return httpx.Response(302, headers={"location": _CODELOAD})
        return _tarball_response()

    provider, events = _github(handler, tmp_path)
    assert isinstance(provider, RevisionArtifactProvider)
    store = InMemoryArtifactStore()
    result = provider.materialize_revision(_source("octo/repo", _SHA, _GITHUB_HEAD), store)
    assert result.revision_artifact is not None
    assert result.revision_artifact.media_type == PREFIXED_ARCHIVE_MEDIA_TYPE
    assert result.revision_artifact.classification == "revision_archive"
    assert store.read(result.revision_artifact).startswith(b"\x1f\x8b")
    assert [request.url.host for request in seen] == ["api.github.com", "codeload.github.com"]
    assert seen[0].headers["authorization"] == "Bearer read-token"
    assert "authorization" not in seen[1].headers
    serialized = "".join(str(event.payload) for event in events.read("run-gh"))
    assert "SHORTLIVED" not in serialized and "gzip-bytes" not in serialized
    types = [str(event.type) for event in events.read("run-gh")]
    assert types == ["adapter_call_started", "data_egress", "data_egress", "adapter_call_completed"]
    events.close()


def test_github_enterprise_tarball_may_redirect_to_its_own_host(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.startswith("/api/v3/"):
            return httpx.Response(
                302,
                headers={
                    "location": f"https://ghe.example.test/_codeload/octo/repo/"
                    f"legacy.tar.gz/{_GITHUB_HEAD}?token=t"
                },
            )
        assert "authorization" not in request.headers
        return _tarball_response()

    provider, events = _github(handler, tmp_path, base_url="https://ghe.example.test")
    store = InMemoryArtifactStore()
    result = provider.materialize_revision(_source("octo/repo", _SHA, _GITHUB_HEAD), store)
    assert result.revision_artifact is not None
    events.close()


@pytest.mark.parametrize(
    ("location", "message"),
    [
        (f"https://evil.example.test/octo/repo/legacy.tar.gz/{_GITHUB_HEAD}", "download host"),
        (f"http://codeload.github.com/octo/repo/legacy.tar.gz/{_GITHUB_HEAD}", "download host"),
        ("https://codeload.github.com/octo/repo/legacy.tar.gz/main", "download host"),
        (
            f"https://user:pw@codeload.github.com/octo/repo/legacy.tar.gz/{_GITHUB_HEAD}",
            "download host",
        ),
        (
            f"https://codeload.github.com:8443/octo/repo/legacy.tar.gz/{_GITHUB_HEAD}",
            "download host",
        ),
        (f"https://codeload.github.com/octo/%2e%2e/{_GITHUB_HEAD}", "unsafe download path"),
    ],
    ids=["foreign-host", "downgrade", "mutable-ref", "credentials", "port", "traversal"],
)
def test_github_tarball_refuses_redirects_off_the_download_host(
    tmp_path: Path, location: str, message: str
) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(302, headers={"location": location})

    provider, events = _github(handler, tmp_path)
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactError, match=message):
        provider.materialize_revision(_source("octo/repo", _SHA, _GITHUB_HEAD), store)
    assert len(seen) == 1
    assert store.refs == []
    events.close()


def test_github_tarball_refuses_a_second_redirect_and_bad_archives(tmp_path: Path) -> None:
    def chained(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"location": _CODELOAD})

    provider, events = _github(chained, tmp_path)
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactError, match="second redirect"):
        provider.materialize_revision(_source("octo/repo", _SHA, _GITHUB_HEAD), store)
    events.close()

    for response, message in (
        (httpx.Response(200, json={"message": "x"}), "non-archive"),
        (
            httpx.Response(
                200,
                content=b"gz",
                headers={
                    "content-type": "application/x-gzip",
                    "content-disposition": "attachment; filename=octo-repo-main.tar.gz",
                },
            ),
            "identify the requested revision",
        ),
        (httpx.Response(200, content=b"", headers={"content-type": "application/x-gzip"}), "empty"),
        (httpx.Response(404), "HTTP 404"),
    ):
        direct, events = _github(lambda request, response=response: response, tmp_path)
        with pytest.raises(RevisionArtifactError, match=message):
            direct.materialize_revision(_source("octo/repo", _SHA, _GITHUB_HEAD), store)
        events.close()
    assert store.refs == []


def test_github_tarball_bounds_bytes_and_requires_owner_repository(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"x" * 5_000, headers={"content-type": "application/x-gzip"}
        )

    provider, events = _github(handler, tmp_path, bounds=ArchiveBounds(max_compressed_bytes=4_096))
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactError, match="compressed byte bound"):
        provider.materialize_revision(_source("octo/repo", _SHA, _GITHUB_HEAD), store)
    for repository in ("repo", "octo/repo/extra", "../x", "octo/.."):
        with pytest.raises(RevisionArtifactError, match="owner"):
            provider.materialize_revision(_source(repository, _SHA, _GITHUB_HEAD), store)
    assert store.refs == []
    with pytest.raises(ValueError):
        GitHubRevisionArtifactProvider(
            base_url="ftp://github.com", recorder=Recorder(events, "run-gh", "test")
        )
    events.close()


def test_github_tarball_maps_authorization_failures(tmp_path: Path) -> None:
    for status, expected in ((401, ProviderAuthenticationError), (403, ProviderPermissionError)):
        provider, events = _github(lambda request, status=status: httpx.Response(status), tmp_path)
        with pytest.raises(expected):
            provider.materialize_revision(
                _source("octo/repo", _SHA, _GITHUB_HEAD), InMemoryArtifactStore()
            )
        events.close()


def _bitbucket(
    handler, tmp_path: Path, **kwargs
) -> tuple[BitbucketRevisionArtifactProvider, SQLiteEventStore]:
    events = SQLiteEventStore(migrated_url(tmp_path / 'events.sqlite'))
    recorder = Recorder(events, "run-vk5", "test")
    client = httpx.Client(transport=httpx.MockTransport(handler))
    provider = BitbucketRevisionArtifactProvider(
        base_url="https://stash.example.test/bitbucket",
        recorder=recorder,
        client=client,
        **kwargs,
    )
    return provider, events


def test_bitbucket_archive_is_stored_opaquely_for_the_exact_sha(tmp_path: Path) -> None:
    archive_bytes = _hostile_tar((_info("../not-inspected-on-host"), b"opaque"))
    head = "b" * 40
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        assert request.url.path == "/bitbucket/rest/api/1.0/projects/PROJ/repos/repo/archive"
        assert request.url.params["at"] == head
        assert request.url.params["format"] == "tar"
        return httpx.Response(
            200,
            content=archive_bytes,
            headers={
                "content-type": "application/x-tar",
                "content-disposition": f'attachment; filename="repo-{head}.tar"',
            },
        )

    provider, events = _bitbucket(handler, tmp_path)
    assert isinstance(provider, RevisionArtifactProvider)
    store = InMemoryArtifactStore()
    result = provider.materialize_revision(_source("PROJ/repo", _SHA, head), store)
    assert result.revision_artifact is not None
    assert store.read(result.revision_artifact) == archive_bytes
    assert result.revision_artifact.classification == "revision_archive"
    assert len(seen) == 1
    types = [str(event.type) for event in events.read("run-vk5")]
    assert types == [
        "adapter_call_started",
        "data_egress",
        "adapter_call_completed",
    ]
    serialized = "".join(str(event.payload) for event in events.read("run-vk5"))
    assert "opaque" not in serialized and "not-inspected" not in serialized
    events.close()


@pytest.mark.parametrize(
    ("response", "message"),
    [
        (
            httpx.Response(302, headers={"location": "https://stash.example.test/other"}),
            "redirect",
        ),
        (
            httpx.Response(
                200,
                content=b"tar",
                headers={
                    "content-type": "application/x-tar",
                    "content-disposition": 'attachment; filename="repo-main.tar"',
                },
            ),
            "identify the requested revision",
        ),
        (
            httpx.Response(200, json={"errors": []}, headers={"content-type": "application/json"}),
            "non-archive",
        ),
        (httpx.Response(200, content=b"", headers={"content-type": "application/x-tar"}), "empty"),
        (httpx.Response(404), "HTTP 404"),
    ],
)
def test_bitbucket_refuses_mismatched_or_redirected_archives(
    tmp_path: Path, response: httpx.Response, message: str
) -> None:
    provider, events = _bitbucket(lambda request: response, tmp_path)
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactError, match=message):
        provider.materialize_revision(_source("PROJ/repo", _SHA, "b" * 40), store)
    assert store.refs == []
    events.close()


def test_bitbucket_bounds_compressed_bytes_while_streaming(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=b"x" * 5_000, headers={"content-type": "application/octet-stream"}
        )

    provider, events = _bitbucket(
        handler, tmp_path, bounds=ArchiveBounds(max_compressed_bytes=4_096)
    )
    store = InMemoryArtifactStore()
    with pytest.raises(RevisionArtifactError, match="compressed byte bound"):
        provider.materialize_revision(_source("PROJ/repo", _SHA, "b" * 40), store)
    assert store.refs == []

    def declared(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"x",
            headers={"content-type": "application/x-tar", "content-length": "999999999"},
        )

    declared_provider, _ = _bitbucket(
        declared, tmp_path, bounds=ArchiveBounds(max_compressed_bytes=4_096)
    )
    with pytest.raises(RevisionArtifactError, match="compressed byte bound"):
        declared_provider.materialize_revision(_source("PROJ/repo", _SHA, "b" * 40), store)
    assert store.refs == []
    events.close()


def test_bitbucket_requires_project_repository_identity(tmp_path: Path) -> None:
    provider, events = _bitbucket(lambda request: httpx.Response(500), tmp_path)
    store = InMemoryArtifactStore()
    for repository in ("repo", "PROJ/repo/extra", "../x/repo", "PROJ/.."):
        with pytest.raises(RevisionArtifactError, match="project"):
            provider.materialize_revision(_source(repository, _SHA, "b" * 40), store)
    assert store.refs == []
    events.close()
