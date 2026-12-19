from __future__ import annotations

import inspect
import shlex
from typing import TYPE_CHECKING, Optional, Tuple

if TYPE_CHECKING:
    from kitt.interface.tui.app import KittUIApp


def parse_model_command(arg: str) -> Tuple[str, str, Optional[str], Optional[str]]:
    tokens = shlex.split(arg) if arg else []
    if not tokens:
        return "", "", None, None

    role = tokens[0].lower()
    valid_roles = {"principal", "context", "validation", "escalation", "all"}
    if role not in valid_roles:
        return "all", tokens[0], None, tokens[1] if len(tokens) > 1 else None
    if len(tokens) == 1:
        return role, "", None, None
    if len(tokens) == 2:
        return role, tokens[1], None, None
    if len(tokens) == 3:
        return role, tokens[2], tokens[1], None
    return role, tokens[2], tokens[1], tokens[3]


async def _handle_local_decision(app: KittUIApp, tokens: list[str]) -> None:
    """Configure the agent advisor independently of reverse-proxy instances."""
    router = app.runtime.processor.router
    setting = tokens[0].lower() if tokens else "status"
    try:
        if len(tokens) <= 1 and setting in {"status", "auto", "off"}:
            if setting != "status":
                router.config.routing["decision"] = setting
                await app._run_blocking(router.save_config, app.state.workspace_path)
                if await app._ensure_daemon_management():
                    await app.bridge.reload_router()
            mode = router.config.routing.get("decision", "auto")
            profile = router.config.profiles.get(mode if mode != "auto" else "decision")
            configured = f" ({profile.backend}/{profile.model})" if profile else ""
            runtime_config = getattr(app.runtime.processor, "config", None)
            if getattr(runtime_config, "decision_mode", "auto") == "off":
                configured += " [runtime override: off]"
            app._show_result(
                f"Agent decision: {mode}{configured}. "
                "Usage: /model decision local auto|off|status|<provider> <model> [base_url]"
            )
            return
        if len(tokens) not in {2, 3}:
            raise ValueError("Usage: /model decision local <provider> <model> [base_url]")
        provider, model = tokens[:2]
        base_url = tokens[2] if len(tokens) == 3 else None
        if base_url:
            if not base_url.startswith(("http://", "https://")):
                base_url = f"http://{base_url}"
        await app._set_model_role("decision", model, provider, base_url)
        app._show_result(f"Agent decision model saved: {provider}/{model}")
    except Exception as error:
        app._show_result(f"Agent decision: {error}")


async def handle_model_command(app: KittUIApp, arg: str) -> None:
    tokens = shlex.split(arg) if arg else []
    if tokens and tokens[0].lower() == "decision":
        if len(tokens) > 1 and tokens[1].lower() == "local":
            await _handle_local_decision(app, tokens[2:])
            return
        if len(tokens) == 2 and tokens[1].lower() in {"auto", "off", "status"}:
            await _handle_local_decision(app, tokens[1:])
            return
        # Reverse-proxy decision models remain independently configured.
        if len(tokens) == 1:
            await app._open_reverse_proxy_overlay()
            return
        if len(tokens) == 2:
            from kitt.interface.tui.reverse_proxy_panel import handle_reverse_proxy_command
            await handle_reverse_proxy_command(app, "models " + shlex.quote(tokens[1]))
            return
        if len(tokens) > 4:
            app._show_result("Usage: /model decision <instance> [model] [off|shadow|assist]")
            return
        mode = tokens[3] if len(tokens) == 4 else "assist"
        try:
            instance = await app._run_blocking(
                app.reverse_proxy_client.configure_instance,
                tokens[1],
                decision_model=tokens[2],
                decision_mode=mode,
            )
            app._show_result(
                f"Decisão atualizada: {instance.id} → "
                f"{instance.decision_mode}/{instance.decision_model}"
            )
        except Exception as error:
            app._show_result(f"Modelo de decisão: {error}")
        return
    if not arg:
        await app._open_model_setup_overlay()
        return

    role, model, provider, base_url = parse_model_command(arg)
    if not model:
        app._show_result(
            "Usage: /model <principal|context|validation|all> [provider] <model> [base_url]"
        )
        return

    roles = ("principal", "context", "validation") if role == "all" else (role,)
    if base_url:
        if not base_url.startswith(("http://", "https://")):
            base_url = f"http://{base_url}"
        from kitt.adapters.providers.endpoint_security import ProviderEndpointTrustStore
        effective_provider = provider or app._profile_for_role(roles[0]).backend
        ProviderEndpointTrustStore().trust(effective_provider, base_url)
    for selected_role in roles:
        await app._set_model_role(selected_role, model, provider, base_url)
    backend = app._profile_for_role(roles[0]).backend
    app._show_result(f"{role.title()} model saved and active: {(provider or backend)}/{model}")


