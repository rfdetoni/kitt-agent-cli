"""CLI commands for models catalog and provider authentication."""
from __future__ import annotations

import getpass
import sys
from typing import Optional, TYPE_CHECKING

if TYPE_CHECKING:
    from kitt.adapters.providers.auth import ProviderAuthService
    from kitt.adapters.providers.registry import ProviderRegistry


def handle_models_command(
    provider: Optional[str] = None,
    refresh: bool = False,
    verbose: bool = False,
    registry: Optional[ProviderRegistry] = None,
    root_dir: Optional[str] = None,
) -> int:
    from kitt.adapters.providers.registry import ProviderRegistry

    reg = registry or ProviderRegistry()
    if refresh:
        print("[Catalog] Refreshing models catalog from Models.dev...")
        success = reg.catalog.refresh(force=True)
        if success:
            print("\033[32m✓ Catalog refreshed successfully!\033[0m")
        else:
            print("\033[33m⚠ Offline or refresh failed; using cached/builtin catalog.\033[0m")

    router_config = None
    if root_dir:
        from kitt.adapters.providers.endpoint_security import is_reserved_provider_id
        from kitt.router.router import TaskRouter

        router_config = TaskRouter(root_dir).config
        for cp in getattr(router_config, "custom_providers", []) or []:
            cp_name = str(cp.get("name", "") or "").strip().lower()
            if not cp_name or is_reserved_provider_id(cp_name):
                continue
            try:
                reg.register_custom_provider(
                    provider_id=cp_name,
                    name=cp_name,
                    protocol=cp.get("protocol") or "openai-chat-completions",
                    base_url=cp.get("base_url") or None,
                )
            except ValueError:
                continue

    if provider:
        pid = provider.strip().lower()
        p = reg.get_provider(pid)
        if not p:
            print(f"\033[31mError: Unknown provider '{provider}'. Run 'kitt models' to list all.\033[0m")
            return 1

        base_url = None
        if router_config is not None:
            profiles = router_config.profiles.values()
            base_url = next((prof.base_url for prof in profiles if prof.backend == pid and prof.base_url), None)
        models = reg.effective_models(pid, base_url=base_url)
        if not models:
            # Try runtime discovery
            res = reg.discover_runtime_models(pid, base_url=base_url, timeout=4.0)
            models = res.models

        if not models:
            print(f"\033[90mNo models discovered for provider '{pid}'.\033[0m")
            return 0

        print(f"\n\033[1;36m=== Models for {p.name} ({pid}) ===\033[0m")
        for m in models:
            if verbose:
                tools_badge = "\033[32m[tools]\033[0m" if m.supports_tools else "\033[90m[no-tools]\033[0m"
                reason_badge = "\033[33m[reasoning]\033[0m" if m.supports_reasoning else ""
                print(f"  \033[1m{pid}/{m.id}\033[0m {tools_badge} {reason_badge}")
                print(f"    Name           : {m.name}")
                print(f"    Context Window : {m.context_window or 'N/A'}")
                print(f"    Max Output     : {m.max_output_tokens or 'N/A'}")
                print(f"    Modalities     : {','.join(m.input_modalities)} -> {','.join(m.output_modalities)}")
            else:
                print(f"{pid}/{m.id}")
        return 0

    # List all providers and their models
    providers = reg.list_providers()
    print("\n\033[1;36m=== Available Providers & Models ===\033[0m")
    for p in providers:
        models = reg.effective_models(p.id)
        print(f"\n\033[1;33m[{p.name}] ({p.id})\033[0m — Protocol: {p.protocol}")
        if not models:
            print("  \033[90m(Run 'kitt models " + p.id + "' to discover runtime models)\033[0m")
            continue
        for m in models[:12]:
            if verbose:
                tools_badge = " [tools]" if m.supports_tools else ""
                print(f"  {p.id}/{m.id} (ctx: {m.context_window}){tools_badge}")
            else:
                print(f"  {p.id}/{m.id}")
        if len(models) > 12:
            print(f"  \033[90m... and {len(models) - 12} more models (run 'kitt models {p.id}' for full list)\033[0m")
    return 0


