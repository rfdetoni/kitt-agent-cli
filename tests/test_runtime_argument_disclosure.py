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
    data = disclose(runtime, ["repo.create_directory", "artifacts.read"])
    for row, tool in zip(data["disclosed"], ["create_directory", "artifact_read"], strict=True):
        assert row["arguments"] == runtime.registry.get_tool_definitions([tool])[0]["args"]
        assert row["schema_source"] == tool
        assert row["schema_status"] == "delegate"


def test_lean_operations_disclose_structured_runtime_contracts(runtime):
    names = ["repo.read", "repo.list", "repo.search", "patch.apply", "repo.write_file", "process.run", "repo.batch_read"]
    data = disclose(runtime, names)
    for row in data["disclosed"]:
        schema = row["arguments"]
        assert row["schema_status"] == row["schema_source"] == "runtime"
        assert schema.get("type") == "object" or isinstance(schema.get("oneOf"), list)
        assert schema.get("properties") or schema.get("oneOf")
    assert data["disclosed"][-1]["arguments"]["oneOf"][0]["properties"]["calls"]["maxItems"] == 8
    # Returned data cannot mutate the canonical contract shared by later calls.
    data["disclosed"][0]["arguments"]["properties"].clear()
    again = disclose(runtime, ["repo.read"])["disclosed"][0]["arguments"]
    assert "start_line" in again["properties"]
    assert "start_byte" in again["properties"]
    assert "file" not in disclose(runtime, ["repo.write_file"])["disclosed"][0]["arguments"]["properties"]
    process = disclose(runtime, ["process.run"])["disclosed"][0]["arguments"]
    from kitt.tools.handlers.system import RunCommandHandler
    assert process["additionalProperties"] is False
    assert set(process["properties"]) == RunCommandHandler._ALLOWED_ARGS
    batch = disclose(runtime, ["repo.batch_read"])["disclosed"][0]["arguments"]
    variants = batch["oneOf"][0]["properties"]["calls"]["items"]["oneOf"]
    search_args = next(v["properties"]["arguments"] for v in variants
                       if v["properties"]["operation"]["const"] == "repo.search")
    assert search_args["properties"]["max_results"]["maximum"] == 20
    assert search_args["properties"]["max_tokens"]["default"] == 1200


def test_policy_alias_is_never_disclosed_as_argument_contract(runtime):
    data = disclose(runtime, ["repo.inspect_symbol", "repo.references", "sandbox.wasm", "repo.list"])
    for row in data["disclosed"][:3]:
        assert row["arguments"] is None
        assert row["schema_source"] is None
        assert row["schema_status"] == "unavailable"
    assert data["disclosed"][3]["schema_source"] == "runtime"


def test_missing_delegate_schema_or_registry_is_explicit(runtime, tmp_path):
    # artifact_store currently has no tool argument schema.
    assert disclose(runtime, ["artifacts.store"])["disclosed"][0]["arguments"] is None
    bare = SafeRuntime(tmp_path, "ws", "conv")
    row = disclose(bare, ["repo.write_file"])["disclosed"][0]
    assert row["schema_status"] == "runtime"
    assert row["arguments"]["required"] == ["path", "content"]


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
