"""Regression tests for local/LAN OpenAI-compatible server support in agent-cli."""
from __future__ import annotations

import asyncio
import contextlib
import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from kitt.cli.commands import handle_models_command
from kitt.domain.entities import ModelProfile
from kitt.llm.catalog import ProviderCatalogService
from kitt.llm.client import LLMClient
from kitt.llm.domain import ProviderDiscoveryStatus
from kitt.llm.endpoint_security import ProviderEndpointTrustStore
from kitt.llm.health import ProviderHealthChecker
from kitt.llm.providers.base import LLMRequest
from kitt.llm.providers.openai_chat import (
    OpenAIChatAdapter,
    openai_chat_completions_url,
    openai_models_url,
)
from kitt.llm.registry import ProviderRegistry
from kitt.router.router import TaskRouter
from kitt.ui.model_service import _models_for_provider, _set_model_role
from kitt.ui.overlay_models import ModelSetupModel
from kitt.ui.provider_flow import (
    _apply_selected_model,
    _is_local_or_no_auth_provider,
    _persist_custom_providers,
)


class _FakeHTTPResponse:
    def __init__(self, payload: bytes, headers: dict | None = None, status: int = 200):
        self._buf = io.BytesIO(payload)
        self.headers = headers or {}
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False

    def read(self, amt: int = -1) -> bytes:
        return self._buf.read(amt)

    def __iter__(self):
        return iter(self._buf)


