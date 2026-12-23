from __future__ import annotations

import json
import time
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from kitt.core.execution_request import ExecutionRequest
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_events import TurnBlocked
from kitt.core.turn_tool_helpers import _tool_failure_error_fingerprint
from kitt.core.turn_tool_loop import TurnToolLoopMixin
from kitt.domain.entities import ModelProfile
from kitt.dreaming.gather import DreamGatherPhase
from kitt.dreaming.models import (
    DreamSnapshot,
    MemoryRecord,
    SessionDigest,
    SessionEntryDigest,
)
from kitt.dreaming.service import DreamingService
from kitt.security.context import ExecutionSecurityContext
from kitt.tools.models import ToolResult


class _InMemoryRepo:
    def __init__(self, initial: list[MemoryRecord] | None = None):
        self.memories: dict[str, MemoryRecord] = {m.id: m for m in (initial or [])}
        self.runs = []

    def get_all_memories(self, workspace_id: str, status: str | None = None) -> list[MemoryRecord]:
        items = [m for m in self.memories.values() if m.workspace_id == workspace_id]
        if status:
            items = [m for m in items if m.status == status]
        return items

    def get_active_memories(self, workspace_id: str) -> list[MemoryRecord]:
        return self.get_all_memories(workspace_id, status="ACTIVE")

    def touch_memory_access(self, memory_ids: list[str]) -> None:
        return None

    def commit_dream(self, *, workspace_id, dream_run, new_memories, updated_memories, new_evidence):
        self.runs.append(dream_run)
        for mem in new_memories:
            self.memories[mem.id] = mem
        for mem in updated_memories:
            self.memories[mem.id] = mem

    def rebuild_materialized_view(self, workspace_id: str, root_dir=None) -> None:
        return None

    def record_dream_run(self, dream_run) -> None:
        self.runs.append(dream_run)


def _make_dream_service(repo: _InMemoryRepo, snapshot_box: list[DreamSnapshot]) -> DreamingService:
    svc = DreamingService(
        db=MagicMock(),
        memory_repo=repo,  # type: ignore[arg-type]
        history_repo=MagicMock(),
        session_tree=MagicMock(),
    )
    svc.orient_phase = SimpleNamespace(orient=lambda _ws: snapshot_box[0])  # type: ignore[assignment]
    return svc


def test_gather_extracts_failure_to_validation_and_caps_per_session():
    gather = DreamGatherPhase()
    snap = DreamSnapshot(
        workspace_id="ws",
        memories=(),
        recent_sessions=(
            SessionDigest(
                conversation_id="c1",
                started_at=100.0,
                completed_at=110.0,
                user_requests=(),
                decisions=(),
                failures=("Command `pytest` failed with ModuleNotFoundError",),
                validations=(
                    "Verified with `python -m pytest` (10 passed)",
                    "Verified with `cargo test`",
                    "Verified with `make check`",
                    "Verified with `npm test`",
                ),
                changed_files=(),
                entry_ids=("e1", "e2"),
            ),
        ),
        recent_entries=(),
        last_dream_at=None,
        completed_sessions_since_last_dream=1,
        generated_at=120.0,
    )
    signals = gather.gather(snap)
    working = [s for s in signals if s.kind_hint == "WORKING_PATTERN"]
    assert len(working) == 3
    assert working[0].normalized_content == "Prefer `python -m pytest` instead of `pytest` (verified after failure)"