def handle_auth_command(
    action: str,
    provider: Optional[str] = None,
    method: str = "api_key",
    secret: Optional[str] = None,
    auth_service: Optional[ProviderAuthService] = None,
) -> int:
    from kitt.adapters.providers.auth import ProviderAuthService

    auth = auth_service or ProviderAuthService()
    action = (action or "list").strip().lower()

    if action == "list":
        states = auth.authenticated()
        print("\n\033[1;36m=== Authenticated Providers ===\033[0m")
        if not states:
            print("\033[90mNo active provider credentials configured.\033[0m")
            print("To log in to a provider: \033[1mkitt auth login <provider>\033[0m")
            return 0

        for s in states:
            print(f"  • \033[1;32m{s.provider_id}\033[0m (Method: {s.auth_type}, Ref: {s.credential_ref})")
        return 0

    if action == "login":
        if not provider:
            print("\033[31mError: Missing provider name. Usage: kitt auth login <provider>\033[0m")
            return 1
        pid = provider.strip().lower()

        val = secret
        if not val:
            try:
                val = getpass.getpass(f"Enter API Key / Token for '{pid}': ").strip()
            except (KeyboardInterrupt, EOFError):
                print("\nLogin cancelled.")
                return 1

        if not val:
            print("\033[31mError: Empty secret provided.\033[0m")
            return 1

        state = auth.login(pid, val, method=method)
        print(f"\033[32m✓ Successfully authenticated {pid}! (Saved to CredentialStore as {state.credential_ref})\033[0m")
        return 0

    if action == "logout":
        if not provider:
            print("\033[31mError: Missing provider name. Usage: kitt auth logout <provider>\033[0m")
            return 1
        pid = provider.strip().lower()
        auth.logout(pid)
        print(f"\033[32m✓ Successfully logged out from {pid}.\033[0m")
        return 0

    print(f"\033[31mUnknown auth action '{action}'. Choices: list, login, logout.\033[0m")
    return 1


