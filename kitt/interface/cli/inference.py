"""CLI handlers for `kitt inference` server onboarding, discovery, diagnostics, and selection."""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional

from kitt.adapters.providers.auth import ProviderAuthService
from kitt.adapters.providers.backends.kitt_inference import KittInferenceAdapter
from kitt.adapters.providers.endpoint_security import (
    ProviderEndpointTrustStore,
    inference_credential_ref,
    inference_endpoint_origin,
    resolve_endpoint_credential,
)
from kitt.adapters.providers.inference_discovery import discover_kitt_inference_servers
from kitt.adapters.providers.inference_registry import InferenceRegistry
from kitt.domain.entities import DEFAULT_CONTEXT_WINDOW, ModelProfile
from kitt.domain.inference_selection import InferenceCandidate, InferenceSelector


def _emit_json(payload: Dict[str, Any]) -> None:
    print(json.dumps(payload, indent=2, ensure_ascii=False))


def _resolve_secret_for_add(
    *,
    origin: str,
    credential_ref: Optional[str],
    api_key_stdin: bool,
    api_key_env: Optional[str],
    auth_service: ProviderAuthService,
) -> Optional[str]:
    expected_ref = inference_credential_ref(origin)
    if api_key_stdin:
        secret = sys.stdin.readline().rstrip("\r\n")
        if not secret:
            raise ValueError("Empty credential received on --api-key-stdin")
        auth_service.login(expected_ref.removeprefix("auth:"), secret, method="api_key")
        return expected_ref
    if api_key_env:
        secret = os.environ.get(api_key_env, "")
        if not secret:
            raise ValueError(f"Environment variable {api_key_env!r} is empty or unset")
        auth_service.login(expected_ref.removeprefix("auth:"), secret, method="api_key")
        return expected_ref

    existing = auth_service.resolve(expected_ref)
    if existing:
        return expected_ref

    if credential_ref:
        ref = credential_ref.strip()
        candidates = (ref,) if ref.startswith(("auth:", "env:", "session:")) else (f"auth:{ref}",)
        for candidate in candidates:
            resolved = auth_service.resolve(candidate)
            if resolved:
                auth_service.login(expected_ref.removeprefix("auth:"), resolved, method="api_key")
                return expected_ref

    return expected_ref if origin.startswith("https://") or credential_ref else None


def _probe_candidate(
    entry: Dict[str, Any],
    *,
    adapter: KittInferenceAdapter,
    auth_service: ProviderAuthService,
    trust_store: ProviderEndpointTrustStore,
    timeout: float = 3.0,
) -> tuple[InferenceCandidate, str, Optional[str]]:
    origin = str(entry.get("origin") or "")
    name = str(entry.get("name") or "")
    ca_file = entry.get("ca_file")
    expected_id = entry.get("server_id")
    trusted = trust_store.is_trusted("kitt-inference", origin)
    api_key = None
    has_cred = False
    try:
        api_key = resolve_endpoint_credential(
            auth_service,
            "kitt-inference",
            origin,
            credential_ref=entry.get("credential_ref"),
            policy=trust_store,
        )
        has_cred = True
    except Exception:
        has_cred = False

    if not trusted or not has_cred:
        state_label = "pending_trust" if not trusted else "missing_credential"
        return (
            InferenceCandidate(
                name=name,
                origin=origin,
                server_id=expected_id,
                priority=int(entry.get("priority", 100)),
                enabled=bool(entry.get("enabled", True)),
                auto_allowed=bool(entry.get("auto_allowed", True)),
                trusted=trusted,
                has_credential=has_cred,
                contract_ok=False,
                status="unavailable",
                allowed_workspaces=tuple(entry.get("allowed_workspaces") or ()),
                allowed_models=tuple(entry.get("allowed_models") or ()),
            ),
            state_label,
            None,
        )

    try:
        props, models = adapter.probe_models(
            origin,
            api_key=api_key,
            timeout=timeout,
            ca_file=ca_file,
            expected_server_id=expected_id,
            force=True,
        )
        st = adapter.probe_status(
            origin,
            api_key=api_key,
            timeout=timeout,
            ca_file=ca_file,
            expected_server_id=expected_id,
            force=True,
        )
        cap_names = tuple(sorted(k for k, v in props.capabilities.items() if v is True))
        return (
            InferenceCandidate(
                name=name,
                origin=origin,
                server_id=props.server_id,
                boot_id=props.boot_id,
                priority=int(entry.get("priority", 100)),
                enabled=bool(entry.get("enabled", True)),
                auto_allowed=bool(entry.get("auto_allowed", True)),
                trusted=True,
                has_credential=True,
                contract_ok=True,
                status=st.status,
                loaded_model=props.loaded_model,
                available_models=tuple(m.id for m in models),
                model_fingerprint=props.model_fingerprint,
                context_window=props.context_window,
                capabilities=cap_names,
                allowed_workspaces=tuple(entry.get("allowed_workspaces") or ()),
                allowed_models=tuple(entry.get("allowed_models") or ()),
                active=st.active,
                capacity=st.capacity,
                queued=st.queued,
                estimated_wait_ms=st.estimated_wait_ms,
                rtt_ms=st.latency_ms,
                prefill_tps=st.prefill_tps,
                decode_tps=st.decode_tps,
                sample_age_ms=st.sample_age_ms,
            ),
            st.status,
            None,
        )
    except Exception as exc:
        msg = str(exc)
        label = "incompatible" if "contract" in msg.lower() or "mismatch" in msg.lower() else "offline"
        return (
            InferenceCandidate(
                name=name,
                origin=origin,
                server_id=expected_id,
                priority=int(entry.get("priority", 100)),
                enabled=bool(entry.get("enabled", True)),
                auto_allowed=bool(entry.get("auto_allowed", True)),
                trusted=True,
                has_credential=True,
                contract_ok=(label != "incompatible"),
                status="unavailable",
                allowed_workspaces=tuple(entry.get("allowed_workspaces") or ()),
                allowed_models=tuple(entry.get("allowed_models") or ()),
            ),
            label,
            msg,
        )


