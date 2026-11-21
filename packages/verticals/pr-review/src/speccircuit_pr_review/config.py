"""Configuration for the bounded PR-review flow."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from speccircuit_core.pricing import RateCard


@dataclass(frozen=True, slots=True)
class PrReviewConfig:
    """Hard limits applied by source collection, policy, and agent runtime."""

    tool_call_budget: int = 12
    max_turns: int = 8
    # Reasoning tokens come out of this ceiling, so a thinking model needs room
    # for the reasoning and the verdict; too low truncates the verdict.
    max_tokens: int = 4096
    thinking: Literal["adaptive", "disabled"] | None = None
    temperature: float = 0.0
    min_evidence_calls: int = 0
    max_gate_retries: int = 3
    refutation_rounds: int = 0
    # Share of each review's tool budget held back for the refutation turn, and its floor;
    # never more than half the budget. Both zero leave the refutation what exploration left.
    challenge_reserve_fraction: float = 0.0
    challenge_reserve_min: int = 0
    # Identical results one tool may return for one path, glob, or node in a review before
    # it is refused there; zero turns the guard off.
    repeated_result_limit: int = 0
    # Operator-owned review profiles (*.toml); None reviews every run with the built-in one.
    review_profiles_dir: Path | None = None
    max_blast_radius: int = 100
    max_source_files: int = 100
    max_dependency_depth: int = 5
    # Repository paths the reviewer may read beyond the snapshot, at the head revision.
    max_fetched_files: int = 40
    # Unchanged importers of changed files added to both snapshots from the whole-revision
    # index, when one is bound; 0 turns dependent collection off.
    max_dependent_files: int = 20
    # Characters one file or library read returns before the agent must page by line.
    max_read_chars: int = 24_000
    max_convention_chars: int = 48_000
    # The pull request's description, commit messages, and comments shown to the
    # reviewer as data; 0 leaves them out.
    max_discussion_chars: int = 24_000
    max_document_chars: int = 100_000
    max_behavior_candidates: int = 8
    max_behavior_requests: int = 20
    max_behavior_transient_retries: int = 2
    max_behavior_output_tokens: int = 65_536
    # A thinking model draws its reasoning from the same ceiling as its answer, so a
    # request funded below this cannot return a parseable body however it is prompted.
    min_behavior_turn_tokens: int = 2_048
    max_behavior_prompt_chars: int = 120_000
    response_cache_enabled: bool = True
    rate_card: RateCard | None = None
    model: str | None = None
    # Large changes are reviewed in package-local units of at most this many changed
    # lines each, no more than max_review_units of them.
    max_unit_changed_lines: int = 1_200
    max_review_units: int = 8
    # Units this large go to strong_model; None keeps every unit on ``model``.
    strong_model: str | None = None
    strong_unit_min_changed_lines: int = 800
    # Push back on a review that leaves a scoped changed file without a verdict.
    require_file_verdicts: bool = False

    def __post_init__(self) -> None:
        if self.tool_call_budget < 0:
            raise ValueError("tool_call_budget must be non-negative")
        if self.max_turns < 1:
            raise ValueError("max_turns must be positive")
        if self.max_tokens < 1:
            raise ValueError("max_tokens must be positive")
        if self.thinking not in {None, "adaptive", "disabled"}:
            raise ValueError("thinking must be 'adaptive', 'disabled', or None")
        if not math.isfinite(self.temperature) or not 0 <= self.temperature <= 2:
            raise ValueError("temperature must be between 0 and 2")
        if self.min_evidence_calls < 0:
            raise ValueError("min_evidence_calls must be non-negative")
        if self.max_gate_retries < 0:
            raise ValueError("max_gate_retries must be non-negative")
        if not 0 <= self.refutation_rounds <= 3:
            raise ValueError("refutation_rounds must be between 0 and 3")
        if not math.isfinite(self.challenge_reserve_fraction) or not (
            0 <= self.challenge_reserve_fraction <= 0.5
        ):
            raise ValueError("challenge_reserve_fraction must be between 0 and 0.5")
        if not 0 <= self.challenge_reserve_min <= 100:
            raise ValueError("challenge_reserve_min must be between 0 and 100")
        if self.repeated_result_limit != 0 and not 2 <= self.repeated_result_limit <= 20:
            raise ValueError("repeated_result_limit must be 0 or between 2 and 20")
        if self.max_blast_radius < 0:
            raise ValueError("max_blast_radius must be non-negative")
        if not 1 <= self.max_source_files <= 500:
            raise ValueError("max_source_files must be between 1 and 500")
        if not 0 <= self.max_dependency_depth <= 5:
            raise ValueError("max_dependency_depth must be between 0 and 5")
        if not 0 <= self.max_fetched_files <= 500:
            raise ValueError("max_fetched_files must be between 0 and 500")
        if not 0 <= self.max_dependent_files <= 200:
            raise ValueError("max_dependent_files must be between 0 and 200")
        if not 1_000 <= self.max_read_chars <= 1_000_000:
            raise ValueError("max_read_chars must be between 1000 and 1000000")
        if not 1 <= self.max_document_chars <= 1_000_000:
            raise ValueError("max_document_chars must be between 1 and 1000000")
        if not 1 <= self.max_convention_chars <= 400_000:
            raise ValueError("max_convention_chars must be between 1 and 400000")
        if not 0 <= self.max_discussion_chars <= 200_000:
            raise ValueError("max_discussion_chars must be between 0 and 200000")
        if not 1 <= self.max_behavior_candidates <= 64:
            raise ValueError("max_behavior_candidates must be between 1 and 64")
        if not 1 <= self.max_behavior_requests <= 128:
            raise ValueError("max_behavior_requests must be between 1 and 128")
        if not 0 <= self.max_behavior_transient_retries <= 8:
            raise ValueError("max_behavior_transient_retries must be between 0 and 8")
        if not 1 <= self.max_behavior_output_tokens <= 16_384_000:
            raise ValueError(
                "max_behavior_output_tokens must be between 1 and 16384000"
            )
        if not 1 <= self.min_behavior_turn_tokens <= 1_048_576:
            raise ValueError(
                "min_behavior_turn_tokens must be between 1 and 1048576"
            )
        if not 50 <= self.max_unit_changed_lines <= 100_000:
            raise ValueError("max_unit_changed_lines must be between 50 and 100000")
        if not 1 <= self.max_review_units <= 32:
            raise ValueError("max_review_units must be between 1 and 32")
        if self.strong_unit_min_changed_lines < 1:
            raise ValueError("strong_unit_min_changed_lines must be positive")
        if not 1 <= self.max_behavior_prompt_chars <= 1_000_000:
            raise ValueError("max_behavior_prompt_chars must be between 1 and 1000000")
