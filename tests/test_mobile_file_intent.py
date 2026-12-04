from types import SimpleNamespace
from unittest.mock import MagicMock
import pytest

from kitt.context_filter.fallback import is_workspace_creation_request
from kitt.core.completion_guard import requires_workspace_mutation
from kitt.core.turn_command import TurnCommand
from kitt.core.turn_context import TurnContextMixin

@pytest.mark.parametrize("prompt", ["gere um html se apresentando", "crie uma página HTML", "create a webpage"])
def test_file_creation_without_filename(prompt):
    assert is_workspace_creation_request(prompt)
    processor = SimpleNamespace(config=SimpleNamespace(workspace_file_tools_only=True),
                                session_state=SimpleNamespace(last_task=None))
    assert requires_workspace_mutation(processor, TurnCommand("s", prompt))
    assert not requires_workspace_mutation(processor, TurnCommand("s", prompt, mode="ask"))

def test_explicit_edit_mode_requires_write():
    processor = SimpleNamespace(config=SimpleNamespace(workspace_file_tools_only=True),
                                session_state=SimpleNamespace(last_task=None))
    assert requires_workspace_mutation(processor, TurnCommand("s", "landing page", mode="code"))

def test_mobile_tools_not_removed_by_semantic_classifier():
    processor = MagicMock()
    processor.config.workspace_file_tools_only = True
    processor._specialist_execution = None
    processor.execution_client = None
    processor._addresses_kitt.return_value = False
    processor.router.resolve_profile_for_task.return_value = ("mobile", SimpleNamespace(backend="openai", protocol="openai-chatgpt-plan", base_url="https://api.openai.com"))
    processor._agent_role_policies = {}
    for mode, expected in (("auto", ["list_files", "read_file", "write_file"]),
                           ("code", ["list_files", "read_file", "write_file"]),
                           ("ask", ["list_files", "read_file"])):
        cmd = TurnCommand("s", "gere um html se apresentando", mode=mode)
        task, plan, result, client, _, _ = TurnContextMixin._run_semantic_filter(processor, cmd)
        assert plan.enabled_tools == expected
        assert result.source == "LLM_FIRST"
        assert task.original_prompt == cmd.prompt
        assert client is None