def test_dream_quorum_requires_three_distinct_sessions_for_fact_patterns_only():
    repo = _InMemoryRepo()
    snapshot_box = [
        DreamSnapshot(
            workspace_id="ws",
            memories=(),
            recent_sessions=(
                SessionDigest(
                    conversation_id="c1",
                    started_at=100.0,
                    completed_at=110.0,
                    user_requests=("Project rule: stdlib first in all modules",),
                    decisions=(),
                    failures=("`pytest` failed",),
                    validations=("`python -m pytest` passed",),
                    changed_files=(),
                    entry_ids=("e1a", "e1b"),
                ),
            ),
            recent_entries=(
                SessionEntryDigest("e1a", "c1", "t1", "USER_TURN", "Project rule: stdlib first in all modules", 101.0),
                SessionEntryDigest("e1b", "c1", "t2", "TOOL", "`pytest` failed; `python -m pytest` passed", 102.0),
            ),
            last_dream_at=None,
            completed_sessions_since_last_dream=1,
            generated_at=120.0,
        )
    ]
    svc = _make_dream_service(repo, snapshot_box)
    svc.dream("ws")

    rules = [m for m in repo.memories.values() if m.kind == "PROJECT_RULE"]
    patterns = [m for m in repo.memories.values() if m.kind == "WORKING_PATTERN"]
    assert len(rules) == 1 and rules[0].status == "ACTIVE"
    assert len(patterns) == 1 and patterns[0].status == "CANDIDATE"
    assert json.loads(patterns[0].metadata_json)["confirmed_sessions"] == ["c1"]

    # Duplicate confirmation within the SAME session c1 must NOT promote to ACTIVE.
    snapshot_box[0] = DreamSnapshot(
        workspace_id="ws",
        memories=tuple(repo.memories.values()),
        recent_sessions=(
            SessionDigest(
                conversation_id="c1",
                started_at=100.0,
                completed_at=130.0,
                user_requests=(),
                decisions=(),
                failures=("`pytest` failed",),
                validations=("`python -m pytest` passed",),
                changed_files=(),
                entry_ids=("e1c",),
            ),
        ),
        recent_entries=(
            SessionEntryDigest("e1c", "c1", "t3", "TOOL", "`pytest` failed; `python -m pytest` passed", 125.0),
        ),
        last_dream_at=120.0,
        completed_sessions_since_last_dream=1,
        generated_at=135.0,
    )
    svc.dream("ws")
    assert repo.memories[patterns[0].id].status == "CANDIDATE"

    # Session 2 -> still CANDIDATE; Session 3 -> promoted to ACTIVE.
    for idx, conv in enumerate(("c2", "c3"), start=2):
        eid = f"e{idx}"
        snapshot_box[0] = DreamSnapshot(
            workspace_id="ws",
            memories=tuple(repo.memories.values()),
            recent_sessions=(
                SessionDigest(
                    conversation_id=conv,
                    started_at=140.0 + idx,
                    completed_at=150.0 + idx,
                    user_requests=(),
                    decisions=(),
                    failures=("`pytest` failed",),
                    validations=("`python -m pytest` passed",),
                    changed_files=(),
                    entry_ids=(eid,),
                ),
            ),
            recent_entries=(
                SessionEntryDigest(eid, conv, f"t{idx}", "TOOL", "`pytest` failed; `python -m pytest` passed", 145.0 + idx),
            ),
            last_dream_at=135.0,
            completed_sessions_since_last_dream=1,
            generated_at=160.0 + idx,
        )
        svc.dream("ws")
        expected = "CANDIDATE" if idx == 2 else "ACTIVE"
        assert repo.memories[patterns[0].id].status == expected
    assert len([m for m in repo.memories.values() if m.kind == "WORKING_PATTERN"]) == 1


def test_dream_quorum_activates_when_three_sessions_merged_in_single_snapshot():
    repo = _InMemoryRepo()
    sessions = tuple(
        SessionDigest(
            conversation_id=f"c{i}",
            started_at=100.0 + i,
            completed_at=110.0 + i,
            user_requests=(),
            decisions=(),
            failures=("`pytest` failed",),
            validations=("`python -m pytest` passed",),
            changed_files=(),
            entry_ids=(f"e{i}",),
        )
        for i in range(1, 4)
    )
    entries = tuple(
        SessionEntryDigest(f"e{i}", f"c{i}", f"t{i}", "TOOL", "`pytest` failed; `python -m pytest` passed", 105.0 + i)
        for i in range(1, 4)
    )
    svc = _make_dream_service(
        repo,
        [DreamSnapshot("ws", (), sessions, entries, None, 3, 200.0)],
    )
    svc.dream("ws")
    patterns = [m for m in repo.memories.values() if m.kind == "WORKING_PATTERN"]
    assert len(patterns) == 1
    assert patterns[0].status == "ACTIVE"
    assert json.loads(patterns[0].metadata_json)["confirmed_sessions"] == ["c1", "c2", "c3"]


