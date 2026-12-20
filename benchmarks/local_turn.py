"""Deterministic local-turn benchmark (v1.1 F0 instruments; no network).

Measures one scripted multi-file turn against a mock local backend so later
phases can prove wins instead of asserting them:

- F1 (restricted decoding): ``--mode restricted`` runs the production
  route decision (``select_action_route`` over a no-native-tools Ollama
  profile). Since shell-first became the default wire format, that
  decision lands on the ``shell`` route: the mock emits only
  schema-shaped ``{"type":"shell"|"final","content":...}`` envelopes,
  as a constrained sampler would, and the production conversion
  (``parse_shell_response`` -> ``process.run`` bridge, as in
  ``turn_tool_loop``) turns them into host actions; the scripted steps
  run as real ``sh -c`` scripts against the fixtures. Baseline
  ``--mode text`` injects a deterministic malformed frame on the first attempt
  of every ``--malformed-every``-th planned step (default 3), so
  ``malformed_frames``/``recovery_rounds`` start above zero.
- F2 (KV/slot reuse): the mock keeps ``--slots`` KV slots. A slot is bound to
  one conversation; a request reuses the longest common token prefix with the
  slot's cached sequence and is charged ``prefill`` only for the suffix. A
  conversation switch with no free slot evicts the LRU slot and charges the
  full prompt (conservative: no cross-conversation frozen-prefix credit, so
  slot-pinning gains read as an upper bound). ``alternating_slots_1`` vs
  ``alternating_slots_2`` is the ready-made comparison.
- F3 (action packing): ``discovery_packed`` runs the same discovery with
  the four independent reads packed in one response, instead of four
  sequential rounds; ``discovery_sequential_clean`` is its malformed-free
  counterpart. On the restricted (shell) route the pack is one script
  batching the four reads (one ``process.run``, one receipt); on the
  text/native routes it is the concatenated bridge frame with per-action
  receipts and the aggregate output cap split evenly. (The pre-F3
  counterfactual packed via one ``repo.batch_read``; the realistic pack
  supersedes it.)
- F4 (calibration / num_ctx / think-off): the ``f4`` block replays the
  packed turn's per-round input projections through the production
  on-demand window sizing (grow-only stabilization), simulates provider
  usage at a fixed true calibration factor through the production
  ledger + persisted median store across two sessions, and counts mock
  thinking tokens on action rounds with the production think default.
- F5 (startup): the ``volatile.startup`` block records import-time and
  ``kitt --help`` wall time / imported ``kitt`` modules from fresh
  subprocesses. It is volatile by nature and excluded from determinism.
- RustingStrata: the ``rustingstrata`` block models prefix/history
  prompt caching with parked conversations (no per-request id_slot):
  append-only rounds prefill only the delta, alternating conversations
  keep their parked cache, and preserving earlier <think> blocks in
  the rendered history is compared against stripping them (which
  breaks the common prefix at the first think block).
- F6 (tiny tier): the ``tiny`` block records guidance tokens before
  (small-tier numbered prose, what tiny received pre-F6) vs after
  (schema + one canonical example) and mock format errors at a 4k
  window on both routes.

Production code exercised for real: envelope assembly/lowering
(``ContextEnvelopeBuilder``/``lower_context_envelope`` with the same segment
kinds, priorities and cache regions as ``TurnContextMixin._build_system_prompt``),
tool definitions/instructions (``TurnProcessor._tool_definitions`` /
``_tool_instructions`` over the real ``ToolRegistry`` schemas), the text
envelope parser (``parse_tool_call(explicit_only=True)``), the malformed-frame
recovery message, host receipt framing (``_host_tool_prefix`` /
``_format_host_tool_result`` / ``_tool_feedback_suffix``) and consumed-result
compaction (``compact_consumed_tool_results`` /
``compact_executed_tool_calls`` with an in-memory artifact store, applied at
the same point in the loop as production: after the model consumes a result
and proposes its next call, so the next request sees the receipt).

Boundary (what is simulated, and why): the full ``TurnProcessor`` loop needs
composition (router, registry execution, approvals, ledger, persistence) and
has no fake-transport precedent in the test suite, so the model, tool
execution and tokenization are simulated here. Fixture files (~30 KB over 4
files) are generated in a tempdir and really read/searched/patched; receipt
payloads are the real file bytes (``repo.read`` may add its own framing in
production). Tokens are a deterministic regex pseudo-tokenizer, not a model
tokenizer: absolute counts are comparable across runs/phases, not to Ollama's
``prompt_eval_count``. ``usage.prompt_eval_count`` is the total prompt tokens;
``prefill_charged`` is the KV-miss suffix actually charged.

Output JSON splits ``deterministic`` (byte-identical across runs; guarded by
``--check`` against the recorded baseline) from ``volatile`` (startup timing).
``--write-baseline`` records ``benchmarks/local_turn_baseline.json``.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import shlex
import statistics
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from kitt_protocol import (  # noqa: E402
    CacheRegion, ContextKind, ContextStability, ContextTrust, RecoveryMode,
)

from kitt.application.context_envelope import (  # noqa: E402
    ContextEnvelopeBuilder, lower_context_envelope,
)
from kitt.application.evict_payloads import (  # noqa: E402
    compact_consumed_tool_results, compact_executed_tool_calls,
)
from kitt.application.project_budget import PromptBudget  # noqa: E402
from kitt.core.turn_processor import TurnProcessor  # noqa: E402
from kitt.core.turn_tool_helpers import (  # noqa: E402
    _format_host_tool_result, _host_tool_prefix, _is_environment_discovery,
    _tool_feedback_suffix,
)
from kitt.domain.shell_facade import (  # noqa: E402
    parse_shell_response, shell_contract,
)
from kitt.domain.entities import ModelProfile  # noqa: E402
from kitt.core.calibration_store import (  # noqa: E402
    CalibrationStore, calibration_key,
)
from kitt.application.token_ledger import TokenLedger  # noqa: E402
from kitt.domain.local_model import (  # noqa: E402
    default_think, effective_max_output_tokens, is_small_local,
    on_demand_context_window, strip_thinking, tier_for_window,
    tool_output_token_cap,
)
from kitt.domain.tokens import TokenCounter  # noqa: E402
from kitt.domain.tool_protocol import (  # noqa: E402
    format_tool_call_bridge, host_message, parse_tool_calls,
)
from kitt.adapters.providers.constrained import (  # noqa: E402
    select_action_route,
)
from kitt.adapters.providers.backends.local_server import (  # noqa: E402
    acquire_slot, clear_probe_cache,
)
from kitt.prompts import (  # noqa: E402
    EXECUTION_CONTRACT, PROMPT_VERSION, render_weak_model_guidance,
)
from kitt.tools.registry import ToolRegistry  # noqa: E402

BASELINE_PATH = Path(__file__).with_name("local_turn_baseline.json")
FIXTURE_FILES = ("src/alpha.py", "src/beta.py", "src/gamma.py", "src/delta.py")
DISCOVERY_OPS = frozenset({
    "repo.list", "repo.read", "repo.batch_read", "repo.search",
    "repo.inspect_symbol", "repo.read_symbol", "repo.references",
})
_TOKEN_RE = re.compile(r"[A-Za-z0-9_]+|[^\sA-Za-z0-9_]")
# Deterministic malformed shapes a weak text-envelope model actually emits:
# trailing comma, then single-quoted JSON. Both must fail the real parser.
_MALFORMED_SHAPES = (
    '<kitt-tool>{{"name":"kitt_runtime","arguments":'
    '{{"operation":"{op}",}}}}</kitt-tool>',
    "<kitt-tool>{{'name': 'kitt_runtime', 'arguments': "
    "{{'operation': '{op}'}}}}</kitt-tool>",
)


def pseudo_tokens(text: str) -> list[str]:
    return _TOKEN_RE.findall(text)


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True,
                      separators=(",", ":"))


# --- fixtures ---------------------------------------------------------------

FIXTURE_LINES = 64  # 4 files x ~7.6 KB ~= 30 KB total


def _fixture_content(name: str, lines: int = FIXTURE_LINES) -> str:
    stem = Path(name).stem
    rows = [f'"""Fixture module {stem} for the local-turn benchmark."""', ""]
    for i in range(lines):
        rows.append(
            f"def handle_{stem}_{i}(value_{i}):  # {stem} section {i}\n"
            f"    marker_{stem}_{i} = value_{i} + {i}\n"
            f"    return marker_{stem}_{i} * 2"
        )
    return "\n\n".join(rows) + "\n"


def _write_fixtures(root: Path) -> dict[str, int]:
    sizes = {}
    for name in FIXTURE_FILES:
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        content = _fixture_content(name)
        path.write_text(content, encoding="utf-8")
        sizes[name] = len(content.encode("utf-8"))
    return sizes


class MemoryArtifacts:
    """Deterministic in-memory artifact store (receipts need durable ids)."""

    def __init__(self) -> None:
        self.contents: dict[str, str] = {}

    def put(self, _workspace: str, content: str, *_a: Any, **_kw: Any) -> Any:
        artifact_id = f"art_{len(self.contents):032x}"
        self.contents[artifact_id] = content
        return SimpleNamespace(id=artifact_id)


# --- production prompt assembly ----------------------------------------------

def _processor_facade() -> SimpleNamespace:
    registry = ToolRegistry.__new__(ToolRegistry)
    registry._custom_tools = {}
    facade = SimpleNamespace(registry=registry)
    facade._tool_definitions = (
        lambda tools, planned_tools=None: TurnProcessor._tool_definitions(
            facade, tools, planned_tools=planned_tools))
    facade._tool_instructions = (
        lambda tools, planned_tools=None, **kw: TurnProcessor._tool_instructions(
            facade, tools, planned_tools=planned_tools, **kw))
    return facade


def build_request(task: str, *, native_tools: bool = False, window: int,
                  epoch: str = "bench",
                  mode: str | None = None) -> dict[str, Any]:
    """Assemble system+messages exactly as turn_context does for a local turn.

    Segment kinds/priorities/cache regions mirror
    ``TurnContextMixin._build_system_prompt``; live segments carry a fixed
    guideline + repository map so SESSION_PREFIX/LIVE_ZONE lowering and the
    small-local compact headers + weak-model guidance are exercised.
    """
    facade = _processor_facade()
    tools = ["kitt_runtime"]
    definitions = facade._tool_definitions(tools, planned_tools=tools)
    mode = mode or ("native" if native_tools else "text")
    # Profiles mirror discovery outcomes per mode; the production route
    # decision (not the benchmark) picks the route from them. Text mode
    # is a local server with neither tools nor JSON-schema support, so
    # it stays on the free-text envelope. Restricted mode is the
    # shell-first default: wire_format stays "shell", so the decision
    # lands on the schema-enforced shell envelope, not the pre-2.1
    # action-envelope schema route.
    profile = ModelProfile(
        backend="local" if mode == "text" else "ollama",
        model="mock-local:7b",
        base_url=("http://localhost:8080" if mode == "text"
                  else "http://localhost:11434"),
        context_window=window,
        supports_tools=mode == "native",
        supports_json=mode != "text")
    route = select_action_route(profile, definitions)
    expected = {"native": "native", "restricted": "shell", "text": "text"}
    assert route.kind == expected[mode], (mode, route.kind)
    shell_wire = route.kind == "shell"
    if shell_wire:
        # turn_context: shell wire replaces tool instructions with the
        # shell contract and drops definitions from the frozen prefix.
        instructions = shell_contract()
    else:
        instructions = facade._tool_instructions(
            tools, planned_tools=tools, native_tools=mode == "native",
            structured_action=route.structured)
    budget = PromptBudget(window, effective_max_output_tokens(profile, "code"))
    context_budget = max(
        256, budget.max_input_tokens - TokenCounter.count_tokens(task) - 128)
    builder = ContextEnvelopeBuilder(epoch=epoch, max_tokens=context_budget)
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
                {**({} if shell_wire else {"definitions": definitions}),
                 "instructions": instructions},
                source="tool-registry", trust=ContextTrust.TRUSTED,
                stability=ContextStability.BUILD, priority=98,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.FROZEN_PREFIX, lifecycle="build")
    builder.add(ContextKind.OUTPUT_CONTRACT,
                {"instructions": "", "loop_action_budget": 4,
                 "planning_mode": False, "discovery_required": False},
                source="run-coordinator", trust=ContextTrust.TRUSTED,
                stability=ContextStability.TURN, priority=97,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.LIVE_ZONE, lifecycle="turn",
                ttl_turns=1)
    builder.add(ContextKind.PROJECT_GUIDELINE,
                "Run the focused tests before merging; keep changes small.",
                source="workspace-guidelines",
                trust=ContextTrust.UNTRUSTED_WORKSPACE,
                stability=ContextStability.SESSION, priority=76,
                recovery=RecoveryMode.SOURCE_REF,
                cache_region=CacheRegion.SESSION_PREFIX, lifecycle="session")
    repo_map = "Repository map:\n" + "\n".join(
        f"{name} ({_fixture_content(name).__len__()} chars, "
        f"handle_{Path(name).stem}_0..handle_{Path(name).stem}_{FIXTURE_LINES - 1})"
        for name in FIXTURE_FILES)
    builder.add(ContextKind.REPOSITORY_MAP, repo_map, source="repository",
                trust=ContextTrust.UNTRUSTED_WORKSPACE,
                stability=ContextStability.TURN, priority=86,
                recovery=RecoveryMode.RECOMPUTE,
                cache_region=CacheRegion.LIVE_ZONE, lifecycle="turn",
                ttl_turns=1)
    envelope = builder.build()
    system = lower_context_envelope(
        envelope, cache_regions=frozenset({CacheRegion.FROZEN_PREFIX}))
    small_local = is_small_local(profile)
    live = lower_context_envelope(
        envelope,
        cache_regions=frozenset({CacheRegion.SESSION_PREFIX,
                                 CacheRegion.LIVE_ZONE,
                                 CacheRegion.UNCACHED}),
        label_host=True, compact=small_local)
    if small_local and live:
        guidance = (
            'Reply with {"type":"shell","content":"script"} or '
            '{"type":"final","content":"summary"} when done.'
            if shell_wire else
            render_weak_model_guidance(
                tier_for_window(window).name,
                structured=route.structured))
        live = (live + "\n\n" + guidance
                + "\nObjective (repeat): " + task.strip()[:500])
    messages = []
    if live:
        messages.append({"role": "user", "content": live})
    messages.append({"role": "user", "content": task})
    return {"system": system, "messages": messages,
            # Shell wire sends no tool definitions on the wire.
            "tool_definitions": [] if shell_wire else definitions,
            "profile": profile, "action_route": route.kind}


def prefix_sha256(system: str, tool_definitions: Any) -> str:
    """sha256(system + canonical wire tools): the FROZEN_PREFIX identity."""
    payload = system + "\n" + _canonical(tool_definitions)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


# --- mock backend with KV slots ----------------------------------------------

def _shell_script(operation: str, arguments: dict[str, Any]) -> str:
    """The script a shell-first model emits for one scripted step."""
    if operation == "repo.list":
        return f"find {shlex.quote(str(arguments.get('path', '.')))} -type f | sort"
    if operation == "repo.read":
        return f"cat {shlex.quote(str(arguments['path']))}"
    if operation == "repo.batch_read":
        paths = " ".join(
            shlex.quote(str(call["path"]))
            for call in arguments.get("calls", []))
        return f"cat {paths}"
    if operation == "repo.search":
        pattern = shlex.quote(str(arguments.get("pattern", "")))
        return f"grep -rn {pattern} src | head -40"
    if operation == "patch.apply":
        return (
            "sed -i 's/marker_alpha_0 = value_0 + 0/"
            "marker_alpha_0 = value_0 + 1/' "
            f"{shlex.quote(FIXTURE_FILES[0])} && "
            f"echo 'patched {FIXTURE_FILES[0]} (1 hunk applied)'")
    raise ValueError(f"unscripted operation {operation!r}")


class MockLocalBackend:
    """Scripted local model + KV-slot accounting. No network, no randomness.

    ``mode``: ``text`` (text envelope, malformed injection on),
    ``restricted`` (shell route: schema-enforced shell/final envelope,
    always valid), ``native`` (wire tools, always valid bridge frame).
    """

    def __init__(self, *, mode: str = "text", slots: int = 1,
                 malformed_every: int = 3) -> None:
        if mode not in {"text", "restricted", "native"}:
            raise ValueError(f"unknown mode {mode!r}")
        self.mode = mode
        self.slot_capacity = max(1, int(slots))
        self.malformed_every = int(malformed_every)
        # slot index -> (conversation_id, cached token sequence, last_used)
        self._slots: dict[int, tuple[str, list[str], int]] = {}
        self._clock = 0
        self.evictions = 0

    @property
    def native_tools(self) -> bool:
        return self.mode == "native"

    def _serialize(self, system: str, tool_definitions: Any,
                   messages: list[dict[str, str]]) -> list[str]:
        parts = [system]
        if self.native_tools:
            parts.append(_canonical(tool_definitions))
        parts.extend(f"<{m['role']}>\n{m['content']}" for m in messages)
        return pseudo_tokens("\n".join(parts))

    def _charge(self, conversation_id: str,
                tokens: list[str]) -> dict[str, int]:
        self._clock += 1
        for index, (owner, cached, _used) in self._slots.items():
            if owner == conversation_id:
                reused = 0
                for old, new in zip(cached, tokens, strict=False):
                    if old != new:
                        break
                    reused += 1
                self._slots[index] = (owner, tokens, self._clock)
                return {"slot": index, "cache_reused_tokens": reused,
                        "prefill_charged": len(tokens) - reused,
                        "evicted": 0}
        if len(self._slots) < self.slot_capacity:
            index = len(self._slots)
            evicted = 0
        else:
            index = min(self._slots, key=lambda i: self._slots[i][2])
            evicted = 1
            self.evictions += 1
        self._slots[index] = (conversation_id, tokens, self._clock)
        return {"slot": index, "cache_reused_tokens": 0,
                "prefill_charged": len(tokens), "evicted": evicted}

    def chat(self, *, conversation_id: str, system: str,
             tool_definitions: Any, messages: list[dict[str, str]],
             step: dict[str, Any], step_index: int,
             attempt: int) -> tuple[str, dict[str, int]]:
        tokens = self._serialize(system, tool_definitions, messages)
        usage = self._charge(conversation_id, tokens)
        usage["prompt_eval_count"] = len(tokens)
        if step.get("final"):
            text = str(step["final"])
            if self.mode == "restricted":
                text = json.dumps(
                    {"type": "final", "content": text}, ensure_ascii=False)
        elif (self.mode == "text" and attempt == 0
              and self.malformed_every > 0
              and (step_index + 1) % self.malformed_every == 0):
            shape = _MALFORMED_SHAPES[
                (step_index // self.malformed_every) % len(_MALFORMED_SHAPES)]
            text = shape.format(op=step["operation"])
        elif step.get("actions"):
            # F3 pack: restricted batches the reads into one shell
            # script; native/text emit the concatenated bridge frame
            # the adapters produce.
            if self.mode == "restricted":
                script = "\n".join(
                    _shell_script(a["operation"],
                                  dict(a.get("arguments") or {}))
                    for a in step["actions"])
                text = json.dumps({"type": "shell", "content": script},
                                  ensure_ascii=False)
            else:
                text = "".join(
                    format_tool_call_bridge(
                        "kitt_runtime",
                        {"operation": a["operation"],
                         "arguments": a.get("arguments", {})},
                        f"call_bench_{i}")
                    for i, a in enumerate(step["actions"]))
        elif self.mode == "restricted":
            # Constrained sampler: only the shell envelope can come out.
            text = json.dumps(
                {"type": "shell",
                 "content": _shell_script(
                     step["operation"], dict(step.get("arguments") or {}))},
                ensure_ascii=False)
        else:
            frame = {"name": "kitt_runtime",
                     "arguments": {"operation": step["operation"],
                                   "arguments": step.get("arguments", {})}}
            text = "<kitt-tool>" + json.dumps(frame, ensure_ascii=False) \
                + "</kitt-tool>"
        usage["eval_count"] = len(pseudo_tokens(text))
        return text, usage


# --- fixture tool execution ----------------------------------------------------

def _contained(root: Path, relative: str) -> Path:
    path = (root / relative).resolve()
    if not path.is_relative_to(root.resolve()):
        raise ValueError(f"fixture path escapes tempdir: {relative!r}")
    return path


def _execute(root: Path, operation: str, arguments: dict[str, Any],
             window: int) -> str:
    cap_chars = tool_output_token_cap(window) * 4
    if operation == "process.run":
        argv = list(arguments.get("argv") or [])
        assert argv[:2] == ["sh", "-c"] and len(argv) == 3, argv
        proc = subprocess.run(
            argv, cwd=root, capture_output=True, text=True, timeout=30)
        assert proc.returncode == 0, (
            f"fixture script failed: {argv[2]!r} -> {proc.stderr[-300:]}")
        return proc.stdout[:cap_chars]
    if operation == "repo.list":
        base = _contained(root, str(arguments.get("path", ".")))
        listing = sorted(
            str(p.relative_to(root)) for p in base.rglob("*") if p.is_file())
        return "\n".join(listing)
    if operation == "repo.read":
        return _contained(root, str(arguments["path"])) \
            .read_text(encoding="utf-8")[:cap_chars]
    if operation == "repo.batch_read":
        parts = []
        for call in arguments.get("calls", []):
            path = str(call["path"])
            body = _contained(root, path).read_text(encoding="utf-8")[:cap_chars]
            parts.append(f"=== {path} ===\n{body}")
        return "\n".join(parts)
    if operation == "repo.search":
        pattern = str(arguments.get("pattern", ""))
        hits = []
        for name in FIXTURE_FILES:
            for number, line in enumerate(
                    (root / name).read_text(encoding="utf-8").splitlines(), 1):
                if pattern in line:
                    hits.append(f"{name}:{number}: {line.strip()}")
        return "\n".join(hits[:40])
    if operation == "patch.apply":
        path = root / FIXTURE_FILES[0]
        before = path.read_text(encoding="utf-8")
        after = before.replace("marker_alpha_0 = value_0 + 0",
                               "marker_alpha_0 = value_0 + 1", 1)
        assert after != before, "fixture patch anchor missing"
        path.write_text(after, encoding="utf-8")
        return f"patched {FIXTURE_FILES[0]} (1 hunk applied)"
    raise ValueError(f"unscripted operation {operation!r}")


# --- scenario runner -----------------------------------------------------------

def _conversation_gen(*, root: Path, backend: MockLocalBackend,
                      conversation_id: str, task: str,
                      script: list[dict[str, Any]], window: int) -> Any:
    """One scripted turn as a generator: yields after every model round so
    alternating conversations can share one backend (slot pressure); the
    metrics dict is the generator's return value."""
    request = build_request(task, mode=backend.mode,
                            window=window, epoch=conversation_id)
    system, messages = request["system"], list(request["messages"])
    definitions = request["tool_definitions"]
    store = MemoryArtifacts()
    host_results: list[dict[str, str]] = []
    rounds: list[dict[str, Any]] = []
    malformed = recovery = discovery_rounds = tool_calls = shell_attempt = 0
    discovery_streak = 0
    prefix_hashes: set[str] = set()

    def one_round(step: dict[str, Any], step_index: int, attempt: int) -> str:
        nonlocal shell_attempt
        prefix_hashes.add(prefix_sha256(system, definitions))
        text, usage = backend.chat(
            conversation_id=conversation_id, system=system,
            tool_definitions=definitions, messages=messages, step=step,
            step_index=step_index, attempt=attempt)
        if backend.mode == "restricted":
            # Production conversion (turn_tool_loop): shell/final
            # envelope -> process.run bridge / final text, validated
            # fail-closed by parse_shell_response.
            shell_attempt += 1
            shell_action = parse_shell_response(text)
            text = (
                shell_action if isinstance(shell_action, str) else
                format_tool_call_bridge(
                    "kitt_runtime",
                    {"operation": shell_action.operation,
                     "arguments": shell_action.arguments},
                    f"shell_{shell_attempt}"))
        rounds.append({
            "round": len(rounds) + 1, "step": step_index, "attempt": attempt,
            "operation": step.get("operation") or (
                "packed:" + ",".join(a["operation"] for a in step["actions"])
                if step.get("actions") else "final"),
            "input_tokens": usage["prompt_eval_count"],
            "prefill_charged": usage["prefill_charged"],
            "cache_reused_tokens": usage["cache_reused_tokens"],
            "output_tokens": usage["eval_count"],
            "slot": usage["slot"], "evicted": bool(usage["evicted"]),
        })
        return text

    for step_index, step in enumerate(script):
        attempt = 0
        while True:
            text = one_round(step, step_index, attempt)
            yield  # round boundary: alternating drivers switch here
            if step.get("final"):
                break
            try:
                call = parse_tool_calls(text, explicit_only=True)
            except (ValueError, TypeError) as exc:
                # Same recovery frame production appends (turn_tool_loop).
                malformed += 1
                recovery += 1
                rounds[-1]["malformed"] = True
                messages.extend([
                    {"role": "assistant", "content": text},
                    {"role": "user", "content": host_message(
                        f"The host tool call is invalid ({exc}). Return one "
                        "valid complete tool envelope, or answer directly.")},
                ])
                attempt += 1
                if attempt > 4:
                    raise AssertionError("mock never recovered") from exc
                continue
            assert call is not None, f"scripted step produced no call: {text!r}"
            # Production compacts consumed results once the model proposes
            # its next call; the following request sees receipts, not bodies.
            compact_executed_tool_calls(
                messages, host_results=host_results, store=store,
                workspace_id="bench", conversation_id=conversation_id,
                turn_id="bench-turn")
            compact_consumed_tool_results(
                messages, host_results=host_results, store=store,
                workspace_id="bench", conversation_id=conversation_id,
                turn_id="bench-turn")
            messages.append({"role": "assistant", "content": text})
            # Packed round: aggregate output cap split evenly per action,
            # one host receipt per action in pack order (production loop).
            per_action_window = window if len(call) == 1 else max(
                1024, window // len(call))
            round_discovery = False
            for name, args in call:
                operation = str(args.get("operation", name))
                output = _execute(root, operation,
                                  dict(args.get("arguments") or {}),
                                  per_action_window)
                tool_calls += 1
                if operation in DISCOVERY_OPS or _is_environment_discovery(
                        operation, args):
                    round_discovery = True
                    discovery_streak += 1
                else:
                    discovery_streak = 0
                status, body = _format_host_tool_result(
                    success=True, output=output, error=None)
                host_message_text = (
                    _host_tool_prefix(name, status) + body
                    + _tool_feedback_suffix(
                        discovery_streak, tool_calls, operation,
                        shell_wire=backend.mode == "restricted"))
                result_message = {"role": "user", "content": host_message_text}
                messages.append(result_message)
                host_results.append(result_message)
            if round_discovery:
                discovery_rounds += 1
            break

    return {
        "conversation_id": conversation_id,
        "action_route": request["action_route"],
        "planned_steps": len(script),
        "rounds": len(rounds),
        "discovery_rounds": discovery_rounds,
        "tool_calls": tool_calls,
        "malformed_frames": malformed,
        "recovery_rounds": recovery,
        "input_tokens_total": sum(r["input_tokens"] for r in rounds),
        "prefill_charged_total": sum(r["prefill_charged"] for r in rounds),
        "prefill_charged_per_round": [r["prefill_charged"] for r in rounds],
        "input_tokens_per_round": [r["input_tokens"] for r in rounds],
        "output_tokens_total": sum(r["output_tokens"] for r in rounds),
        "cache_reused_tokens_total": sum(
            r["cache_reused_tokens"] for r in rounds),
        "slot_evictions": sum(1 for r in rounds if r["evicted"]),
        "prefix_sha256": sorted(prefix_hashes),
        "prefix_stable_within_turn": len(prefix_hashes) == 1,
        "receipts_compacted": len(store.contents),
        "final_context_tokens": sum(
            len(pseudo_tokens(m["content"])) for m in messages)
            + len(pseudo_tokens(system)),
        "rounds_detail": rounds,
    }


def run_conversation(**kwargs: Any) -> dict[str, Any]:
    """Drive one scripted turn to completion (see ``_conversation_gen``)."""
    gen = _conversation_gen(**kwargs)
    while True:
        try:
            next(gen)
        except StopIteration as done:
            return done.value


def _main_script() -> list[dict[str, Any]]:
    steps: list[dict[str, Any]] = [
        {"operation": "repo.list", "arguments": {"path": "src"}}]
    steps += [{"operation": "repo.read", "arguments": {"path": name}}
              for name in FIXTURE_FILES]
    steps += [
        {"operation": "repo.search", "arguments": {"pattern": "def handle_"}},
        {"operation": "patch.apply",
         "arguments": {"patch": f"{FIXTURE_FILES[0]}: marker_alpha_0 +1"}},
        {"final": "Patched src/alpha.py after reading all four modules; "
                  "focused tests not run in benchmark."},
    ]
    return steps


def _packed_script() -> list[dict[str, Any]]:
    return [
        {"operation": "repo.list", "arguments": {"path": "src"}},
        {"actions": [
            {"operation": "repo.read", "arguments": {"path": name}}
            for name in FIXTURE_FILES]},
        {"operation": "repo.search", "arguments": {"pattern": "def handle_"}},
        {"operation": "patch.apply",
         "arguments": {"patch": f"{FIXTURE_FILES[0]}: marker_alpha_0 +1"}},
        {"final": "Patched src/alpha.py after packed-reading all four modules."},
    ]


_TASK = ("Read the four modules under src/, find the handle_ functions, and "
         "fix the marker_alpha_0 off-by-one in src/alpha.py.")


def _alternating(root: Path, *, mode: str, slots: int, window: int,
                 malformed_every: int) -> dict[str, Any]:
    """Two conversations alternated round-by-round on one backend."""
    backend = MockLocalBackend(mode=mode, slots=slots,
                               malformed_every=malformed_every)
    scripts = {
        "conv-a": [
            {"operation": "repo.read", "arguments": {"path": FIXTURE_FILES[0]}},
            {"operation": "repo.read", "arguments": {"path": FIXTURE_FILES[1]}},
            {"final": "Alpha and beta reviewed."}],
        "conv-b": [
            {"operation": "repo.read", "arguments": {"path": FIXTURE_FILES[2]}},
            {"operation": "repo.read", "arguments": {"path": FIXTURE_FILES[3]}},
            {"final": "Gamma and delta reviewed."}],
    }
    tasks = {"conv-a": "Review src/alpha.py and src/beta.py.",
             "conv-b": "Review src/gamma.py and src/delta.py."}
    # Generators yield after every model round; drive them alternately so
    # the conversations genuinely contend for slots round-by-round.
    results: dict[str, Any] = {}
    pending = {
        conv_id: _conversation_gen(
            root=root, backend=backend, conversation_id=conv_id,
            task=tasks[conv_id], script=scripts[conv_id], window=window)
        for conv_id in scripts
    }
    while pending:
        for conv_id in list(pending):
            try:
                next(pending[conv_id])
            except StopIteration as done:
                results[conv_id] = done.value
                del pending[conv_id]
    combined = {
        "slots": slots,
        "rounds": sum(r["rounds"] for r in results.values()),
        "input_tokens_total": sum(
            r["input_tokens_total"] for r in results.values()),
        "prefill_charged_total": sum(
            r["prefill_charged_total"] for r in results.values()),
        "slot_evictions": backend.evictions,
        "conversations": results,
    }
    return combined


def _llamacpp_pinned(slots: int) -> dict[str, Any]:
    """F2 scenario: production slot pinning + cache_prompt accounting.

    Two conversations alternate round-by-round with append-only prompts
    (no receipt rewrite), each request acquiring its pinned slot from
    the production registry. A slot charges prefill only for the suffix
    past the longest common prefix with its cached sequence; a slot
    taken over by the other conversation charges the full prompt and
    counts an eviction. With enough slots, round 2+ prefill is exactly
    the new delta; with one slot every switch evicts.
    """
    clear_probe_cache()
    endpoint = "http://localhost:8080"
    prefix = "frozen system contract and tool schema " * 40
    histories = {"conv-a": "", "conv-b": ""}
    cached: dict[int, tuple[str, list[str]]] = {}
    rounds: list[dict[str, Any]] = []
    evictions = 0
    for step in range(3):
        for conv_id in ("conv-a", "conv-b"):
            histories[conv_id] += f"{conv_id} step {step} evidence " * 10
            tokens = pseudo_tokens(prefix + histories[conv_id])
            lease = acquire_slot(endpoint, conv_id, slots)
            assert lease is not None
            slot = lease.slot
            owner, previous = cached.get(slot, (None, []))
            if owner == conv_id:
                reused = 0
                for old, new in zip(previous, tokens, strict=False):
                    if old != new:
                        break
                    reused += 1
                evicted = False
            else:
                reused = 0
                evicted = owner is not None
                evictions += int(evicted)
            cached[slot] = (conv_id, tokens)
            lease.release()
            rounds.append({
                "conversation_id": conv_id, "step": step, "slot": slot,
                "input_tokens": len(tokens),
                "prefill_charged": len(tokens) - reused,
                "cache_reused_tokens": reused, "evicted": evicted,
            })
    return {
        "slots": slots,
        "rounds": len(rounds),
        "input_tokens_total": sum(r["input_tokens"] for r in rounds),
        "prefill_charged_total": sum(r["prefill_charged"] for r in rounds),
        "prefill_charged_per_round": [r["prefill_charged"] for r in rounds],
        "slot_evictions": evictions,
        "rounds_detail": rounds,
    }


def _f4_scenario(packed: dict[str, Any], *, window: int) -> dict[str, Any]:
    """F4 measurements over the packed turn (deterministic, mock usage)."""
    profile = ModelProfile(
        backend="ollama", model="qwen3:8b",
        base_url="http://localhost:11434", protocol="ollama-chat",
        context_window=window, discovered_context_window=window,
        supports_tools=True, supports_json=True, supports_thinking=True,
        quantization="Q4_K_M")
    reserve = effective_max_output_tokens(profile)
    projections = list(packed["input_tokens_per_round"])
    sent: list[int] = []
    current = 0
    for projection in projections:
        # Grow-only stabilization within the turn (production rule).
        current = max(current, on_demand_context_window(
            window, projection, reserve))
        sent.append(current)

    # Calibration: provider usage simulated at a fixed true factor over
    # the heuristic estimate; session 1 observes + persists, session 2
    # (fresh objects, same store file) starts from the trusted median.
    true_factor = 1.35
    texts = [
        "system contract " * 40,
        "read the four modules and fix the off-by-one " * 12,
        "def handle_alpha(value): return value + 1\n" * 30,
        "tool result receipt with file evidence " * 25,
    ]
    held_out = "summarize the patch and run the focused tests " * 18
    with tempfile.TemporaryDirectory(prefix="kitt-f4-cal-") as tmp:
        store_path = Path(tmp) / "token-calibration.json"
        key = calibration_key(
            profile.backend, profile.base_url, profile.model,
            profile.quantization)
        session1 = TokenLedger()
        store = CalibrationStore(store_path)
        for text in texts:
            raw = TokenLedger().estimate_request(text, [], "")
            measured = int(round(raw * true_factor))
            factor = session1.observe_request(text, [], "", measured)
            store.record(key, factor)
        trusted = CalibrationStore(store_path).trusted_factor(key)
    raw_held_out = TokenLedger().estimate_request(held_out, [], "")
    true_held_out = int(round(raw_held_out * true_factor))
    calibrated = TokenLedger()
    if trusted is not None:
        calibrated.configure(trusted)
    calibrated_held_out = calibrated.estimate_request(held_out, [], "")

    def _error_pct(estimate: int) -> float:
        return round(abs(estimate - true_held_out) / true_held_out * 100, 2)

    # Think-off: hybrid small-tier profile; the mock emits a reasoning
    # block only when think is not False. Action rounds are all packed
    # rounds except the final synthesis.
    small = ModelProfile(
        backend="ollama", model="qwen3:8b",
        base_url="http://localhost:11434", protocol="ollama-chat",
        context_window=8192, discovered_context_window=8192,
        supports_tools=True, supports_json=True, supports_thinking=True)
    think_block = "<think>" + "plan the next action carefully " * 12 + "</think>"
    action_rounds = max(0, int(packed["rounds"]) - 1)
    think_sent = default_think(small, action_round=True)
    thinking_tokens = (
        0 if think_sent is False
        else len(pseudo_tokens(think_block)) * action_rounds)
    history_after = strip_thinking(think_block + "action")
    return {
        "num_ctx": {
            "full_window": window,
            "output_reserve": reserve,
            "projections_per_round": projections,
            "sent_per_round": sent,
            "max_sent": max(sent) if sent else window,
            "kv_proxy_saved_pct_at_max": round(
                (1 - (max(sent) / window)) * 100, 1) if sent else 0.0,
        },
        "calibration": {
            "true_factor": true_factor,
            "samples": len(texts),
            "trusted_factor_new_session": (
                round(trusted, 4) if trusted is not None else None),
            "held_out_true_tokens": true_held_out,
            "estimate_error_pct_before": _error_pct(raw_held_out),
            "estimate_error_pct_after": _error_pct(calibrated_held_out),
        },
        "think": {
            "action_rounds": action_rounds,
            "think_sent_on_action_rounds": think_sent,
            "thinking_tokens_action_rounds": thinking_tokens,
            "thinking_tokens_counterfactual_no_think_off": (
                len(pseudo_tokens(think_block)) * action_rounds),
            "history_thinking_tokens_after_strip": len(pseudo_tokens(
                history_after)) - len(pseudo_tokens("action")),
        },
    }


def _tiny_scenario(root: Path, *, malformed_every: int) -> dict[str, Any]:
    """F6 tiny tier (4k window): guidance cost + mock format errors.

    Before F6 the tiny tier received the small-tier numbered guidance;
    ``guidance_tokens_before`` is that rendering, ``_after`` the tiny
    schema+example contract, both pseudo-tokenized like the rest of the
    benchmark. The mock runs are mode-independent (restricted packed and
    text main at a 4096 window) so the tiny numbers are comparable
    whichever ``--mode`` recorded the baseline: the restricted (shell)
    route must keep malformed frames at zero; the text route keeps the injected
    malformed frames, reported as measured.
    """
    guidance = {}
    for route_name, structured in (("structured", True), ("text", False)):
        before = render_weak_model_guidance("small", structured=structured)
        after = render_weak_model_guidance("tiny", structured=structured)
        guidance[route_name] = {
            "tokens_before": len(pseudo_tokens(before)),
            "tokens_after": len(pseudo_tokens(after)),
            "chars_before": len(before),
            "chars_after": len(after),
        }
    restricted = run_conversation(
        root=root,
        backend=MockLocalBackend(mode="restricted", slots=1,
                                 malformed_every=0),
        conversation_id="conv-tiny", task=_TASK, script=_packed_script(),
        window=4096)
    _write_fixtures(root)
    text = run_conversation(
        root=root,
        backend=MockLocalBackend(mode="text", slots=1,
                                 malformed_every=malformed_every),
        conversation_id="conv-tiny", task=_TASK, script=_main_script(),
        window=4096)
    _write_fixtures(root)
    return {
        "window": 4096,
        "guidance": guidance,
        "restricted_packed": {
            key: restricted[key] for key in (
                "rounds", "input_tokens_total", "prefill_charged_total",
                "malformed_frames", "recovery_rounds",
                "prefix_stable_within_turn")
        },
        "text_main": {
            key: text[key] for key in (
                "rounds", "input_tokens_total", "prefill_charged_total",
                "malformed_frames", "recovery_rounds",
                "prefix_stable_within_turn")
        },
    }


def _common_prefix_len(a: list[str], b: list[str]) -> int:
    n = 0
    for x, y in zip(a, b, strict=False):
        if x != y:
            break
        n += 1
    return n


def _rustingstrata_scenario(root: Path) -> dict[str, Any]:
    """RustingStrata cache accounting: prefix reuse, parked history.

    No id_slot exists on this server: a request reuses the longest
    common prefix with the parked conversation it continues, and a
    different history parks the previous conversation in host RAM
    instead of evicting it. Think preservation is measured on the
    same append-only history: with blocks preserved every round
    prefills only its delta; stripped, the first think block breaks
    the prefix and everything after it is re-prefilled.
    """
    restricted = run_conversation(
        root=root,
        backend=MockLocalBackend(mode="restricted", slots=1,
                                 malformed_every=0),
        conversation_id="conv-strata", task=_TASK,
        script=_packed_script(), window=16384)
    _write_fixtures(root)

    system = EXECUTION_CONTRACT + " " + _TASK
    think = "<think>" + " ".join(
        f"reasoning step {i} about the fixture layout" for i in range(24)
    ) + "</think>"
    deltas = [
        "assistant answer " + " ".join(["finding"] * 180),
        "tool result alpha contents " + " ".join(["line"] * 120),
        "assistant action repo.read beta",
        "tool result beta contents " + " ".join(["line"] * 120),
        "user follow up please also check gamma",
    ]
    # Request 1 is system+task; the server generates think+action and
    # caches that whole sequence. Later requests append tool results.
    # Preserved history renders exactly the cached sequence plus the
    # new delta; stripped history diverges at the think block, so the
    # action and everything after it is re-prefilled once.
    def prefill_series(*, preserve: bool) -> list[int]:
        cached = pseudo_tokens(system + " " + think + " " + deltas[0])
        charged = [len(pseudo_tokens(system))]
        history = system + " " + (think + " " if preserve else "") + deltas[0]
        for delta in deltas[1:]:
            history += " " + delta
            tokens = pseudo_tokens(history)
            reused = _common_prefix_len(cached, tokens)
            charged.append(len(tokens) - reused)
            cached = tokens
        return charged

    preserved = prefill_series(preserve=True)
    stripped = prefill_series(preserve=False)

    # Parked conversations: two alternating histories, both retained.
    parked: dict[str, list[str]] = {}
    alternating_charged = []
    histories = {"a": system + " conversation a", "b": system + " conversation b"}
    for step in range(4):
        for conv in ("a", "b"):
            histories[conv] += f" round {step} delta tokens here"
            tokens = pseudo_tokens(histories[conv])
            reused = _common_prefix_len(parked.get(conv, []), tokens)
            alternating_charged.append(len(tokens) - reused)
            parked[conv] = tokens

    return {
        "route": "shell (schema-enforced envelope) > schema>grammar>text "
                 "(native when tools discovered)",
        "id_slot_sent": False,
        "restricted_packed": {
            key: restricted[key] for key in (
                "rounds", "input_tokens_total", "prefill_charged_total",
                "malformed_frames", "recovery_rounds")
        },
        "think_preserved_prefill_by_round": preserved,
        "think_stripped_prefill_by_round": stripped,
        "think_preserved_prefill_total": sum(preserved),
        "think_stripped_prefill_total": sum(stripped),
        "parked_alternating_prefill_by_request": alternating_charged,
        "parked_alternating_prefill_total": sum(alternating_charged),
        "parked_evictions": 0,
    }


def run_benchmark(*, mode: str = "text", slots: int = 1,
                  malformed_every: int = 3, window: int = 16384) -> dict[str, Any]:
    """Deterministic metrics only (startup timing lives in volatile)."""
    with tempfile.TemporaryDirectory(prefix="kitt-local-turn-") as tmp:
        root = Path(tmp)
        sizes = _write_fixtures(root)

        def fresh_backend(**kw: Any) -> MockLocalBackend:
            return MockLocalBackend(mode=mode, slots=slots,
                                    malformed_every=malformed_every, **kw)

        main = run_conversation(
            root=root, backend=fresh_backend(), conversation_id="conv-main",
            task=_TASK, script=_main_script(), window=window)
        # Fixture was patched by main; restore for comparable scenarios.
        _write_fixtures(root)
        sequential_clean = run_conversation(
            root=root,
            backend=MockLocalBackend(mode=mode, slots=slots,
                                     malformed_every=0),
            conversation_id="conv-main", task=_TASK, script=_main_script(),
            window=window)
        _write_fixtures(root)
        packed = run_conversation(
            root=root,
            backend=MockLocalBackend(mode=mode, slots=slots,
                                     malformed_every=0),
            conversation_id="conv-main", task=_TASK, script=_packed_script(),
            window=window)
        _write_fixtures(root)
        alternating_1 = _alternating(
            root, mode=mode, slots=1, window=window,
            malformed_every=malformed_every)
        _write_fixtures(root)
        alternating_2 = _alternating(
            root, mode=mode, slots=2, window=window,
            malformed_every=malformed_every)
        _write_fixtures(root)
        tiny = _tiny_scenario(root, malformed_every=malformed_every)
        _write_fixtures(root)
        rustingstrata = _rustingstrata_scenario(root)

    return {
        "schema": "kitt-local-turn/1",
        "prompt_version": PROMPT_VERSION,
        "config": {"mode": mode, "slots": slots,
                   "malformed_every": malformed_every, "window": window,
                   "tokenizer": "regex-pseudo (comparative, not model BPE)"},
        "fixtures": {"files": list(FIXTURE_FILES), "bytes_per_file": sizes,
                     "total_bytes": sum(sizes.values())},
        "main_turn": main,
        "discovery_sequential_clean": sequential_clean,
        "discovery_packed": packed,
        "discovery": {
            "independent_reads": len(FIXTURE_FILES),
            "sequential_discovery_rounds": sequential_clean["discovery_rounds"],
            "packed_discovery_rounds": packed["discovery_rounds"],
            "rounds_saved_by_packing": (
                sequential_clean["rounds"] - packed["rounds"]),
            "prefill_saved_by_packing": (
                sequential_clean["prefill_charged_total"]
                - packed["prefill_charged_total"]),
            "input_tokens_saved_by_packing": (
                sequential_clean["input_tokens_total"]
                - packed["input_tokens_total"]),
        },
        "alternating_slots_1": alternating_1,
        "alternating_slots_2": alternating_2,
        "alternating": {
            "prefill_saved_by_second_slot": (
                alternating_1["prefill_charged_total"]
                - alternating_2["prefill_charged_total"]),
        },
        "f4": _f4_scenario(packed, window=window),
        "tiny": tiny,
        "rustingstrata": rustingstrata,
        "llamacpp_pinned_slots_1": _llamacpp_pinned(1),
        "llamacpp_pinned_slots_2": _llamacpp_pinned(2),
        # Measured gaps at baseline time; a later phase fixing one should
        # move the numbers above and delete its line here. (The F0
        # frozen-prefix truncation gap was fixed in F5.)
        "known_gaps": [],
    }


# --- startup measurement (volatile) --------------------------------------------

def _subprocess_json(code: str, *, importtime: bool = False) -> tuple[dict, str]:
    argv = [sys.executable]
    if importtime:
        argv.append("-X")
        argv.append("importtime")
    argv += ["-c", code]
    proc = subprocess.run(argv, capture_output=True, text=True, cwd=ROOT,
                          timeout=60)
    if proc.returncode != 0:
        raise RuntimeError(f"startup probe failed: {proc.stderr[-500:]}")
    return json.loads(proc.stdout.strip().splitlines()[-1]), proc.stderr


def measure_startup(repeats: int = 3) -> dict[str, Any]:
    """Import-time + `kitt --help` equivalents from fresh subprocesses."""
    import_code = (
        "import json, sys\n"
        "import kitt.interface.cli.main\n"
        "mods=[m for m in sys.modules if m=='kitt' or m.startswith('kitt.')]\n"
        "print(json.dumps({'kitt_modules': len(mods)}))\n")
    payload, stderr = _subprocess_json(import_code, importtime=True)
    cumulative_us = None
    for line in stderr.splitlines():
        if line.rstrip().endswith("| kitt.interface.cli.main"):
            cumulative_us = int(line.split("|")[1].strip())
    help_code = (
        "import contextlib, io, json, sys, time\n"
        "t0=time.perf_counter()\n"
        "from kitt.interface.cli.main import main\n"
        "buf=io.StringIO()\n"
        "try:\n"
        "    with contextlib.redirect_stdout(buf):\n"
        "        main(['--help'])\n"
        "except SystemExit as exc:\n"
        "    assert exc.code in (None, 0)\n"
        "mods=[m for m in sys.modules if m=='kitt' or m.startswith('kitt.')]\n"
        "print(json.dumps({'wall_ms': (time.perf_counter()-t0)*1000,\n"
        "                  'kitt_modules': len(mods),\n"
        "                  'help_chars': len(buf.getvalue())}))\n")
    help_runs = [_subprocess_json(help_code)[0] for _ in range(repeats)]
    console_script = Path(sys.executable).with_name("kitt")
    console_runs = []
    if console_script.exists():
        for _ in range(repeats):
            started = time.perf_counter()
            subprocess.run([str(console_script), "--help"],
                           capture_output=True, cwd=ROOT, timeout=60,
                           check=True)
            console_runs.append((time.perf_counter() - started) * 1000)
    return {
        "entrypoint": "kitt.interface.cli.main:main (console script `kitt`)",
        "import_cli_main": {
            "importtime_cumulative_ms": (
                round(cumulative_us / 1000, 1)
                if cumulative_us is not None else None),
            "kitt_modules": payload["kitt_modules"],
        },
        "cli_help": {
            "wall_ms_median": round(
                statistics.median(r["wall_ms"] for r in help_runs), 1),
            "wall_ms_runs": [round(r["wall_ms"], 1) for r in help_runs],
            "kitt_modules": help_runs[0]["kitt_modules"],
            "help_chars": help_runs[0]["help_chars"],
            "note": "in-process main(['--help']) after interpreter start; "
                    "excludes interpreter boot",
        },
        "console_script_help": {
            "wall_ms_median": (
                round(statistics.median(console_runs), 1)
                if console_runs else None),
            "wall_ms_runs": [round(run, 1) for run in console_runs],
            "note": "full `kitt --help` subprocess incl. interpreter boot; "
                    "null when the console script is not installed next to "
                    "the interpreter",
        },
        "benchmark_process_kitt_modules": len(
            [m for m in sys.modules if m == "kitt" or m.startswith("kitt.")]),
    }


def _git_commit() -> str:
    try:
        proc = subprocess.run(["git", "rev-parse", "--short", "HEAD"],
                              capture_output=True, text=True, cwd=ROOT,
                              timeout=10)
        return proc.stdout.strip() if proc.returncode == 0 else "unknown"
    except OSError:
        return "unknown"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--mode", choices=("text", "restricted", "native"),
                        default="text")
    parser.add_argument("--slots", type=int, default=1)
    parser.add_argument("--malformed-every", type=int, default=3,
                        help="text mode: malform first attempt of every "
                             "Nth planned step (0 = never)")
    parser.add_argument("--window", type=int, default=16384)
    parser.add_argument("--no-startup", action="store_true",
                        help="skip volatile startup subprocess probes")
    parser.add_argument("--write-baseline", action="store_true",
                        help=f"write {BASELINE_PATH.name} next to this script")
    parser.add_argument("--check", action="store_true",
                        help="fail if deterministic metrics differ from "
                             "the recorded baseline")
    args = parser.parse_args(argv)

    deterministic = run_benchmark(
        mode=args.mode, slots=args.slots,
        malformed_every=args.malformed_every, window=args.window)
    result: dict[str, Any] = {"deterministic": deterministic}
    if not args.no_startup:
        result["volatile"] = {"startup": measure_startup()}
    if args.write_baseline:
        baseline = {"schema": "kitt-local-turn-baseline/1",
                    "source_commit": _git_commit(), **result}
        BASELINE_PATH.write_text(
            json.dumps(baseline, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if args.check:
        recorded = json.loads(BASELINE_PATH.read_text(encoding="utf-8"))
        if recorded.get("deterministic") != deterministic:
            print("local_turn: deterministic metrics differ from baseline",
                  file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
