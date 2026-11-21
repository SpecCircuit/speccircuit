"""Canonical event vocabulary for the platform."""

from __future__ import annotations

from enum import StrEnum


class EventType(StrEnum):
    """Stable event names. Values are persisted and must not be renamed."""

    RUN_ADMITTED = "run_admitted"
    RUN_STARTED = "run_started"
    RUN_INTERRUPTED = "run_interrupted"
    RUN_COMPLETED = "run_completed"
    RUN_FAILED = "run_failed"
    FLOW_PAUSED = "flow_paused"
    FLOW_RESUMED = "flow_resumed"
    STEP_STARTED = "step_started"
    STEP_COMPLETED = "step_completed"
    STEP_SKIPPED = "step_skipped"
    STEP_FAILED = "step_failed"

    AGENT_TURN = "agent_turn"
    TOOL_USE = "tool_use"
    TOOL_RESULT = "tool_result"
    TOKENS_USED = "tokens_used"

    KNOWLEDGE_WRITTEN = "knowledge_written"
    ATTENTION_REQUESTED = "attention_requested"
    HUMAN_DECISION = "human_decision"
    ATTENTION_RESOLVED = "attention_resolved"
    DATA_EGRESS = "data_egress"

    ADAPTER_CALL = "adapter_call"
    ADAPTER_CALL_STARTED = "adapter_call_started"
    ADAPTER_CALL_COMPLETED = "adapter_call_completed"
    ADAPTER_CALL_FAILED = "adapter_call_failed"
    GRAPH_BUILD_STARTED = "graph_build_started"
    GRAPH_BUILT = "graph_built"
    GRAPH_BUILD_COMPLETED = "graph_build_completed"
    GRAPH_NODE_READ = "graph_node_read"
    REVIEW_STARTED = "review_started"
    REVIEW_COMPLETED = "review_completed"
    REVIEW_RESULT = "review_result"
    BEHAVIOR_COMPARISON_RECORDED = "behavior_comparison_recorded"
    CACHE_READ = "cache_read"
    CACHE_HIT = "cache_hit"
    CACHE_MISS = "cache_miss"
    CACHE_WRITTEN = "cache_written"
    PROMPT_RETAINED = "prompt_retained"

    VERIFICATION_REQUESTED = "verification_requested"
    VERIFICATION_ATTEMPT_STARTED = "verification_attempt_started"
    VERIFICATION_EVIDENCE_RECORDED = "verification_evidence_recorded"
    VERIFICATION_CLAIM_ASSESSED = "verification_claim_assessed"
    VERIFICATION_GATE_DECIDED = "verification_gate_decided"
    VERIFICATION_GATE_SELECTED = "verification_gate_selected"
    VERIFICATION_CANCELLATION_REQUESTED = "verification_cancellation_requested"
    VERIFICATION_CANCELLATION_COMPLETED = "verification_cancellation_completed"
    VERIFICATION_WORKSPACE_DESTROYED = "verification_workspace_destroyed"
    VERIFICATION_POLICY_ACTIVATED = "verification_policy_activated"
