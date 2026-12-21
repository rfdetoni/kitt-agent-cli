"""Operator-facing session and incident diagnostics."""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Optional

from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository, resolve_workspace_identity


_CONTROL_CHARS = re.compile(r"[\x00-\x1f\x7f-\x9f]")
_DURATION = re.compile(r"^(\d+)([smhd])$", re.IGNORECASE)
_INCIDENT_TERMS = (
    "error",
    "fail",
    "timeout",
    "timed_out",
    "retry",
    "recovery",
    "restart",
    "crash",
    "blocked",
    "cancel",
    "disconnect",
    "truncated",
)


def _clean(value: Any, limit: int = 160) -> str:
    text = _CONTROL_CHARS.sub(" ", str(value or ""))
    text = " ".join(text.split())
    return text[:limit]


def _parse_time(value: Any) -> Optional[datetime]:
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except (ValueError, OSError, OverflowError):
            return None
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _since_time(value: str, now: Optional[datetime] = None) -> datetime:
    current = (now or datetime.now(timezone.utc)).astimezone(timezone.utc)
    raw = str(value or "1h").strip()
    match = _DURATION.fullmatch(raw)
    if match:
        amount = int(match.group(1))
        unit = match.group(2).lower()
        seconds = amount * {"s": 1, "m": 60, "h": 3600, "d": 86400}[unit]
        return current - timedelta(seconds=seconds)
    parsed = _parse_time(raw)
    if parsed is None:
        raise ValueError(
            "--since must be an ISO-8601 timestamp or a duration such as 30m, 2h or 1d"
        )
    return parsed


def _human_age(seconds: Optional[float]) -> str:
    if seconds is None:
        return "-"
    value = max(0, int(seconds))
    if value < 60:
        return f"{value}s"
    if value < 3600:
        return f"{value // 60}m"
    if value < 86400:
        return f"{value // 3600}h"
    return f"{value // 86400}d"


_CACHE_FIELDS = (
    "prompt_tokens", "cached_tokens", "new_prefill_tokens", "prompt_n", "cache_n",
    "prompt_ms", "ttft_ms", "first_divergent_message_index",
)


def _latest_provider_cache(conn, conversation_id):
    row = conn.execute(
        "SELECT payload_json FROM session_events WHERE conversation_id=? "
        "AND event_type='ContextCacheObserved' ORDER BY sequence DESC LIMIT 1",
        (conversation_id,),
    ).fetchone()
    if row is None:
        return None
    try:
        payload = json.loads(row[0])
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    return {key: value if type(value) in (int, float)
            and 0 <= value <= 1_000_000_000_000 and math.isfinite(value) else None
            for key in _CACHE_FIELDS if (value := payload.get(key)) is not None or key in payload}


def build_session_report(
    root_dir: str,
    sessions: Optional[Iterable[dict[str, Any]]] = None,
    *,
    active_id: str = "",
    limit: int = 20,
    now: Optional[float] = None,
) -> list[dict[str, Any]]:
    """Enrich daemon/local session rows from the Agent's durable SQLite state."""
    cap = min(100, max(1, int(limit)))
    db = HistoryDatabase(root_dir)
    try:
        if sessions is None:
            identity = resolve_workspace_identity(db, root_dir)
            repo = HistoryRepository(db)
            source_rows = repo.list_conversations(identity.id, limit=cap)
        else:
            source_rows = list(sessions)[:cap]

        current = float(
            now if now is not None else datetime.now(timezone.utc).timestamp()
        )
        rows: list[dict[str, Any]] = []
        with db.get_connection() as conn:
            for raw in source_rows:
                sid = str(raw.get("id") or "")
                if not sid:
                    continue
                conversation = conn.execute(
                    """SELECT c.status, c.updated_at, c.last_turn_at,
                              r.value_json AS runtime_binding
                       FROM conversations c
                       LEFT JOIN runtime_states r ON r.workspace_id=c.workspace_id
                         AND r.conversation_id=c.id
                         AND r.state_key='conversation.runtime.binding'
                         AND (r.expires_at IS NULL OR r.expires_at >= strftime('%s','now'))
                       WHERE c.id=?""",
                    (sid,),
                ).fetchone()
                latest = conn.execute(
                    """SELECT state, mode, semantic_intent, started_at,
                              completed_at, error_code
                       FROM turns WHERE conversation_id=?
                       ORDER BY ordinal DESC LIMIT 1""",
                    (sid,),
                ).fetchone()
                usage = conn.execute(
                    """SELECT COALESCE(SUM(input_tokens),0),
                              COALESCE(SUM(output_tokens),0)
                       FROM telemetry_events WHERE conversation_id=?""",
                    (sid,),
                ).fetchone()

                last_activity = None
                if latest:
                    last_activity = latest["completed_at"] or latest["started_at"]
                if last_activity is None and conversation:
                    last_activity = (
                        conversation["last_turn_at"]
                        or conversation["updated_at"]
                    )
                age_seconds = (
                    max(0.0, current - float(last_activity))
                    if last_activity is not None
                    else None
                )
                status = raw.get("status")
                if not status and conversation:
                    status = conversation["status"]

                runtime_binding = None
                if conversation and conversation["runtime_binding"]:
                    try:
                        candidate = json.loads(conversation["runtime_binding"])
                        if isinstance(candidate, dict):
                            # Report only operational metadata, never the config
                            # or connection credentials.
                            runtime_binding = {
                                "backend": _clean(candidate.get("backend"), 32),
                                "state": _clean(candidate.get("state"), 32),
                                "runtime_id": _clean(candidate.get("runtime_id"), 128),
                            }
                    except (ValueError, TypeError):
                        pass
                rows.append(
                    {
                        "runtime_binding": runtime_binding,
                        "id": sid,
                        "title": _clean(raw.get("title") or sid, 120),
                        "status": _clean(status or "UNKNOWN", 32),
                        "active": sid == active_id,
                        "last_state": _clean(
                            latest["state"] if latest else "",
                            32,
                        ),
                        "activity": _clean(
                            (latest["semantic_intent"] or latest["mode"])
                            if latest
                            else "",
                            48,
                        ),
                        "last_error": _clean(
                            latest["error_code"] if latest else "",
                            200,
                        ),
                        "age_seconds": age_seconds,
                        "age": _human_age(age_seconds),
                        "input_tokens": int(usage[0] if usage else 0),
                        "output_tokens": int(usage[1] if usage else 0),
                        "agentic": _agentic_metrics(conn, sid),
                        "latest_provider_cache": _latest_provider_cache(conn, sid),
                    }
                )
        return rows
    finally:
        db.close()


