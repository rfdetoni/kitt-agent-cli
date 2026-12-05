import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from kitt.extensions.mcp.models import MCPResource
from kitt.runtime.virtual_catalog import _query_remote_client, query_remote_catalog
from kitt.security.capabilities import CAP_MCP_CALL


class RemoteCatalogTests(unittest.IsolatedAsyncioTestCase):
    def make_client(self):
        return SimpleNamespace(
            _server_capabilities={"resources": {}},
            list_resources=AsyncMock(return_value=[
                MCPResource("test", "opaque://project/file", "file"),
                MCPResource("test", "opaque://project/SKILL.md", "SKILL.md"),
            ]),
            read_resource=AsyncMock(return_value="remote text"),
        )

    async def test_skill_catalog_read_is_text_only(self):
        client = self.make_client()
        root = "kitt://skills/mcp/"
        catalog = await _query_remote_client(client, {"action": "list"}, root, "test")
        self.assertEqual(len(catalog["entries"]), 1)
        path = catalog["entries"][0]["path"]
        result = await _query_remote_client(client, {"action": "read", "paths": [path, path]}, root, "test")
        self.assertEqual(result["entries"][0]["body"], "remote text")
        self.assertFalse(result["skills_executable"])
        client.read_resource.assert_awaited_once_with("opaque://project/SKILL.md", use_cache=True)

    async def test_unknown_path_never_reads(self):
        client = self.make_client()
        root = "kitt://resources/mcp/"
        result = await _query_remote_client(client, {"action": "read", "paths": [root + "test/" + "0" * 64]}, root, "test")
        self.assertIn("error", result["entries"][0])
        client.read_resource.assert_not_awaited()

    def test_scoped_principal_is_denied(self):
        principal = SimpleNamespace(is_path_scoped=True, principal_type="USER", capabilities={CAP_MCP_CALL})
        with self.assertRaises(ValueError):
            query_remote_catalog(None, {"action": "list", "prefix": "kitt://resources/mcp/test/"},
                                 security_context=principal, capabilities={CAP_MCP_CALL})
