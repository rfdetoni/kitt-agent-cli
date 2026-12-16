import json
from unittest.mock import patch

import pytest

from kitt.core.autonomy_policy import AutonomyPolicy
from kitt.domain.shell_facade import SPEC, ShellFacadeError, parse_shell_action, shell_grammar
from kitt.runtime.safe_runtime import SafeRuntime
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_WRITE
from kitt.tools.registry import ToolRegistry
from kitt.tools.process_runner import ProcessRunner
from tests.test_constrained_decoding import _Gbnf


@pytest.mark.parametrize("body", ["", "hello\n", "é\r\n", "; rm -rf /\n$(whoami)\n`id`\n",
                                      "E\nEO\nEOFX\nEOF \nEOF\rX\n"])
@pytest.mark.parametrize("newline", ["\n", "\r\n"])
def test_write_envelope_preserves_literal_body_and_matches_grammar(body, newline):
    raw = "cat > 'a b.txt' <<'EOF'" + newline + body + "EOF" + newline
    action = parse_shell_action(raw)
    assert action.operation == "process.run"
    assert action.arguments == {"argv": ["sh", "-c", raw], "shell_session": True}
    assert _Gbnf(shell_grammar()).match(json.dumps({"type": "shell", "content": raw}))


@pytest.mark.parametrize("raw", [
    "cat > a <<'EOF'\n\ud800\nEOF",
    "cat > a <<'EOF'\n" + "x" * SPEC.max_input_bytes + "\nEOF",
    "cat > a <<'EOF'\nhello\x00world\nEOF",
])
def test_write_rejects_invalid_envelopes_and_both_byte_limits(raw):
    with pytest.raises(ShellFacadeError):
        parse_shell_action(raw)
    assert not _Gbnf(shell_grammar()).match("cat > a <<'EOF'\nhello\x00world\nEOF")


def test_write_keeps_capability_approval_single_use_and_containment(tmp_path):
    registry = ToolRegistry(root_dir=str(tmp_path))
    registry.policy.autonomy = AutonomyPolicy.preset("supervised")
    runtime = SafeRuntime(tmp_path, "ws", "conv", tool_registry=registry)
    body = "hello\n; rm -rf /\n$(whoami)\n`id`\n"
    # Direct repository writes retain their own capability and approval rules.
    from kitt.domain.shell_facade import ShellAction
    action = ShellAction("write", "repo.write_file", {"path": "data.txt", "content": body})
    try:
        denied = runtime.execute(action.operation, action.arguments, effective_capabilities={CAP_REPO_READ})
        assert not denied.success and not (tmp_path / "data.txt").exists()
        pending = runtime.execute(action.operation, action.arguments, effective_capabilities={CAP_REPO_WRITE},
                                  turn_id="write-turn", origin="MODEL")
        assert pending.requires_approval
        action_hash = registry.policy.generate_action_hash("write_file", action.arguments)
        registry.approval_manager.register_request("write-turn", "conv", "ws", action_hash, "write-approval",
                                                   tool_name="write_file")
        grant = registry.approval_manager.issue_grant("write-turn", "conv", "ws", action_hash,
                                                     approval_id="write-approval")
        assert grant is not None
        with patch("subprocess.Popen", side_effect=AssertionError("no shell execution")):
            approved = runtime.execute(action.operation, action.arguments, effective_capabilities={CAP_REPO_WRITE},
                                       turn_id="write-turn", origin="MODEL", approval_grant=grant,
                                       expected_approval_id="write-approval")
        assert approved.success, approved.error
        assert (tmp_path / "data.txt").read_text() == body
        reused = runtime.execute(action.operation, action.arguments, effective_capabilities={CAP_REPO_WRITE},
                                  turn_id="write-turn", origin="MODEL", approval_grant=grant,
                                  expected_approval_id="write-approval")
        assert not reused.success
        (tmp_path / "outside-link").symlink_to(tmp_path.parent, target_is_directory=True)
        escaped = ShellAction("write", "repo.write_file", {"path": "outside-link/escape.txt", "content": "hello\n"})
        result = runtime.execute(escaped.operation, escaped.arguments, effective_capabilities={CAP_REPO_WRITE},
                                 turn_id="write-turn", origin="MODEL")
        assert not result.success and not (tmp_path.parent / "escape.txt").exists()
    finally:
        registry.close()


def test_shell_heredoc_writes_literal_body(tmp_path):
    body = "hello\n; rm -rf /\n$(whoami)\n`id`\n"
    action = parse_shell_action("cat > data.txt <<'EOF'\n" + body + "EOF\n")
    result = ProcessRunner(str(tmp_path)).run(action.arguments["argv"])
    assert result.returncode == 0
    assert (tmp_path / "data.txt").read_text() == body