def handle_plugins_command(
    action: str = "list",
    name: Optional[str] = None,
    root_dir: str = ".",
) -> int:
    import asyncio
    from kitt.extensions.manager import ExtensionManager

    try:
        from kitt.daemon.client import DaemonClient
    except ModuleNotFoundError as exc:
        if exc.name and not exc.name.startswith("kitt.daemon"):
            raise
        DaemonClient = None

    ext = ExtensionManager(workspace_root=root_dir)
    manifests = ext.plugins.discover()
    action = (action or "list").strip().lower()

    async def _daemon_request(ipc_action: str, params=None):
        if DaemonClient is None:
            return None
        client = DaemonClient(workspace_root=root_dir)
        try:
            if not await client.is_running():
                return None
            payload = {"workspace": root_dir}
            if params:
                payload.update(params)
            return await client.send_request(ipc_action, payload)
        finally:
            await client.close()

    if action == "list":
        print("\n\033[1;36m=== Discovered Plugins ===\033[0m")
        if not manifests:
            print("\033[90mNo plugins found.\033[0m")
            return 0
        for plugin_id, manifest in manifests.items():
            enabled = ext.plugins.is_enabled(plugin_id, manifest)
            trusted = ext.plugin_trust.is_trusted(manifest)
            state = "enabled" if enabled else "disabled"
            trust = "trusted" if trusted else "untrusted"
            print(
                f"  • \033[1m{manifest.name}\033[0m v{manifest.version} "
                f"({manifest.source}) [{state}] [{trust}]"
            )
        return 0

    if not name:
        print(f"\033[31mError: Missing plugin name for action '{action}'.\033[0m")
        return 1
    plugin_id = name.strip().lower()
    manifest = manifests.get(plugin_id)
    if not manifest:
        print(f"\033[31mError: Plugin '{plugin_id}' not found.\033[0m")
        return 1

    if action == "inspect":
        trust = ext.plugin_trust.status(manifest)
        print(f"\n\033[1;36m=== Plugin: {manifest.name} ===\033[0m")
        print(f"  Version      : {manifest.version}")
        print(f"  API Version  : {manifest.api_version}")
        print(f"  Entrypoint   : {manifest.entrypoint}")
        print(f"  Source       : {manifest.source}")
        print(f"  Path         : {manifest.manifest_path}")
        print(f"  Permissions  : {', '.join(sorted(manifest.permissions)) or 'None'}")
        print(f"  Enabled      : {ext.plugins.is_enabled(plugin_id, manifest)}")
        trust_label = (
            "first-party distribution"
            if manifest.source == "builtin"
            else str(trust["trusted"])
        )
        print(f"  Trust         : {trust_label}")
        print(f"  Content SHA  : {trust['digest']}")
        return 0

    if action == "enable":
        daemon_res = asyncio.run(
            _daemon_request("plugin.enable", {"name": plugin_id})
        )
        if daemon_res is not None:
            if daemon_res.get("status") != "ok":
                print(f"\033[31mPlugin enable failed: {daemon_res.get('error')}\033[0m")
                return 1
            print(f"\033[32m✓ Plugin '{plugin_id}' enabled.\033[0m")
            return 0
        ext.plugins.enable(plugin_id)
        print(f"\033[32m✓ Plugin '{plugin_id}' enabled in local workspace state.\033[0m")
        return 0
    if action == "disable":
        daemon_res = asyncio.run(
            _daemon_request("plugin.disable", {"name": plugin_id})
        )
        if daemon_res is not None:
            if daemon_res.get("status") != "ok":
                print(f"\033[31mPlugin disable failed: {daemon_res.get('error')}\033[0m")
                return 1
            print(f"\033[32m✓ Plugin '{plugin_id}' disabled.\033[0m")
            return 0
        ext.plugins.disable(plugin_id)
        print(f"\033[32m✓ Plugin '{plugin_id}' disabled in local workspace state.\033[0m")
        return 0
    if action == "trust":
        if manifest.source == "builtin":
            print(
                f"\033[32m✓ '{plugin_id}' is bundled and trusted by "
                "the installed KITT distribution.\033[0m"
            )
            return 0
        try:
            digest = ext.plugin_trust.grant(manifest)
        except Exception as exc:
            print(f"\033[31mTrust grant failed: {exc}\033[0m")
            return 1
        print(f"\033[32m✓ Trusted '{plugin_id}' for exact content hash {digest[:16]}…\033[0m")
        return 0
    if action == "untrust":
        if manifest.source == "builtin":
            print(
                f"\033[33mBundled plugin '{plugin_id}' cannot be untrusted "
                "independently; disable it instead.\033[0m"
            )
            return 1
        removed = ext.plugin_trust.revoke(plugin_id)
        if removed:
            daemon_res = asyncio.run(
                _daemon_request("plugin.unload", {"name": plugin_id})
            )
            if daemon_res is not None and daemon_res.get("status") != "ok":
                print(
                    f"\033[31mTrust revoked, but active daemon unload failed: "
                    f"{daemon_res.get('error')}. Restart the daemon before continuing.\033[0m"
                )
                return 1
        print(
            f"\033[32m✓ Trust revoked for '{plugin_id}'.\033[0m"
            if removed else f"\033[90mPlugin '{plugin_id}' had no trust grant.\033[0m"
        )
        return 0
    if action == "reload":
        daemon_res = asyncio.run(
            _daemon_request("plugin.reload", {"name": plugin_id})
        )
        if daemon_res is not None:
            if daemon_res.get("status") != "ok":
                print(f"\033[31mPlugin reload failed: {daemon_res.get('error')}\033[0m")
                return 1
            print(f"\033[32m✓ Plugin '{plugin_id}' reloaded in active daemon.\033[0m")
            return 0
        async def _reload():
            await ext.plugins.reload(plugin_id)
            await ext.plugins.unload(plugin_id)
        try:
            asyncio.run(_reload())
        except Exception as exc:
            print(f"\033[31mPlugin reload validation failed: {exc}\033[0m")
            return 1
        print(
            f"\033[32m✓ Plugin '{plugin_id}' reload validated. "
            "Restart long-running KITT/daemon runtimes to pick up disk changes.\033[0m"
        )
        return 0

    print(f"\033[31mUnknown plugins action '{action}'.\033[0m")
    return 1


