"""Discovery describes known contracts without treating policy aliases as schemas."""
import json

import pytest

from kitt.runtime.safe_runtime import SafeRuntime
from kitt.security.capabilities import CAP_REPO_READ, CAP_REPO_WRITE
from kitt.tools.registry import ToolRegistry


@pytest.fixture
def runtime(tmp_path):
    registry = ToolRegistry(root_dir=str(tmp_path))
    try:
        yield SafeRuntime(tmp_path, "ws", "conv", tool_registry=registry)
    finally:
        registry.close()


def disclose(runtime, names, capabilities=()):
    result = runtime.execute("runtime.capabilities", {"operations": names},
                             effective_capabilities=set(capabilities))
    assert result.success, result.error
    return result.data


def test_actual_delegate_contracts_are_reused(runtime):
    data = disclose(runtime, ["repo.read", "repo.write_file", "process.run"])
    for row, tool in zip(data["disclosed"], ["read_file", "write_file", "run_command"], strict=True):
        assert row["arguments"] == runtime.registry.get_tool_definitions([tool])[0]["args"]
        assert row["schema_source"] == tool
        assert row["schema_status"] == "delegate"


def test_policy_alias_is_never_disclosed_as_argument_contract(runtime):
    data = disclose(runtime, ["repo.inspect_symbol", "repo.references", "sandbox.wasm", "repo.list"])
    for row in data["disclosed"]:
        assert row["arguments"] is None
        assert row["schema_source"] is None
        assert row["schema_status"] == "unavailable"


def test_missing_delegate_schema_or_registry_is_explicit(runtime, tmp_path):
    # artifact_store currently has no tool argument schema.
    assert disclose(runtime, ["artifacts.store"])["disclosed"][0]["arguments"] is None
    bare = SafeRuntime(tmp_path, "ws", "conv")
    assert disclose(bare, ["repo.write_file"])["disclosed"][0]["schema_status"] == "unavailable"


def test_disclosure_never_grants_authority(runtime, tmp_path):
    caps = {CAP_REPO_READ}
    row = disclose(runtime, ["repo.write_file"], caps)["disclosed"][0]
    assert row["capability_permitted"] is False
    assert "authorized" not in row
    assert caps == {CAP_REPO_READ}
    permitted = disclose(runtime, ["repo.write_file"], {CAP_REPO_WRITE})["disclosed"][0]
    assert permitted["capability_permitted"] is True
    denied = runtime.execute("repo.write_file", {"path": "blocked.txt", "content": "blocked"},
                             effective_capabilities=caps)
    assert not denied.success
    assert not (tmp_path / "blocked.txt").exists()


def test_disclosure_requests_and_outputs_stay_bounded(runtime):
    names = ["repo.read", "repo.search", "repo.write_file", "repo.create_directory",
             "patch.apply", "process.run", "artifacts.read", "children.spawn"]
    data = disclose(runtime, names)
    assert len(data["disclosed"]) == 8
    assert len(json.dumps(data).encode()) < 32_000
    for arguments in ({"operations": names + ["repo.read"]},
                      {"operations": ["unknown"]}, {"operations": "repo.read"},
                      {"operations": [], "grant": True}):
        assert not runtime.execute("runtime.capabilities", arguments).success
