"""Plugin loader for user-approved immutable snapshots."""
from __future__ import annotations

from kitt.security.private_state import kitt_home

import asyncio
import ast
import importlib.util
import inspect
import logging
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Protocol

from kitt.extensions.errors import PluginLoadError
from kitt.extensions.manifest import parse_manifest_file
from kitt.extensions.models import (
    PluginIdentity,
    PluginManifest,
    PluginState,
)
from kitt.extensions.plugins.api import (
    CommandAPI,
    EventAPI,
    HookAPI,
    PluginConfigAPI,
    PluginLogger,
    ToolAPI,
    MCPAPI,
)
from kitt.extensions.plugins.context import PluginContext
from kitt.extensions.plugins.security import (
    PluginTrustStore,
    prepare_trusted_plugin_snapshot,
)
from kitt.extensions.plugins.worker import PluginWorkerClient

logger = logging.getLogger("kitt.extensions.plugins.loader")


class PluginHandle(Protocol):
    async def start(self) -> None: ...
    async def stop(self) -> None: ...


class WorkerPluginHandle:
    def __init__(self, client: PluginWorkerClient):
        self.client = client

    async def start(self) -> None:
        await asyncio.to_thread(self.client.lifecycle, "start")

    async def stop(self) -> None:
        await asyncio.to_thread(self.client.lifecycle, "stop")


class DefaultPluginHandle:
    def __init__(
        self,
        start_fn: Optional[Callable] = None,
        stop_fn: Optional[Callable] = None,
    ):
        self._start_fn = start_fn
        self._stop_fn = stop_fn

    async def start(self) -> None:
        if self._start_fn:
            result = self._start_fn()
            if inspect.isawaitable(result):
                await result

    async def stop(self) -> None:
        if self._stop_fn:
            result = self._stop_fn()
            if inspect.isawaitable(result):
                await result


@dataclass
class PluginInstance:
    manifest: PluginManifest
    identity: PluginIdentity
    context: PluginContext
    handle: Optional[PluginHandle] = None
    state: PluginState = PluginState.DISCOVERED
    last_error: Optional[str] = None
    module_prefix: Optional[str] = None
    snapshot_root: Optional[Path] = None
    execution_mode: str = "in_process"
    worker_client: Optional[PluginWorkerClient] = None
    worker_sandbox: Optional[dict] = None
    event_unsubscribers: List[Callable[[], Any]] = None

    def __post_init__(self) -> None:
        if self.event_unsubscribers is None:
            self.event_unsubscribers = []