def handle_mcp_command(
    action: str = "list",
    server: Optional[str] = None,
    root_dir: str = ".",
) -> int:
    import asyncio
    from kitt.extensions.manager import ExtensionManager

    try:
        from kitt.daemon.client import DaemonClient
    except ModuleNotFoundError as exc:
        if exc.name and not exc.name.startswith("kitt.daemon"):
            raise
        DaemonClient = None

    ext = ExtensionManager(workspace_root=root_dir)
    action = (action or "list").strip().lower()
    servers = {cfg.server_id: cfg for cfg in ext.mcp.list_servers()}

    async def _daemon_request(ipc_action: str, params=None):
        if DaemonClient is None:
            return None
        client = DaemonClient(workspace_root=root_dir)
        try:
            if not await client.is_running():
                return None
            payload = {"workspace": root_dir}
            if params:
                payload.update(params)
            return await client.send_request(ipc_action, payload)
        finally:
            await client.close()

    if action == "list":
        print("\n\033[1;36m=== Configured MCP Servers ===\033[0m")
        if not servers:
            print("\033[90mNo MCP servers configured.\033[0m")
            return 0
        for server_id, cfg in servers.items():
            status = ext.mcp.get_server_status(server_id).value
            print(
                f"  • \033[1m{server_id}\033[0m "
                f"(Transport: {cfg.transport}, Status: {status}, Enabled: {cfg.enabled}, "
                f"Source: {cfg.source}, Trusted: {ext.mcp.is_trusted(server_id)})"
            )
        return 0

    if action == "inspect":
        if not server:
            print("\033[31mError: Missing MCP server name.\033[0m")
            return 1
        cfg = servers.get(server.strip().lower())
        if not cfg:
            print(f"\033[31mError: MCP server '{server}' not found.\033[0m")
            return 1
        print(f"\n\033[1;36m=== MCP: {cfg.server_id} ===\033[0m")
        print(f"  Transport : {cfg.transport}")
        print(f"  Command   : {cfg.command or 'N/A'}")
        print(f"  Args      : {' '.join(cfg.args)}")
        print(f"  Enabled   : {cfg.enabled}")
        print(f"  Trust     : {cfg.trust}")
        print(f"  Source    : {cfg.source}")
        print(f"  Trusted   : {ext.mcp.is_trusted(cfg.server_id)}")
        print(f"  Timeout   : {cfg.timeout_seconds}s")
        print(f"  Allow     : {cfg.allow_tools or 'all'}")
        print(f"  Deny      : {cfg.deny_tools or 'none'}")
        return 0

    if action in {"trust", "untrust"}:
        if not server:
            print("\033[31mError: Missing MCP server name.\033[0m")
            return 1
        server_id = server.strip().lower()
        if action == "trust" and server_id not in servers:
            print(
                f"\033[31mError: MCP server '{server_id}' not found.\033[0m"
            )
            return 1
        daemon_res = asyncio.run(
            _daemon_request(
                f"mcp.{action}",
                {"server_id": server_id},
            )
        )
        if daemon_res is not None:
            if daemon_res.get("status") != "ok":
                print(
                    f"\033[31mMCP {action} failed: {daemon_res.get('error')}\033[0m"
                )
                return 1
            print(
                f"\033[32m✓ MCP '{server_id}' "
                f"{'trusted' if action == 'trust' else 'untrusted'}.\033[0m"
            )
            return 0
        try:
            if action == "trust":
                ext.mcp.trust_server(server_id)
            else:
                asyncio.run(ext.mcp.untrust_server(server_id))
        except Exception as exc:
            print(f"\033[31mMCP {action} failed: {exc}\033[0m")
            return 1
        print(
            f"\033[32m✓ MCP '{server_id}' "
            f"{'trusted' if action == 'trust' else 'untrusted'}.\033[0m"
        )
        return 0

    if action == "disconnect":
        if not server:
            print("\033[31mError: Missing MCP server name.\033[0m")
            return 1
        daemon_res = asyncio.run(
            _daemon_request(
                "mcp.disconnect",
                {"server_id": server.strip().lower() if server else ""},
            )
        )
        if daemon_res is not None:
            if daemon_res.get("status") != "ok":
                print(f"\033[31mMCP disconnect failed: {daemon_res.get('error')}\033[0m")
                return 1
            print(f"\033[32m✓ MCP '{server}' disconnected.\033[0m")
            return 0
        print(
            "\033[90mStandalone CLI owns no persistent MCP transport. "
            "The long-running KITT runtime/daemon owns connections and closes them on shutdown.\033[0m"
        )
        return 0

    if action in {"connect", "tools", "resources"}:
        ipc_action = {
            "connect": "mcp.connect",
            "tools": "mcp.tools",
            "resources": "mcp.resources",
        }[action]
        daemon_res = asyncio.run(
            _daemon_request(
                ipc_action,
                {"server_id": server.strip().lower() if server else ""},
            )
        )
        if daemon_res is not None:
            if daemon_res.get("status") != "ok":
                print(f"\033[31mMCP {action} failed: {daemon_res.get('error')}\033[0m")
                return 1
            if action == "connect":
                print(
                    f"\033[32m✓ MCP '{daemon_res.get('server_id')}' connected; "
                    f"{daemon_res.get('tools', 0)} tool(s) visible.\033[0m"
                )
                return 0
            if action == "tools":
                tools = daemon_res.get("tools", [])
                print(f"\n\033[1;36m=== MCP Tools ({len(tools)}) ===\033[0m")
                for tool in tools:
                    print(f"  • \033[1m{tool.get('full_name')}\033[0m: {tool.get('description', '')}")
                return 0
            resources = daemon_res.get("resources", [])
            print(f"\n\033[1;36m=== MCP Resources ({len(resources)}) ===\033[0m")
            for resource in resources:
                print(
                    f"  • \033[1m{resource.get('name')}\033[0m "
                    f"[{resource.get('server_id')}] {resource.get('uri')}"
                )
            return 0

    async def _inspect_connected():
        clients = []
        try:
            if server:
                clients.append(await ext.mcp.connect(server))
            else:
                for cfg in ext.mcp.list_servers():
                    if cfg.enabled and (cfg.command or cfg.url):
                        clients.append(await ext.mcp.connect(cfg.server_id))
            if action == "connect":
                if not clients:
                    raise RuntimeError("No MCP server selected/eligible")
                for client in clients:
                    tools = await client.list_tools()
                    print(
                        f"\033[32m✓ MCP '{client.config.server_id}' connected; "
                        f"{len(tools)} tool(s) visible.\033[0m"
                    )
                return 0
            if action == "tools":
                tools = ext.mcp.list_tools(server)
                print(f"\n\033[1;36m=== MCP Tools ({len(tools)}) ===\033[0m")
                for tool in tools:
                    print(f"  • \033[1m{tool.full_name}\033[0m: {tool.description}")
                return 0
            if action == "resources":
                resources = []
                for client in clients:
                    resources.extend(await client.list_resources())
                print(f"\n\033[1;36m=== MCP Resources ({len(resources)}) ===\033[0m")
                for resource in resources:
                    print(f"  • \033[1m{resource.name}\033[0m [{resource.server_id}] {resource.uri}")
                return 0
            return 1
        finally:
            await ext.mcp.disconnect_all()

    if action in {"connect", "tools", "resources"}:
        try:
            return asyncio.run(_inspect_connected())
        except Exception as exc:
            print(f"\033[31mMCP {action} failed: {exc}\033[0m")
            return 1

    print(f"\033[31mUnknown MCP action '{action}'.\033[0m")
    return 1