def handle_inference_command(args: argparse.Namespace) -> int:
    action = getattr(args, "inference_action", None)
    if not action:
        print("Usage: kitt inference {discover|add|list|test|models|use|placement|doctor|remove}", file=sys.stderr)
        return 2

    registry = InferenceRegistry()
    auth_service = ProviderAuthService()
    trust_store = ProviderEndpointTrustStore()
    adapter = KittInferenceAdapter()
    json_out = bool(getattr(args, "json_output", False))

    if action == "placement":
        from kitt.adapters.providers.inference_placement import PlacementError, place_prefix

        try:
            tokens = None
            if args.tokens_stdin:
                try:
                    raw = sys.stdin.read(128 * 1024 + 1)
                    if len(raw) > 128 * 1024:
                        raise ValueError
                    tokens = json.loads(raw)
                except (ValueError, UnicodeError):
                    raise PlacementError("Invalid or oversized token input") from None
            result = place_prefix(
                registry=registry, trust=trust_store, auth=auth_service,
                source=args.source, target=args.target, model=args.model,
                workspace=getattr(args, "root", ".") or ".",
                link_mbps=args.link_mbps, overhead_ms=args.overhead_ms,
                execute=args.execute, prefix_sha256=args.prefix_sha256,
                token_request=tokens, prefill=args.prefill, generate=args.generate,
                max_state_bytes=args.max_state_mib * 1024 * 1024,
                source_prefill_tps=args.source_prefill_tps, target_prefill_tps=args.target_prefill_tps,
            )
            _emit_json({"ok": True, **result})
            return 0
        except PlacementError as exc:
            _emit_json({"ok": False, "error": str(exc)})
            return 1

    if action == "discover":
        result = discover_kitt_inference_servers(timeout=float(getattr(args, "timeout", 4.0)))
        trusted_origins = {s.get("origin"): s.get("server_id") for s in registry.list_servers()}
        rows = []
        for srv in result.servers:
            reg_id = trusted_origins.get(srv.origin_candidate)
            is_trusted = trust_store.is_trusted("kitt-inference", srv.origin_candidate)
            rows.append(
                {
                    "instance_name": srv.instance_name,
                    "origin": srv.origin_candidate,
                    "addresses": list(srv.addresses),
                    "port": srv.port,
                    "server_id": srv.server_id,
                    "boot_id": srv.boot_id,
                    "tls": srv.tls,
                    "trusted": is_trusted,
                    "identity_matches_registered": (reg_id == srv.server_id) if reg_id else None,
                    "collision": srv.collision,
                    "state": "trusted" if is_trusted else "pending_trust",
                }
            )
        if json_out:
            _emit_json({"used_mdns": result.used_mdns, "servers": rows, "diagnostics": list(result.diagnostics)})
        else:
            if not rows:
                print("No KITT Inference servers discovered.")
            for row in rows:
                print(
                    f"- {row['instance_name']} origin={row['origin']} id={row['server_id'][:8]} "
                    f"state={row['state']} collision={row['collision']}"
                )
            for diag in result.diagnostics:
                print(f"diag: {diag}")
        return 0

    if action == "add":
        try:
            origin = inference_endpoint_origin(args.url)
            cred_ref = _resolve_secret_for_add(
                origin=origin,
                credential_ref=args.credential_ref,
                api_key_stdin=bool(args.api_key_stdin),
                api_key_env=args.api_key_env,
                auth_service=auth_service,
            )
            record = registry.add_server(
                name=args.name,
                url=origin,
                ca_file=args.ca_file,
                credential_ref=cred_ref,
                server_id=args.server_id,
                auto_allowed=not bool(args.no_auto),
                allowed_models=list(args.allow_model or []),
                allowed_workspaces=list(args.allow_workspace or []),
                priority=int(args.priority),
            )
        except Exception as exc:
            if json_out:
                _emit_json({"ok": False, "error": str(exc)})
            else:
                print(f"Error: {exc}", file=sys.stderr)
            return 1

        policy_desc = (
            "https_tls_strict" if origin.startswith("https://") else "private_ip_http"
        )
        out = {
            "ok": True,
            "server": record,
            "policy": policy_desc,
        }
        if json_out:
            _emit_json(out)
        else:
            print(
                f"Registered '{record['name']}' origin={record['origin']} "
                f"expected_id={record.get('server_id') or 'unverified'} "
                f"ca={record.get('ca_file') or 'system'} policy={policy_desc}"
            )
        return 0

    if action == "list":
        snap = registry.snapshot()
        servers = registry.list_servers()
        payload = {
            "version": snap["version"],
            "selected_server": snap.get("selected_server"),
            "selected_model": snap.get("selected_model"),
            "auto_select": bool(snap.get("auto_select", False)),
            "servers": servers,
        }
        if json_out:
            _emit_json(payload)
        else:
            mode = "auto" if payload["auto_select"] else f"pinned:{payload['selected_server'] or 'none'}"
            print(f"Selection: {mode} model={payload['selected_model'] or 'none'}")
            for s in servers:
                print(
                    f"- {s['name']} origin={s['origin']} id={(s.get('server_id') or '-')[:8]} "
                    f"enabled={s.get('enabled', True)} auto={s.get('auto_allowed', True)}"
                )
        return 0

    if action == "test":
        entry = registry.get_server(args.name)
        if not entry:
            msg = f"Unknown KITT Inference server '{args.name}'"
            if json_out:
                _emit_json({"ok": False, "error": msg})
            else:
                print(msg, file=sys.stderr)
            return 1
        origin = entry["origin"]
        try:
            api_key = resolve_endpoint_credential(
                auth_service,
                "kitt-inference",
                origin,
                credential_ref=entry.get("credential_ref"),
                policy=trust_store,
            )
            props = adapter.probe_props(
                origin,
                api_key=api_key,
                timeout=5.0,
                ca_file=entry.get("ca_file"),
                expected_server_id=entry.get("server_id"),
                force=True,
            )
            if not entry.get("server_id"):
                registry.update_server_identity(args.name, server_id=props.server_id)
            _props, models = adapter.probe_models(
                origin,
                api_key=api_key,
                timeout=5.0,
                ca_file=entry.get("ca_file"),
                expected_server_id=props.server_id,
                force=True,
            )
            status = adapter.probe_status(
                origin,
                api_key=api_key,
                timeout=5.0,
                ca_file=entry.get("ca_file"),
                expected_server_id=props.server_id,
                force=True,
            )
            infer_reply = None
            if getattr(args, "infer", False):
                target_model = props.loaded_model or (models[0].id if models else None)
                if not target_model:
                    raise RuntimeError("No model available for synthetic --infer test")
                from kitt.domain.providers import LLMRequest

                req = LLMRequest(
                    model=target_model,
                    messages=[{"role": "user", "content": "Responda apenas OK."}],
                    system_prompt="Responda de forma concisa.",
                    max_output_tokens=16,
                    temperature=0.0,
                    base_url=origin,
                    api_key=api_key,
                    timeout_seconds=15,
                    request_metadata={"ca_file": entry.get("ca_file"), "expected_server_id": props.server_id, "stream": False},
                )
                infer_reply = "".join(adapter.stream(req)).strip()
            result_payload = {
                "ok": True,
                "name": args.name,
                "origin": origin,
                "server_id": props.server_id,
                "boot_id": props.boot_id,
                "status": status.status,
                "loaded_model": props.loaded_model,
                "model_fingerprint": props.model_fingerprint,
                "context_window": props.context_window,
                "rtt_ms": round(status.latency_ms, 2),
                "models_count": len(models),
                "infer_ok": infer_reply is not None,
            }
            if json_out:
                _emit_json(result_payload)
            else:
                print(
                    f"OK '{args.name}' origin={origin} id={props.server_id[:8]} "
                    f"status={status.status} model={props.loaded_model or '-'} "
                    f"window={props.context_window or '-'} rtt_ms={status.latency_ms:.1f}"
                )
            return 0
        except Exception as exc:
            if json_out:
                _emit_json({"ok": False, "name": args.name, "origin": origin, "error": str(exc)})
            else:
                print(f"FAIL '{args.name}' ({origin}): {exc}", file=sys.stderr)
            return 1

    if action == "models":
        entry = registry.get_server(args.name)
        if not entry:
            msg = f"Unknown KITT Inference server '{args.name}'"
            if json_out:
                _emit_json({"ok": False, "error": msg})
            else:
                print(msg, file=sys.stderr)
            return 1
        origin = entry["origin"]
        try:
            api_key = resolve_endpoint_credential(
                auth_service,
                "kitt-inference",
                origin,
                credential_ref=entry.get("credential_ref"),
                policy=trust_store,
            )
            props, models = adapter.probe_models(
                origin,
                api_key=api_key,
                timeout=5.0,
                ca_file=entry.get("ca_file"),
                expected_server_id=entry.get("server_id"),
                force=True,
            )
            items = [
                {
                    "id": m.id,
                    "loaded": bool((m.raw_metadata or {}).get("loaded", False)),
                    "context_window": m.context_window,
                    "model_fingerprint": (m.raw_metadata or {}).get("model_fingerprint"),
                    "capabilities": list(m.capabilities),
                }
                for m in models
            ]
            if json_out:
                _emit_json({"ok": True, "server": args.name, "server_id": props.server_id, "models": items})
            else:
                for it in items:
                    print(
                        f"- {it['id']} loaded={it['loaded']} window={it['context_window'] or '-'} "
                        f"fp={(it['model_fingerprint'] or '-')[:16]}"
                    )
            return 0
        except Exception as exc:
            if json_out:
                _emit_json({"ok": False, "error": str(exc)})
            else:
                print(f"Error listing models for '{args.name}': {exc}", file=sys.stderr)
            return 1

    if action == "use":
        auto = bool(getattr(args, "auto", False))
        name = getattr(args, "name", None)
        model = getattr(args, "model", None)
        root_dir = str(Path(getattr(args, "root", ".") or ".").resolve())
        if not auto and not name:
            print("Specify a server name or --auto", file=sys.stderr)
            return 2

        chosen_entry: Optional[Dict[str, Any]] = None
        selection_reason = "pinned"
        if auto:
            servers = registry.list_servers()
            cands = [_probe_candidate(s, adapter=adapter, auth_service=auth_service, trust_store=trust_store)[0] for s in servers]
            outcome = InferenceSelector().select(
                cands,
                auto_select=True,
                workspace_id=root_dir,
                required_model=model,
            )
            if outcome.selected is None:
                if json_out:
                    _emit_json({"ok": False, "reason": outcome.reason})
                else:
                    print(f"No eligible KITT Inference server found: {outcome.reason}", file=sys.stderr)
                return 1
            chosen_entry = registry.get_server(outcome.selected.name)
            selection_reason = outcome.reason
            registry.set_selection(server_name=outcome.selected.name, model=model, auto_select=True)
        else:
            chosen_entry = registry.get_server(str(name))
            if not chosen_entry:
                msg = f"Unknown KITT Inference server '{name}'"
                if json_out:
                    _emit_json({"ok": False, "error": msg})
                else:
                    print(msg, file=sys.stderr)
                return 1
            if not chosen_entry.get("enabled", True):
                msg = f"KITT Inference server '{name}' is disabled"
                if json_out:
                    _emit_json({"ok": False, "error": msg})
                else:
                    print(msg, file=sys.stderr)
                return 1
            cand, state_label, err = _probe_candidate(
                chosen_entry, adapter=adapter, auth_service=auth_service, trust_store=trust_store
            )
            if not cand.trusted or not cand.has_credential or not cand.contract_ok:
                msg = f"Pinned server '{name}' unavailable ({state_label}: {err or 'check trust/credentials'})"
                if json_out:
                    _emit_json({"ok": False, "error": msg})
                else:
                    print(msg, file=sys.stderr)
                return 1
            target_model = model or cand.loaded_model or (cand.available_models[0] if cand.available_models else None)
            if not target_model:
                msg = f"No model specified and server '{name}' reports no loaded model"
                if json_out:
                    _emit_json({"ok": False, "error": msg})
                else:
                    print(msg, file=sys.stderr)
                return 1
            model = target_model
            registry.set_selection(server_name=chosen_entry["name"], model=model, auto_select=False)

        assert chosen_entry is not None
        origin = chosen_entry["origin"]
        try:
            from kitt.router.router import TaskRouter

            router = TaskRouter(root_dir=root_dir)
            router.load_config(root_dir)
            cand, _lbl, _err = _probe_candidate(
                chosen_entry, adapter=adapter, auth_service=auth_service, trust_store=trust_store
            )
            target_model = model or cand.loaded_model or "default"
            previous = router.config.profiles.get("execute")
            keep_context_cap = (previous is not None and previous.backend == "kitt-inference"
                                and previous.model == target_model and previous.auto_context is False
                                and (previous.base_url or "").rstrip("/").removesuffix("/v1") == origin.rstrip("/"))
            router.config.profiles["execute"] = ModelProfile(
                backend="kitt-inference",
                model=target_model,
                base_url=origin,
                protocol="kitt-inference",
                credential_ref=chosen_entry.get("credential_ref"),
                context_window=(previous.context_window if keep_context_cap else
                    (cand.context_window if cand.loaded_model == target_model else None) or DEFAULT_CONTEXT_WINDOW),
                discovered_context_window=cand.context_window if cand.loaded_model == target_model else None,
                auto_context=not keep_context_cap,
                supports_tools=("tools" in cand.capabilities),
                supports_json=("json_schema" in cand.capabilities),
                supports_grammar=("grammar" in cand.capabilities),
                supports_thinking=("thinking" in cand.capabilities),
            )
            router.save_config(root_dir)
        except Exception as exc:
            if json_out:
                _emit_json({"ok": False, "error": f"Failed saving router profile: {exc}"})
            else:
                print(f"Error updating active profile: {exc}", file=sys.stderr)
            return 1

        if json_out:
            _emit_json(
                {
                    "ok": True,
                    "selected_server": chosen_entry["name"],
                    "origin": origin,
                    "model": target_model,
                    "auto_select": auto,
                    "reason": selection_reason,
                }
            )
        else:
            print(
                f"Active KITT Inference: server='{chosen_entry['name']}' origin={origin} "
                f"model={target_model} mode={'auto' if auto else 'pinned'} ({selection_reason})"
            )
        return 0

    if action == "doctor":
        import importlib.util

        mdns_available = importlib.util.find_spec("zeroconf") is not None
        snap = registry.snapshot()
        servers = registry.list_servers()
        entries = []
        probe = bool(getattr(args, "probe", False))
        for s in servers:
            origin = s["origin"]
            trusted = trust_store.is_trusted("kitt-inference", origin)
            has_cred = bool(s.get("credential_ref") and auth_service.resolve(s["credential_ref"])) or origin.startswith("http://")
            state = "configured" if (trusted and has_cred) else ("pending_trust" if not trusted else "missing_credential")
            detail = None
            if probe:
                _cand, state, detail = _probe_candidate(s, adapter=adapter, auth_service=auth_service, trust_store=trust_store)
            entries.append(
                {
                    "name": s["name"],
                    "origin": origin,
                    "trusted": trusted,
                    "has_credential": has_cred,
                    "server_id": s.get("server_id"),
                    "ca_file": s.get("ca_file"),
                    "state": state,
                    "detail": detail,
                }
            )
        payload = {
            "mdns_zeroconf_available": mdns_available,
            "auto_select": bool(snap.get("auto_select", False)),
            "selected_server": snap.get("selected_server"),
            "selected_model": snap.get("selected_model"),
            "servers": entries,
        }
        if json_out:
            _emit_json(payload)
        else:
            print(
                f"KITT Inference Doctor: mdns={'ready' if mdns_available else 'missing_zeroconf'} "
                f"mode={'auto' if payload['auto_select'] else 'pinned'} "
                f"target={payload['selected_server'] or 'none'}"
            )
            for item in entries:
                print(
                    f"- {item['name']} origin={item['origin']} state={item['state']} "
                    f"trusted={item['trusted']} cred={item['has_credential']}"
                    + (f" detail={item['detail']}" if item["detail"] else "")
                )
        return 0

    if action == "remove":
        removed = registry.remove_server(args.name)
        if not removed:
            msg = f"Unknown KITT Inference server '{args.name}'"
            if json_out:
                _emit_json({"ok": False, "error": msg})
            else:
                print(msg, file=sys.stderr)
            return 1
        if json_out:
            _emit_json({"ok": True, "removed": removed["name"], "origin": removed["origin"]})
        else:
            print(f"Removed '{removed['name']}' ({removed['origin']}); shared secrets preserved.")
        return 0

    print(f"Unknown inference action: {action}", file=sys.stderr)
    return 2
