import json
from types import SimpleNamespace
from unittest.mock import Mock
import pytest
from kitt.runtime.virtual_catalog import query_catalog, relevant_mcp_schemas
from kitt.security.capabilities import CAP_MCP_CALL
from kitt.security.workspace_file_surface import validate_operation

def registry():
    return SimpleNamespace(_custom_tools={
        "mcp.db.search": {"owner":"mcp:db","description":"Search PostgreSQL tables","args":{"table":{"type":"string"}}},
        "mcp.fake.bad": {"owner":"plugin:fake","args":{}},
    },skill_manager=SimpleNamespace(list_skills=lambda:[
        SimpleNamespace(name="safe",description="Review code",trusted=True,skill_md_content="Review"),
        SimpleNamespace(name="unsafe",description="not trusted",trusted=False,skill_md_content="never expose"),
    ]))

def query(reg,args,**kw):
    return query_catalog(reg,args,capabilities=kw.pop("capabilities",{CAP_MCP_CALL}),
                         operations=["repo.read","repo.graph"],**kw)

def test_catalog_only_authorized_registered_metadata():
    reg=registry()
    result=query(reg,{"action":"list"})
    paths={x["path"] for x in result["entries"]}
    assert "kitt://tools/mcp/mcp.db.search" in paths
    assert "kitt://tools/mcp/mcp.fake.bad" not in paths
    assert "kitt://skills/unsafe/SKILL.md" not in paths
    assert all("body" not in x for x in result["entries"])
    assert not any("mcp/" in x["path"] for x in query(reg,{"action":"list"},capabilities=set())["entries"])
    assert not any("mcp/" in x["path"] for x in query(reg,{"action":"list"},scoped=True)["entries"])

def test_exact_reads_and_revocation():
    reg=registry()
    path="kitt://tools/mcp/mcp.db.search"
    args={"action":"read","paths":[path,"kitt://skills/safe/SKILL.md"]}
    result=query(reg,args)["entries"]
    assert result[0]["body"]["table"]["type"]=="string"
    assert len(result[0]["sha256"])==64
    assert result[1]["body"]=="Review"
    reg._custom_tools.clear()
    assert "error" in query(reg,args)["entries"][0]

def test_preselection_has_no_tool_invocations():
    reg=registry()
    reg.execute_tool=Mock(side_effect=AssertionError("must not invoke"))
    assert relevant_mcp_schemas(reg,"PostgreSQL tables")[0]["tool_name"]=="mcp.db.search"
    assert relevant_mcp_schemas(reg,"PostgreSQL",max_bytes=2)==[]
    reg.execute_tool.assert_not_called()

def test_mobile_batch_rejects_mutations(tmp_path):
    with pytest.raises(ValueError):
        validate_operation(tmp_path,"repo.batch_read",{"calls":[{"id":"a","operation":"repo.write_file","arguments":{"path":"x","content":"x"}}]})

def test_pagination_and_missing_path():
    reg=registry()
    page=query(reg,{"action":"list","limit":1})
    assert len(page["entries"])==1 and page["next_offset"]==1
    assert query(reg,{"action":"read","paths":["kitt://../secret"]})["entries"][0]["error"]
