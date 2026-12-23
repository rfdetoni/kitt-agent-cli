import pytest

from kitt.artifacts.store import ArtifactStore
from kitt.harness.refiner import HarnessRefiner
from kitt.harness.repository import HarnessRepository
from kitt.learn.service import LearnService
from tests.test_event_ledger_replay import _ledger


def test_offline_probe_composes_only_verified_cheaper_revision_and_undoes(tmp_path):
    db, _, conversation = _ledger(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conversation,)).fetchone()[0]
    repo = HarnessRepository(db)
    original = repo.add("SKILL", "WORKSPACE", "answer", "Be concise. " * 100, "user", workspace)
    calls = []

    class Client:
        def chat(self, messages, **kwargs):
            calls.append((messages, kwargs))
            return "42"

    try:
        service = LearnService(tmp_path, db, workspace)
        result = service.probe(Client(), ArtifactStore(str(tmp_path), db),
            {"name": "answer", "task": "Return 42", "expected": "42", "candidate": "Be concise.", "recursion_budget": 0})
        assert result["state"] == "OUTCOME_SUPPORTED"
        assert len(calls) == result["model_calls"] == 2
        assert all(kwargs["route"] == "learn" and kwargs["loop_action_budget"] == 0 for _, kwargs in calls)
        assert result["arms"][1]["input_tokens"] < result["arms"][0]["input_tokens"]
        assert any(entry.content == "Be concise." for entry in repo.active(workspace, None))
        HarnessRefiner(repo).rollback(result["refinement_id"], workspace_id=workspace)
        assert any(entry.id == original.id for entry in repo.active(workspace, None))
    finally:
        db.close()


def test_invalid_outcome_never_changes_skill_and_recursion_is_rejected(tmp_path):
    db, _, conversation = _ledger(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conversation,)).fetchone()[0]
    repo = HarnessRepository(db)
    original = repo.add("SKILL", "WORKSPACE", "answer", "Long guidance. " * 100, "user", workspace)
    service = LearnService(tmp_path, db, workspace)
    manifest = {"name": "answer", "task": "Return 42", "expected": "42", "candidate": "short", "recursion_budget": 0}

    class Client:
        def chat(self, *args, **kwargs):
            with pytest.raises(RuntimeError, match="recursion"):
                service.probe(self, ArtifactStore(str(tmp_path), db), manifest)
            return "wrong"

    try:
        result = service.probe(Client(), ArtifactStore(str(tmp_path), db), manifest)
        assert result["state"] == "UNOBSERVED" and result["refinement_id"] is None
        assert any(entry.id == original.id for entry in repo.active(workspace, None))
        with pytest.raises(ValueError):
            service.probe(Client(), None, {**manifest, "recursion_budget": 1})
        with pytest.raises(ValueError):
            service.probe(Client(), None, {**manifest, "recursion_budget": False})

        class RetryingClient:
            def chat(self, *args, **kwargs):
                kwargs["attempt_callback"](0)
                kwargs["attempt_callback"](1)
                pytest.fail("Retry must be refused before a second transport attempt")

        with pytest.raises(RuntimeError, match="retry budget"):
            service.probe(RetryingClient(), ArtifactStore(str(tmp_path), db), manifest)
        assert not service._probe_lock.locked()
    finally:
        db.close()


