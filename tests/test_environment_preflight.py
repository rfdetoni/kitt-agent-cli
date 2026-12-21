from __future__ import annotations

from types import SimpleNamespace
import json
import time

from kitt.core.turn_command import TurnCommand
from kitt.core.turn_context import TurnContextMixin
from kitt.core.turn_tool_helpers import _is_environment_discovery
from kitt.domain.shell_facade import is_readonly_shell_script, readonly_shell_progress_key
from kitt.domain.tokens import TokenCounter
from kitt.history.database import HistoryDatabase
from kitt.security.capabilities import CAP_REPO_READ
from kitt.tools import environment_preflight as preflight


def test_snapshot_reused_across_sessions_and_only_changed_project_reprobed(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project/>")
    (tmp_path / "package.json").write_text("{}")
    (tmp_path / "package-lock.json").write_text('{"version":"1"}')
    called = []
    monkeypatch.setattr(preflight, "_version", lambda name, _: called.append(name) or "17.0.1")
    monkeypatch.setattr(preflight, "_system_binary", lambda *_: None)
    db = HistoryDatabase(root_dir=str(tmp_path), in_memory=True)
    try:
        state = preflight.workspace_preflight_state(db, "ws", enabled=True)
        engine = preflight.EnvironmentPreflight(tmp_path, state=state)
        first = engine.snapshot()
        assert set(called) == {"java", "mvn", "node", "npm", "bwrap"}
        assert first.facts["build_tools"] == "maven,node"
        assert first.facts["maven_cache"] == "empty_or_inaccessible"
        assert not first.cache_hit
        assert first.duration_ms < 3000
        called.clear()

        preflight._CACHE.clear()  # different process/session, existing durable state
        repeated = preflight.EnvironmentPreflight(tmp_path, state=state).snapshot()
        assert repeated.cache_hit and not called
        assert repeated.context_segment() == first.context_segment()
        assert TokenCounter.count_tokens("[CTX:ENV]\n" + repeated.context_segment()) <= 300

        (tmp_path / "package-lock.json").write_text('{"version":"2"}')
        updated = engine.snapshot()
        assert not updated.cache_hit
        assert set(called) == {"node", "npm"}
        assert updated.facts["java"] == "17.0.1"

        called.clear()
        expired = preflight.EnvironmentPreflight(tmp_path, state=state, ttl_seconds=0).snapshot()
        assert not expired.cache_hit
        assert set(called) == {"java", "mvn", "node", "npm", "bwrap"}

        (tmp_path / "package.json").unlink()
        (tmp_path / "package-lock.json").unlink()
        assert engine.snapshot().facts["build_tools"] == "maven"
        (tmp_path / "pom.xml").write_text("<project><!-- changed --></project>")
        engine.snapshot()
        called.clear()
        preflight._CACHE.clear()
        assert engine.snapshot().cache_hit and not called
    finally:
        db.close()


def test_manifest_symlink_and_git_worktree_pointer_are_not_followed(tmp_path):
    outer = tmp_path / "outside"
    outer.mkdir()
    (outer / "pom.xml").write_text("<project/>")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "pom.xml").symlink_to(outer / "pom.xml")
    (workspace / ".git").write_text(f"gitdir: {outer}")
    snapshot = preflight.EnvironmentPreflight(workspace).snapshot()
    assert snapshot.facts == {}