class LocalOpenAILanServerTests(unittest.TestCase):
    def setUp(self):
        self.tmpdir = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def test_openai_url_normalization_for_lan_endpoints(self):
        self.assertEqual(
            openai_chat_completions_url("192.168.1.50:1234"),
            "http://192.168.1.50:1234/v1/chat/completions",
        )
        self.assertEqual(
            openai_chat_completions_url("http://192.168.1.50:8000/v1/"),
            "http://192.168.1.50:8000/v1/chat/completions",
        )
        self.assertEqual(
            openai_models_url("http://192.168.1.50:8000/v1"),
            "http://192.168.1.50:8000/v1/models",
        )
        self.assertEqual(
            openai_models_url("http://192.168.1.50:8080/v1/chat/completions"),
            "http://192.168.1.50:8080/v1/models",
        )
        self.assertEqual(
            openai_models_url("http://192.168.1.50:1234"),
            "http://192.168.1.50:1234/v1/models",
        )

    def test_health_check_does_not_double_v1_prefix(self):
        captured = []

        def fake_open(req, timeout=2.0):
            captured.append(req.full_url)
            return _FakeHTTPResponse(b'{"data":[]}', status=200)

        with patch("kitt.llm.health.secure_urlopen", side_effect=fake_open):
            ok, _detail = ProviderHealthChecker.check_openai_compatible("http://192.168.1.50:8000/v1")
        self.assertTrue(ok)
        self.assertEqual(captured, ["http://192.168.1.50:8000/v1/models"])

    def test_sse_without_space_after_data_colon_streams_correctly(self):
        raw = (
            b'data:{"choices":[{"delta":{"content":"Ola "}}]}\n\n'
            b'data:{"choices":[{"delta":{"content":"LAN"},"finish_reason":"stop"}]}\n\n'
            b"data:[DONE]\n\n"
        )
        req = LLMRequest(
            model="local-qwen",
            messages=[{"role": "user", "content": "oi"}],
            base_url="http://192.168.1.50:8080/v1",
        )
        with patch("kitt.llm.providers.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
            text = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(text, "Ola LAN")

    def test_streaming_tool_call_tolerates_empty_continuation_id_and_empty_args(self):
        events = [
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "call_lan_1", "function": {"name": "list_files", "arguments": ""}}]}}]},
            {"choices": [{"delta": {"tool_calls": [{"index": 0, "id": "", "function": {"name": "", "arguments": ""}}]}, "finish_reason": "tool_calls"}]},
        ]
        raw = b"".join(b"data: " + json.dumps(e).encode() + b"\n\n" for e in events) + b"data: [DONE]\n\n"
        req = LLMRequest(
            model="qwen2.5-coder",
            messages=[{"role": "user", "content": "lista"}],
            base_url="http://192.168.1.50:1234/v1",
            tool_definitions=[{"name": "list_files", "args": {"path": "string"}}],
        )
        with patch("kitt.llm.providers.openai_chat.secure_urlopen", return_value=io.BytesIO(raw)):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertIn('"id": "call_lan_1"', out)
        self.assertIn('"name": "list_files"', out)
        self.assertIn('"arguments": {}', out)

    def test_non_streaming_json_response_is_parsed(self):
        body = json.dumps({
            "choices": [{"message": {"role": "assistant", "content": "Resposta JSON"}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3, "total_tokens": 8},
        }).encode()
        resp = _FakeHTTPResponse(body, headers={"Content-Type": "application/json; charset=utf-8"})
        usage = []
        req = LLMRequest(
            model="local-model",
            messages=[{"role": "user", "content": "hi"}],
            base_url="http://192.168.1.50:8000/v1",
            usage_callback=usage.append,
        )
        with patch("kitt.llm.providers.openai_chat.secure_urlopen", return_value=resp):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(out, "Resposta JSON")
        self.assertEqual(usage[0]["total_tokens"], 8)

    def test_retries_once_without_optional_fields_on_400(self):
        sent_payloads = []

        def fake_open(req, timeout=10.0):
            payload = json.loads(req.data.decode("utf-8"))
            sent_payloads.append(payload)
            if len(sent_payloads) == 1:
                raise urllib.error.HTTPError(
                    req.full_url,
                    400,
                    "Bad Request",
                    {},
                    io.BytesIO(b'{"error":{"message":"Unknown field: stream_options"}}'),
                )
            raw = b'data: {"choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]}\n\ndata: [DONE]\n\n'
            return io.BytesIO(raw)

        req = LLMRequest(
            model="local-model",
            messages=[{"role": "user", "content": "hi"}],
            base_url="http://192.168.1.50:1234/v1",
            tool_definitions=[{"name": "read_file", "args": {"path": "string"}}],
            usage_callback=lambda _u: None,
        )
        with patch("kitt.llm.providers.openai_chat.secure_urlopen", side_effect=fake_open):
            out = "".join(OpenAIChatAdapter().stream(req))
        self.assertEqual(out, "ok")
        self.assertEqual(len(sent_payloads), 2)
        self.assertIn("stream_options", sent_payloads[0])
        self.assertIn("parallel_tool_calls", sent_payloads[0])
        self.assertNotIn("stream_options", sent_payloads[1])
        self.assertNotIn("parallel_tool_calls", sent_payloads[1])

    def test_client_uses_openai_adapter_for_ollama_v1_lan_endpoint(self):
        profile = ModelProfile(
            backend="lan-ollama-openai",
            model="qwen2.5:14b",
            base_url="http://192.168.1.50:11434/v1",
            protocol=None,
        )
        registry = MagicMock()
        openai_adapter = MagicMock()
        openai_adapter.stream.return_value = iter(["ok"])
        registry.get_adapter_for_provider.return_value = openai_adapter
        with patch("kitt.llm.client.resolve_endpoint_credential", return_value=None):
            with LLMClient(profile, registry=registry) as client:
                self.assertEqual(list(client.chat_stream([{"role": "user", "content": "hi"}])), ["ok"])
        registry.get_adapter_for_provider.assert_called_once_with("lan-ollama-openai")
        registry.get_adapter_for_protocol.assert_not_called()

    def test_registry_discovery_sends_credentials_to_trusted_lan_server(self):
        policy = ProviderEndpointTrustStore(self.root / "trust" / "endpoints.json")
        auth = MagicMock()
        auth.resolve.return_value = "lan-secret-token"
        auth.get_default_env_var.return_value = "LAN_VLLM_API_KEY"
        auth.get_env_value.return_value = None
        reg = ProviderRegistry(
            catalog=ProviderCatalogService(cache_dir=str(self.root / "cache")),
            auth_service=auth,
            endpoint_policy=policy,
        )
        endpoint = "http://192.168.1.50:8000/v1"
        reg.register_custom_provider("lan-vllm", "LAN vLLM", protocol="openai-chat-completions", base_url=endpoint)
        policy.trust("lan-vllm", endpoint)

        response = io.BytesIO(json.dumps({"data": [{"id": "qwen2.5-32b"}]}).encode())
        with patch("kitt.llm.providers.openai_chat.secure_urlopen", return_value=response) as send:
            result = reg.discover_runtime_models("lan-vllm", base_url=endpoint)
        self.assertEqual(result.status, ProviderDiscoveryStatus.SUCCESS)
        self.assertEqual([m.id for m in result.models], ["qwen2.5-32b"])
        request = send.call_args.args[0]
        self.assertEqual(request.full_url, "http://192.168.1.50:8000/v1/models")
        self.assertEqual(request.get_header("Authorization"), "Bearer lan-secret-token")

    def test_cli_models_command_loads_custom_lan_provider_from_workspace(self):
        workspace = self.root / "ws"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        router.config.custom_providers = [{
            "name": "lan-llama",
            "base_url": "http://192.168.1.50:8080/v1",
            "backend": "openai",
            "protocol": "openai-chat-completions",
            "api_key": "",
        }]
        router.save_config(str(workspace))

        policy = ProviderEndpointTrustStore(self.root / "trust" / "endpoints.json")
        reg = ProviderRegistry(
            catalog=ProviderCatalogService(cache_dir=str(self.root / "cache")),
            endpoint_policy=policy,
        )
        response = io.BytesIO(json.dumps({"data": [{"id": "llama-3.3-local"}]}).encode())
        out = io.StringIO()
        with patch("kitt.llm.providers.openai_chat.secure_urlopen", return_value=response):
            with contextlib.redirect_stdout(out):
                code = handle_models_command("lan-llama", registry=reg, root_dir=str(workspace))
        self.assertEqual(code, 0)
        self.assertIn("lan-llama/llama-3.3-local", out.getvalue())

    def test_persist_custom_providers_succeeds_when_processor_registry_is_tool_registry(self):
        workspace = self.root / "ws-ui"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="lan-server",
            base_url="http://192.168.1.50:8000/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )
        toasts = []

        async def run_blocking(fn, *args):
            return fn(*args)

        async def no_daemon():
            return False

        # ToolRegistry-like object without register_custom_provider
        tool_registry = SimpleNamespace(tools={})
        ui = SimpleNamespace(
            runtime=SimpleNamespace(processor=SimpleNamespace(router=router, registry=tool_registry)),
            model_setup_model=setup_model,
            state=SimpleNamespace(workspace_path=str(workspace), add_toast=lambda msg, **_: toasts.append(msg)),
            _run_blocking=run_blocking,
            _ensure_daemon_management=no_daemon,
        )
        asyncio.run(_persist_custom_providers(ui))
        self.assertEqual(toasts, [])
        reloaded = TaskRouter(str(workspace))
        self.assertEqual(len(reloaded.config.custom_providers), 1)
        self.assertEqual(reloaded.config.custom_providers[0]["base_url"], "http://192.168.1.50:8000/v1")

    def test_set_model_role_sets_openai_protocol_even_from_proxy_or_port_3000(self):
        workspace = self.root / "ws-role"
        workspace.mkdir()
        router = TaskRouter(str(workspace))
        router.config.profiles["execute"] = ModelProfile(
            backend="kitt-reverse-proxy",
            model="chatgpt-web",
            base_url="http://127.0.0.1:3000",
            protocol="kitt-reverse-proxy",
        )
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="openwebui-lan",
            base_url="http://192.168.1.50:3000/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )
        toasts = []

        async def run_blocking(fn, *args):
            return fn(*args)

        async def no_daemon():
            return False

        ui = SimpleNamespace(
            runtime=SimpleNamespace(processor=SimpleNamespace(router=router)),
            model_setup_model=setup_model,
            state=SimpleNamespace(workspace_path=str(workspace), add_toast=lambda msg, **_: toasts.append(msg)),
            _role_tasks=lambda _r: ("execute", ("chat", "code-generation", "code-edit")),
            _provider_defaults=lambda _p: ("http://localhost:8000/v1", ""),
            _run_blocking=run_blocking,
            _ensure_daemon_management=no_daemon,
            _init_models_from_runtime=lambda: None,
        )
        asyncio.run(_set_model_role(ui, "principal", "qwen-lan", "openwebui-lan", None))
        prof = router.config.profiles["execute"]
        self.assertEqual(prof.backend, "openwebui-lan")
        self.assertEqual(prof.base_url, "http://192.168.1.50:3000/v1")
        self.assertEqual(prof.protocol, "openai-chat-completions")

    def test_apply_selected_model_preserves_custom_lan_base_url(self):
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="lan-llm",
            base_url="http://192.168.1.50:8000/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )
        setup_model.models = ["deepseek-coder-local"]
        setup_model.model_index = 0
        setup_model.base_url_override = None

        applied = []

        async def set_role(role, model, provider, base_url):
            applied.append((role, model, provider, base_url))

        ui = SimpleNamespace(
            model_setup_model=setup_model,
            application=None,
            state=SimpleNamespace(add_toast=lambda *_a, **_kw: None),
            _profile_for_role=lambda _r: ModelProfile(backend="ollama", model="old", base_url="http://localhost:11434"),
            _provider_defaults=lambda _p: ("http://localhost:8000/v1", ""),
            _is_local_or_no_auth_provider=lambda p, u="": _is_local_or_no_auth_provider(ui, p, u),
            _set_model_role=set_role,
        )
        with patch("pathlib.Path.home", return_value=self.root):
            asyncio.run(_apply_selected_model(ui))
            self.assertEqual(
                applied,
                [("principal", "deepseek-coder-local", "lan-llm", "http://192.168.1.50:8000/v1")],
            )
            self.assertTrue(
                ProviderEndpointTrustStore().is_trusted("lan-llm", "http://192.168.1.50:8000/v1")
            )

    def test_models_for_provider_discovers_custom_lan_models_without_cloud_fallback(self):
        setup_model = ModelSetupModel()
        setup_model.add_custom_provider(
            name="lan-studio",
            base_url="http://192.168.1.50:1234/v1",
            backend="openai",
            protocol="openai-chat-completions",
        )

        async def run_blocking(fn, *args):
            return fn(*args)

        ui = SimpleNamespace(
            model_setup_model=setup_model,
            runtime=None,
            state=SimpleNamespace(workspace_path=str(self.root)),
            _run_blocking=run_blocking,
            _is_local_or_no_auth_provider=lambda p, u="": _is_local_or_no_auth_provider(ui, p, u),
        )
        response = io.BytesIO(json.dumps({"data": [{"id": "gemma-3-27b-local"}]}).encode())
        with patch("pathlib.Path.home", return_value=self.root):
            with patch("kitt.llm.providers.openai_chat.secure_urlopen", return_value=response):
                models = asyncio.run(_models_for_provider(ui, "lan-studio", "http://192.168.1.50:1234/v1"))
            self.assertEqual(models, ["gemma-3-27b-local"])

            # When LAN server is unreachable, do NOT return cloud OpenAI models (e.g. gpt-4o)
            with patch("kitt.llm.providers.openai_chat.secure_urlopen", side_effect=OSError("unreachable")):
                fallback_models = asyncio.run(_models_for_provider(ui, "lan-studio", "http://192.168.1.50:1234/v1"))
            self.assertEqual(fallback_models, ["lan-studio-default"])
            self.assertNotIn("gpt-4o", fallback_models)


if __name__ == "__main__":
    unittest.main()