def test_dream_contradiction_demotion_respects_pinned_and_recovery():
    now = time.time()
    active_unpinned = MemoryRecord(
        id="mem_unpinned",
        workspace_id="ws",
        kind="WORKING_PATTERN",
        content="Prefer `python -m pytest` instead of `pytest` (verified after failure)",
        normalized_content="Prefer `python -m pytest` instead of `pytest` (verified after failure)",
        status="ACTIVE",
        importance=0.7,
        confidence=0.95,
        created_at=10.0,
        updated_at=10.0,
        pinned=False,
        metadata_json=json.dumps({"confirmed_sessions": ["c1", "c2", "c3"], "working_command": "python -m pytest"}),
    )
    active_pinned = MemoryRecord(
        id="mem_pinned",
        workspace_id="ws",
        kind="WORKING_PATTERN",
        content="Prefer `cargo test` instead of `pytest` (verified after failure)",
        normalized_content="Prefer `cargo test` instead of `pytest` (verified after failure)",
        status="ACTIVE",
        importance=0.7,
        confidence=0.95,
        created_at=now - 60.0,
        updated_at=now - 60.0,
        pinned=True,
        metadata_json=json.dumps({"confirmed_sessions": ["c1", "c2", "c3"], "working_command": "cargo test"}),
    )
    active_recovered = MemoryRecord(
        id="mem_recovered",
        workspace_id="ws",
        kind="WORKING_PATTERN",
        content="Prefer `make test` instead of `make` (verified after failure)",
        normalized_content="Prefer `make test` instead of `make` (verified after failure)",
        status="ACTIVE",
        importance=0.7,
        confidence=0.95,
        created_at=now - 60.0,
        updated_at=now - 60.0,
        pinned=False,
        metadata_json=json.dumps({"confirmed_sessions": ["c1", "c2", "c3"], "working_command": "make test"}),
    )
    repo = _InMemoryRepo([active_unpinned, active_pinned, active_recovered])
    snapshot_box = [
        DreamSnapshot(
            workspace_id="ws",
            memories=tuple(repo.memories.values()),
            recent_sessions=(
                SessionDigest(
                    conversation_id="c4",
                    started_at=200.0,
                    completed_at=210.0,
                    user_requests=(),
                    decisions=(),
                    failures=(
                        "`python -m pytest` failed: broken venv",
                        "`cargo test` failed",
                        "`make test` failed transiently",
                    ),
                    validations=("`make test` passed on retry",),
                    changed_files=(),
                    entry_ids=(),
                ),
            ),
            recent_entries=(),
            last_dream_at=100.0,
            completed_sessions_since_last_dream=1,
            generated_at=220.0,
        )
    ]
    svc = _make_dream_service(repo, snapshot_box)
    svc.dream("ws")

    assert repo.memories["mem_unpinned"].status == "ARCHIVED"
    assert json.loads(repo.memories["mem_unpinned"].metadata_json)["demoted_reason"] == "contradicted_by_session_failure"
    assert repo.memories["mem_pinned"].status == "ACTIVE"
    assert repo.memories["mem_recovered"].status == "ACTIVE"