@pytest.mark.parametrize("same_fixture", [True, False])
def test_coding_probe_uses_two_identical_fixtures_and_records_guardrail(tmp_path, same_fixture):
    db, _, conversation = _ledger(tmp_path)
    with db.get_connection() as conn:
        workspace = conn.execute("SELECT workspace_id FROM conversations WHERE id=?", (conversation,)).fetchone()[0]
    repo = HarnessRepository(db)
    repo.add("SKILL", "WORKSPACE", "coding", "Verbose guidance. " * 100, "user", workspace)
    fixture = {"calc.py": "broken", "test_calc.py": "fixed guardrail"}
    calls = []
    def trial(client, files, task, guidance):
        calls.append((dict(files), task, guidance))
        return {"input_tokens": len(guidance), "model_calls": 2, "validation_ok": True,
                "fixture_sha256": "same" if same_fixture else str(len(calls))}
    try:
        service = LearnService(tmp_path, db, workspace)
        result = service.probe(None, ArtifactStore(str(tmp_path), db),
            {"name": "coding", "task": "Fix calc", "candidate": "short", "fixture": fixture,
             "recursion_budget": 0}, coding_trial=trial)
        assert result["state"] == ("OUTCOME_SUPPORTED" if same_fixture else "UNOBSERVED")
        assert result["model_calls"] == 4
        assert calls[0][:2] == calls[1][:2] == (fixture, "Fix calc")
        if same_fixture:
            HarnessRefiner(repo).rollback(result["refinement_id"], workspace_id=workspace)
        else:
            assert result["refinement_id"] is None
        assert any(entry.content.startswith("Verbose guidance.") for entry in repo.active(workspace, None))
    finally:
        db.close()


@pytest.mark.parametrize("path", ["../escape.py", "/tmp/escape.py", "a/../escape.py", ".git/evil.py", "a\\evil.py"])
def test_coding_fixture_rejects_unsafe_paths_before_any_model_call(tmp_path, monkeypatch, path):
    from types import SimpleNamespace
    from kitt.composition.learn import run_coding_trial
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    client = SimpleNamespace(retry_policy=SimpleNamespace(config=SimpleNamespace(max_retries=0)))
    with pytest.raises((ValueError, PermissionError)):
        run_coding_trial(client, {path: "broken", "test_calc.py": "test"}, "Fix", "short")


@pytest.mark.parametrize("tamper_tests", [False, True])
def test_coding_trial_executes_real_turn_and_verifies_unchanged_tests(tmp_path, monkeypatch, tamper_tests):
    import json
    from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
    from kitt.composition.learn import run_coding_trial
    from kitt.domain.entities import ModelProfile
    from kitt.security.execution_sandbox import ExecutionSandbox
    if not ExecutionSandbox(tmp_path).is_strong_available("workspace-write"):
        pytest.skip("Real OS sandbox integration; fail-closed is covered separately")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    class Client:
        profile = ModelProfile(backend="local", protocol="openai-compatible", model="fixture", supports_tools=True)
        retry_policy = RetryPolicy(RetryConfig(max_retries=0))
        calls = 0
        def chat_stream(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield '<kitt-tool>' + json.dumps({"name": "kitt_runtime", "arguments": {
                    "operation": "repo.write_file", "arguments": {
                        "path": "test_calc.py" if tamper_tests else "calc.py",
                        "content": "def add(a,b): return a+b\n"}}}) + '</kitt-tool>'
            else:
                yield "Fixed."
    result = run_coding_trial(Client(), {
        "calc.py": "def add(a,b): return a-b\n",
        "test_calc.py": "import unittest\nfrom calc import add\nclass Tests(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n",
    }, "Fix calc.py", "Read and fix the arithmetic.")
    assert result["validation_ok"] is (not tamper_tests), json.dumps(result)
    assert result["model_calls"] == 2
    assert result["duration_ms"] >= 0
    assert result["measured_prompt_tokens"] is None and result["measured_cached_tokens"] is None
    assert result["policy_violations"] == 0
    assert result["action_metrics"]["write_valid"] == 1
    assert result["execution_budget"]["budget"]["max_model_calls"] == 6
    assert result["initial_validation"]["returncode"] != 0
    if tamper_tests:
        assert not result["unchanged_tests"] and result["validation"] is None
    else:
        assert result["validation"]["returncode"] == 0
        assert result["validation"]["sandbox_strong"]
        assert result["unchanged_tests"] and result["unchanged_layout"]
    assert not list((tmp_path / "private" / "workspaces").iterdir())


def test_coding_trial_stops_transport_at_model_call_budget(tmp_path, monkeypatch):
    import json
    from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
    from kitt.composition.learn import run_coding_trial
    from kitt.domain.entities import ModelProfile
    from kitt.security.execution_sandbox import ExecutionSandbox
    if not ExecutionSandbox(tmp_path).is_strong_available("workspace-write"):
        pytest.skip("Real OS sandbox integration; fail-closed is covered separately")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))

    class Client:
        profile = ModelProfile(backend="local", protocol="openai-compatible", model="fixture", supports_tools=True)
        retry_policy = RetryPolicy(RetryConfig(max_retries=0))
        calls = 0

        def chat_stream(self, messages, **kwargs):
            self.calls += 1
            yield '<kitt-tool>' + json.dumps({"name": "kitt_runtime", "arguments": {
                "operation": "repo.write_file", "arguments": {"path": "calc.py",
                    "content": f"def add(a,b): return a-b\n# attempt {self.calls}\n"}}}) + '</kitt-tool>'

    client = Client()
    result = run_coding_trial(client, {
        "calc.py": "def add(a,b): return a-b\n",
        "test_calc.py": "import unittest\nfrom calc import add\nclass Tests(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n",
    }, "Fix calc.py", "Read the sources.")
    assert client.calls == 6
    assert client.calls == result["model_calls"]
    assert result["terminal_event"] == "TurnBlocked"
    assert not result["validation_ok"]


