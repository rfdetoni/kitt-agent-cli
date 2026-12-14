"""Measure Ollama prompt-evaluation counters with a synthetic two-request prefix.

The script only talks to loopback Ollama, selects an already installed small
tool-capable model, sends no workspace data, and unloads the model afterward.
Prompt-evaluation counts alone do not prove KV-cache reuse.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

BASE_URL = "http://127.0.0.1:11434"
OUTPUT = Path("/tmp/kitt-local-cache-proof.json")
MAX_PARAMS = 2_000_000_000
MAX_QUANTIZED_BYTES = 2 * 1024**3
SYSTEM = (
    "You are a local prefix-cache benchmark. Use only the supplied tool for the "
    "synthetic example; never access real files. Keep the answer brief."
)
TOOLS = [{
    "type": "function",
    "function": {
        "name": "repo.read",
        "description": "Read one workspace-relative file.",
        "parameters": {
            "type": "object",
            "properties": {"path": {"type": "string"}},
            "required": ["path"],
        },
    },
}]


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def _request(path: str, payload: dict[str, Any] | None = None, timeout: float = 10) -> tuple[int, Any, float, int, str]:
    url = urllib.parse.urljoin(BASE_URL + "/", path.lstrip("/"))
    parsed = urllib.parse.urlsplit(url)
    if parsed.hostname not in {"127.0.0.1", "localhost", "::1"}:
        raise ValueError("local prefix probe refuses non-loopback endpoints")
    body = None if payload is None else json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode()
    req = urllib.request.Request(
        url,
        data=body,
        headers={"Accept": "application/json", "Content-Type": "application/json"},
        method="GET" if payload is None else "POST",
    )
    start = time.perf_counter()
    with _OPENER.open(req, timeout=timeout) as response:
        raw = response.read(2_000_000)
        elapsed_ms = (time.perf_counter() - start) * 1000
        try:
            decoded = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            decoded = raw.decode("utf-8", errors="replace")
        return response.status, decoded, elapsed_ms, len(body or b""), hashlib.sha256(body or b"").hexdigest()


def _parameter_count(text: str) -> int | None:
    match = re.fullmatch(r"\s*([0-9]+(?:\.[0-9]+)?)\s*([BM])\s*", text.upper())
    if not match:
        return None
    return int(float(match.group(1)) * (1_000_000_000 if match.group(2) == "B" else 1_000_000))


def _smallest_tool_model() -> dict[str, Any]:
    _, catalog, _, _, _ = _request("/api/tags")
    candidates = []
    for item in catalog.get("models", []):
        details = item.get("details") or {}
        size = int(item.get("size") or 0)
        params = _parameter_count(str(details.get("parameter_size") or ""))
        quantized = bool(details.get("quantization_level")) and str(details.get("quantization_level")).lower() != "unknown"
        if not (params is not None and params <= MAX_PARAMS or quantized and size <= MAX_QUANTIZED_BYTES):
            continue
        candidates.append((size, str(item.get("name") or ""), details))
    candidates.sort(key=lambda row: row[0])
    for size, name, details in candidates:
        _, shown, _, _, _ = _request("/api/show", {"name": name})
        capabilities = shown.get("capabilities", [])
        if "tools" in capabilities and "completion" in capabilities:
            return {
                "name": name,
                "size_bytes": size,
                "parameter_size": details.get("parameter_size"),
                "quantization_level": details.get("quantization_level"),
                "capabilities": capabilities,
            }
    raise RuntimeError("no already-installed small Ollama model advertises tool support")


def _metrics() -> dict[str, Any]:
    try:
        status, text, _, _, _ = _request("/metrics")
    except urllib.error.HTTPError as exc:
        return {"status": exc.code, "matching_metrics": []}
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        return {"status": "unavailable", "error_type": type(exc).__name__, "matching_metrics": []}
    matches = []
    for line in str(text).splitlines():
        if line.startswith("#") or not any(word in line.lower() for word in ("cache", "prompt_eval")):
            continue
        metric, _, value = line.partition(" ")
        matches.append({"name": metric.partition("{")[0], "value": value.strip()})
    return {"status": status, "matching_metrics": matches}


def _call(model: str, messages: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, Any]]:
    payload = {
        "model": model,
        "messages": messages,
        "tools": TOOLS,
        "stream": False,
        "keep_alive": "60s",
        "options": {"temperature": 0, "num_predict": 8, "num_ctx": 8192},
    }
    status, response, elapsed_ms, body_bytes, body_sha256 = _request("/api/chat", payload, timeout=180)
    message = response.get("message") or {}
    prefix = messages[0]["content"] + "\n" + json.dumps(
        TOOLS, ensure_ascii=False, sort_keys=True, separators=(",", ":")
    )
    metrics = {
        "http_status": status,
        "request_body_bytes": body_bytes,
        "request_body_sha256": body_sha256,
        "elapsed_ms": round(elapsed_ms, 3),
        "prefix_sha256": hashlib.sha256(prefix.encode("utf-8")).hexdigest(),
        "prefix_bytes": len(prefix.encode("utf-8")),
        "prompt_eval_count": response.get("prompt_eval_count"),
        "prompt_eval_duration_ns": response.get("prompt_eval_duration"),
        "eval_count": response.get("eval_count"),
        "eval_duration_ns": response.get("eval_duration"),
        "load_duration_ns": response.get("load_duration"),
        "total_duration_ns": response.get("total_duration"),
        "tool_call_count": len(message.get("tool_calls") or []),
        "tool_names": [call.get("function", {}).get("name") for call in message.get("tool_calls") or []],
        "message_sha256": hashlib.sha256(json.dumps(message, sort_keys=True, ensure_ascii=False).encode()).hexdigest(),
    }
    return metrics, message


def _write_artifact(artifact: dict[str, Any]) -> None:
    fd, staged = tempfile.mkstemp(prefix=".kitt-prefix-", dir=OUTPUT.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as output:
            json.dump(artifact, output, ensure_ascii=False, indent=2)
            output.write("\n")
            output.flush()
            os.fsync(output.fileno())
        os.replace(staged, OUTPUT)
    finally:
        Path(staged).unlink(missing_ok=True)


def main() -> int:
    prefix = SYSTEM + "\n" + json.dumps(TOOLS, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    prefix_bytes = prefix.encode("utf-8")
    artifact: dict[str, Any] = {
        "endpoint": BASE_URL,
        "prefix_serialization": prefix,
        "prefix_bytes": len(prefix_bytes),
        "prefix_sha256": hashlib.sha256(prefix_bytes).hexdigest(),
        "prefix_hash_scope": "Exact UTF-8 bytes of system content + newline + canonical tools JSON; Ollama's rendered/tokenized prompt bytes are not exposed by this API.",
        "requests": [],
        "metrics_before": _metrics(),
    }
    model: dict[str, Any] | None = None
    model_started_by_probe = False
    try:
        _, ps_before, _, _, _ = _request("/api/ps")
        artifact["loaded_model_count_before"] = len(ps_before.get("models", []))
        if ps_before.get("models"):
            raise RuntimeError("Ollama already has a loaded model; refusing to disturb it")
        model = _smallest_tool_model()
        artifact["selected_model"] = model
        first_messages = [
            {"role": "system", "content": SYSTEM},
            {"role": "user", "content": "Synthetic example only: call repo.read once for path cache_probe_fixture.txt."},
        ]
        model_started_by_probe = True
        first, first_assistant = _call(model["name"], first_messages)
        artifact["requests"].append(first)
        second_messages = [*first_messages, first_assistant]
        first["assistant_message_used_by_second_request"] = True
        first["assistant_thinking_field_present"] = "thinking" in first_assistant
        if first_assistant.get("tool_calls"):
            for call in first_assistant["tool_calls"]:
                call_name = call.get("function", {}).get("name", "repo.read")
                second_messages.append({
                    "role": "tool", "name": call_name,
                    "content": "Synthetic fixture result only: value=OK; no workspace file was read.",
                })
        if first_assistant.get("tool_calls"):
            first["synthetic_tool_results_added"] = len(first_assistant["tool_calls"])
        else:
            first["synthetic_tool_results_added"] = 0
        second_messages.append({"role": "user", "content": "Now answer READY."})
        second, _ = _call(model["name"], second_messages)
        artifact["requests"].append(second)
        artifact["metrics_after_requests"] = _metrics()
        artifact["prefix_hashes_identical"] = len({call["prefix_sha256"] for call in artifact["requests"]}) == 1
        artifact["cache_interpretation"] = (
            "Ollama prompt_eval counters and latency are recorded; no KV-cache reuse is inferred unless a cache-specific metric appears."
        )
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
        artifact["error"] = {"type": type(exc).__name__, "message": str(exc)[:300]}
    finally:
        model_info = artifact.get("selected_model")
        if model_info and model_started_by_probe:
            try:
                _, ps_before_unload, _, _, _ = _request("/api/ps")
                running = ps_before_unload.get("models", [])
                artifact["loaded_model_count_before_unload"] = len(running)
                running_names = {str(item.get("name", "")) for item in running}
                if model_info["name"] in running_names:
                    _, _, unload_ms, _, _ = _request("/api/generate", {
                        "model": model_info["name"], "prompt": "", "stream": False, "keep_alive": 0,
                    }, timeout=60)
                    artifact["unload_request_elapsed_ms"] = round(unload_ms, 3)
                else:
                    artifact["unload_request_skipped"] = "probe model no longer appears in Ollama /api/ps"
                _, ps_after, _, _, _ = _request("/api/ps")
                artifact["loaded_model_count_after_unload"] = len(ps_after.get("models", []))
            except (urllib.error.URLError, TimeoutError, OSError, ValueError, RuntimeError, json.JSONDecodeError) as exc:
                artifact["unload_error"] = {"type": type(exc).__name__, "message": str(exc)[:300]}
    _write_artifact(artifact)
    print(str(OUTPUT))
    print(json.dumps({
        "selected_model": artifact.get("selected_model"),
        "requests": [{key: call.get(key) for key in (
            "http_status", "request_body_bytes", "elapsed_ms", "prompt_eval_count",
            "prompt_eval_duration_ns", "eval_count", "load_duration_ns", "tool_call_count",
        )} for call in artifact.get("requests", [])],
        "cache_metrics": artifact.get("metrics_after_requests", {}).get("matching_metrics", []),
        "loaded_model_count_after_unload": artifact.get("loaded_model_count_after_unload"),
        "error": artifact.get("error"),
    }, ensure_ascii=False, separators=(",", ":")))
    return 1 if artifact.get("error") else 0


if __name__ == "__main__":
    raise SystemExit(main())