def render_session_report(
    rows: list[dict[str, Any]],
    *,
    json_output: bool = False,
) -> str:
    if json_output:
        return json.dumps({"sessions": rows}, indent=2, ensure_ascii=False)
    if not rows:
        return "No KITT sessions found."

    header = (
        f"{'ID':12}  {'STATUS':12}  {'TURN':12}  "
        f"{'AGE':>6}  {'TOKENS':>9}  TITLE"
    )
    lines = ["=== KITT Sessions ===", header, "-" * len(header)]
    for row in rows:
        marker = "*" if row.get("active") else " "
        tokens = int(row.get("input_tokens", 0)) + int(row.get("output_tokens", 0))
        lines.append(
            f"{marker}{str(row.get('id', ''))[:11]:11}  "
            f"{str(row.get('status', ''))[:12]:12}  "
            f"{str(row.get('last_state', ''))[:12]:12}  "
            f"{str(row.get('age', '-')):>6}  "
            f"{tokens:>9}  {row.get('title', '')}"
        )
        binding = row.get("runtime_binding")
        if binding:
            lines.append(f"  runtime: {binding['backend']} / {binding['state']} / {binding['runtime_id']}")
        cache = row.get("latest_provider_cache")
        if cache:
            shown = [f"{key}={value}" for key, value in cache.items() if value is not None]
            if "cached_tokens" in cache and cache.get("new_prefill_tokens") is None:
                shown.append("new_prefill_tokens=unknown")
            if shown:
                lines.append("  cache: " + " ".join(shown))
        detail = row.get("last_error")
        if detail:
            lines.append(f"  error: {detail}")
    return "\n".join(lines)


def _candidate_logs(root_dir: str) -> list[Path]:
    root = Path(root_dir).expanduser().resolve(strict=False)
    candidates: dict[str, Path] = {}
    configured = str(
        os.getenv("KITT_LOG_FILE", "")
        or os.getenv("KITT_DEBUG_LOG", "")
    ).strip()
    if configured:
        path = Path(configured).expanduser().resolve(strict=False)
        if path.is_file():
            candidates[str(path)] = path
    for folder in (root / ".kitt" / "logs", root / ".kitt" / "daemon"):
        if not folder.is_dir():
            continue
        for path in folder.rglob("*.log*"):
            if path.is_file():
                candidates[str(path.resolve(strict=False))] = path
    return sorted(
        candidates.values(),
        key=lambda path: path.stat().st_mtime if path.exists() else 0.0,
        reverse=True,
    )[:32]


def _tail_json_lines(path: Path, max_bytes: int = 4 * 1024 * 1024):
    try:
        with path.open("rb") as handle:
            size = path.stat().st_size
            start = max(0, size - max_bytes)
            handle.seek(start)
            if start:
                handle.readline()
            for raw in handle:
                try:
                    line = raw.decode("utf-8", "replace").strip()
                    if line:
                        yield json.loads(line)
                except (json.JSONDecodeError, UnicodeError):
                    continue
    except (OSError, ValueError):
        return