class PluginLoader:
    """Load only an externally-approved content snapshot."""

    def __init__(
        self,
        workspace_root: str = ".",
        global_plugins_dir: Optional[str] = None,
        builtin_plugins_dir: Optional[str] = None,
        event_bus=None,
        hook_registry=None,
        tool_registry=None,
        command_registry=None,
        mcp_manager=None,
        trust_store: Optional[PluginTrustStore] = None,
    ):
        self.workspace_root = Path(workspace_root).resolve()
        self.global_plugins_dir = Path(
            global_plugins_dir or (kitt_home() / "plugins")
        ).resolve()
        self.builtin_plugins_dir = (
            Path(builtin_plugins_dir).resolve()
            if builtin_plugins_dir
            else None
        )
        self.event_bus = event_bus
        self.hook_registry = hook_registry
        self.tool_registry = tool_registry
        self.command_registry = command_registry
        self.mcp_manager = mcp_manager
        self.trust_store = trust_store or PluginTrustStore(
            self.workspace_root
        )

    def discover_manifests(self) -> Dict[str, PluginManifest]:
        manifests: Dict[str, PluginManifest] = {}

        if (
            self.builtin_plugins_dir is not None
            and self.builtin_plugins_dir.is_dir()
        ):
            for child in sorted(self.builtin_plugins_dir.iterdir()):
                if not child.is_dir():
                    continue
                manifest_file = child / "plugin.toml"
                if not manifest_file.is_file():
                    continue
                try:
                    manifest = parse_manifest_file(
                        manifest_file, source="builtin"
                    )
                    manifests[manifest.name] = manifest
                except Exception as exc:
                    logger.error(
                        "Failed to parse bundled plugin manifest in %s: %s",
                        child,
                        exc,
                    )

        if self.global_plugins_dir.is_dir():
            for child in sorted(self.global_plugins_dir.iterdir()):
                if not child.is_dir():
                    continue
                manifest_file = child / "plugin.toml"
                if not manifest_file.is_file():
                    continue
                try:
                    manifest = parse_manifest_file(
                        manifest_file, source="global"
                    )
                    if manifest.name in manifests:
                        logger.warning(
                            "Ignoring global plugin '%s': name collides "
                            "with a bundled first-party plugin.",
                            manifest.name,
                        )
                        continue
                    manifests[manifest.name] = manifest
                except Exception as exc:
                    logger.warning(
                        "Failed to parse global plugin manifest in %s: %s",
                        child,
                        exc,
                    )

        kitt_dir = self.workspace_root / ".kitt"
        workspace_plugins = kitt_dir / "plugins"
        if kitt_dir.is_symlink():
            logger.warning(
                "Ignoring workspace plugins: .kitt is a symlink."
            )
            return manifests
        if workspace_plugins.is_symlink():
            logger.warning(
                "Ignoring workspace plugins: .kitt/plugins is a symlink."
            )
            return manifests
        if workspace_plugins.is_dir():
            for child in sorted(workspace_plugins.iterdir()):
                if child.is_symlink():
                    logger.warning(
                        "Ignoring workspace plugin symlink: %s",
                        child,
                    )
                    continue
                if not child.is_dir():
                    continue
                manifest_file = child / "plugin.toml"
                if manifest_file.is_symlink():
                    logger.warning(
                        "Ignoring symlink plugin manifest: %s",
                        manifest_file,
                    )
                    continue
                if not manifest_file.is_file():
                    continue
                try:
                    manifest = parse_manifest_file(
                        manifest_file, source="workspace"
                    )
                    if manifest.name in manifests:
                        logger.warning(
                            "Ignoring workspace plugin '%s': name collides with a global plugin. Use a unique plugin name.",
                            manifest.name,
                        )
                        continue
                    manifests[manifest.name] = manifest
                except Exception as exc:
                    logger.warning(
                        "Failed to parse workspace plugin manifest in %s: %s",
                        child,
                        exc,
                    )
        return manifests

    def _approved_digest(self, manifest: PluginManifest) -> str:
        approved = self.trust_store.approved_digest(manifest)
        if approved:
            return approved
        raise PluginLoadError(
            f"Plugin '{manifest.name}' is not trusted by the local user "
            "for this workspace/content hash."
        )

    @staticmethod
    def _safe_module_name(value: str) -> str:
        return "".join(
            char if char.isalnum() or char == "_" else "_"
            for char in value
        )

    def _package_key(
        self, manifest: PluginManifest, digest: str
    ) -> str:
        return (
            f"kitt_plugin_{self._safe_module_name(manifest.name)}_"
            f"{digest}"
        )

    @staticmethod
    def _local_top_level_names(snapshot_root: Path) -> set[str]:
        names: set[str] = set()
        for candidate in snapshot_root.iterdir():
            if (
                candidate.is_file()
                and candidate.suffix == ".py"
                and candidate.name != "__init__.py"
            ):
                names.add(candidate.stem)
            elif (
                candidate.is_dir()
                and (candidate / "__init__.py").is_file()
            ):
                names.add(candidate.name)
        return names

    def _validate_relative_local_imports(
        self,
        manifest: PluginManifest,
        snapshot_root: Path,
    ) -> None:
        """Local plugin modules must be imported through the synthetic package."""
        local_names = self._local_top_level_names(snapshot_root)
        if not local_names:
            return
        for candidate in snapshot_root.rglob("*.py"):
            try:
                tree = ast.parse(
                    candidate.read_text(encoding="utf-8"),
                    filename=str(candidate),
                )
            except (UnicodeDecodeError, SyntaxError) as exc:
                raise PluginLoadError(
                    f"Plugin '{manifest.name}' has invalid Python source "
                    f"{candidate.name}: {exc}"
                ) from exc

            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        if alias.name.split(".", 1)[0] in local_names:
                            raise PluginLoadError(
                                f"Plugin '{manifest.name}' must use "
                                f"relative import for local module "
                                f"'{alias.name}'"
                            )
                elif (
                    isinstance(node, ast.ImportFrom)
                    and node.level == 0
                    and node.module
                    and node.module.split(".", 1)[0] in local_names
                ):
                    raise PluginLoadError(
                        f"Plugin '{manifest.name}' must use relative "
                        f"import for local module '{node.module}'"
                    )

    def _build_instance(
        self,
        manifest: PluginManifest,
        snapshot_root: Path,
    ) -> PluginInstance:
        identity = PluginIdentity(
            name=manifest.name,
            version=manifest.version,
            source=manifest.source,
            root_path=snapshot_root,
        )
        context = PluginContext(
            identity=identity,
            manifest=manifest,
            events=EventAPI(
                manifest.name,
                manifest.permissions,
                self.event_bus,
            ),
            hooks=HookAPI(
                manifest.name,
                manifest.permissions,
                self.hook_registry,
                declared_hooks=manifest.capabilities.hooks,
            ),
            tools=ToolAPI(
                manifest.name,
                manifest.permissions,
                self.tool_registry,
                trusted_first_party=(
                    manifest.source == "builtin"
                ),
                declared_tools=manifest.capabilities.tools,
            ),
            commands=CommandAPI(
                manifest.name,
                manifest.permissions,
                self.command_registry,
                declared_commands=manifest.capabilities.commands,
            ),
            mcp=MCPAPI(
                manifest.name,
                manifest.permissions,
                self.mcp_manager,
            ),
            config=PluginConfigAPI(manifest.name),
            logger=PluginLogger(manifest.name),
            workspace_root=self.workspace_root,
        )
        return PluginInstance(
            manifest=manifest,
            identity=identity,
            context=context,
            state=PluginState.LOADING,
            snapshot_root=snapshot_root,
        )

    def _resolve_entrypoint(
        self,
        snapshot_root: Path,
        module_name: str,
    ) -> tuple[list[str], Path, bool]:
        normalized = module_name.replace("\\", "/").strip("/")
        if normalized.endswith(".py"):
            normalized = normalized[:-3]
        if "/" not in normalized and "." in normalized:
            normalized = normalized.replace(".", "/")
        parts = [part for part in normalized.split("/") if part]
        if not parts or any(part in {".", ".."} for part in parts):
            raise PluginLoadError(
                f"Invalid plugin entrypoint module '{module_name}'"
            )

        module_candidate = snapshot_root.joinpath(*parts)
        py_file = module_candidate.with_suffix(".py")
        package_init = module_candidate / "__init__.py"
        if py_file.is_file():
            return parts, py_file, False
        if package_init.is_file():
            return parts, package_init, True
        if module_candidate.is_file():
            return parts, module_candidate, False
        raise PluginLoadError(
            f"Plugin entrypoint file not found for '{module_name}'"
        )

    @staticmethod
    def _ensure_package(module_name: str, package_path: Path) -> None:
        if module_name in sys.modules:
            return
        module = types.ModuleType(module_name)
        module.__path__ = [str(package_path)]
        module.__package__ = module_name
        module.__file__ = str(package_path / "__init__.py")
        sys.modules[module_name] = module

    def unload_instance(self, instance: PluginInstance) -> None:
        for unsubscribe in list(instance.event_unsubscribers or []):
            try:
                unsubscribe()
            except Exception:
                logger.debug("Plugin event unsubscribe failed", exc_info=True)
        instance.event_unsubscribers.clear()

        if (
            self.command_registry
            and hasattr(self.command_registry, "unregister_by_owner")
        ):
            try:
                self.command_registry.unregister_by_owner(
                    instance.manifest.name
                )
            except Exception:
                logger.debug("Plugin command cleanup failed", exc_info=True)

        if instance.worker_client is not None:
            instance.worker_client.close()
            instance.worker_client = None

        prefix = instance.module_prefix
        if not prefix:
            return
        for name in list(sys.modules):
            if name == prefix or name.startswith(prefix + "."):
                sys.modules.pop(name, None)

    @staticmethod
    def _decode_worker_hook_result(value: Any) -> Any:
        if isinstance(value, dict) and value.get("__kitt_type__") == "HookResult":
            from kitt.extensions.hooks.models import HookResult

            return HookResult(
                value=value.get("value"),
                stop=bool(value.get("stop", False)),
            )
        return value

    def _register_worker_callbacks(
        self,
        instance: PluginInstance,
        client: PluginWorkerClient,
        registrations: list[dict],
    ) -> None:
        for registration in registrations:
            kind = str(registration.get("kind") or "")
            name = str(registration.get("name") or "")
            handler_id = str(registration.get("handler_id") or "")
            if not kind or not name or not handler_id:
                raise PluginLoadError(
                    f"Plugin '{instance.manifest.name}' returned invalid worker registration."
                )

            if kind == "tool":
                declared = frozenset(instance.manifest.capabilities.tools)
                if declared and name not in declared:
                    raise PluginLoadError(
                        f"Plugin '{instance.manifest.name}' worker registered "
                        f"undeclared tool '{name}'."
                    )
                if self.tool_registry is None:
                    continue

                def tool_proxy(args, _handler_id=handler_id):
                    return client.invoke(_handler_id, [args])

                self.tool_registry.register(
                    name,
                    tool_proxy,
                    description=str(registration.get("description") or ""),
                    schema=(
                        registration.get("schema")
                        if isinstance(registration.get("schema"), dict)
                        else {}
                    ),
                    owner_plugin_id=instance.manifest.name,
                )
                continue

            if kind == "hook":
                declared = frozenset(instance.manifest.capabilities.hooks)
                if declared and name not in declared:
                    raise PluginLoadError(
                        f"Plugin '{instance.manifest.name}' worker registered "
                        f"undeclared hook '{name}'."
                    )
                if self.hook_registry is None:
                    continue

                def hook_proxy(value, context=None, _handler_id=handler_id):
                    result = client.invoke(
                        _handler_id,
                        [value, context],
                    )
                    return self._decode_worker_hook_result(result)

                self.hook_registry.register(
                    name,
                    hook_proxy,
                    priority=int(registration.get("priority") or 0),
                    plugin_id=instance.manifest.name,
                    fail_closed=bool(registration.get("fail_closed", False)),
                    timeout_seconds=registration.get("timeout_seconds"),
                )
                continue

            if kind == "event":
                if self.event_bus is None or not hasattr(self.event_bus, "subscribe"):
                    continue

                def event_proxy(_event, payload, _handler_id=handler_id):
                    return client.invoke(_handler_id, [payload])

                unsubscribe = self.event_bus.subscribe(name, event_proxy)
                if callable(unsubscribe):
                    instance.event_unsubscribers.append(unsubscribe)
                continue

            if kind == "command":
                declared = frozenset(
                    "/" + str(item).lstrip("/")
                    for item in instance.manifest.capabilities.commands
                )
                if declared and name not in declared:
                    raise PluginLoadError(
                        f"Plugin '{instance.manifest.name}' worker registered "
                        f"undeclared command '{name}'."
                    )
                if self.command_registry is None or not hasattr(
                    self.command_registry, "register"
                ):
                    continue

                def command_proxy(*args, _handler_id=handler_id, **kwargs):
                    return client.invoke(_handler_id, list(args), kwargs)

                self.command_registry.register(
                    name,
                    command_proxy,
                    help_text=str(registration.get("help_text") or ""),
                    owner_plugin_id=instance.manifest.name,
                )
                continue

            raise PluginLoadError(
                f"Plugin '{instance.manifest.name}' returned unsupported "
                f"worker registration kind '{kind}'."
            )

    async def _load_worker_async(
        self,
        instance: PluginInstance,
        snapshot_root: Path,
    ) -> PluginInstance:
        manifest = instance.manifest
        client = PluginWorkerClient(
            plugin_name=manifest.name,
            event_bus=self.event_bus,
            config_api=instance.context.config,
            workspace_root=self.workspace_root,
            permissions=manifest.permissions,
        )
        manifest_payload = {
            "name": manifest.name,
            "version": manifest.version,
            "api_version": manifest.api_version,
            "entrypoint": manifest.entrypoint,
            "permissions": sorted(manifest.permissions),
            "capabilities": {
                "tools": list(manifest.capabilities.tools),
                "providers": list(manifest.capabilities.providers),
                "skills": list(manifest.capabilities.skills),
                "hooks": list(manifest.capabilities.hooks),
                "commands": list(manifest.capabilities.commands),
                "context_sources": list(
                    manifest.capabilities.context_sources
                ),
                "ui_extensions": list(
                    manifest.capabilities.ui_extensions
                ),
            },
            "source": manifest.source,
        }
        config_payload = dict(
            getattr(instance.context.config, "_data", {}) or {}
        )
        try:
            registrations = await asyncio.to_thread(
                client.start,
                snapshot_root=snapshot_root,
                manifest=manifest_payload,
                config=config_payload,
            )
            instance.worker_client = client
            instance.worker_sandbox = dict(client.sandbox_metadata)
            instance.execution_mode = "worker"
            self._register_worker_callbacks(
                instance,
                client,
                registrations,
            )
            instance.handle = WorkerPluginHandle(client)
            instance.state = PluginState.LOADED
            return instance
        except Exception as exc:
            client.close()
            instance.state = PluginState.FAILED
            instance.last_error = str(exc)
            self._rollback(instance)
            if isinstance(exc, PluginLoadError):
                raise
            raise PluginLoadError(
                f"Failed to load plugin '{manifest.name}' in worker: {exc}"
            ) from exc

    def _rollback(self, instance: PluginInstance) -> None:
        if self.hook_registry:
            self.hook_registry.unregister(
                plugin_id=instance.manifest.name
            )
        if (
            self.tool_registry
            and hasattr(self.tool_registry, "unregister_by_owner")
        ):
            self.tool_registry.unregister_by_owner(
                instance.manifest.name
            )
        self.unload_instance(instance)

    async def load_async(
        self, manifest: PluginManifest
    ) -> PluginInstance:
        approved_digest = self._approved_digest(manifest)
        snapshot_root = prepare_trusted_plugin_snapshot(
            manifest,
            approved_digest,
            self.workspace_root,
        )
        self._validate_relative_local_imports(
            manifest, snapshot_root
        )
        instance = self._build_instance(
            manifest, snapshot_root
        )

        if manifest.entrypoint == "declarative":
            # Agent profile plugins are trusted static data: no Python execution.
            instance.handle = DefaultPluginHandle()
            instance.state = PluginState.LOADED
            return instance

        if manifest.source == "builtin":
            from kitt.extensions.builtin_plugins import shared as builtin_shared

            plugin_id = manifest.name.removeprefix("kitt-")
            if builtin_shared.supports(plugin_id):
                builtin_shared.install(instance.context, plugin_id)
                instance.handle = DefaultPluginHandle()
                instance.state = PluginState.LOADED
                return instance

        # Content trust authorizes only the verified snapshot in a worker;
        # an external manifest cannot opt itself into the host process.
        if manifest.source != "builtin" or not manifest.trusted_in_process:
            return await self._load_worker_async(
                instance,
                snapshot_root,
            )

        package_key = self._package_key(
            manifest, approved_digest
        )
        instance.module_prefix = package_key
        instance.execution_mode = "in_process"

        try:
            module_name, separator, function_name = (
                manifest.entrypoint.partition(":")
            )
            function_name = function_name if separator else "setup"
            parts, module_file, is_package = (
                self._resolve_entrypoint(
                    snapshot_root, module_name
                )
            )

            self._ensure_package(
                package_key, snapshot_root
            )
            for depth in range(1, len(parts)):
                package_name = (
                    package_key
                    + "."
                    + ".".join(parts[:depth])
                )
                package_path = snapshot_root.joinpath(
                    *parts[:depth]
                )
                self._ensure_package(
                    package_name, package_path
                )

            module_key = package_key + "." + ".".join(parts)
            kwargs = {}
            if is_package:
                kwargs["submodule_search_locations"] = [
                    str(module_file.parent)
                ]
            spec = importlib.util.spec_from_file_location(
                module_key,
                module_file,
                **kwargs,
            )
            if spec is None or spec.loader is None:
                raise PluginLoadError(
                    f"Failed creating module spec for "
                    f"'{manifest.name}'"
                )

            module = importlib.util.module_from_spec(spec)
            sys.modules[module_key] = module
            spec.loader.exec_module(module)

            setup = getattr(module, function_name, None)
            if not callable(setup):
                raise PluginLoadError(
                    f"Plugin '{manifest.name}' entrypoint "
                    f"'{function_name}' is not callable"
                )

            result = setup(instance.context)
            if inspect.isawaitable(result):
                result = await result

            if hasattr(result, "start") and hasattr(result, "stop"):
                handle: PluginHandle = result
            elif isinstance(result, tuple) and len(result) == 2:
                handle = DefaultPluginHandle(
                    start_fn=result[0],
                    stop_fn=result[1],
                )
            else:
                handle = DefaultPluginHandle()

            instance.handle = handle
            instance.state = PluginState.LOADED
            return instance
        except Exception as exc:
            instance.state = PluginState.FAILED
            instance.last_error = str(exc)
            self._rollback(instance)
            if isinstance(exc, PluginLoadError):
                raise
            raise PluginLoadError(
                f"Failed to load plugin '{manifest.name}': {exc}"
            ) from exc

    def load(
        self, manifest: PluginManifest
    ) -> PluginInstance:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            return asyncio.run(self.load_async(manifest))
        raise PluginLoadError(
            "PluginLoader.load() cannot run inside an active event loop; "
            "use await load_async()."
        )
