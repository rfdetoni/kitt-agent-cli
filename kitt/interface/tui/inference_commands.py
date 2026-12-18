"""TUI slash command handler for /inference."""
from __future__ import annotations

import shlex
from typing import TYPE_CHECKING, Dict, List

if TYPE_CHECKING:
    from kitt.interface.tui.app import KittUIApp


def _format_server_line(entry: Dict, status_label: str, *, rtt_ms: float | None = None, window: int | None = None, loaded_model: str | None = None) -> str:
    sid = (entry.get("server_id") or "-")[:8]
    rtt_s = f"{rtt_ms:.1f}ms" if rtt_ms is not None else "-"
    win_s = str(window) if window is not None else "-"
    mdl_s = loaded_model or "-"
    return (
        f"- {entry['name']} [{status_label}] id={sid} origin={entry['origin']} "
        f"model={mdl_s} window={win_s} rtt={rtt_s} auto={entry.get('auto_allowed', True)}"
    )


async def handle_inference_command(ui: KittUIApp, arg: str) -> None:
    """Handle /inference slash commands inside the TUI."""
    from kitt.adapters.providers.auth import ProviderAuthService
    from kitt.adapters.providers.backends.kitt_inference import KittInferenceAdapter
    from kitt.adapters.providers.endpoint_security import (
        ProviderEndpointTrustStore,
        inference_endpoint_origin,
        resolve_endpoint_credential,
    )
    from kitt.adapters.providers.inference_discovery import discover_kitt_inference_servers
    from kitt.adapters.providers.inference_registry import InferenceRegistry
    from kitt.interface.cli.inference import _probe_candidate

    try:
        tokens = shlex.split(arg.strip()) if arg.strip() else []
    except ValueError as exc:
        ui._show_result(f"Invalid /inference syntax: {exc}")
        return

    sub = tokens[0].lower() if tokens else "status"
    registry = InferenceRegistry()
    trust_store = ProviderEndpointTrustStore()
    auth_service = ProviderAuthService()
    adapter = KittInferenceAdapter()

    if sub in {"help", "-h", "--help"}:
        ui._show_result(
            "=== KITT INFERENCE ===\n"
            "/inference                          Show registered servers & status\n"
            "/inference discover [timeout]       Discover LAN servers via mDNS\n"
            "/inference add <name> <url> [ca]    Trust origin and register server\n"
            "/inference test <name>              Verify TLS, auth, /props, /v1/models, /v1/status\n"
            "/inference models <name>            List models on server\n"
            "/inference use <name> [model]       Pin server and activate model\n"
            "/inference auto [on|off] [model]    Toggle automatic selection\n"
            "/inference enable|disable <name>    Enable or disable a server\n"
            "/inference remove <name>            Remove server and close connections"
        )
        return

    if sub == "discover":
        timeout = float(tokens[1]) if len(tokens) > 1 else 3.0
        res = await ui._run_blocking(discover_kitt_inference_servers, timeout=timeout)
        lines: List[str] = ["=== KITT INFERENCE DISCOVERY ==="]
        for srv in res.servers:
            trusted = trust_store.is_trusted("kitt-inference", srv.origin_candidate)
            label = "trusted" if trusted else "pending_trust"
            lines.append(
                f"- {srv.instance_name} [{label}] id={srv.server_id[:8]} origin={srv.origin_candidate}"
            )
        if not res.servers:
            lines.append("No servers discovered.")
        for d in res.diagnostics:
            lines.append(f"diag: {d}")
        ui._show_result("\n".join(lines))
        return

    if sub == "add":
        if len(tokens) < 3:
            ui._show_result("Usage: /inference add <name> <url> [ca_file]")
            return
        name, raw_url = tokens[1], tokens[2]
        ca_file = tokens[3] if len(tokens) > 3 else None
        try:
            origin = inference_endpoint_origin(raw_url)
            record = registry.add_server(name=name, url=origin, ca_file=ca_file)
            ui._show_result(
                f"Registered '{record['name']}' origin={record['origin']} "
                f"ca={record.get('ca_file') or 'system'} (status: pending_verification)."
            )
        except Exception as exc:
            ui._show_result(f"Failed to register server: {exc}")
        return

    if sub == "test":
        if len(tokens) < 2:
            ui._show_result("Usage: /inference test <name>")
            return
        entry = registry.get_server(tokens[1])
        if not entry:
            ui._show_result(f"Unknown server '{tokens[1]}'")
            return
        cand, label, err = await ui._run_blocking(
            _probe_candidate, entry, adapter=adapter, auth_service=auth_service, trust_store=trust_store
        )
        if cand.server_id and not entry.get("server_id"):
            registry.update_server_identity(entry["name"], server_id=cand.server_id)
        display_label = "modelo_descarregado" if label == "idle_unloaded" else label
        line = _format_server_line(
            {**entry, "server_id": cand.server_id or entry.get("server_id")},
            display_label,
            rtt_ms=cand.rtt_ms,
            window=cand.context_window,
            loaded_model=cand.loaded_model,
        )
        if err:
            line += f"\nError: {err}"
        ui._show_result(line)
        return

    if sub == "models":
        if len(tokens) < 2:
            ui._show_result("Usage: /inference models <name>")
            return
        entry = registry.get_server(tokens[1])
        if not entry:
            ui._show_result(f"Unknown server '{tokens[1]}'")
            return
        try:
            api_key = resolve_endpoint_credential(
                auth_service, "kitt-inference", entry["origin"],
                credential_ref=entry.get("credential_ref"), policy=trust_store,
            )
            _props, models = await ui._run_blocking(
                adapter.probe_models, entry["origin"],
                api_key=api_key, ca_file=entry.get("ca_file"), expected_server_id=entry.get("server_id"),
            )
            lines = [
                f"- {m.id} loaded={bool((m.raw_metadata or {}).get('loaded'))} window={m.context_window or '-'}"
                for m in models
            ] or ["No models reported."]
            ui._show_result("\n".join(lines))
        except Exception as exc:
            ui._show_result(f"Error probing models: {exc}")
        return

    if sub in {"enable", "disable"}:
        if len(tokens) < 2:
            ui._show_result(f"Usage: /inference {sub} <name>")
            return
        updated = registry.set_enabled(tokens[1], sub == "enable")
        ui._show_result(
            f"Server '{tokens[1]}' {'enabled' if sub == 'enable' else 'disabled'}."
            if updated else f"Unknown server '{tokens[1]}'"
        )
        return

    if sub == "auto":
        mode_arg = tokens[1].lower() if len(tokens) > 1 else "on"
        model_arg = tokens[2] if len(tokens) > 2 else None
        if mode_arg not in {"on", "off"}:
            ui._show_result("Usage: /inference auto [on|off] [model]")
            return
        registry.set_selection(auto_select=(mode_arg == "on"), model=model_arg)
        ui._show_result(f"KITT Inference auto-selection: {mode_arg}.")
        return

    if sub == "use":
        if len(tokens) < 2:
            ui._show_result("Usage: /inference use <name> [model]")
            return
        name = tokens[1]
        model = tokens[2] if len(tokens) > 2 else None
        entry = registry.get_server(name)
        if not entry:
            ui._show_result(f"Unknown server '{name}'")
            return
        registry.set_selection(server_name=name, model=model, auto_select=False)
        ui._show_result(f"Pinned KITT Inference server '{name}' (model={model or 'auto/loaded'}).")
        return

    if sub == "remove":
        if len(tokens) < 2:
            ui._show_result("Usage: /inference remove <name>")
            return
        removed = registry.remove_server(tokens[1])
        if removed:
            try:
                adapter.close_origin(removed["origin"])
            except Exception:
                pass
        ui._show_result(
            f"Removed '{tokens[1]}' ({removed['origin']})."
            if removed else f"Unknown server '{tokens[1]}'"
        )
        return

    # Default: status / list
    snap = registry.snapshot()
    servers = registry.list_servers()
    lines = [
        f"=== KITT INFERENCE ({'auto' if snap.get('auto_select') else 'pinned:' + str(snap.get('selected_server') or 'none')}) ==="
    ]
    if not servers:
        lines.append("No servers registered. Use /inference discover or /inference add <name> <url>.")
    else:
        for entry in servers:
            cand, label, _err = await ui._run_blocking(
                _probe_candidate, entry, adapter=adapter, auth_service=auth_service, trust_store=trust_store
            )
            display_label = "modelo_descarregado" if label == "idle_unloaded" else label
            lines.append(
                _format_server_line(
                    {**entry, "server_id": cand.server_id or entry.get("server_id")},
                    display_label,
                    rtt_ms=cand.rtt_ms,
                    window=cand.context_window,
                    loaded_model=cand.loaded_model,
                )
            )
    ui._show_result("\n".join(lines))