async def handle_setup_models_command(app: KittUIApp, arg: str) -> None:
    if arg and not arg.startswith(("http://", "https://")):
        app._show_result("Usage: /setup-models [http://server:11434]")
        return
    await app._open_model_setup_overlay(arg or None)


async def _await_if_needed(result) -> None:
    if inspect.isawaitable(result):
        await result


async def handle_add_provider_command(app: KittUIApp, arg: str) -> None:
    tokens = shlex.split(arg) if arg else []
    if not tokens:
        app._open_add_provider_overlay()
        return

    name = tokens[0].lower()
    pattern = tokens[1].lower() if len(tokens) > 1 else "ollama"
    url = tokens[2] if len(tokens) > 2 else ""

    if not url and pattern.startswith(
        ("http://", "https://", "192.", "10.", "172.", "127.", "localhost")
    ):
        url = pattern
        url_lower = url.lower().rstrip("/")
        explicit_openai = url_lower.endswith(("/v1", "/v1beta", "/chat/completions"))
        pattern = "ollama" if (not explicit_openai and ("11434" in url_lower or "ollama" in name)) else "openai"

    if not url:
        app._show_result(
            "Uso: /add-provider <nome> [ollama|openai|anthropic|gemini] <url_base> [api_key]"
        )
        return

    if not url.startswith(("http://", "https://")):
        url = f"http://{url}"

    from kitt.adapters.providers.endpoint_security import (
        ProviderEndpointTrustStore,
        is_reserved_provider_id,
    )
    if is_reserved_provider_id(name):
        app._show_result(
            f"'{name}' é um ID built-in reservado. Use um nome customizado único."
        )
        return
    ProviderEndpointTrustStore().trust(name, url)

    api_key = tokens[3] if len(tokens) > 3 else ""
    if api_key:
        from kitt.adapters.providers.auth import ProviderAuthService
        ProviderAuthService().login(name, api_key, method="api_key")

    app.model_setup_model.set_pattern_by_id(pattern)
    selected_pattern = app.model_setup_model.selected_pattern
    app.model_setup_model.add_custom_provider(
        name=name,
        base_url=url,
        backend=selected_pattern.get("default_backend", "openai"),
        protocol=selected_pattern.get("protocol", "openai-chat-completions"),
        api_key=api_key,
    )

    if hasattr(app, "_persist_custom_providers"):
        await _await_if_needed(app._persist_custom_providers())
    if hasattr(app, "_open_model_setup_overlay"):
        await _await_if_needed(app._open_model_setup_overlay(url, provider=name))

    app.state.add_toast(
        f"✓ Provedor '{name}' ({selected_pattern['label']}) adicionado com sucesso!",
        persistent=False,
    )


async def handle_edit_provider_command(app: KittUIApp, arg: str) -> None:
    tokens = shlex.split(arg) if arg else []
    if not tokens:
        app._show_result(
            "Uso: /edit-provider <nome> [nova_url] [padrao: ollama|openai|anthropic|gemini] [api_key]"
        )
        return

    name = tokens[0].lower()
    existing = app.model_setup_model.get_custom_provider(name)
    if not existing:
        app._show_result(f"Provedor customizado '{name}' não encontrado para edição.")
        return

    if len(tokens) == 1:
        app._open_edit_provider_overlay(name)
        return

    url = tokens[1] if len(tokens) > 1 else existing.get("base_url", "")
    if url and not url.startswith(("http://", "https://")):
        url = f"http://{url}"

    from kitt.adapters.providers.endpoint_security import (
        ProviderEndpointTrustStore,
        is_reserved_provider_id,
    )
    if is_reserved_provider_id(name):
        app._show_result(
            f"'{name}' é um ID built-in reservado e não pode ser editado como custom."
        )
        return
    ProviderEndpointTrustStore().trust(name, url)

    pattern = tokens[2].lower() if len(tokens) > 2 else existing.get("backend", "openai")
    app.model_setup_model.set_pattern_by_id(pattern)
    selected_pattern = app.model_setup_model.selected_pattern
    api_key = tokens[3] if len(tokens) > 3 else existing.get("api_key", "")

    app.model_setup_model.edit_custom_provider(
        name=name,
        base_url=url,
        backend=selected_pattern.get("default_backend", "openai"),
        protocol=selected_pattern.get("protocol", "openai-chat-completions"),
        api_key=api_key,
    )

    if hasattr(app, "_persist_custom_providers"):
        await _await_if_needed(app._persist_custom_providers())
    if hasattr(app, "_open_model_setup_overlay"):
        await _await_if_needed(app._open_model_setup_overlay(url, provider=name))

    app.state.add_toast(f"✓ Provedor '{name}' atualizado e persistido com sucesso!", persistent=False)