def test_coding_trial_refuses_ineligible_profile_before_transport(tmp_path, monkeypatch):
    from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
    from kitt.composition.learn import run_coding_trial
    from kitt.domain.entities import ModelProfile
    from kitt.security.execution_sandbox import ExecutionSandbox

    if not ExecutionSandbox(tmp_path).is_strong_available("workspace-write"):
        pytest.skip("Real OS sandbox integration; fail-closed is covered separately")
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))

    class Client:
        profile = ModelProfile(backend="local", protocol="openai-compatible", model="fixture")
        retry_policy = RetryPolicy(RetryConfig(max_retries=0))

        def chat_stream(self, messages, **kwargs):
            raise AssertionError("ineligible profile must not reach transport")

    result = run_coding_trial(Client(), {
        "calc.py": "def add(a,b): return a-b\n",
        "test_calc.py": "import unittest\nfrom calc import add\nclass Tests(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n",
    }, "Fix calc.py", "Read and fix the arithmetic.")
    assert result["model_calls"] == 0
    assert result["terminal_event"] == "TurnBlocked"
    assert result["terminal_error"] == "profile 'execute' lacks required tool support"


def test_coding_probe_refuses_missing_strong_sandbox_before_model_calls(tmp_path, monkeypatch):
    from types import SimpleNamespace
    from kitt.composition.learn import run_coding_trial
    from kitt.domain.entities import ModelProfile
    from kitt.security.execution_sandbox import ExecutionSandbox
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))
    monkeypatch.setattr(ExecutionSandbox, "is_strong_available", lambda *args: False)
    client = SimpleNamespace(profile=ModelProfile(backend="local", model="fixture"),
        retry_policy=SimpleNamespace(config=SimpleNamespace(max_retries=0)))
    with pytest.raises(RuntimeError, match="strong OS sandbox"):
        run_coding_trial(client, {"calc.py": "broken", "test_calc.py": "test"}, "Fix", "short")
    assert not list((tmp_path / "private" / "workspaces").iterdir())


