"""Publication adapters: one contract suite for GitHub (github.com, GHES) and Bitbucket DC.

Recorded-style fakes only; no network. Every scenario runs unchanged against each
deployment shape. A provider-specific limit that the program's payload bound already makes
unreachable is declared below with its reason, never skipped.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import pytest
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa

from speccircuit_adapters.vcs._http import RetryingSender, RetryPolicy
from speccircuit_adapters.vcs.publication import (
    INSTALLATION_PERMISSIONS,
    BitbucketPublicationAdapter,
    GitHubPublicationAdapter,
    comment_marker_line,
    load_private_key,
    report_key,
)
from speccircuit_core.program import (
    PROTECTED_SCOPE_STATEMENT,
    ProviderObjectRef,
    PublicationPayload,
    PublicationTarget,
    RepositoryIdentity,
)
from speccircuit_program.ports import PublicationPort, PublicationProviderError
from support.publication_fakes import (
    EVIL_ORIGIN,
    INSTALLATION_TOKEN,
    PUBLISH_TOKEN,
    BitbucketPublicationFake,
    GitHubPublicationFake,
    decode_jwt_segment,
)

APP_ID = 4242
NOW = 1_800_000_000.0
EXTERNAL_A = "pubk_" + "a" * 40
EXTERNAL_B = "pubk_" + "b" * 40
MARKER = "tgt_" + "c" * 24 + ":comparison_comment"

# GitHub's comment (65,536) and check-run text (65,535) limits exceed the program's own
# payload bound (60,000 characters plus the marker line), so a valid payload cannot reach
# them; the guard is unit-tested directly instead. Bitbucket's limits are reachable.
UNREACHABLE_LIMITS = {
    "github.com": "program payload bound (60,000) is below GitHub's 65,535-character limits",
    "ghes": "program payload bound (60,000) is below GitHub's 65,535-character limits",
}


def _private_key_file(directory: Path) -> tuple[Path, rsa.RSAPrivateKey]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    path = directory / "app.pem"
    path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    os.chmod(path, 0o600)
    return path, key


@dataclass
class Deployment:
    name: str
    adapter: Any
    fake: Any
    target: PublicationTarget
    key: rsa.RSAPrivateKey | None
    clock: list[float]


def _retry() -> RetryingSender:
    return RetryingSender(RetryPolicy(max_attempts=4), sleep=lambda _: None, jitter=lambda: 0.0)


def _github(name: str, tmp_path: Path) -> Deployment:
    if name == "github.com":
        fake = GitHubPublicationFake(app_id=APP_ID)
        base_url, host = "https://github.com", "github.com"
    else:
        fake = GitHubPublicationFake("https://ghe.example.test", "/api/v3", app_id=APP_ID)
        base_url, host = "https://ghe.example.test", "ghe.example.test"
    key_path, key = _private_key_file(tmp_path)
    clock = [NOW]
    adapter = GitHubPublicationAdapter(
        base_url=base_url,
        app_id=str(APP_ID),
        private_key_path=str(key_path),
        client=httpx.Client(transport=fake.transport()),
        retry=_retry(),
        clock=lambda: clock[0],
    )
    target = PublicationTarget(
        project_id="prj_payments",
        attachment_id="att_payments",
        repository=RepositoryIdentity(
            provider_kind="github", host=host, repository_key="acme/payments"
        ),
        pull_request=7,
        head_revision=fake.head,
    )
    return Deployment(name, adapter, fake, target, key, clock)


def _bitbucket(tmp_path: Path) -> Deployment:
    fake = BitbucketPublicationFake()
    adapter = BitbucketPublicationAdapter(
        base_url="https://bitbucket.example.test/bitbucket",
        publish_token=PUBLISH_TOKEN,
        client=httpx.Client(transport=fake.transport()),
        retry=_retry(),
    )
    target = PublicationTarget(
        project_id="prj_payments",
        attachment_id="att_payments",
        repository=RepositoryIdentity(
            provider_kind="bitbucket_dc",
            host="bitbucket.example.test",
            repository_key="PAY/payments",
        ),
        pull_request=7,
        head_revision=fake.head,
    )
    return Deployment("bitbucket_dc", adapter, fake, target, None, [NOW])


@pytest.fixture(params=["github.com", "ghes", "bitbucket_dc"])
def deployment(request, tmp_path) -> Deployment:
    if request.param == "bitbucket_dc":
        return _bitbucket(tmp_path)
    return _github(request.param, tmp_path)


def _report(
    title: str = "Behavior comparison", summary: str = "1 behavior changed"
) -> PublicationPayload:
    return PublicationPayload(
        artifact_kind="comparison_report",
        title=title,
        summary=summary,
        body=f"## {title}\n\nDetails.",
        conclusion="neutral",
    )


def _comment(body: str = "## SpecCircuit\n\nOne behavior changed.") -> PublicationPayload:
    return PublicationPayload(
        artifact_kind="comparison_comment",
        title="Behavior comparison",
        summary="1 behavior changed",
        body=body,
        conclusion="neutral",
    )


def _own_comment_id(deployment: Deployment) -> int:
    (comment,) = deployment.fake.own_comments()
    return comment["id"]


def test_adapters_satisfy_the_publication_port(deployment) -> None:
    assert isinstance(deployment.adapter, PublicationPort)
    assert deployment.adapter.current_head(deployment.target) == deployment.fake.head


def test_three_publications_leave_one_report_and_one_comment_updated_in_place(deployment) -> None:
    reports = {
        deployment.adapter.upsert_report(
            deployment.target, EXTERNAL_A, _report(summary=f"run {index}")
        )
        for index in range(3)
    }
    comments = {
        deployment.adapter.upsert_comment(deployment.target, MARKER, _comment(f"version {index}"))
        for index in range(3)
    }
    assert len(reports) == 1 and len(comments) == 1
    assert deployment.fake.report_count == 1
    assert deployment.fake.report(next(iter(reports)).object_id)["summary"] == "run 2"
    comment_id = _own_comment_id(deployment)
    assert deployment.fake.comment_text(comment_id) == f"{comment_marker_line(MARKER)}\nversion 2"
    comment_creates = [
        request
        for request in deployment.fake.requests
        if request[0] == "POST" and request[2].endswith("/comments")
    ]
    assert len(comment_creates) == 1


def test_a_lost_acknowledgement_is_retried_without_a_duplicate(deployment) -> None:
    adapter, fake = deployment.adapter, deployment.fake
    adapter.current_head(deployment.target)  # authenticate first; token mint is not the write
    write = "PUT" if deployment.name == "bitbucket_dc" else "POST"
    fake.lose_next_ack(write)
    with pytest.raises(PublicationProviderError) as lost:
        adapter.upsert_report(deployment.target, EXTERNAL_A, _report(summary="first"))
    assert lost.value.category == "unavailable"
    assert fake.report_count == 1  # the provider accepted it
    ref = adapter.upsert_report(deployment.target, EXTERNAL_A, _report(summary="retried"))
    assert fake.report_count == 1
    assert fake.report(ref.object_id)["summary"] == "retried"

    fake.lose_next_ack("POST")
    with pytest.raises(PublicationProviderError):
        adapter.upsert_comment(deployment.target, MARKER, _comment("first"))
    adapter.upsert_comment(deployment.target, MARKER, _comment("retried"))
    assert len(fake.own_comments()) == 1
    assert fake.comment_text(_own_comment_id(deployment)).endswith("\nretried")


def test_superseding_marks_the_old_report_and_comment(deployment) -> None:
    adapter, fake, target = deployment.adapter, deployment.fake, deployment.target
    old = adapter.upsert_report(target, EXTERNAL_A, _report(title="Behavior comparison"))
    adapter.upsert_comment(target, MARKER, _comment("old body"))
    comment = ProviderObjectRef(kind="comment", object_id=str(_own_comment_id(deployment)))

    adapter.mark_superseded(target, old, EXTERNAL_B)
    adapter.mark_superseded(target, comment, EXTERNAL_B)
    adapter.mark_superseded(target, comment, EXTERNAL_B)

    report = fake.report(old.object_id)
    assert report["title"] == "Superseded: Behavior comparison"
    assert EXTERNAL_B in report["summary"]
    assert report["conclusion"] == "neutral"
    text = fake.comment_text(int(comment.object_id))
    assert text.startswith(comment_marker_line(MARKER) + "\n> **Superseded**")
    assert text.count("**Superseded**") == 1
    assert text.endswith("old body")


def test_protected_requirements_keep_their_scope_and_map_conclusions(deployment) -> None:
    payload = PublicationPayload(
        artifact_kind="protected_requirements",
        title=f"Requirements blocked ({PROTECTED_SCOPE_STATEMENT})",
        summary="1 protected requirement failed",
        body="details",
        conclusion="failure",
    )
    ref = deployment.adapter.upsert_report(deployment.target, EXTERNAL_A, payload)
    stored = deployment.fake.report(ref.object_id)
    assert stored["conclusion"] == "failure"
    assert PROTECTED_SCOPE_STATEMENT in stored["title"]
    deployment.adapter.mark_superseded(deployment.target, ref, EXTERNAL_B)
    assert deployment.fake.report(ref.object_id)["conclusion"] == "neutral"


def test_foreign_objects_with_our_marker_are_never_edited(deployment) -> None:
    adapter, fake, target = deployment.adapter, deployment.fake, deployment.target
    foreign_body = f"{comment_marker_line(MARKER)}\nI am not SpecCircuit"
    foreign = fake.seed_foreign_comment(foreign_body)
    adapter.upsert_comment(target, MARKER, _comment("ours"))
    assert fake.comment_text(foreign) == foreign_body
    assert len(fake.own_comments()) == 1
    with pytest.raises(PublicationProviderError) as refused:
        adapter.mark_superseded(
            target, ProviderObjectRef(kind="comment", object_id=str(foreign)), EXTERNAL_B
        )
    assert refused.value.category == "destination_refused"
    assert fake.comment_text(foreign) == foreign_body
    owned = adapter.list_owned_objects(target)
    assert ProviderObjectRef(kind="comment", object_id=str(foreign)) not in owned
    assert [ref.kind for ref in owned] == ["comment"]


def test_bitbucket_never_overwrites_another_reporters_report(tmp_path) -> None:
    deployment = _bitbucket(tmp_path)
    deployment.fake.seed_foreign_report(deployment.fake.head, report_key(EXTERNAL_A))
    with pytest.raises(PublicationProviderError) as refused:
        deployment.adapter.upsert_report(deployment.target, EXTERNAL_A, _report())
    assert refused.value.category == "destination_refused"
    assert deployment.fake.method_counts["PUT"] == 0


@pytest.mark.parametrize(
    ("status", "category", "headers"),
    [
        (401, "unauthenticated", {}),
        (403, "forbidden", {}),
        (404, "not_found", {}),
        (429, "rate_limited", {"retry-after": "1"}),
        (503, "unavailable", {}),
    ],
)
def test_read_failures_map_to_categories_and_only_reads_retry(
    deployment, status, category, headers
) -> None:
    adapter, fake = deployment.adapter, deployment.fake
    adapter.current_head(deployment.target)
    head_path = "pull-requests/7$" if deployment.name == "bitbucket_dc" else "pulls/7$"
    fake.inject("GET", head_path, status, times=10, **headers)
    before = fake.method_counts["GET"]
    with pytest.raises(PublicationProviderError) as failed:
        adapter.current_head(deployment.target)
    assert failed.value.category == category
    assert "SECRETBODY" not in str(failed.value)
    retried = status in {429, 503}
    assert fake.method_counts["GET"] - before == (4 if retried else 1)


def test_writes_are_sent_exactly_once_on_server_errors(deployment) -> None:
    adapter, fake = deployment.adapter, deployment.fake
    adapter.current_head(deployment.target)
    fake.inject("POST", "comments$", 503, times=10)
    before = fake.method_counts["POST"]
    with pytest.raises(PublicationProviderError) as failed:
        adapter.upsert_comment(deployment.target, MARKER, _comment())
    assert failed.value.category == "unavailable"
    assert fake.method_counts["POST"] - before == 1
    write = "PUT" if deployment.name == "bitbucket_dc" else "POST"
    pattern = "reports/speccircuit-" if write == "PUT" else "check-runs$"
    fake.inject(write, pattern, 502, times=10)
    before = fake.method_counts[write]
    with pytest.raises(PublicationProviderError):
        adapter.upsert_report(deployment.target, EXTERNAL_A, _report())
    assert fake.method_counts[write] - before == 1


def test_redirects_and_cross_origin_links_are_refused_and_credentials_stay_home(
    deployment,
) -> None:
    adapter, fake = deployment.adapter, deployment.fake
    fake.redirect_next = "pull-requests/7$|pulls/7$"
    with pytest.raises(PublicationProviderError) as redirected:
        adapter.current_head(deployment.target)
    assert redirected.value.category == "destination_refused"
    if deployment.name != "bitbucket_dc":
        adapter.upsert_comment(deployment.target, MARKER, _comment("one"))
        fake.seed_foreign_comment("second page")
        fake.evil_link_next = True
        with pytest.raises(PublicationProviderError) as linked:
            adapter.upsert_comment(deployment.target, MARKER, _comment("two"))
        assert linked.value.category == "destination_refused"
    assert {origin for _, origin, _ in fake.requests} == {fake.origin}
    assert EVIL_ORIGIN not in {origin for _, origin, _ in fake.requests}


def test_targets_on_another_deployment_or_provider_are_refused(deployment) -> None:
    for repository in (
        RepositoryIdentity(provider_kind="github", host="elsewhere.test", repository_key="a/b"),
        RepositoryIdentity(
            provider_kind="bitbucket_dc", host="elsewhere.test", repository_key="A/b"
        ),
    ):
        target = deployment.target.model_copy(update={"repository": repository})
        with pytest.raises(PublicationProviderError) as refused:
            deployment.adapter.upsert_comment(target, MARKER, _comment())
        assert refused.value.category == "destination_refused"
    assert deployment.fake.requests == []
    with pytest.raises(PublicationProviderError):
        deployment.adapter.upsert_comment(deployment.target, "bad marker!", _comment())


def test_oversized_payloads_are_refused_not_truncated(deployment) -> None:
    if deployment.name in UNREACHABLE_LIMITS:
        from speccircuit_adapters.vcs.publication.github_checks import (
            MAX_CHECK_TEXT,
            GitHubPublicationAdapter,
        )

        with pytest.raises(PublicationProviderError) as refused:
            GitHubPublicationAdapter._output("t", "s" * (MAX_CHECK_TEXT + 1), None)
        assert refused.value.category == "payload_too_large"
        return
    with pytest.raises(PublicationProviderError) as refused:
        deployment.adapter.upsert_report(deployment.target, EXTERNAL_A, _report(summary="s" * 2001))
    assert refused.value.category == "payload_too_large"
    with pytest.raises(PublicationProviderError):
        deployment.adapter.upsert_comment(deployment.target, MARKER, _comment("x" * 40_000))
    assert deployment.fake.method_counts["PUT"] == 0
    assert deployment.fake.method_counts["POST"] == 0


def test_list_owned_objects_returns_only_this_identitys_objects(deployment) -> None:
    adapter, target = deployment.adapter, deployment.target
    report = adapter.upsert_report(target, EXTERNAL_A, _report())
    comment = adapter.upsert_comment(target, MARKER, _comment())
    deployment.fake.seed_foreign_comment("<!-- speccircuit:other -->\nforeign")
    assert set(adapter.list_owned_objects(target)) == {report, comment}


# GitHub App authentication ------------------------------------------------------------
@pytest.fixture(params=["github.com", "ghes"])
def github(request, tmp_path) -> Deployment:
    return _github(request.param, tmp_path)


def test_app_jwt_is_rs256_signed_with_bounded_claims(github) -> None:
    github.adapter.current_head(github.target)
    token = github.fake.jwts[0]
    header_segment, claims_segment, signature_segment = token.split(".")
    assert decode_jwt_segment(header_segment) == {"alg": "RS256", "typ": "JWT"}
    claims = decode_jwt_segment(claims_segment)
    assert claims == {"iat": int(NOW) - 60, "exp": int(NOW) + 540, "iss": str(APP_ID)}
    assert claims["exp"] - claims["iat"] <= 600
    import base64

    signature = base64.urlsafe_b64decode(signature_segment + "=" * (-len(signature_segment) % 4))
    github.key.public_key().verify(
        signature,
        f"{header_segment}.{claims_segment}".encode("ascii"),
        padding.PKCS1v15(),
        hashes.SHA256(),
    )


def test_installation_token_is_scoped_requested_once_and_refreshed_near_expiry(github) -> None:
    from datetime import UTC, datetime

    adapter, fake = github.adapter, github.fake
    fake.token_expires_at = datetime.fromtimestamp(NOW + 3600, UTC).isoformat()
    for _ in range(3):
        adapter.upsert_comment(github.target, MARKER, _comment())
    assert fake.token_requests == 1
    assert fake.token_bodies[0] == {
        "repositories": ["payments"],
        "permissions": INSTALLATION_PERMISSIONS,
    }
    github.clock[0] = NOW + 3600 - 60  # inside the refresh margin of the cached token
    adapter.current_head(github.target)
    assert fake.token_requests == 2


def test_credentials_never_appear_in_errors_reprs_or_logs(github, caplog) -> None:
    caplog.set_level(logging.DEBUG)
    adapter, fake = github.adapter, github.fake
    adapter.current_head(github.target)
    fake.inject("PATCH", "comments/", 403)
    adapter.upsert_comment(github.target, MARKER, _comment())
    with pytest.raises(PublicationProviderError) as failed:
        adapter.upsert_comment(github.target, MARKER, _comment("again"))
    pem = github.key.private_bytes(
        serialization.Encoding.PEM,
        serialization.PrivateFormat.PKCS8,
        serialization.NoEncryption(),
    ).decode()
    for text in (
        str(failed.value),
        repr(failed.value),
        repr(adapter),
        repr(adapter.auth),
        caplog.text,
    ):
        assert INSTALLATION_TOKEN not in text
        assert "BEGIN PRIVATE KEY" not in text and pem[40:80] not in text


def test_bitbucket_publish_token_never_appears_in_errors_or_repr(tmp_path) -> None:
    deployment = _bitbucket(tmp_path)
    deployment.fake.inject("GET", "pull-requests/7$", 401)
    with pytest.raises(PublicationProviderError) as failed:
        deployment.adapter.current_head(deployment.target)
    for text in (str(failed.value), repr(deployment.adapter)):
        assert PUBLISH_TOKEN not in text


@pytest.mark.parametrize("mode", [0o644, 0o640, 0o604])
def test_group_or_world_readable_private_keys_are_refused(tmp_path, mode) -> None:
    path, _ = _private_key_file(tmp_path)
    os.chmod(path, mode)
    with pytest.raises(PublicationProviderError) as refused:
        load_private_key(path)
    assert refused.value.category == "configuration"


def test_symlinked_or_weak_private_keys_are_refused(tmp_path) -> None:
    path, _ = _private_key_file(tmp_path)
    link = tmp_path / "link.pem"
    link.symlink_to(path)
    with pytest.raises(PublicationProviderError):
        load_private_key(link)
    weak = tmp_path / "weak.pem"
    weak.write_bytes(
        rsa.generate_private_key(public_exponent=65537, key_size=1024).private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    os.chmod(weak, 0o600)
    with pytest.raises(PublicationProviderError):
        load_private_key(weak)


def test_report_keys_are_deterministic_bounded_and_safe() -> None:
    key = report_key(EXTERNAL_A)
    assert key == report_key(EXTERNAL_A) != report_key(EXTERNAL_B)
    assert len(key) == 39 and key.startswith("speccircuit-")
    assert set(key) <= set("abcdefghijklmnopqrstuvwxyz0123456789-")
    with pytest.raises(PublicationProviderError):
        report_key("../../reports")