async def handle_delete_provider_command(app: KittUIApp, arg: str) -> None:
    name = arg.strip().lower() if arg else ""
    if not name:
        app._show_result("Uso: /delete-provider <nome>")
        return

    app.model_setup_model.delete_custom_provider(name)
    if hasattr(app, "_persist_custom_providers"):
        await _await_if_needed(app._persist_custom_providers())

    app.state.add_toast(f"✓ Provedor '{name}' removido.", persistent=False)


async def handle_local_limits_command(app: KittUIApp, arg: str) -> None:
    tokens = shlex.split(arg) if arg else []
    router = app.runtime.processor.router

    if not tokens:
        lines = [
            "◈ LIMITES LOCAIS DE TOOL CALLS (ENFORCE LOCAL LIMITS) ◈",
            "Permite ignorar o limite local de 8 tool calls e confiar nas mensagens/limites do chat remoto.",
            "",
            "Status por Perfil:",
        ]
        for name, profile in router.config.profiles.items():
            enforced = getattr(profile, "enforce_local_limits", True)
            status_tag = "ATIVADO (Padrão local)" if enforced else "DESATIVADO (Confiar no chat)"
            lines.append(f"  • {name:12} [{profile.backend}/{profile.model}]: {status_tag}")
        lines.extend([
            "",
            "Uso: /local-limits <role|provider|all> <on|off|ativar|desativar>",
            "Exemplo: /local-limits principal off",
            "Exemplo: /local-limits kitt-reverse-proxy off",
        ])
        app._show_result("\n".join(lines))
        return

    target = tokens[0].lower()
    val_str = tokens[1].lower() if len(tokens) > 1 else ""

    if val_str in {"on", "true", "1", "ativar", "enable"}:
        enable = True
    elif val_str in {"off", "false", "0", "desativar", "disable"}:
        enable = False
    elif not val_str:
        target_profiles = []
        if target == "all":
            target_profiles = list(router.config.profiles.keys())
        elif target in router.config.profiles:
            target_profiles = [target]
        else:
            matched = [k for k, p in router.config.profiles.items() if (p.backend or "").lower() == target]
            target_profiles = matched
        if not target_profiles:
            app._show_result(f"Alvo '{target}' não encontrado em perfis ou provedores configurados.")
            return
        first_prof = router.config.profiles[target_profiles[0]]
        enable = not getattr(first_prof, "enforce_local_limits", True)
    else:
        app._show_result("Opção inválida. Use 'on'/'ativar' ou 'off'/'desativar'.")
        return

    from dataclasses import replace
    updated = 0
    for name, profile in list(router.config.profiles.items()):
        match = (
            target == "all"
            or target == name
            or (profile.backend or "").lower() == target
            or (target in {"principal", "context", "validation"} and name == app._role_tasks(target)[0])
        )
        if match:
            router.config.profiles[name] = replace(profile, enforce_local_limits=enable)
            updated += 1

    if updated > 0:
        await app._run_blocking(router.save_config, app.state.workspace_path)
        if hasattr(app, "_ensure_daemon_management") and await app._ensure_daemon_management():
            await app.bridge.reload_router()
        status_txt = "ATIVADOS" if enable else "DESATIVADOS"
        app.state.add_toast(f"Limites locais {status_txt} para '{target}' ({updated} perfil(s) atualizados).", persistent=False)
        app._show_result(f"Limites locais de tool calls {status_txt} para: {target}")
    else:
        app._show_result(f"Nenhum perfil correspondente a '{target}' encontrado.")