@pytest.mark.parametrize("first_action,expected_feedback,expected_runs", [
    ("cat > calc.py <<'EOF'\ndef add(a,b): return 0\nEOF", "AssertionError", 2),
    ("cat calc.py", "AssertionError", 1),
    ("rm calc.py", "fixture layout changed", 1),
])
def test_coding_trial_can_correct_failed_completion_within_original_budget(
        tmp_path, monkeypatch, first_action, expected_feedback, expected_runs):
    import json
    from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
    from kitt.composition.learn import run_coding_trial
    from kitt.domain.entities import ModelProfile
    from kitt.domain.providers import ShellResponse
    from kitt.security.execution_sandbox import ExecutionSandbox, SandboxPlan
    from pathlib import Path
    from kitt.tools.process_runner import ProcessRunner, ProcessResult

    # Deterministic sandbox result double: no real command executes in this
    # test, which isolates the host feedback and original budget accounting.
    monkeypatch.setattr(ExecutionSandbox, "is_strong_available", lambda *args: True)
    monkeypatch.setattr(ExecutionSandbox, "plan", lambda self, argv, cwd, **kw:
                        SandboxPlan(list(argv), kw.get("profile", "workspace-write"),
                                    "test", True, True, cwd))

    real_run = ProcessRunner.run

    def run_fixture(self, argv, **kwargs):
        if argv[:2] == ["sh", "-c"]:
            kwargs.update(sandbox_profile="full-access", require_strong_sandbox=False,
                          prefer_docker_toolchain=False)
            return real_run(self, argv, **kwargs)
        assert argv[-4:] == ["-m", "unittest", "discover", "-v"]
        assert kwargs["require_strong_sandbox"] is True
        correct = "return a+b" in (Path(kwargs["cwd"]) / "calc.py").read_text()
        stderr = ("Ran 1 test in 0.001s\nOK" if correct else
                  "AssertionError: expected 5\nRan 1 test in 0.001s\nFAILED")
        return ProcessResult(argv, 0 if correct else 1, "", stderr, 1.0, sandbox_strong=True)

    monkeypatch.setattr(ProcessRunner, "run", run_fixture)
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "private"))

    class Client:
        profile = ModelProfile(backend="rustingstrata", model="fixture", supports_grammar=True,
                               supports_json=True, wire_format="shell", context_window=16384)
        retry_policy = RetryPolicy(RetryConfig(max_retries=0))
        calls = 0

        def chat_stream(self, messages, **kwargs):
            self.calls += 1
            if self.calls == 1:
                yield ShellResponse(json.dumps({"type": "shell", "content": first_action}))
            elif self.calls == 2:
                yield ShellResponse(json.dumps({"type": "final", "content": "Done."}))
            elif self.calls == 3:
                assert expected_feedback in str(messages)
                required_type = kwargs.get("request_metadata", {}).get("shell_response_type")
                if first_action.startswith("rm "):
                    assert required_type == "shell"
                    yield ShellResponse(json.dumps({"type": "shell", "content": "cat > calc.py <<'EOF'\ndef add(a,b): return a+b\nEOF"}))
                else:
                    assert required_type == "replace"
                    yield ShellResponse(json.dumps({"type": "replace", "content": "def add(a,b): return a+b\n"}))
            else:
                yield ShellResponse(json.dumps({"type": "final", "content": "Verified."}))

    result = run_coding_trial(Client(), {
        "calc.py": "def add(a,b): return a-b\n",
        "test_contract.py": "import unittest\nfrom calc import add\nclass Tests(unittest.TestCase):\n def test_add(self): self.assertEqual(add(2,3),5)\n",
    }, "Fix calc.py", "Read and fix arithmetic.", verify_before_final=True)
    assert result["validation_ok"], result
    assert result["completion_validation_runs"] == expected_runs
    assert result["completion_checks"] == 2
    assert result["model_calls"] == 4
    assert result["unchanged_tests"] and result["unchanged_layout"]


def test_coding_trial_tool_observations_capture_timeout_without_payloads():
    from kitt.composition.learn import _coding_tool_observations
    from kitt.core.turn_events import ToolCompleted, ToolStarted

    events = [
        (ToolStarted(tool_name="kitt_runtime", call_id="a",
                     args={"operation": "process.run", "arguments": {"argv": ["secret"]}}), 12.0),
        (ToolCompleted(tool_name="kitt_runtime", call_id="a", success=False,
                       metadata={"timed_out": True, "returncode": -1}, error="secret"), 120012.0),
        (ToolStarted(tool_name="kitt_runtime", call_id="b", args={"operation": "repo.read"}), 120013.0),
        (ToolCompleted(tool_name="kitt_runtime", call_id="b", success=True), 120015.0),
        (ToolStarted(tool_name="secret", call_id="c"), 120016.0),
    ]
    assert _coding_tool_observations(events, 120017.0) == [
        {"operation": "process.run", "status": "timeout", "wall_ms": 120000.0, "returncode": -1},
        {"operation": "repo.read", "status": "ok", "wall_ms": 2.0, "returncode": None},
        {"operation": "other", "status": "incomplete", "wall_ms": 1.0, "returncode": None},
    ]
