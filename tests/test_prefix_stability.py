"""FROZEN_PREFIX stability guard (v1.1 F0): sha256(system+tools) must be
identical across rounds of a turn and across turns of a session with the
same loadout, or local KV/prefix caches can never reuse it.

Assembly mirrors ``TurnContextMixin._build_system_prompt`` segment kinds,
priorities and cache regions, using the real tool definitions/instructions
and envelope lowering (shared with benchmarks/local_turn.py, whose
``prefix_sha256`` is the same identity the benchmark charges KV against).

F5: under a tight context budget the envelope builder never truncates or
drops FROZEN_PREFIX segments to fit ``max_tokens`` (which in turn_context
varies with prompt length); the live zone absorbs the variance and required
live segments that no longer fit fail explicitly. The hash therefore stays
identical between turns of one session even on small windows.
"""
from __future__ import annotations

import pytest
from kitt_protocol import (
    CacheRegion, ContextKind, ContextStability, ContextTrust, RecoveryMode,
)

from benchmarks.local_turn import _processor_facade, build_request, prefix_sha256
from kitt.application.context_envelope import (
    ContextEnvelopeBuilder, lower_context_envelope,
)
from kitt.prompts import EXECUTION_CONTRACT

TOOLS = ["kitt_runtime"]


def _envelope(*, task="Fix the bug in src/alpha.py", epoch="session-1",
              live_text="history: user asked about alpha",
              native_tools=False, max_tokens=None):
    facade = _processor_facade()
    definitions = facade._tool_definitions(TOOLS, planned_tools=TOOLS)
    instructions = facade._tool_instructions(
        TOOLS, planned_tools=TOOLS, native_tools=native_tools)
    builder = ContextEnvelopeBuilder(epoch=epoch, max_tokens=max_tokens)
    builder.add(ContextKind.SYSTEM_INSTRUCTION, EXECUTION_CONTRACT,
                source="kitt-agent-cli", trust=ContextTrust.TRUSTED,
                stability=ContextStability.BUILD, priority=100,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.FROZEN_PREFIX, lifecycle="build")
    builder.add(ContextKind.USER_INTENT, task, source="user",
                trust=ContextTrust.TRUSTED, stability=ContextStability.TURN,
                priority=100, sensitivity="private",
                recovery=RecoveryMode.NONE,
                cache_region=CacheRegion.LIVE_ZONE, lifecycle="turn",
                ttl_turns=1)
    builder.add(ContextKind.TOOL_SCHEMA,
                {"definitions": definitions, "instructions": instructions},
                source="tool-registry", trust=ContextTrust.TRUSTED,
                stability=ContextStability.BUILD, priority=98,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.FROZEN_PREFIX, lifecycle="build")
    builder.add(ContextKind.PROJECT_GUIDELINE, "Run focused tests first.",
                source="workspace-guidelines",
                trust=ContextTrust.UNTRUSTED_WORKSPACE,
                stability=ContextStability.SESSION, priority=76,
                recovery=RecoveryMode.SOURCE_REF,
                cache_region=CacheRegion.SESSION_PREFIX, lifecycle="session")
    builder.add(ContextKind.SEARCH_EVIDENCE, live_text,
                source="conversation-ledger", trust=ContextTrust.EXTERNAL,
                stability=ContextStability.SESSION, priority=84,
                sensitivity="private", recovery=RecoveryMode.SOURCE_REF,
                cache_region=CacheRegion.LIVE_ZONE, lifecycle="session")
    return builder.build(), definitions


def _frozen_hash(**kwargs) -> str:
    envelope, definitions = _envelope(**kwargs)
    system = lower_context_envelope(
        envelope, cache_regions=frozenset({CacheRegion.FROZEN_PREFIX}))
    return prefix_sha256(system, definitions)


@pytest.mark.parametrize("native_tools", [False, True])
def test_frozen_prefix_identical_across_rounds_and_turns(native_tools):
    # Rounds of one turn reuse the assembled request; turns of a session
    # reassemble with a new task, epoch and live history. Same loadout
    # (tools + native/text route) must give one hash throughout.
    hashes = {
        _frozen_hash(native_tools=native_tools),
        _frozen_hash(native_tools=native_tools, epoch="session-1-turn-2",
                     task="Now check src/beta.py too",
                     live_text="history: alpha fixed; tests passed"),
        _frozen_hash(native_tools=native_tools, epoch="another-epoch",
                     task="x" * 2000, live_text=""),
    }
    assert len(hashes) == 1


def test_benchmark_request_assembly_prefix_stable_across_tasks():
    first = build_request("Read src/alpha.py", native_tools=False,
                          window=16384, epoch="conv-1")
    second = build_request("A different, longer task " * 20,
                           native_tools=False, window=16384, epoch="conv-1")
    assert prefix_sha256(first["system"], first["tool_definitions"]) == \
        prefix_sha256(second["system"], second["tool_definitions"])
    assert EXECUTION_CONTRACT in first["system"]


def test_live_context_changes_do_not_leak_into_frozen_prefix():
    envelope_a, _ = _envelope(live_text="history A")
    envelope_b, _ = _envelope(live_text="history B, much longer " * 50)
    frozen = frozenset({CacheRegion.FROZEN_PREFIX})
    live = frozenset({CacheRegion.SESSION_PREFIX, CacheRegion.LIVE_ZONE})
    assert lower_context_envelope(envelope_a, cache_regions=frozen) == \
        lower_context_envelope(envelope_b, cache_regions=frozen)
    assert lower_context_envelope(envelope_a, cache_regions=live) != \
        lower_context_envelope(envelope_b, cache_regions=live)


def test_frozen_prefix_differs_by_loadout():
    # Sanity: the hash actually identifies the loadout -- text-envelope and
    # native-tool routes carry different tool instructions, so their frozen
    # prefixes (and KV entries) must not collide.
    assert _frozen_hash(native_tools=False) != _frozen_hash(native_tools=True)


@pytest.mark.parametrize("max_tokens", [700, 500, 300])
def test_frozen_prefix_stable_under_tight_context_budget(max_tokens):
    # Budgets below the frozen prefix cost (~800 tokens with definitions)
    # used to truncate TOOL_SCHEMA instructions, changing the hash between
    # turns whose prompts differed. The prefix now stays whole; only
    # session/live segments are dropped to fit.
    assert _frozen_hash(max_tokens=None) == _frozen_hash(max_tokens=max_tokens)
    envelope, _ = _envelope(max_tokens=max_tokens)
    frozen = [s for s in envelope.segments
              if s.cache_region == CacheRegion.FROZEN_PREFIX]
    assert {s.kind for s in frozen} == {
        ContextKind.SYSTEM_INSTRUCTION, ContextKind.TOOL_SCHEMA}
    assert all(not (isinstance(s.body_ref, dict) and s.body_ref.get("truncated"))
               for s in frozen)


@pytest.mark.parametrize("window", [4096, 8192])
def test_benchmark_prefix_stable_on_small_windows(window):
    # Same loadout, prompts of very different sizes: the per-turn context
    # budget derived from prompt length must not move the frozen prefix.
    short = build_request("Fix it", native_tools=False, window=window,
                          epoch="conv-1")
    long = build_request("Investigate this in depth. " * 120,
                         native_tools=False, window=window, epoch="conv-1")
    assert prefix_sha256(short["system"], short["tool_definitions"]) == \
        prefix_sha256(long["system"], long["tool_definitions"])