def test_tool_failure_error_fingerprint_groups_same_executable_and_error():
    fp1 = _tool_failure_error_fingerprint(
        "run_command",
        {"argv": ["pytest", "-q", "tests/a.py"]},
        error="2026-12-17T10:00:00Z ImportError: missing dep",
        output="",
    )
    fp2 = _tool_failure_error_fingerprint(
        "run_command",
        {"argv": ["pytest", "-k", "foo", "tests/a.py"]},
        error="2026-12-17T10:05:00Z ImportError: missing dep",
        output="",
    )
    fp_other = _tool_failure_error_fingerprint(
        "run_command",
        {"argv": ["python", "-m", "pytest"]},
        error="2026-12-17T10:05:00Z ImportError: missing dep",
        output="",
    )
    fp_empty = _tool_failure_error_fingerprint("run_command", {"argv": ["pytest"]}, error="", output="")
    assert fp1 is not None
    assert fp1 == fp2
    assert fp1 != fp_other
    assert fp_empty is None


class _ScriptedLoop(TurnToolLoopMixin):
    def __init__(self, script):
        self.config = RuntimeConfig()
        self.cancelled_turns = set()
        self.registry = SimpleNamespace(execute_tool=self._exec)
        self.diff_parser = SimpleNamespace(parse=lambda _p: False, format=lambda _p: "")
        self.context_engine = None
        self.task_plans = None
        self.working_set = MagicMock()
        self.turn_guard = SimpleNamespace(begin=lambda _tid: True, end=lambda _tid: None)
        self._script = list(script)
        self.calls = 0
        self.last_messages: list[dict] = []

    def _exec(self, _name, _args, **_kwargs):
        self.calls += 1
        return self._script[self.calls - 1][1]

    def _rebudget_execution_messages(self, *_a, **_kw):
        return None

    def _compact_consumed_tool_results(self, *_a, **_kw):
        return 0

    def _record_latency(self, *_a, **_kw):
        return None

    def _provider_session_key(self, *_a, **_kw):
        return "sess"

    def _paths_from_tool(self, *_a, **_kw):
        return []

    def _fit_tool_output(self, output, *_a, **_kw):
        return str(output or "")

    def _stream_execution_response(self, *args, **_kw):
        if len(args) >= 2 and isinstance(args[1], list):
            self.last_messages = list(args[1])
        if self.calls < len(self._script):
            args = self._script[self.calls][0]
            yield f'<kitt-tool>{{"id":"call_{self.calls + 1}","name":"run_command","arguments":{json.dumps(args)}}}</kitt-tool>', None
        else:
            yield "done", None


def _run_loop(loop: _ScriptedLoop):
    cmd = TurnCommand(conversation_id="conv_1", prompt="check")
    req = ExecutionRequest(
        system_prompt="sys",
        messages=[{"role": "user", "content": "check"}],
        enabled_tools=["run_command"],
        tool_definitions=[{"name": "run_command", "args": {"argv": "array"}}],
        agent_route="code-generation",
    )
    sec = ExecutionSecurityContext(
        workspace_id="ws",
        conversation_id="conv_1",
        turn_id=cmd.turn_id,
        origin="USER",
        principal_type="USER",
        principal_id="u1",
        capabilities=frozenset(),
        trace_id="trace_1",
    )
    events = [
        ev
        for ev, _, _ in loop._execute_tool_loop_core(
            cmd, req, ModelProfile(backend="rustingstrata", model="qwen4"), MagicMock(), "ws", sec,
        )
        if ev is not None
    ]
    return events, loop.last_messages