def handle_daemon_command(action: str = "status", root_dir: str = ".") -> int:
    from kitt.daemon.process import (
        start_daemon_detached,
        run_daemon_foreground,
        stop_daemon,
        get_daemon_status,
    )

    action = (action or "status").strip().lower()

    if action == "start":
        res = start_daemon_detached(workspace=root_dir)
        if res.get("status") == "ok":
            print(f"\033[32m✓ {res.get('message')}\033[0m")
            return 0
        else:
            print(f"\033[31mError: {res.get('error')}\033[0m")
            return 1

    elif action == "run":
        run_daemon_foreground(workspace=root_dir)
        return 0

    elif action == "stop":
        res = stop_daemon(workspace=root_dir)
        if res.get("status") == "ok":
            print(f"\033[32m✓ {res.get('message')}\033[0m")
            return 0
        else:
            print(f"\033[90m{res.get('error')}\033[0m")
            return 0

    elif action == "status":
        info = get_daemon_status(workspace=root_dir)
        if info["running"]:
            print(f"\033[32m● KITT Daemon: RUNNING (PID {info['pid']})\033[0m")
            print(f"  Transport: {info['transport']} -> {info['address']}{':' + str(info['port']) if info['port'] else ''}")
        else:
            print("\033[90m○ KITT Daemon: STOPPED\033[0m")
        return 0

    print(f"\033[31mUnknown daemon action '{action}'. Choices: start, run, stop, status.\033[0m")
    return 1


