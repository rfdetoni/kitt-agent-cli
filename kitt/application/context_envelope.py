"""Typed context IR and deterministic provider lowering.

This module is deliberately orchestration-only. Durable memory, repository state,
tools and provider sessions remain owned by their respective K.I.T.T. services.
"""
from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from typing import Any

from kitt.domain.tokens import TokenCounter
from kitt_protocol import (
    CacheRegion,
    ContextEnvelope,
    ContextKind,
    ContextSegment,
    ContextStability,
    ContextTrust,
    RecoveryMode,
)


_CACHE_ORDER = {
    CacheRegion.FROZEN_PREFIX: 0,
    CacheRegion.SESSION_PREFIX: 1,
    CacheRegion.LIVE_ZONE: 2,
    CacheRegion.UNCACHED: 3,
}


def _canonical(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def _digest(value: Any) -> str:
    return hashlib.sha256(_canonical(value).encode("utf-8")).hexdigest()


def _token_cost(value: Any) -> int:
    return TokenCounter.count_tokens(_canonical(value))


def _truncate_body(body: Any, budget: int) -> Any:
    if _token_cost(body) <= budget:
        return body
    if not isinstance(body, dict):
        raise ValueError("Required structured context exceeds the token budget")
    text_key = next(
        (key for key in ("text", "instructions") if isinstance(body.get(key), str)),
        None,
    )
    if text_key is None:
        raise ValueError("Required structured context exceeds the token budget")
    candidate = {**body, text_key: "", "truncated": True}
    if _token_cost(candidate) > budget:
        raise ValueError("Required context metadata exceeds the token budget")
    text = body[text_key]
    low, high = 0, len(text)
    # Binary search with a final authoritative serialized-cost check.
    while low < high:
        middle = (low + high + 1) // 2
        candidate[text_key] = text[:middle]
        if _token_cost(candidate) <= budget: low = middle
        else: high = middle - 1
    candidate[text_key] = text[:low]
    if _token_cost(candidate) > budget:
        raise ValueError("Required context exceeds the token budget")
    return candidate


def _minimum_body(body: Any) -> Any:
    if isinstance(body, dict):
        minimum = dict(body)
        for key in ("text", "instructions"):
            if isinstance(minimum.get(key), str):
                minimum[key] = ""
        if isinstance(minimum.get("definitions"), list):
            definitions = minimum["definitions"]
            minimum["definitions"] = definitions[:1]
        minimum["truncated"] = True
        return minimum
    return body


def _fit_tool_schema(body: Any, budget: int) -> Any:
    """Fit a tool schema without emitting partial tool definitions."""
    if not isinstance(body, dict) or not isinstance(body.get("definitions"), list):
        raise ValueError("Required structured context exceeds the token budget")
    candidate = {**body, "definitions": list(body["definitions"]), "truncated": True}
    instructions = candidate.get("instructions")
    if isinstance(instructions, str):
        candidate["instructions"] = ""

    # Keep a deterministic prefix of complete definitions. Tool selection is
    # already prioritized by the registry; an advertised tool must stay whole.
    for definition in reversed(candidate["definitions"]):
        if _token_cost(candidate) <= budget:
            break
        candidate["definitions"].pop()
    if _token_cost(candidate) > budget:
        raise ValueError("Required tool schemas exceed the token budget")

    if isinstance(instructions, str) and instructions:
        candidate["instructions"] = instructions
        if _token_cost(candidate) > budget:
            candidate["instructions"] = ""
            low, high = 0, len(instructions)
            while low < high:
                middle = (low + high + 1) // 2
                candidate["instructions"] = instructions[:middle]
                if _token_cost(candidate) <= budget:
                    low = middle
                else:
                    high = middle - 1
            candidate["instructions"] = instructions[:low]
    return candidate


@dataclass
class ContextEnvelopeBuilder:
    epoch: str
    max_tokens: int | None = None
    max_live_tokens: int | None = None

    def __post_init__(self) -> None:
        self._segments: list[ContextSegment] = []

    def add(
        self,
        kind: ContextKind,
        body_ref: Any,
        *,
        source: str,
        trust: ContextTrust,
        stability: ContextStability,
        priority: int,
        sensitivity: str = "normal",
        recovery: RecoveryMode = RecoveryMode.NONE,
        cache_region: CacheRegion = CacheRegion.LIVE_ZONE,
        lifecycle: str = "turn",
        ttl_turns: int | None = None,
    ) -> "ContextEnvelopeBuilder":
        if body_ref is None:
            return self
        if isinstance(body_ref, str):
            if not body_ref.strip():
                return self
            body_ref = {"text": body_ref}
        digest = _digest(body_ref)
        segment = ContextSegment(
            id=f"{kind.value.lower()}-{digest[:16]}",
            kind=kind,
            source=source,
            trust=trust,
            stability=stability,
            priority=int(priority),
            sensitivity=sensitivity,
            recovery=recovery,
            cache_region=cache_region,
            lifecycle=lifecycle,
            ttl_turns=ttl_turns,
            provenance_digest=digest,
            token_cost=_token_cost(body_ref),
            body_ref=body_ref,
        )
        self._segments.append(segment)
        return self

    def build(self) -> ContextEnvelope:
        segments = sorted(
            self._segments,
            key=lambda item: (-item.priority, item.id),
        )
        budget = self.max_tokens
        if self.max_live_tokens is not None:
            # The non-frozen zone absorbs the soft diet. Account for the whole
            # frozen prefix but never cut it, even if the actual window is tight.
            frozen = sum(s.token_cost for s in segments if s.cache_region == CacheRegion.FROZEN_PREFIX)
            required_live = sum(
                s.token_cost for s in segments
                if s.cache_region != CacheRegion.FROZEN_PREFIX
                and s.kind != ContextKind.USER_INTENT and s.priority >= 90
            )
            limit = frozen + max(required_live, self.max_live_tokens)
            budget = limit if budget is None else min(budget, limit)
        if budget is not None:
            remaining = max(0, int(budget))
            fitted: list[ContextSegment] = []
            for index, segment in enumerate(segments):
                # User intent is carried by the user message and retained here for
                # provenance. It must never be dropped or rewritten for budget.
                if segment.kind == ContextKind.USER_INTENT:
                    fitted.append(segment)
                    continue
                # Frozen prefix (system contract + tool schema) is byte-stable
                # per loadout so local KV/prefix caches can reuse it across
                # turns. It is never truncated or dropped to fit a budget
                # that varies with prompt length; the live zone absorbs the
                # variance instead, and required live segments that no longer
                # fit fail explicitly below rather than silently shrinking
                # the prefix.
                if segment.cache_region == CacheRegion.FROZEN_PREFIX:
                    fitted.append(segment)
                    remaining -= segment.token_cost
                    continue
                future_required = [
                    item for item in segments[index + 1:]
                    if item.kind != ContextKind.USER_INTENT and item.priority >= 90
                ]
                reserve = sum(
                    item.token_cost
                    if item.cache_region == CacheRegion.FROZEN_PREFIX
                    else _token_cost(_minimum_body(item.body_ref))
                    for item in future_required
                )
                if segment.token_cost <= remaining:
                    if segment.token_cost <= max(0, remaining - reserve):
                        fitted.append(segment)
                        remaining -= segment.token_cost
                        continue
                if segment.priority >= 90:
                    body_budget = max(0, remaining - reserve)
                    body = (
                        _fit_tool_schema(segment.body_ref, body_budget)
                        if segment.kind == ContextKind.TOOL_SCHEMA
                        else _truncate_body(segment.body_ref, body_budget)
                    )
                    fitted.append(
                        ContextSegment(
                            id=segment.id,
                            kind=segment.kind,
                            source=segment.source,
                            trust=segment.trust,
                            stability=segment.stability,
                            priority=segment.priority,
                            sensitivity=segment.sensitivity,
                            recovery=segment.recovery,
                            cache_region=segment.cache_region,
                            lifecycle=segment.lifecycle,
                            provenance_digest=segment.provenance_digest,
                            token_cost=_token_cost(body),
                            body_ref=body,
                            ttl_turns=segment.ttl_turns,
                        )
                    )
                    remaining -= _token_cost(body)
            segments = fitted
        segments.sort(key=lambda item: (_CACHE_ORDER[item.cache_region], -item.priority, item.id))
        return ContextEnvelope(epoch=self.epoch, segments=tuple(segments))


def envelope_mapping(envelope: ContextEnvelope) -> dict[str, Any]:
    return envelope.to_mapping()


def _render_body(segment: ContextSegment) -> str:
    body = segment.body_ref
    if isinstance(body, dict):
        instructions = body.get("instructions")
        if isinstance(instructions, str) and instructions.strip():
            return instructions.strip()
        text = body.get("text")
        if isinstance(text, str):
            return text.strip()
    if isinstance(body, str):
        return body.strip()
    return _canonical(body)


_AUTHORITY_BY_KIND = {
    ContextKind.SYSTEM_INSTRUCTION: "host-instruction",
    ContextKind.TOOL_SCHEMA: "host-instruction",
    ContextKind.OUTPUT_CONTRACT: "host-instruction",
    ContextKind.PROJECT_GUIDELINE: "project-guidance",
    ContextKind.SKILL: "project-guidance",
    ContextKind.MEMORY_RECALL: "recalled-knowledge",
    ContextKind.MEMORY_CORRECTION: "recalled-knowledge",
    ContextKind.HARNESS_KNOWLEDGE: "recalled-knowledge",
}


def _segment_authority(segment: ContextSegment) -> str:
    """Authority label matching the precedence rule in the execution contract."""
    return _AUTHORITY_BY_KIND.get(segment.kind, "evidence-only")


def lower_context_envelope(
    envelope: ContextEnvelope, *, cache_regions: frozenset[CacheRegion] | None = None,
    label_host: bool = False, compact: bool = False,
) -> str:
    """Lower typed context for providers that only accept text.

    This is a one-way operation. No K.I.T.T. component is allowed to recover
    semantic categories by parsing the resulting labels. Source, trust and
    authority survive lowering so the model can apply the precedence rule
    from the execution contract instead of treating every block alike.
    """
    parts: list[str] = []
    for segment in envelope.segments:
        if segment.kind == ContextKind.USER_INTENT:
            continue
        if cache_regions is not None and segment.cache_region not in cache_regions:
            continue
        rendered = _render_body(segment)
        if not rendered:
            continue
        if compact:
            # Small local models: keep the authority signal, drop the
            # verbose source/trust metadata that costs scarce tokens.
            header = f"[CTX:{segment.kind.value} {_segment_authority(segment)}]"
        else:
            header = (
                f"[CTX:{segment.kind.value} source={segment.source} "
                f"trust={segment.trust.value} authority={_segment_authority(segment)}]"
            )
        parts.append(f"{header}\n{rendered}")
    text = "\n\n".join(parts).strip()
    if label_host and text:
        from kitt.domain.tool_protocol import host_message

        text = host_message(
            "Context assembled by the host follows; segment headers state "
            "source, trust and authority. The user's own request is the "
            "separate message after this one.\n\n" + text
        )
    return text


def envelope_token_cost(envelope: ContextEnvelope) -> int:
    return sum(segment.token_cost for segment in envelope.segments)
