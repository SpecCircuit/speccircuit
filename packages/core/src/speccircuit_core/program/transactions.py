"""The single reviewer and analyzer mutation contract for persistent behaviors.

``BehaviorCommandTransaction`` is a strict superset of ``CommandTransaction``: the same
``baseRevision`` and ordered ``commands`` plus project addressing, the target pointer,
origin, actor, and rationale. Validation and application are all-or-nothing and yield at
most one new revision. No field here carries layout, coordinates, anchors, or renderer
state.
"""

from __future__ import annotations

from typing import Annotated, Literal, get_args

from pydantic import Field, StringConstraints, model_validator

from ..behavior.commands import (
    CommandTransaction,
    CorrectiveBehaviorCommand,
    ReplaceBehaviorCommand,
    UpdateBehaviorCommand,
)
from ..behavior.diff import SemanticDiff
from .common import (
    MAX_COMMANDS_PER_TRANSACTION,
    PROGRAM_SCHEMA_VERSION,
    ActorRef,
    PointerKind,
    ProgramId,
    ProgramModel,
    Rationale,
    Sha256,
    program_digest,
)

TransactionOrigin = Literal[
    "drakon", "api", "cli", "text", "analyzer", "reconciliation", "migration"
]
TRANSACTION_ORIGINS: tuple[TransactionOrigin, ...] = get_args(TransactionOrigin)
REVIEWER_ORIGINS: frozenset[str] = frozenset({"drakon", "api", "cli", "text"})

TransactionRejectionCode = Literal[
    "stale_base",
    "invalid_command",
    "unknown_target",
    "depth_limit",
    "step_limit",
    "replacement_forbidden",
    "pointer_conflict",
    "transaction_id_conflict",
    "writes_disabled",
    "access_lost",
    "unknown_behavior",
]
TRANSACTION_REJECTION_CODES: tuple[TransactionRejectionCode, ...] = get_args(
    TransactionRejectionCode
)


class BehaviorCommandTransaction(CommandTransaction):
    """Accepts every as-built command plus ``UpdateBehaviorCommand`` (union version 2)."""

    commands: tuple[CorrectiveBehaviorCommand, ...]
    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    transaction_id: ProgramId
    project_id: ProgramId
    project_behavior_id: ProgramId
    target_pointer: PointerKind
    origin: TransactionOrigin
    actor: ActorRef | None = None
    rationale: Rationale | None = None
    exceptional: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_program_transaction(self) -> BehaviorCommandTransaction:
        if not self.commands:
            raise ValueError("a transaction must contain at least one command")
        if len(self.commands) > MAX_COMMANDS_PER_TRANSACTION:
            raise ValueError(
                f"a transaction may contain at most {MAX_COMMANDS_PER_TRANSACTION} commands"
            )
        if self.origin in REVIEWER_ORIGINS and self.actor is None:
            raise ValueError("reviewer transactions require an actor")
        if self.exceptional and self.rationale is None:
            raise ValueError("exceptional transactions require a rationale")
        return self

    @property
    def uses_replacement(self) -> bool:
        return any(isinstance(command, ReplaceBehaviorCommand) for command in self.commands)

    def as_command_transaction(self) -> CommandTransaction:
        """The as-built transaction; refused when a version-2-only command is present."""

        if any(isinstance(command, UpdateBehaviorCommand) for command in self.commands):
            raise ValueError("update_behavior is not part of the analyzer command union")
        return CommandTransaction(base_revision=self.base_revision, commands=self.commands)


def replacement_policy_violation(transaction: BehaviorCommandTransaction) -> bool:
    """Reviewer transactions may replace a whole behavior only when marked exceptional."""

    return (
        transaction.uses_replacement
        and transaction.origin in REVIEWER_ORIGINS
        and not transaction.exceptional
    )


def compute_transaction_digest(transaction: BehaviorCommandTransaction) -> str:
    return program_digest(BehaviorCommandTransaction.model_validate(transaction))


class TransactionOutcome(ProgramModel):
    """The typed result of validating or applying one transaction."""

    schema_version: Literal[PROGRAM_SCHEMA_VERSION] = PROGRAM_SCHEMA_VERSION
    transaction_id: ProgramId
    transaction_digest: Sha256
    project_behavior_id: ProgramId
    target_pointer: PointerKind
    status: Literal["applied", "rejected", "valid"]
    rejection_code: TransactionRejectionCode | None = None
    rejection_detail: Annotated[str, StringConstraints(max_length=200)] | None = None
    base_revision: Sha256
    resulting_revision: Sha256 | None = None
    diff: SemanticDiff | None = None
    pointer_version: int | None = Field(default=None, ge=1, strict=True)
    exceptional: bool = Field(default=False, strict=True)

    @model_validator(mode="after")
    def validate_outcome(self) -> TransactionOutcome:
        if self.status == "rejected":
            if self.rejection_code is None:
                raise ValueError("a rejected outcome requires a rejection code")
            if self.resulting_revision is not None or self.diff is not None:
                raise ValueError("a rejected outcome produces no revision")
        else:
            if self.rejection_code is not None:
                raise ValueError("only rejected outcomes carry a rejection code")
            if self.resulting_revision is None or self.diff is None:
                raise ValueError("a valid or applied outcome carries its revision and diff")
        if self.status == "applied" and self.pointer_version is None:
            raise ValueError("an applied outcome records the new pointer version")
        return self


__all__ = [
    "REVIEWER_ORIGINS",
    "TRANSACTION_ORIGINS",
    "TRANSACTION_REJECTION_CODES",
    "BehaviorCommandTransaction",
    "TransactionOrigin",
    "TransactionOutcome",
    "TransactionRejectionCode",
    "compute_transaction_digest",
    "replacement_policy_violation",
]
