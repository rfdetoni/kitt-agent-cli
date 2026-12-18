"""Golden tests for assembled default prompts (prompt_version kitt-prompts/6).

These pin the model-visible shape per route so prompt changes are deliberate:
authority labels survive envelope lowering, host text is marked, the
execution contract stays lean, and later goal iterations carry only a delta.
A full eval harness (A/B on task outcomes) is intentionally out of scope.
"""
from __future__ import annotations

from types import SimpleNamespace

from kitt_protocol import CacheRegion, ContextKind, ContextStability, ContextTrust, RecoveryMode

from kitt.application.context_envelope import ContextEnvelopeBuilder, lower_context_envelope
from kitt.context_filter.semantic_filter import SYSTEM_CONTEXT_FILTER_PROMPT
from kitt.core.turn_execution_slice import ExecutionSlice, _milestones
from kitt.formatting.contract import FormattingContractManager
from kitt.goals.completion import AutonomousCompletionEngine
from kitt.prompts import (
    COMPACTION_SUMMARY_SYSTEM,
    CONTEXT_SUMMARY_SYSTEM,
    EXECUTION_CONTRACT,
    HOST_MESSAGE_MARKER,
    PROMPT_VERSION,
    host_message,
)
from kitt.runtime.argument_contracts import lean_argument_guidance


def _envelope():
    builder = ContextEnvelopeBuilder(epoch="golden")
    builder.add(
        ContextKind.SYSTEM_INSTRUCTION, EXECUTION_CONTRACT,
        source="kitt-agent-cli", trust=ContextTrust.TRUSTED,
        stability=ContextStability.BUILD, priority=100,
        recovery=RecoveryMode.RECOMPUTE, cache_region=CacheRegion.FROZEN_PREFIX,
        lifecycle="build",
    )
    builder.add(
        ContextKind.PROJECT_GUIDELINE, "Run pytest before merging.",
        source="workspace-guidelines", trust=ContextTrust.UNTRUSTED_WORKSPACE,
        stability=ContextStability.SESSION, priority=76,
        recovery=RecoveryMode.SOURCE_REF, cache_region=CacheRegion.SESSION_PREFIX,
        lifecycle="session",
    )
    builder.add(
        ContextKind.FILE_EVIDENCE, "def main(): ...",
        source="repository", trust=ContextTrust.UNTRUSTED_WORKSPACE,
        stability=ContextStability.TURN, priority=88,
        recovery=RecoveryMode.SOURCE_REF, cache_region=CacheRegion.LIVE_ZONE,
        lifecycle="turn", ttl_turns=1,
    )
    return builder.build()


def test_prompt_version_is_identifiable():
    assert PROMPT_VERSION == "kitt-prompts/6"


def test_execution_contract_golden():
    assert EXECUTION_CONTRACT.startswith("Precedence: host policy/system > current user request")
    assert "project guidelines > memory/harness > file/tool evidence" in EXECUTION_CONTRACT
    assert "never revert others' work" in EXECUTION_CONTRACT
    assert "state what was not verified" in EXECUTION_CONTRACT
    assert "Reply in the user's language at the requested depth" in EXECUTION_CONTRACT
    assert "Answer concisely" not in EXECUTION_CONTRACT
    assert len(EXECUTION_CONTRACT.split()) < 100


def test_envelope_lowering_keeps_authority_and_marks_host():
    envelope = _envelope()
    frozen = lower_context_envelope(
        envelope, cache_regions=frozenset({CacheRegion.FROZEN_PREFIX})
    )
    assert frozen.startswith(
        "[CTX:SYSTEM_INSTRUCTION source=kitt-agent-cli trust=TRUSTED "
        "authority=host-instruction]\n"
    )
    live = lower_context_envelope(
        envelope,
        cache_regions=frozenset({CacheRegion.SESSION_PREFIX, CacheRegion.LIVE_ZONE}),
        label_host=True,
    )
    assert live.startswith(HOST_MESSAGE_MARKER)
    assert (
        "[CTX:PROJECT_GUIDELINE source=workspace-guidelines "
        "trust=UNTRUSTED_WORKSPACE authority=project-guidance]" in live
    )
    assert "authority=evidence-only" in live


def test_host_message_marks_exactly_once():
    assert host_message("x") == f"{HOST_MESSAGE_MARKER}\nx"
    assert host_message(host_message("x")) == f"{HOST_MESSAGE_MARKER}\nx"


def test_tool_guidance_marks_required_types_and_examples():
    guidance = lean_argument_guidance()
    assert "path*:str" in guidance
    assert "argv*:arr" in guidance
    assert 'repo.read {"path":"src/app.py"}' in guidance
    assert len(guidance) < 1200


def test_execution_slice_references_objective_without_copying_it():
    slice_ = ExecutionSlice(
        phase="DISCOVERY",
        objective="SECRET-OBJECTIVE-TEXT",
        milestones=_milestones("DEBUG"),
        preferred_operations=("repo.read",),
    )
    rendered = slice_.render()
    assert "output pipelines can hide failure status" in rendered
    assert "change the approach before retrying" in rendered
    assert "SECRET-OBJECTIVE-TEXT" not in rendered
    assert "FOUNDATION" not in rendered
    assert _milestones("IMPLEMENT") == ("DISCOVERY", "CHANGE", "VERIFY")
    assert "FOUNDATION" in _milestones("IMPLEMENT", broad=True)


def test_auxiliary_prompts_keep_language_and_citations():
    assert "in English" not in SYSTEM_CONTEXT_FILTER_PROMPT
    assert "user's language" in SYSTEM_CONTEXT_FILTER_PROMPT
    assert "exact substring" in SYSTEM_CONTEXT_FILTER_PROMPT
    assert "path: claim" in CONTEXT_SUMMARY_SYSTEM
    for phrase in ("rejected options", "dirty/uncommitted git state",
                   "exact commands", "open questions"):
        assert phrase in COMPACTION_SUMMARY_SYSTEM


def test_goal_later_iterations_carry_only_delta():
    goal = SimpleNamespace(
        success_criteria=["Tests pass"],
        gates=[SimpleNamespace(name="pytest", argv=["pytest", "-q"])],
    )
    engine = AutonomousCompletionEngine()
    first = engine.build_execution_prompt(goal, "Implement it")
    assert "[KITT AUTONOMOUS COMPLETION CONTRACT]" in first
    assert "EXECUTION FIRST" in first
    delta = engine.build_execution_prompt(
        goal, "Implement it",
        {"feedback": "gate pytest failed", "iteration": 1},
    )
    assert "[KITT COMPLETION DELTA]" in delta
    assert "gate pytest failed" in delta
    assert "Tests pass" in delta and "pytest" in delta
    assert "EXECUTION FIRST" not in delta
    assert len(delta) < len(first)


def test_formatting_summary_empty_without_relevant_delta(tmp_path):
    manager = FormattingContractManager(tmp_path)
    assert manager.prompt_summary(paths=[]) == ""
    assert manager.prompt_summary(paths=["notes.unknownext"]) == ""