def test_context_hook_uses_read_scope_and_emits_bounded_latency(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project/>")
    (tmp_path / "application.properties").write_text(
        "spring.datasource.url=jdbc:postgresql://private.example/db\n"
        "spring.datasource.password=sensitive-secret\n"
    )
    monkeypatch.setattr(preflight, "_version", lambda *_: "17.0.21")
    monkeypatch.setattr(preflight, "_system_binary", lambda *_: None)

    class Context(TurnContextMixin):
        root_path = tmp_path
        registry = SimpleNamespace(process_runner=object())
        config = SimpleNamespace(persistence_enabled=False)
        phases = []

        def _record_latency(self, *args, **kwargs):
            self.phases.append((args, kwargs["detail"]))

    component = Context()
    task = SimpleNamespace(paths=["pom.xml"], symbols=[], intent="IMPLEMENT")
    unrestricted = SimpleNamespace(capabilities={CAP_REPO_READ}, path_scope=None)
    first = component._workspace_environment_context(
        TurnCommand("one", "Compile", security_context=unrestricted), task, "ws",
    )
    second = component._workspace_environment_context(
        TurnCommand("two", "Compile", security_context=unrestricted), task, "ws",
    )
    assert first == second
    assert json.loads(first)["java"] == "17.0.21"
    assert "configuration_detected" in first
    assert "private.example" not in first and "sensitive-secret" not in first
    assert component.phases[-1][1]["cache_hit"] is True
    assert component.phases[-1][1]["rounds_saved_basis"].startswith("estimated")
    scoped = SimpleNamespace(capabilities={CAP_REPO_READ}, path_scope={"src"})
    assert not component._workspace_environment_context(
        TurnCommand("two", "Compile", security_context=scoped), task, "ws",
    )


def test_git_probe_uses_isolated_fixed_arguments(tmp_path, monkeypatch):
    (tmp_path / ".git").mkdir()
    monkeypatch.setattr(preflight, "_system_binary", lambda *_: "/usr/bin/git")
    calls = []

    def run(argv, **kwargs):
        calls.append((argv, kwargs))
        return SimpleNamespace(returncode=1, timed_out=False, cancelled=False)

    assert preflight._git_state(tmp_path, SimpleNamespace(run=run)) == "staged_changes"
    argv, args = calls[0]
    assert argv[:3] == ["/usr/bin/git", "-c", "core.fsmonitor=false"]
    assert {"--cached", "--no-ext-diff", "--no-textconv"}.issubset(argv)
    assert "status" not in argv
    assert args["require_strong_sandbox"] and args["sandbox_profile"] == "workspace-write"


def test_preflight_returns_partial_snapshot_on_bounded_probe_wait(tmp_path, monkeypatch):
    (tmp_path / "pom.xml").write_text("<project/>")
    monkeypatch.setattr(preflight, "_FOREGROUND_BUDGET", 0.01)
    monkeypatch.setattr(preflight, "_version", lambda *_: (time.sleep(0.18), "17.0.21")[1])
    started = time.monotonic()
    snapshot = preflight.EnvironmentPreflight(tmp_path).snapshot()
    assert time.monotonic() - started < 0.15
    assert snapshot.facts["java"] == "unavailable"


def test_environment_discovery_does_not_change_shell_authority():
    script = "java -version 2>&1; mvn --version; ls -la; pg_isready -q"
    args = {"operation": "process.run", "arguments": {"argv": ["sh", "-c", script]}}
    assert _is_environment_discovery("process.run", args)
    assert readonly_shell_progress_key(script) is None
    assert not is_readonly_shell_script(script)
    assert _is_environment_discovery("project.probe_env", {})
    assert _is_environment_discovery("process.run", {"arguments": {"argv": ["cat", "pom.xml"]}})
    assert not _is_environment_discovery("process.run", {
        "arguments": {"argv": ["sh", "-c", script + "; mvn compile"]}
    })


def test_turn_dispatch_gets_preflight_as_live_context_not_model_work(tmp_path, monkeypatch):
    from kitt.composition.turn import build_turn_processor
    from kitt.core.runtime_config import RuntimeConfig
    from kitt.core.turn_events import TurnCompleted
    from kitt.domain.entities import ModelProfile

    (tmp_path / "pom.xml").write_text("<project/>")
    calls = []

    class Client:
        profile = ModelProfile(
            backend="freellmapi", protocol="openai-compatible",
            model="auto", context_window=32768,
        )

        def chat_stream(self, messages, **kwargs):
            calls.append((list(messages), kwargs.get("system_prompt")))
            yield "Compile the project with Maven."

    probes = []
    monkeypatch.setattr(preflight, "_version", lambda name, _: probes.append(name) or "17.0.21")
    monkeypatch.setattr(preflight, "_system_binary", lambda *_: None)
    processor = build_turn_processor(
        root_dir=str(tmp_path), execution_client=Client(),
        config=RuntimeConfig(history_enabled=False, persistence_enabled=False, semantic_mode="local"),
    )
    try:
        for conversation in ("first", "second"):
            events = list(processor.run_turn(TurnCommand(
                conversation, "Plan compiling the project in pom.xml.",
                mode="plan", explicit_files={"pom.xml"}, no_history=True,
            )))
            assert isinstance(events[-1], TurnCompleted)

        assert len(calls) == 2  # one actual model request per turn, no probe turn
        assert set(probes) == {"java", "mvn", "bwrap"} and len(probes) == 3
        live_snapshots = []
        for messages, system in calls:
            assert "[CTX:ENV]" not in (system or "")
            live_snapshots.append(next(
                message["content"].split("[CTX:ENV]\n", 1)[1].splitlines()[0]
                for message in messages if "[CTX:ENV]\n" in message["content"]
            ))
        assert live_snapshots[0] == live_snapshots[1]
    finally:
        processor.close()
        processor.registry.close()
