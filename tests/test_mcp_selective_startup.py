import threading
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from kitt.extensions.mcp.manager import MCPManager
from kitt.extensions.mcp.models import MCPServerConfig


class MCPSelectiveStartupTests(unittest.IsolatedAsyncioTestCase):
    def manager(self):
        manager = MCPManager.__new__(MCPManager)
        manager._lock = threading.RLock()
        manager._custom_transports = {}
        manager._configs = {
            name: MCPServerConfig(server_id=name, command="example", enabled=name != "disabled")
            for name in ("first", "second", "disabled", "untrusted")
        }
        manager.trust_store = SimpleNamespace(is_trusted=lambda cfg: cfg.server_id != "untrusted")
        manager.connect = AsyncMock()
        return manager

    async def test_selection_respects_enabled_and_trust(self):
        manager = self.manager()
        await manager.connect_all_enabled(("SECOND", "disabled", "untrusted", "missing"))
        manager.connect.assert_awaited_once_with("second")

    async def test_empty_selection_does_not_connect(self):
        manager = self.manager()
        await manager.connect_all_enabled(())
        manager.connect.assert_not_awaited()

    async def test_unset_selection_preserves_legacy(self):
        manager = self.manager()
        await manager.connect_all_enabled()
        self.assertEqual([item.args[0] for item in manager.connect.await_args_list], ["first", "second"])