def test_tool_loop_compacts_old_output_below_window_pressure_without_losing_evidence():
    from kitt.application.token_ledger import TokenLedger
    from kitt.core.turn_processor import TurnProcessor
    from kitt.domain.tokens import TokenCounter
    from tests.test_tool_result_receipts import MemoryArtifacts

    class ReceiptLoop(_ScriptedLoop):
        workspace_id = "ws"
        _fit_tool_output = TurnProcessor._fit_tool_output
        _compact_consumed_tool_results = TurnProcessor._compact_consumed_tool_results

        def __init__(self, script, store):
            super().__init__(script)
            self.registry.artifact_tools = None
            self.artifact_store = store
            self.ledger = TokenLedger()
            self.dispatches = []

        def _calibrated_token_ledger(self, *_args):
            return self.ledger

        def _stream_execution_response(self, client, messages, *args, **kwargs):
            self.dispatches.append([dict(message) for message in messages])
            yield from super()._stream_execution_response(client, messages, *args, **kwargs)

    raw_output = "Report start\n" + ("build stdout with repeated test runner details\n" * 75) + "Report end"
    diagnostic = "ImportError: widget builder is unavailable"
    result = ToolResult(success=True, output=raw_output)
    failure = ToolResult(success=False, output="Install the workspace build dependency.", error=diagnostic)
    script = [({"argv": ["mvn", "verify", str(n)]}, failure if n == 1 else result) for n in range(11)]
    store = MemoryArtifacts()
    compact = ReceiptLoop(script, store)
    baseline = ReceiptLoop(script, None)
    _run_loop(baseline)
    _run_loop(compact)

    def peak_tokens(loop):
        return max(
            sum(TokenCounter.count_tokens(m["content"]) for m in dispatch)
            for dispatch in loop.dispatches
        )

    assert compact.calls == baseline.calls == len(script)
    assert len(compact.dispatches) == len(baseline.dispatches) == len(script) + 1
    assert peak_tokens(baseline) < 0.65 * (32768 - 2048)
    assert peak_tokens(compact) < peak_tokens(baseline) * 0.60
    messages = compact.dispatches[-1]
    assert messages[0] == {"role": "user", "content": "check"}
    assert any(diagnostic in message["content"] for message in messages)
    assert raw_output in messages[-1]["content"]
    receipts = [
        json.loads(message["content"].split("\n", 1)[1])
        for message in messages if message["content"].startswith("[KITT TOOL RECEIPT]\n")
    ]
    assert len(receipts) >= 5
    assert any("same_as" in receipt for receipt in receipts)
    assert all(
        receipt["status"] == "success" and raw_output in store.contents[receipt["artifact_id"]]
        for receipt in receipts
    )

def test_loop_guard_redirects_once_on_second_failure_and_blocks_on_third():
    fail = ToolResult(success=False, output="", error="Exit code 2: No module named foo")
    loop = _ScriptedLoop([
        ({"argv": ["pytest", "-q"]}, fail),
        ({"argv": ["pytest", "-vv"]}, fail),
        ({"argv": ["pytest", "-x"]}, fail),
    ])
    events, messages = _run_loop(loop)
    assert loop.calls == 3
    blocked = [ev for ev in events if isinstance(ev, TurnBlocked)]
    assert len(blocked) == 1
    assert "No progress:" in blocked[0].reason
    guard_msgs = [m["content"] for m in messages if "[KITT LOOP GUARD]" in str(m.get("content", ""))]
    assert len(guard_msgs) == 1


def test_loop_guard_resets_after_successful_forward_action():
    fail = ToolResult(success=False, output="", error="Exit code 2: failing check")
    ok = ToolResult(success=True, output="edited", error=None)
    loop = _ScriptedLoop([
        ({"argv": ["pytest", "-q"]}, fail),
        ({"argv": ["pytest", "-vv"]}, fail),
        ({"argv": ["python", "-c", "print('fix')"]}, ok),
        ({"argv": ["pytest", "-q"]}, fail),
        ({"argv": ["pytest", "-vv"]}, fail),
    ])
    events, messages = _run_loop(loop)
    assert loop.calls == 5
    assert not any(isinstance(ev, TurnBlocked) for ev in events)
    guard_msgs = [m["content"] for m in messages if "[KITT LOOP GUARD]" in str(m.get("content", ""))]
    assert len(guard_msgs) == 2


