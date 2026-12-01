from types import SimpleNamespace
from unittest.mock import patch
import json

from kitt.cli.connections import inventory, run_connections
from kitt.cli.main import build_parser


def test_inventory_is_passive_and_does_not_disclose_paths(monkeypatch):
    monkeypatch.setenv("KITT_EXTERNAL_AGENT_DELEGATION", "codex-app-server")
    with patch("kitt.cli.connections.shutil.which", return_value="/private/codex"):
        data = inventory()
    rows = {row["id"]: row for row in data["connections"]}
    assert rows["codex-app-server"]["enabled"]
    assert rows["codex-app-server"]["authentication"] == "unverified"
    assert not rows["antigravity-acp"]["enabled"]
    assert rows["chatgpt-plan"]["host_tools"]
    assert "/private/" not in json.dumps(data)


def test_verify_requires_explicit_usage_confirmation(capsys):
    args = build_parser().parse_args(["connections", "verify", "chatgpt-plan", "--model", "m"])
    assert run_connections(args) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "CONFIRM_USAGE_REQUIRED"


def test_unknown_provider_fails_without_network(capsys):
    assert run_connections(SimpleNamespace(connection_action="status", provider="unknown")) == 2
    assert json.loads(capsys.readouterr().out)["error"] == "UNKNOWN_PROVIDER"


def test_verify_uses_fixed_prompt_and_never_prints_model_output(capsys):
    args = build_parser().parse_args(["connections", "verify", "chatgpt-plan", "--model", "m", "--confirm-usage"])
    with patch("kitt.llm.client.LLMClient") as constructor:
        client = constructor.return_value.__enter__.return_value
        client.chat.return_value = "sensitive unexpected output"
        assert run_connections(args) == 2
        messages = client.chat.call_args.args[0]
        assert messages == [{"role": "user", "content": "Reply with exactly KITT_OK and nothing else."}]
    output = capsys.readouterr().out
    assert "sensitive unexpected output" not in output
    assert json.loads(output)["error"] == "UNEXPECTED_REPLY"
