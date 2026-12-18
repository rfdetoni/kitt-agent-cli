from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from kitt.adapters.providers.auth import ProviderAuthService
from kitt.adapters.providers.endpoint_security import (
    ProviderEndpointTrustStore,
    inference_credential_ref,
)
from kitt.adapters.providers.inference_registry import InferenceRegistry
from kitt.adapters.providers.registry import ProviderRegistry
from kitt.adapters.providers.selection import ModelSelectionService
from kitt.interface.cli.main import main as cli_main
from kitt.interface.tui.command_dispatcher import _execute_command
from kitt.interface.tui.commands import CommandRegistry
from kitt.router.router import TaskRouter
from tests.test_kitt_inference_contract import _MockInferenceState, _generate_ca_and_server_cert, _start_server


def test_cli_inference_lifecycle_and_secret_hygiene(tmp_path, monkeypatch, capsys):
    home = tmp_path / "home"
    ws = tmp_path / "ws"
    ws.mkdir()
    monkeypatch.setenv("KITT_HOME", str(home))
    monkeypatch.setenv("GPU_SECRET", "super-secret-token-value")

    ca_pem, srv_pem, key_pem = _generate_ca_and_server_cert(tmp_path)
    state = _MockInferenceState(token="super-secret-token-value")
    srv, origin = _start_server(state, tls_files=(ca_pem, srv_pem, key_pem))
    try:
        # Pre-seed an alternate secret ref 'gpu-sala' so --credential-ref gpu-sala binds cleanly
        ProviderAuthService().login("gpu-sala", "super-secret-token-value", method="api_key")

        assert cli_main([
            "--root", str(ws), "inference", "add",
            "--name", "gpu-sala",
            "--url", f"{origin}/v1",
            "--ca-file", str(ca_pem),
            "--credential-ref", "gpu-sala",
            "--json",
        ]) == 0
        add_out = json.loads(capsys.readouterr().out)
        assert add_out["ok"] is True
        assert add_out["server"]["origin"] == origin
        assert add_out["server"]["credential_ref"] == inference_credential_ref(origin)

        # Secrets must NEVER appear in inference-servers.json or list --json
        reg_text = (home / "inference-servers.json").read_text(encoding="utf-8")
        assert "super-secret-token-value" not in reg_text

        assert cli_main(["--root", str(ws), "inference", "list", "--json"]) == 0
        list_out = json.loads(capsys.readouterr().out)
        assert "super-secret-token-value" not in json.dumps(list_out)
        assert len(list_out["servers"]) == 1

        # Test basic verification (no model generation)
        assert cli_main(["--root", str(ws), "inference", "test", "gpu-sala", "--json"]) == 0
        test_out = json.loads(capsys.readouterr().out)
        assert test_out["ok"] is True
        assert test_out["server_id"] == state.server_id
        assert len(state.generate_calls) == 0

        # Models listing
        assert cli_main(["--root", str(ws), "inference", "models", "gpu-sala", "--json"]) == 0
        models_out = json.loads(capsys.readouterr().out)
        assert models_out["models"][0]["id"] == "qwen4"

        # Use pinned server + model
        assert cli_main(["--root", str(ws), "inference", "use", "gpu-sala", "--model", "qwen4", "--json"]) == 0
        use_out = json.loads(capsys.readouterr().out)
        assert use_out["ok"] is True
        assert use_out["model"] == "qwen4"
        router_text = (ws / ".kitt-router.json").read_text(encoding="utf-8")
        assert "super-secret-token-value" not in router_text

        # Doctor
        assert cli_main(["--root", str(ws), "inference", "doctor", "--probe", "--json"]) == 0
        doc_out = json.loads(capsys.readouterr().out)
        assert doc_out["servers"][0]["state"] == "ready"

        # Remove unlinks without wiping shared 'auth:gpu-sala' secret
        assert cli_main(["--root", str(ws), "inference", "remove", "gpu-sala", "--json"]) == 0
        rm_out = json.loads(capsys.readouterr().out)
        assert rm_out["ok"] is True
        assert ProviderAuthService().resolve("auth:gpu-sala") == "super-secret-token-value"
        assert not ProviderEndpointTrustStore().is_trusted("kitt-inference", origin)
    finally:
        srv.shutdown()
        srv.server_close()


def test_model_selection_service_and_tui_inference_dispatch(tmp_path, monkeypatch):
    monkeypatch.setenv("KITT_HOME", str(tmp_path / "home"))
    ws = tmp_path / "ws"
    ws.mkdir()

    state = _MockInferenceState(token="tok")
    srv, origin = _start_server(state)
    try:
        ProviderAuthService().login(
            inference_credential_ref(origin).removeprefix("auth:"), "tok", method="api_key"
        )
        # Select via ModelSelectionService on loopback HTTP
        router = TaskRouter(root_dir=str(ws))
        router.load_config(str(ws))
        reg = ProviderRegistry()
        svc = ModelSelectionService(str(ws), reg, router)
        res = asyncio.run(svc.select("execute", "kitt-inference", "qwen4", base_url=origin))
        assert res.success is True, res.error_message
        prof = router.config.profiles["execute"]
        assert prof.backend == "kitt-inference"
        assert prof.supports_tools is True

        # TUI /inference command registered and dispatches cleanly
        cmd_reg = CommandRegistry()
        assert cmd_reg.find("/inference") is not None

        shown: list[str] = []

        class _FakeUI:
            commands = cmd_reg
            state = SimpleNamespace(active_overlay=None, add_toast=lambda *_: None)
            application = None
            runtime = SimpleNamespace(canonical_root=str(ws))

            def _show_result(self, text: str):
                shown.append(text)

            async def _run_blocking(self, fn, *args, **kwargs):
                return fn(*args, **kwargs)

        InferenceRegistry().add_server(name="local-inf", url=origin)
        handled = asyncio.run(_execute_command(_FakeUI(), "/inference"))
        assert handled is True
        assert shown and "local-inf" in shown[0]
    finally:
        srv.shutdown()
        srv.server_close()