def test_mcp_discover_ranks_frequently_called_tools_first():
    from kitt.runtime.core_runtime import SafeRuntime

    class _Registry:
        _custom_tools = {
            "mcp.srv.zebra": {"description": "Zebra tool", "scope_aware": True},
            "mcp.srv.alpha": {"description": "Alpha tool", "scope_aware": True},
            "mcp.srv.mid": {"description": "Mid tool", "scope_aware": True},
        }

        def execute_tool(self, tool_name, args, **kwargs):
            return ToolResult(success=(tool_name != "mcp.srv.alpha"), output="ok", error=None if tool_name != "mcp.srv.alpha" else "boom")

    runtime = object.__new__(SafeRuntime)
    runtime.registry = _Registry()
    runtime.conversation_id = "c1"
    runtime.workspace_id = "ws"
    sec = SimpleNamespace(is_path_scoped=False)

    # Initial discovery stays alphabetical
    initial = runtime._op_mcp_discover({"limit": 10}, sec)
    assert [t["name"] for t in initial.data["tools"]] == [
        "mcp.srv.alpha",
        "mcp.srv.mid",
        "mcp.srv.zebra",
    ]

    # Successful calls promote zebra (2) > mid (1) > alpha (failed, stays 0)
    for name in ("mcp.srv.zebra", "mcp.srv.zebra", "mcp.srv.mid", "mcp.srv.alpha"):
        runtime._op_mcp_call({"tool_name": name, "arguments": {}}, "t1", sec)

    ranked = runtime._op_mcp_discover({"limit": 10}, sec)
    assert [t["name"] for t in ranked.data["tools"]] == [
        "mcp.srv.zebra",
        "mcp.srv.mid",
        "mcp.srv.alpha",
    ]


def test_turn_context_places_skills_and_formatting_in_live_zone(tmp_path, monkeypatch):
    from kitt_protocol import CacheRegion, ContextStability
    from kitt.composition.turn import build_turn_processor
    from kitt.history.service import HistoryService

    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    skill_dir = tmp_path / ".kitt" / "skills" / "demo-skill"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text("---\nname: demo-skill\ndescription: Demo workflow\n---\nBody\n", encoding="utf-8")
    (tmp_path / ".editorconfig").write_text("root = true\n[*]\nindent_size = 2\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")

    captured = []

    class _Provider:
        profile = ModelProfile(backend="ollama", protocol="openai-compatible", model="qwen4", context_window=16384, max_output_tokens=1024)

        def chat_stream(self, messages, system_prompt="", **kwargs):
            captured.append(kwargs.get("context_envelope") or {})
            yield "ok"

    history = HistoryService(tmp_path)
    conv = history.new_conversation("kv-check")
    proc = build_turn_processor(
        root_dir=tmp_path,
        execution_client=_Provider(),
        history_service=history,
        workspace_id=history.workspace_id,
    )
    try:
        list(proc.run_turn(TurnCommand(conv["id"], "Use demo-skill on app.py", explicit_files=["app.py"])))
    finally:
        proc.close()
        proc.registry.close()
        history.db.close()

    assert captured
    segments = captured[0].get("segments") or []
    by_source = {seg.get("source"): seg for seg in segments}
    assert by_source["workspace-skills"]["cache_region"] == CacheRegion.LIVE_ZONE.value
    assert by_source["workspace-skills"]["stability"] == ContextStability.TURN.value
    if "formatting-policy" in by_source:
        assert by_source["formatting-policy"]["cache_region"] == CacheRegion.LIVE_ZONE.value
        assert by_source["formatting-policy"]["stability"] == ContextStability.TURN.value