def handle_sessions_command(
    root_dir: str = ".",
    *,
    limit: int = 20,
    show_all: bool = False,
    json_output: bool = False,
) -> int:
    import asyncio

    from kitt.interface.cli.operations import build_session_report, render_session_report

    async def _sessions():
        daemon_rows = None
        active_id = ""
        try:
            from kitt.daemon.client import DaemonClient
        except ModuleNotFoundError as exc:
            if exc.name and not exc.name.startswith("kitt.daemon"):
                raise
            DaemonClient = None

        if DaemonClient is not None:
            client = DaemonClient(workspace_root=root_dir)
            try:
                if await client.connect():
                    resp = await client.list_sessions(workspace=root_dir)
                    if resp.get("status") == "ok":
                        daemon_rows = resp.get("sessions", [])
                        active_id = str(resp.get("active_session_id") or "")
            finally:
                await client.close()

        effective_limit = 100 if show_all else min(100, max(1, int(limit)))
        rows = build_session_report(
            root_dir,
            daemon_rows,
            active_id=active_id,
            limit=effective_limit,
        )
        print(render_session_report(rows, json_output=json_output))
        return 0

    return asyncio.run(_sessions())


def handle_incident_command(
    root_dir: str = ".",
    *,
    since: str = "1h",
    session: Optional[str] = None,
    limit: int = 100,
    json_output: bool = False,
) -> int:
    from kitt.interface.cli.operations import collect_incidents, render_incident_report

    try:
        incidents = collect_incidents(
            root_dir,
            since=since,
            session=session,
            limit=limit,
        )
    except ValueError as exc:
        print(f"\033[31mInvalid incident window: {exc}\033[0m", file=sys.stderr)
        return 2
    print(render_incident_report(incidents, json_output=json_output))
    return 0


def handle_attach_command(session_id: str, root_dir: str = ".") -> int:
    import asyncio
    from kitt.daemon.client import DaemonClient

    async def _attach():
        client = DaemonClient(workspace_root=root_dir)
        if not await client.connect():
            print("\033[31mError: KITT Daemon is not running. Start it with 'kitt daemon start'\033[0m")
            return 1

        def on_event(evt):
            print(f"[{evt.event_type}] {evt.payload}")

        res = await client.attach(session_id, event_callback=on_event, workspace=root_dir)
        if res.get("status") == "ok":
            print(f"\033[32m✓ Attached to session {session_id}. Replaying past events:\033[0m")
            for e in res.get("events", []):
                print(f"  [{e.event_type}] {e.payload}")
            print("\033[90mListening for events... Press Ctrl+C to detach.\033[0m")
            try:
                while True:
                    await asyncio.sleep(1)
            except (KeyboardInterrupt, asyncio.CancelledError):
                await client.detach()
                print("\n\033[90mDetached from session.\033[0m")
        else:
            print(f"\033[31mFailed to attach: {res.get('error')}\033[0m")
        await client.close()
        return 0

    return asyncio.run(_attach())


def handle_detach_command(root_dir: str = ".") -> int:
    import asyncio
    from kitt.daemon.client import DaemonClient

    async def _detach():
        client = DaemonClient(workspace_root=root_dir)
        if await client.connect():
            await client.detach()
            await client.close()
            print("\033[32m✓ Detached from active session.\033[0m")
        else:
            print("\033[90mNo active daemon connection.\033[0m")
        return 0

    return asyncio.run(_detach())


def handle_resume_command(session_id: str, root_dir: str = ".") -> int:
    # Resuming validates session, restores execution context, and attaches
    return handle_attach_command(session_id, root_dir=root_dir)


def handle_doctor_command(root_dir: str = ".", reset_state: bool = False) -> int:
    from kitt.interface.cli.doctor import DoctorCheck
    doc = DoctorCheck(root_dir=root_dir)
    if reset_state:
        msg = doc.reset_state(backup=True)
        print(f"\033[32m✓ {msg}\033[0m")
        return 0

    results = doc.run_diagnostics()
    print("\n\033[1;36m=== K.I.T.T. System Diagnostics ===\033[0m")
    has_fail = False
    for r in results:
        status = r["status"]
        if status == "PASS":
            badge = "\033[32m[PASS]\033[0m"
        elif status == "WARN":
            badge = "\033[33m[WARN]\033[0m"
        elif status == "FAIL":
            badge = "\033[31m[FAIL]\033[0m"
            has_fail = True
        else:
            badge = "\033[90m[INFO]\033[0m"
        print(f"  {badge} \033[1m{r['name']}\033[0m: {r['detail']}")
    print()
    return 1 if has_fail else 0

