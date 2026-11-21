"""Immutable domain models shared by core and adapters."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, JsonValue, model_validator


class DomainModel(BaseModel):
    """Base for value objects crossing port boundaries."""

    model_config = ConfigDict(frozen=True, extra="forbid")


class PRMetadata(DomainModel):
    url: str
    repository: str
    pull_request_id: str
    title: str
    author: str
    source_branch: str
    target_branch: str
    description: str = ""
    source_revision: str | None = None
    target_revision: str | None = None


class PullRequestCommit(DomainModel):
    """One commit of a pull request: its revision and its message, untrusted text."""

    revision: str
    message: str
    author: str = ""


class PullRequestComment(DomainModel):
    """One pull request comment, untrusted text; ``path``/``line`` for inline ones."""

    author: str
    body: str
    path: str | None = None
    line: int | None = None


class PullRequestDiscussion(DomainModel):
    """What people wrote on a pull request besides the code, newest kept when capped.

    ``truncated`` is set when the provider had more comments or commits than were read.
    """

    commits: tuple[PullRequestCommit, ...] = ()
    comments: tuple[PullRequestComment, ...] = ()
    truncated: bool = False


class ChangedFile(DomainModel):
    path: str
    status: Literal["added", "modified", "deleted", "renamed", "copied"] = "modified"
    old_path: str | None = None


class PRDiff(DomainModel):
    text: str
    files: tuple[ChangedFile, ...] = ()


class RevisionDiff(DomainModel):
    base_revision: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    head_revision: str = Field(pattern=r"^(?:[0-9a-f]{40}|[0-9a-f]{64})$")
    diff: PRDiff

    @model_validator(mode="after")
    def validate_distinct_revisions(self) -> RevisionDiff:
        if self.base_revision == self.head_revision:
            raise ValueError("base_revision and head_revision must be distinct")
        return self


class SourceFile(DomainModel):
    path: str
    content: str
    revision: str | None = None
    language: str | None = None


class ToolDefinition(DomainModel):
    name: str
    description: str
    input_schema: dict[str, JsonValue] = Field(default_factory=dict)


class ToolUse(DomainModel):
    id: str
    name: str
    input: dict[str, JsonValue] = Field(default_factory=dict)


class LLMContent(DomainModel):
    type: Literal["text", "thinking", "tool_use", "tool_result"]
    text: str | None = None
    tool_use: ToolUse | None = None
    tool_use_id: str | None = None
    content: str | None = None
    is_error: bool = False
    # Extended-thinking blocks carry a provider signature that must be echoed back
    # verbatim in later turns, or the provider rejects the history with a 400.
    signature: str | None = None


class LLMMessage(DomainModel):
    role: Literal["user", "assistant"]
    content: tuple[LLMContent, ...]


class LLMUsage(DomainModel):
    tokens_in: int = Field(default=0, ge=0)
    tokens_out: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    cost: float = Field(default=0.0, ge=0, allow_inf_nan=False)


class LLMRequest(DomainModel):
    system: str
    messages: tuple[LLMMessage, ...]
    tools: tuple[ToolDefinition, ...] = ()
    model: str | None = None
    max_tokens: int = Field(default=4096, ge=1)
    # Whether the model reasons before answering. ``None`` sends nothing and
    # accepts whatever the model defaults to, which is not portable: newer models
    # think unless told otherwise and older ones never do. Because reasoning
    # tokens are drawn from ``max_tokens``, that default decides whether the
    # answer has room to finish, so state it rather than inherit it.
    thinking: Literal["adaptive", "disabled"] | None = None
    temperature: float = Field(default=0.0, ge=0, le=2, allow_inf_nan=False)
    tool_call_budget: int = Field(default=12, ge=0)
    prompt_cache: bool = True
    prompt_cache_ttl: Literal["5m", "1h"] = "5m"
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class LLMTurn(DomainModel):
    role: Literal["assistant"] = "assistant"
    content: tuple[LLMContent, ...]
    stop_reason: str | None = None
    usage: LLMUsage = Field(default_factory=LLMUsage)
    # The deployment that answered when a provider served a different one than asked.
    model: str | None = None


class KnowledgeNote(DomainModel):
    key: str
    title: str
    body: str
    tags: tuple[str, ...] = ()
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


class KnowledgeRef(DomainModel):
    key: str
    path: str
    title: str
    snippet: str = ""


class Documentation(DomainModel):
    source: str
    title: str
    content: str
    url: str | None = None


class Issue(DomainModel):
    key: str
    title: str
    description: str = ""
    status: str | None = None
    url: str | None = None


class Notification(DomainModel):
    subject: str
    body: str
    severity: Literal["info", "warning", "error"] = "info"
    target: str | None = None


class OperationContext(DomainModel):
    run_id: str
    actor: str
    step: int | None = Field(default=None, ge=1)
    skill: str | None = None
    correlation_id: str | None = None
    metadata: dict[str, JsonValue] = Field(default_factory=dict)


PullRequestMetadata = PRMetadata
Diff = PRDiff
Usage = LLMUsage
AssistantTurn = LLMTurn
NormalizedLLMRequest = LLMRequest

__all__ = [
    "AssistantTurn",
    "ChangedFile",
    "Diff",
    "Documentation",
    "Issue",
    "KnowledgeNote",
    "KnowledgeRef",
    "LLMContent",
    "LLMMessage",
    "LLMRequest",
    "LLMTurn",
    "LLMUsage",
    "NormalizedLLMRequest",
    "Notification",
    "OperationContext",
    "PRDiff",
    "PRMetadata",
    "PullRequestComment",
    "PullRequestCommit",
    "PullRequestDiscussion",
    "PullRequestMetadata",
    "RevisionDiff",
    "SourceFile",
    "ToolDefinition",
    "ToolUse",
    "Usage",
]