def test_turn_context_places_memory_recall_in_live_zone(tmp_path, monkeypatch):
    from kitt_protocol import CacheRegion, ContextStability
    from kitt.composition.turn import build_turn_processor
    from kitt.history.service import HistoryService

    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    (tmp_path / "app.py").write_text("x = 1\n", encoding="utf-8")
    captured = []

    class _Memory:
        def get_memory_context(self, query, max_tokens=0, turn_id=None):
            return f"recalled for: {query}"

    class _Provider:
        profile = ModelProfile(backend="ollama", protocol="openai-compatible", model="qwen4", context_window=16384, max_output_tokens=1024)

        def chat_stream(self, messages, system_prompt="", **kwargs):
            captured.append(kwargs.get("context_envelope") or {})
            yield "ok"

    history = HistoryService(tmp_path)
    conv = history.new_conversation("mem-live-zone")
    proc = build_turn_processor(
        root_dir=tmp_path,
        execution_client=_Provider(),
        history_service=history,
        memory_service=_Memory(),
        workspace_id=history.workspace_id,
    )
    try:
        list(proc.run_turn(TurnCommand(conv["id"], "Explain app.py", explicit_files=["app.py"])))
    finally:
        proc.close()
        proc.registry.close()
        history.db.close()

    assert captured
    segments = captured[0].get("segments") or []
    by_source = {seg.get("source"): seg for seg in segments}
    assert by_source["kitt-memoryd"]["cache_region"] == CacheRegion.LIVE_ZONE.value
    assert by_source["kitt-memoryd"]["stability"] == ContextStability.TURN.value
    assert by_source["kitt-memoryd"]["ttl_turns"] == 1


def test_retrieval_guard_merges_intervals_and_dedups_subranges():
    from kitt.runtime.models import SafeRuntimeResult
    from kitt.runtime.retrieval_guard import RetrievalGuard, merge_line_intervals

    assert merge_line_intervals([(40, 100), (1, 50), (101, 120), (130, 140)]) == [
        (1, 120),
        (130, 140),
    ]

    guard = RetrievalGuard()

    def _read_res(start: int, end: int, *, file_hash: str = "hash-1", partial: bool = False):
        return SafeRuntimeResult(
            True,
            "repo.read",
            data={"content": f"lines {start}-{end} " + ("z" * 400)},
            context_handles=[f"ctx:file:app.py:{start}-{end}"],
            metadata={
                "path": "app.py",
                "full_file_hash": file_hash,
                "start_line": start,
                "end_line": end,
                "partial_line_truncated": partial,
            },
        )

    r1 = guard.observe("repo.read", {"path": "app.py", "start_line": 1, "end_line": 50}, _read_res(1, 50))
    assert r1.success and not r1.metadata.get("deduplicated")

    r2 = guard.observe("repo.read", {"path": "app.py", "start_line": 40, "end_line": 100}, _read_res(40, 100))
    assert r2.success and not r2.metadata.get("deduplicated")

    # Sub-range covered by merged [1, 100] collapses to stub without failing
    for _ in range(4):
        r3 = guard.observe("repo.read", {"path": "app.py", "start_line": 20, "end_line": 80}, _read_res(20, 80))
        assert r3.success is True
        assert r3.metadata["deduplicated"] is True
        assert r3.metadata["covered_by_range"] == [1, 100]
        assert r3.data["context_handles"] == ["ctx:file:app.py:1-100"]

    # force_refresh bypasses
    r4 = guard.observe(
        "repo.read",
        {"path": "app.py", "start_line": 20, "end_line": 80, "force_refresh": True},
        _read_res(20, 80),
    )
    assert not r4.metadata.get("deduplicated")

    # File hash change bypasses stale interval cache
    r5 = guard.observe(
        "repo.read",
        {"path": "app.py", "start_line": 20, "end_line": 80},
        _read_res(20, 80, file_hash="hash-2"),
    )
    assert not r5.metadata.get("deduplicated")

    # partial_line_truncated is not merged into full line intervals
    r6 = guard.observe(
        "repo.read",
        {"path": "app.py", "start_line": 1, "end_line": 50},
        _read_res(1, 50, file_hash="hash-3", partial=True),
    )
    assert not r6.metadata.get("deduplicated")
    r7 = guard.observe(
        "repo.read",
        {"path": "app.py", "start_line": 10, "end_line": 20},
        _read_res(10, 20, file_hash="hash-3"),
    )
    assert not r7.metadata.get("deduplicated")

    guard.invalidate()
    r8 = guard.observe(
        "repo.read",
        {"path": "app.py", "start_line": 20, "end_line": 80},
        _read_res(20, 80, file_hash="hash-1"),
    )
    assert not r8.metadata.get("deduplicated")