def handle_learn_command(args) -> int:
    """Privacy-safe local optimization evidence and control/candidate windows."""
    import json

    from kitt.history.database import HistoryDatabase
    from kitt.history.repository import resolve_workspace_identity
    from kitt.learn import LearnService
    from kitt.memory.shared_client import KittMemoryClient

    db = HistoryDatabase(args.root, in_memory=bool(getattr(args, "no_history", False)))
    try:
        identity = resolve_workspace_identity(db, args.root)
        action = str(getattr(args, "learn_action", "") or "summary").lower()
        if action == "export-dataset":
            if getattr(args, "no_history", False):
                print("Dataset export requires existing local history.", file=sys.stderr)
                return 2
            from kitt.learn.verified_dataset import export_verified_dataset
            try:
                payload = export_verified_dataset(args.root, db, identity.id, limit=args.limit)
            except (ValueError, OSError) as exc:
                print(f"Dataset export refused: {exc}", file=sys.stderr)
                return 2
            print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        memory_client = None
        try:
            candidate = KittMemoryClient(timeout=0.2)
            candidate.ping()
            memory_client = candidate
        except Exception:
            memory_client = None

        service = LearnService(
            args.root,
            db,
            identity.id,
            memory_client=memory_client,
        )
        if action == "summary":
            payload = service.metrics()
        elif action == "probe":
            from dataclasses import replace
            from urllib.parse import urlsplit
            import ipaddress
            from kitt.artifacts.store import ArtifactStore
            from kitt.adapters.providers.client import LLMClient
            from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
            from kitt.router.router import TaskRouter
            from kitt.security.workspace_fs import WorkspaceFileSystem
            profile = TaskRouter(args.root).config.profiles.get(args.profile)
            if profile is None:
                raise ValueError("Unknown local probe profile")
            hostname = urlsplit(profile.base_url).hostname or ""
            try:
                loopback = ipaddress.ip_address(hostname).is_loopback
            except ValueError:
                loopback = hostname.casefold() == "localhost"
            if not loopback or profile.backend.casefold() not in {"local", "ollama", "llamacpp", "llama.cpp", "rustingstrata", "strata", "lmstudio", "lm-studio", "vllm"}:
                raise ValueError("Offline probes require a local loopback provider")
            text, _ = WorkspaceFileSystem(args.root).read_text(args.manifest, max_bytes=32000)
            manifest = json.loads(text)
            coding_trial = None
            if isinstance(manifest, dict) and "fixture" in manifest:
                from kitt.composition.learn import run_coding_trial
                coding_trial = run_coding_trial
            with LLMClient(replace(profile, max_output_tokens=min(1200 if coding_trial else 512, profile.max_output_tokens),
                                   request_timeout_seconds=min(180 if coding_trial else 60, profile.request_timeout_seconds)),
                           retry_policy=RetryPolicy(RetryConfig(max_retries=0))) as client:
                payload = service.probe(client, ArtifactStore(args.root, db), manifest, coding_trial=coding_trial)
        elif action == "undo":
            from kitt.harness.refiner import HarnessRefiner
            from kitt.harness.repository import HarnessRepository
            payload = {"rolled_back": HarnessRefiner(HarnessRepository(db)).rollback(args.refinement_id, workspace_id=identity.id)}
        elif action == "suggest":
            payload = {
                "suggestions": service.suggestions(),
                "auto_apply": False,
            }
        elif action == "experiment":
            experiment_action = str(
                getattr(args, "learn_experiment_action", "") or ""
            ).lower()
            feature = str(getattr(args, "feature", "") or "")
            if experiment_action == "start":
                payload = service.experiment_start(feature)
            elif experiment_action == "switch":
                payload = service.experiment_switch(
                    feature,
                    str(getattr(args, "arm", "") or ""),
                )
            elif experiment_action == "report":
                payload = service.experiment_report(feature)
            else:
                print(
                    "Usage: kitt learn experiment "
                    "start <feature> | switch <feature> control|candidate | "
                    "report <feature>",
                    file=sys.stderr,
                )
                return 2
        else:
            print(f"Unknown learn action: {action}", file=sys.stderr)
            return 2

        print(json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True))
        return 0
    finally:
        db.close()

