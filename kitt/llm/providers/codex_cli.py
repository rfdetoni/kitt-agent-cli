"""Opt-in Codex CLI delegation using the user's existing ChatGPT sign-in.

Read-only execution is not equivalent to raw model inference or tool-free isolation.
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import time

from kitt.llm.domain import (
    ModelDiscoveryResult, ProviderDiscoveryStatus, ProviderHealth, ProviderAuthError,
    ProviderCapabilityError, ProviderProtocolError,
)
from kitt.llm.http_security import _ACTIVE_CANCELLATION
from kitt.llm.providers.acp_agent import _environment as _agent_environment

_MAX_OUTPUT = 4 * 1024 * 1024


def _binary():
    enabled = os.environ.get("KITT_EXTERNAL_AGENT_DELEGATION", "").split(",")
    if "codex-cli" not in {item.strip() for item in enabled}:
        raise ProviderAuthError("Codex delegation requires explicit operator authorization")
    binary = shutil.which("codex")
    if not binary:
        raise ProviderAuthError("Install Codex CLI and run codex login")
    if os.name == "nt" and Path(binary).suffix.lower() != ".exe":
        raise ProviderAuthError("Codex on Windows requires a native executable")
    return os.path.abspath(binary)


def _environment():
    # Do not forward an ambient provider API key or accept a request-selected executable.
    return _agent_environment()


def _check(base, api_key):
    if base not in (None, "", "http://127.0.0.1") or api_key:
        raise ProviderAuthError("Codex CLI uses its own local account, not an API endpoint")


def _logged_in(binary, timeout):
    try:
        result = subprocess.run([binary, "login", "status"], env=_environment(),
                                stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, timeout=min(10, timeout), check=False)
        return result.returncode == 0 and b"logged in using chatgpt" in result.stdout.lower()
    except (OSError, subprocess.TimeoutExpired):
        return False


class CodexCliAdapter:
    def stream(self, request):
        _check(request.base_url, request.api_key)
        if request.tool_definitions or request.response_format or request.context_envelope:
            raise ProviderCapabilityError("Codex CLI delegation accepts plain text only")
        if not isinstance(request.model, str) or not request.model or request.model.startswith("-"):
            raise ProviderCapabilityError("Choose a Codex model or 'default'")
        messages = []
        if request.system_prompt:
            messages.append({"role": "system", "content": request.system_prompt})
        for message in request.messages:
            if (not isinstance(message, dict) or message.get("role") not in {"system", "developer", "user", "assistant"}
                    or not isinstance(message.get("content"), str) or message.get("tool_calls")):
                raise ProviderCapabilityError("Unsupported Codex CLI message")
            messages.append({"role": message["role"], "content": message["content"]})
        prompt = ("Answer the final user message as text. Do not invoke tools or inspect files.\n"
                  + json.dumps(messages, ensure_ascii=False)).encode()
        if len(prompt) > 1024 * 1024:
            raise ProviderCapabilityError("Codex CLI prompt too large")
        binary = _binary()
        if not _logged_in(binary, request.timeout_seconds):
            raise ProviderAuthError("Codex CLI ChatGPT login required; run codex login")
        with tempfile.TemporaryDirectory(prefix="kitt-codex-") as folder:
            root = Path(folder)
            args = [binary, "exec", "--json", "--ephemeral", "--ignore-user-config",
                    "--sandbox", "read-only", "--skip-git-repo-check",
                    "-c", 'approval_policy="never"', "-c", 'web_search="disabled"']
            if request.model != "default":
                args += ["--model", request.model]
            args.append("-")
            with tempfile.TemporaryFile() as input_file, tempfile.TemporaryFile() as output:
                input_file.write(prompt)
                input_file.seek(0)
                try:
                    process = subprocess.Popen(args, cwd=root, env=_environment(), stdin=input_file,
                                               stdout=output, stderr=subprocess.DEVNULL)
                except OSError:
                    raise ProviderProtocolError("Codex CLI failed to start") from None
                deadline = time.monotonic() + max(1, request.timeout_seconds)
                cancel = _ACTIVE_CANCELLATION.get()
                try:
                    while process.poll() is None:
                        if cancel:
                            cancel.check()
                        if time.monotonic() >= deadline or os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                            raise ProviderProtocolError("Codex CLI timed out or exceeded output limit; not replayed")
                        time.sleep(0.05)
                    if process.returncode != 0 or os.fstat(output.fileno()).st_size > _MAX_OUTPUT:
                        raise ProviderProtocolError("Codex CLI failed; request not replayed")
                    output.seek(0)
                    answer = None
                    completed = False
                    for raw in output:
                        event = json.loads(raw)
                        kind = event.get("type")
                        if kind in {"error", "turn.failed"}:
                            raise ProviderProtocolError("Codex CLI turn failed")
                        if kind == "item.completed":
                            item = event.get("item", {})
                            if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                                answer = item["text"]
                            elif item.get("type") not in {"reasoning", "agent_message"}:
                                raise ProviderProtocolError("Codex CLI used a non-text action; result rejected")
                        if kind == "turn.completed":
                            completed = True
                            usage = event.get("usage", {})
                            if request.usage_callback and isinstance(usage, dict):
                                mapped = {}
                                for source, dest in (("input_tokens", "prompt_tokens"), ("output_tokens", "completion_tokens")):
                                    if type(usage.get(source)) is int and usage[source] >= 0:
                                        mapped[dest] = usage[source]
                                if len(mapped) == 2:
                                    mapped["total_tokens"] = sum(mapped.values())
                                if mapped:
                                    request.usage_callback(mapped)
                    if not completed or not answer:
                        raise ProviderProtocolError("Codex CLI returned no completed text")
                    yield answer
                except (ValueError, AttributeError):
                    raise ProviderProtocolError("Invalid Codex CLI event stream") from None
                finally:
                    if process.poll() is None:
                        process.kill()
                        process.wait(timeout=5)

    def list_models(self, base_url=None, api_key=None, timeout=5.0):
        try:
            _check(base_url, api_key)
            if not _logged_in(_binary(), timeout):
                return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)
            return ModelDiscoveryResult(ProviderDiscoveryStatus.UNSUPPORTED,
                                        message="Choose an installed Codex model manually; use default for CLI default")
        except ProviderAuthError:
            return ModelDiscoveryResult(ProviderDiscoveryStatus.AUTH_REQUIRED)

    def health(self, base_url=None, api_key=None, timeout=5.0):
        result = self.list_models(base_url, api_key, timeout)
        ok = result.status == ProviderDiscoveryStatus.UNSUPPORTED
        return ProviderHealth(status="degraded" if ok else "unhealthy",
                              authenticated=ok, error_code="MODEL_ACCESS_UNVERIFIED" if ok else result.status.value)
