import pytest
from kitt.security.workspace_file_surface import validate_operation, validate_tool, verify_write

def test_approved_file_surface(tmp_path):
    args = {"path":"index.html","content":"<h1>Olá</h1>"}
    validate_operation(tmp_path, "repo.write_file", args)
    validate_tool(tmp_path, "write_file", args)
    (tmp_path / "index.html").write_bytes(args["content"].encode())
    assert verify_write(tmp_path, args)["verified"]
    with pytest.raises(ValueError):
        verify_write(tmp_path, {**args, "content":"different"})

@pytest.mark.parametrize("path", ["../outside","/etc/passwd",".kitt-router.json","foo/../bar","foo/.git/config","C:/test"])
def test_deny_unsafe_paths(tmp_path, path):
    with pytest.raises(ValueError):
        validate_operation(tmp_path, "repo.write_file", {"path":path,"content":"test"})

@pytest.mark.parametrize("op", ["process.run","sandbox.run","repo.delete","browser.open","mcp.call","flow.execute","repo.batch_read","repo.ref.write"])
def test_deny_other_operations(tmp_path, op):
    with pytest.raises(ValueError):
        validate_operation(tmp_path, op, {})

def test_deny_symlink(tmp_path):
    (tmp_path / "alias").symlink_to(tmp_path.parent, target_is_directory=True)
    with pytest.raises(ValueError):
        validate_operation(tmp_path, "repo.write_file", {"path":"alias/file.txt","content":"test"})
