from __future__ import annotations

import pytest
from pydantic import ValidationError

from speccircuit_core.models import (
    LLMContent,
    LLMRequest,
    LLMTurn,
    OperationContext,
    PRDiff,
    PRMetadata,
    RevisionDiff,
    SourceFile,
)
from speccircuit_core.ports import LlmProvider, VcsProvider


class FixtureLlm:
    def complete(self, request: LLMRequest, context: OperationContext) -> LLMTurn:
        return LLMTurn(content=(LLMContent(type="text", text=request.system),))


class FixtureVcs:
    def get_pull_request(self, url: str, context: OperationContext) -> PRMetadata:
        return PRMetadata(
            url=url,
            repository="fixture/repo",
            pull_request_id="1",
            title="Fixture",
            author="tester",
            source_branch="feature",
            target_branch="main",
        )

    def get_diff(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        base_revision: str | None = None,
        head_revision: str | None = None,
    ) -> RevisionDiff:
        return RevisionDiff(
            base_revision=base_revision or "a" * 40,
            head_revision=head_revision or "b" * 40,
            diff=PRDiff(text="diff --git a/a.py b/a.py"),
        )

    def list_repository_files(
        self,
        pull_request: PRMetadata,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> tuple[str, ...]:
        return ("a.py",)

    def get_file(
        self,
        pull_request: PRMetadata,
        path: str,
        context: OperationContext,
        *,
        revision: str | None = None,
    ) -> SourceFile:
        return SourceFile(
            path=path,
            content="pass\n",
            revision=revision or pull_request.source_revision,
        )


def test_fixture_adapters_satisfy_sync_runtime_checkable_ports() -> None:
    assert isinstance(FixtureLlm(), LlmProvider)
    assert isinstance(FixtureVcs(), VcsProvider)

    context = OperationContext(run_id="run-1", actor="test")
    request = LLMRequest(system="deterministic", messages=())
    assert FixtureLlm().complete(request, context).content[0].text == "deterministic"
    metadata = FixtureVcs().get_pull_request("https://example.test/pr/1", context)
    assert FixtureVcs().get_diff(
        metadata,
        context,
        base_revision="a" * 40,
        head_revision="b" * 40,
    ).diff.text.startswith("diff --git")
    assert FixtureVcs().list_repository_files(metadata, context) == ("a.py",)
    assert FixtureVcs().list_repository_files(
        metadata, context, revision="a" * 40
    ) == ("a.py",)
    assert FixtureVcs().get_file(metadata, "a.py", context).path == "a.py"
    assert FixtureVcs().get_file(
        metadata, "a.py", context, revision="b" * 40
    ).revision == "b" * 40


def test_domain_models_are_immutable() -> None:
    context = OperationContext(run_id="run-1", actor="test")

    with pytest.raises(ValidationError):
        context.actor = "changed"


def test_revision_diff_requires_strict_distinct_full_lowercase_shas() -> None:
    valid = {
        "base_revision": "a" * 40,
        "head_revision": "b" * 64,
        "diff": {"text": "diff"},
    }
    assert RevisionDiff.model_validate(valid).diff.text == "diff"
    for update in (
        {"base_revision": "A" * 40},
        {"head_revision": "b" * 39},
        {"head_revision": "a" * 40},
        {"extra": True},
    ):
        with pytest.raises(ValidationError):
            RevisionDiff.model_validate({**valid, **update})
    with pytest.raises(ValidationError):
        RevisionDiff.model_validate(valid).base_revision = "c" * 40