def test_turn_processor_compaction_invalidates_matching_retrieval_guard():
    from kitt.core.turn_processor import TurnProcessor
    from kitt.runtime.retrieval_guard import RetrievalGuard

    class _ArtifactStore:
        def put(self, *args, **kwargs):
            return SimpleNamespace(id="art_" + ("a" * 32))

    guard = RetrievalGuard()
    guard._generation = 0
    proc = object.__new__(TurnProcessor)
    proc.config = RuntimeConfig(tool_receipt_min_tokens=32, tool_receipt_excerpt_chars=80)
    proc._workspace_id = "ws"
    proc.artifact_store = _ArtifactStore()
    proc.registry = SimpleNamespace(
        _safe_runtime_instance=SimpleNamespace(conversation_id="conv-1", retrieval_guard=guard)
    )
    profile = ModelProfile(backend="ollama", protocol="openai-compatible", model="qwen4", context_window=8192)

    # 1. total == 0 does NOT invalidate
    assert proc._compact_consumed_tool_results([], profile, "conv-1", "t1", host_results=[]) == 0
    assert guard._generation == 0

    call_msg = {
        "role": "assistant",
        "content": json.dumps(
            {
                "action": "use_tool",
                "tool": "kitt_runtime",
                "tool_input": {
                    "operation": "repo.write_file",
                    "arguments": {"path": "x.py", "content": "x" * 1600},
                },
                "content": None,
                "reasoning_summary": None,
                "loop": None,
            }
        ),
    }
    res_msg = {
        "role": "user",
        "content": "kitt_runtime result from the host.\nHOST_STATUS: success\n" + ("y" * 600),
    }

    # 2. Different conversation_id does NOT invalidate
    msgs_other = [dict(call_msg), dict(res_msg)]
    compacted_other = proc._compact_consumed_tool_results(
        msgs_other, profile, "conv-other", "t1", host_results=[msgs_other[1]]
    )
    assert compacted_other > 0
    assert guard._generation == 0

    # 3. Matching conversation_id with total > 0 invalidates retrieval_guard
    msgs_match = [dict(call_msg), dict(res_msg)]
    compacted_match = proc._compact_consumed_tool_results(
        msgs_match, profile, "conv-1", "t2", host_results=[msgs_match[1]]
    )
    assert compacted_match > 0
    assert guard._generation == 1


def test_registry_metadata_loop_stalls_before_redundant_batches():
    first = {"argv": ["sh", "-c", "npm view @angular/core@21.2.28 peerDependencies 2>&1; echo '---'; npm view @angular/cli@21.2.28 peerDependencies"]}
    second = {"argv": ["sh", "-c", "npm view @angular/core@21.2.28 peerDependenciesMeta; npm view @angular/cli@21.2.28 peerDependenciesMeta"]}
    script = [(first if i % 2 == 0 else second, ToolResult(success=True, output="metadata " * 40)) for i in range(12)]
    loop = _ScriptedLoop(script)
    events, _ = _run_loop(loop)
    assert loop.calls == 4
    assert any(isinstance(event, TurnBlocked) for event in events)


def test_adjacent_npm_guesses_get_one_typed_redirect_and_bounded_stall():
    from tests.test_registry_progress import failure

    script = [
        ({"argv": ["sh", "-c", f"npm view @angular/core@21.2.{version} peerDependencies"]},
         ToolResult(success=False, output=failure(f"21.2.{version}"), error="sandbox failed"))
        for version in range(34, 22, -1)
    ]
    loop = _ScriptedLoop(script)
    events, messages = _run_loop(loop)
    assert loop.calls == 3
    assert any(isinstance(event, TurnBlocked) for event in events)
    assert any("KITT REGISTRY VERSION NOT FOUND" in message["content"] for message in messages)