def collect_incidents(
    root_dir: str,
    *,
    since: str = "1h",
    session: Optional[str] = None,
    limit: int = 100,
    now: Optional[datetime] = None,
) -> list[dict[str, Any]]:
    cutoff = _since_time(since, now=now)
    session_filter = str(session or "").strip().casefold()
    cap = min(500, max(1, int(limit)))
    incidents: list[dict[str, Any]] = []

    for path in _candidate_logs(root_dir):
        for record in _tail_json_lines(path):
            if not isinstance(record, dict):
                continue
            timestamp = _parse_time(record.get("ts"))
            if timestamp is None or timestamp < cutoff:
                continue
            level = str(record.get("level") or "INFO").upper()
            extra = record.get("extra_data")
            extra = extra if isinstance(extra, dict) else {}
            event = str(extra.get("event") or record.get("msg") or "")
            haystack = json.dumps(
                {
                    "event": event,
                    "module": record.get("module"),
                    "extra": extra,
                },
                ensure_ascii=False,
                default=str,
            ).casefold()
            if session_filter and session_filter not in haystack:
                continue
            is_stream = event in {"llm.request", "llm.response.complete", "llm.response.error"}
            interesting = (
                is_stream
                or level in {"WARNING", "WARN", "ERROR", "CRITICAL"}
                or any(term in haystack for term in _INCIDENT_TERMS)
            )
            if not interesting:
                continue

            error = extra.get("error")
            if isinstance(error, dict):
                error = error.get("message") or error.get("type")
            detail = _clean(error or record.get("msg") or event, 240)
            subject = ""
            for key in (
                "session_id",
                "conversation_id",
                "turn_id",
                "child_id",
                "model",
            ):
                if extra.get(key):
                    subject = _clean(extra.get(key), 80)
                    break
            if event == "llm.response.complete":
                metrics = {
                    key: extra[key]
                    for key in ("chunk_count", "bytes", "sha256", "outcome", "ttft_ms",
                                "prefill_ms", "decode_ms", "tokens_per_second", "cached_tokens")
                    if type(extra.get(key)) in {int, float}
                }
                for key, pattern in (("sha256", r"[0-9a-f]{16,64}"),
                                     ("outcome", r"success|error|interrupted")):
                    value = extra.get(key)
                    if isinstance(value, str) and re.fullmatch(pattern, value):
                        metrics[key] = value
                detail = _clean(json.dumps(metrics, sort_keys=True), 400)
            incidents.append(
                {
                    "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
                    "level": level,
                    "event": _clean(event, 120),
                    "subject": subject,
                    "detail": detail,
                    "source": path.name,
                }
            )

    incidents.sort(key=lambda item: item["timestamp"])
    return incidents[-cap:]


def render_incident_report(
    incidents: list[dict[str, Any]],
    *,
    json_output: bool = False,
) -> str:
    if json_output:
        return json.dumps(
            {"incidents": incidents},
            indent=2,
            ensure_ascii=False,
        )
    if not incidents:
        return "No noteworthy KITT events found in the selected window."
    lines = ["=== KITT Incident Timeline ==="]
    for item in incidents:
        subject = f" [{item['subject']}]" if item.get("subject") else ""
        lines.append(
            f"{item['timestamp']} {item['level']:<8} "
            f"{item['event']}{subject} - {item['detail']}"
        )
    return "\n".join(lines)


def _agentic_metrics(conn, conversation_id):
    """Bounded aggregates from durable host events, without tool stdout/prompts."""
    counts = dict(conn.execute(
        "SELECT event_type,COUNT(*) FROM session_events WHERE conversation_id=? "
        "AND event_type IN ('AgentLoopCheckpoint','TaskPlanCheckpoint','SubagentReport','ChildAgentSpawned') GROUP BY event_type",
        (conversation_id,),
    ).fetchall())
    row = conn.execute("SELECT payload_json FROM session_events WHERE conversation_id=? "
                       "AND event_type='TaskPlanUpdated' ORDER BY sequence DESC LIMIT 1", (conversation_id,)).fetchone()
    plan = json.loads(row[0]) if row else {}
    tasks = plan.get("tasks", [])
    depth = {}
    remaining = list(tasks)
    while remaining:
        ready = [t for t in remaining if all(d in depth for d in t["depends_on"])]
        if not ready:
            break
        for task in ready:
            depth[task["local_id"]] = 1 + max((depth[d] for d in task["depends_on"]), default=0)
            remaining.remove(task)
    return {"plan_revision": plan.get("revision"), "task_count": len(tasks),
            "verified_task_count": sum(t["status"] == "VERIFIED" for t in tasks),
            "decomposition_depth": max(depth.values(), default=0),
            "checkpoint_triggered_count": counts.get("AgentLoopCheckpoint", 0) + counts.get("TaskPlanCheckpoint", 0),
            "subagent_spawn_count": counts.get("ChildAgentSpawned", 0),
            "subagent_report_count": counts.get("SubagentReport", 0),
            "maker_checker_iterations": {t["task_id"]: t["attempts"] for t in tasks}}
