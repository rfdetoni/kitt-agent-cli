import asyncio
from unittest.mock import AsyncMock
import pytest

from kitt.extensions.mcp.client import MCPClient
from kitt.extensions.mcp.models import MCPServerConfig, MCPServerState
from kitt.extensions.errors import MCPProtocolError
from kitt.core.runtime_config import RuntimeConfig


def test_mcp_pagination_and_repeated_cursor():
    async def run():
        c = MCPClient(MCPServerConfig(server_id="local"), None)
        c._send_request = AsyncMock(side_effect=[
            {"tools":[{"name":"a"}], "nextCursor":"next"},
            {"tools":[{"name":"b"}]},
        ])
        assert [t.name for t in await c.list_tools()] == ["a","b"]
        assert c._send_request.call_args_list[1].args[1] == {"cursor":"next"}
        c._send_request = AsyncMock(return_value={"tools":[], "nextCursor":"loop"})
        with pytest.raises(MCPProtocolError):
            await c.list_tools()
    asyncio.run(run())


def test_mcp_resource_cache_invalidates_without_tool_replay():
    async def run():
        c = MCPClient(MCPServerConfig(server_id="local"), None)
        c.state = MCPServerState.CONNECTED
        c._send_request = AsyncMock(side_effect=[
            {"contents":[{"text":"first"}]}, {"contents":[{"text":"second"}]},
            {"contents":[{"text":"fresh"}]},
        ])
        assert await c.read_resource("resource://a", use_cache=True) == "first"
        assert await c.read_resource("resource://a", use_cache=True) == "first"
        assert c._send_request.await_count == 1
        c._notification({"method":"notifications/resources/updated","params":{"uri":"resource://a"}})
        assert await c.read_resource("resource://a", use_cache=True) == "second"
        assert await c.read_resource("resource://a") == "fresh"
        assert c._send_request.await_count == 3
        c._clear_read_cache()
        assert not c._resource_cache and c._resource_cache_bytes == 0
    asyncio.run(run())


def test_runtime_economy_controls(monkeypatch):
    monkeypatch.setenv("KITT_MCP_EAGER","0")
    monkeypatch.setenv("KITT_MAX_MODEL_CALLS_PER_TURN","8")
    config = RuntimeConfig.from_env()
    assert not config.mcp_eager_connect
    assert config.max_model_calls_per_turn == 8
    monkeypatch.setenv("KITT_MAX_MODEL_CALLS_PER_TURN","0")
    with pytest.raises(ValueError):
        RuntimeConfig.from_env()


def test_managed_skill_cache_preserves_live_workspace_trust(tmp_path):
    from kitt.skills.skill_manager import SkillManager
    manager = SkillManager(str(tmp_path), persistence_enabled=False)
    skill = tmp_path / "demo"
    skill.mkdir()
    path = skill / "SKILL.md"
    path.write_text("---\nname: demo\ndescription: one\n---\nbody")
    first = manager._load_skill_from_dir(skill, "managed")
    assert first.description == "one"
    assert manager._managed_skill_cache
    path.write_text("---\nname: demo\ndescription: changed\n---\nbody")
    assert manager._load_skill_from_dir(skill, "managed").description == "changed"
    manager.is_workspace_skill_trusted = lambda _: False
    assert not manager._load_skill_from_dir(skill, "workspace").trusted
    manager.is_workspace_skill_trusted = lambda _: True
    assert manager._load_skill_from_dir(skill, "workspace").trusted
