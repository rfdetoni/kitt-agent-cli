import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

from kitt.extensions.errors import PluginLoadError
from kitt.extensions.plugins.registry import PluginRegistry


class RestrictedPluginTests(unittest.IsolatedAsyncioTestCase):
    async def test_only_selected_builtin_readonly_plugins_start(self):
        def manifest(source="builtin", permissions=None):
            return SimpleNamespace(source=source, permissions=permissions or {"filesystem.read"},
                                   enabled_by_default=True, is_critical=False)
        manifests = {"selected": manifest(), "not-selected": manifest(),
                     "external": manifest("workspace"), "network": manifest(permissions={"network"})}
        loader = Mock()
        loader.discover_manifests.return_value = manifests
        loader.trust_store.is_trusted.return_value = True
        store = Mock()
        registry = PluginRegistry(loader, store, ("selected", "external", "network"))
        registry.start = AsyncMock()
        await registry.start_all()
        registry.start.assert_awaited_once_with("selected")
        store.load.assert_not_called()
        store.set_enabled.assert_not_called()
        with self.assertRaises(PluginLoadError):
            registry._manifest("external")
        with self.assertRaises(PluginLoadError):
            registry.enable("not-selected")

    async def test_empty_selection_loads_nothing(self):
        loader = Mock()
        loader.discover_manifests.return_value = {"builtin": SimpleNamespace(source="builtin", permissions=set())}
        registry = PluginRegistry(loader, Mock(), ())
        registry.start = AsyncMock()
        await registry.start_all()
        registry.start.assert_not_awaited()
