from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .bridge import NativeCodeEngine
from .registry_versions import compact_registry_versions
from kitt.runtime.output_retention import normalize_terminal_output


def _estimated_tokens(value: str) -> int:
    return (len(value.encode("utf-8")) + 3) // 4


def _fit_with_footer(candidate: str, footer: str, token_budget: int) -> str:
    max_bytes = max(64, min(int(token_budget or 1200), 32_000)) * 4
    payload = (candidate + footer).encode("utf-8")
    if len(payload) <= max_bytes:
        return candidate + footer

    footer_bytes = footer.encode("utf-8")
    if len(footer_bytes) >= max_bytes:
        return footer_bytes[:max_bytes].decode("utf-8", errors="ignore")

    keep = max_bytes - len(footer_bytes)
    candidate_bytes = candidate.encode("utf-8")[:keep]
    candidate_prefix = candidate_bytes.decode("utf-8", errors="ignore")
    return candidate_prefix + footer


@dataclass(frozen=True)
class OptimizedOutput:
    output: str
    changed: bool
    family: str
    raw_bytes: int
    output_bytes: int
    omitted_lines: int
    raw_sha256: str
    raw_artifact_id: str | None = None
    capture_truncated: bool = False
    raw_total_bytes: int | None = None
    raw_estimated_tokens: int = 0
    output_estimated_tokens: int = 0
    tokens_saved: int = 0
    raw_capture_available: bool = False
    full_raw_recoverable: bool = False
    artifact_error: str | None = None


class OutputOptimizer:
    def __init__(self, engine: NativeCodeEngine):
        self.engine = engine

    def optimize(
        self,
        argv: list[str],
        stdout: str,
        stderr: str,
        returncode: int,
        artifact_store: Any | None = None,
        workspace_id: str = "",
        conversation_id: str = "",
        turn_id: str = "",
        *,
        capture_truncated: bool = False,
        raw_total_bytes: int | None = None,
        token_budget: int = 1200,
    ) -> OptimizedOutput:
        token_budget = max(64, min(int(token_budget or 1200), 32_000))
        raw = stdout if not stderr else stderr if not stdout else stdout + "\n" + stderr
        registry_result = None
        # Never select a maximum from a head/tail capture. Do the semantic
        # projection before generic/native output compression can discard rows.
        if (not capture_truncated
                and (not raw_total_bytes or raw_total_bytes == len(raw.encode("utf-8")))):
            registry_result = compact_registry_versions(argv, stdout, stderr, returncode)
            if registry_result and len(registry_result["output"].encode("utf-8")) + 128 > token_budget * 4:
                registry_result = None
        if registry_result is not None:
            result = registry_result
        else:
            try:
                result = self.engine.compress_output(
                    argv, stdout, stderr, returncode, token_budget=token_budget
                )
            except TypeError:
                # Compatibility with a stale extension while the Python package is
                # upgraded. The post-processing below still enforces metadata truth.
                result = self.engine.compress_output(argv, stdout, stderr, returncode)

        proposed = str(result.get("output", raw))
        candidate = normalize_terminal_output(proposed)
        artifact_id = None
        artifact_error = None

        native_changed = candidate != raw and (bool(result.get("changed")) or candidate != proposed)
        if native_changed and raw and artifact_store is not None:
            try:
                artifact = artifact_store.put(
                    workspace_id,
                    raw,
                    "TOOL_OUTPUT_RAW",
                    f"Captured {'truncated ' if capture_truncated else ''}output for {' '.join(argv[:3])}",
                    conversation_id,
                    turn_id,
                    metadata={
                        "family": result.get("family"),
                        "sha256": result.get("raw_sha256"),
                        "captured_bytes": len(raw.encode("utf-8")),
                        "raw_total_bytes": raw_total_bytes,
                        "capture_truncated": bool(capture_truncated),
                        "token_budget": token_budget,
                    },
                )
                artifact_id = getattr(artifact, "id", None)
                if not artifact_id:
                    artifact_error = "artifact_store returned no artifact id"
            except Exception as exc:
                artifact_error = f"{type(exc).__name__}: {exc}"

        # This projection intentionally drops version evidence. If the
        # complete raw artifact could not be retained, return the captured
        # output instead of presenting an unrecoverable semantic summary.
        if registry_result is not None and not artifact_id:
            candidate = normalize_terminal_output(raw)
            native_changed = False
            result = {"family": "generic", "raw_sha256": registry_result["raw_sha256"]}

        output = candidate
        if native_changed:
            if artifact_id:
                footer = (
                    f"\n[KITT raw capture artifact: {artifact_id}; "
                    f"full={'false' if capture_truncated else 'true'}]"
                )
                if registry_result is not None and len((candidate + footer).encode("utf-8")) > token_budget * 4:
                    output = normalize_terminal_output(raw)
                else:
                    output = _fit_with_footer(candidate, footer, token_budget)
            elif raw:
                # Never claim that raw output was retained when no artifact exists.
                footer = "\n[KITT compacted output; raw capture unavailable]"
                output = _fit_with_footer(candidate, footer, token_budget)

        changed = output != raw and len(output.encode("utf-8")) < len(raw.encode("utf-8"))
        if not changed:
            output = normalize_terminal_output(raw)

        raw_tokens = _estimated_tokens(raw)
        output_tokens = _estimated_tokens(output)
        raw_capture_available = bool(artifact_id)
        full_raw_recoverable = raw_capture_available and not capture_truncated

        return OptimizedOutput(
            output=output,
            changed=changed,
            family=str(result.get("family", "generic")),
            raw_bytes=len(raw.encode("utf-8")),
            output_bytes=len(output.encode("utf-8")),
            omitted_lines=int(result.get("omitted_lines", 0)) if changed else 0,
            raw_sha256=str(result.get("raw_sha256", "")),
            raw_artifact_id=artifact_id,
            capture_truncated=bool(capture_truncated),
            raw_total_bytes=raw_total_bytes,
            raw_estimated_tokens=raw_tokens,
            output_estimated_tokens=output_tokens,
            tokens_saved=max(0, raw_tokens - output_tokens),
            raw_capture_available=raw_capture_available,
            full_raw_recoverable=full_raw_recoverable,
            artifact_error=artifact_error,
        )
