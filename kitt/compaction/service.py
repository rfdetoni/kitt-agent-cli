from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
import threading
import logging
import hashlib
import json
import re
import time
import uuid
from typing import Callable, List, Optional

from kitt.compaction.models import CompactionResult, WorkingState
from kitt.compaction.validator import CompactionValidator
from kitt.domain.tokens import TokenCounter
from kitt.history.database import HistoryDatabase
from kitt.history.session_tree import SessionTreeRepository
from kitt_protocol import CompactionCheckpoint, ContextRecoveryRef, RecoveryMode


class CompactionService:
    def __init__(
        self,
        db: HistoryDatabase,
        tree: SessionTreeRepository,
        summarizer: Optional[Callable[[str], str]] = None,
        keep_recent: int = 6,
        artifact_store=None,
        workspace_id: str = "",
        event_ledger=None,
    ):
        self.db = db
        self.tree = tree
        self.summarizer = summarizer
        self.default_keep_recent = keep_recent
        self.artifact_store = artifact_store
        self.workspace_id = str(workspace_id or "")
        self.validator = CompactionValidator()
        self.event_ledger = event_ledger
        self._lock = threading.Lock()
        self._executor = None
        self._pending = {}
        self._closed = False

    def request_compaction(self, conversation_id: str, *, keep_recent: int = 6) -> bool:
        """Bound maintenance work and leave the foreground execution lane free."""
        with self._lock:
            if self._closed or conversation_id in self._pending or len(self._pending) >= 8:
                return False
            if self._executor is None:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="kitt-summary")
            future = self._executor.submit(self.compact, conversation_id, keep_recent)
            self._pending[conversation_id] = future
        def finished(done):
            with self._lock:
                self._pending.pop(conversation_id, None)
            if not done.cancelled() and done.exception() is not None:
                logging.getLogger(__name__).error("Background compaction failed", exc_info=done.exception())
        future.add_done_callback(finished)
        return True

    def close(self):
        with self._lock:
            self._closed = True
            executor, self._executor = self._executor, None
        if executor is not None:
            executor.shutdown(wait=True, cancel_futures=True)

    def _checkpoint(
        self,
        *,
        conversation_id: str,
        raw: str,
        working_state: WorkingState,
    ) -> CompactionCheckpoint:
        refs: list[ContextRecoveryRef] = []
        if raw and self.artifact_store is not None and self.workspace_id:
            encoded = raw.encode("utf-8")
            artifact = self.artifact_store.put(
                self.workspace_id,
                encoded,
                "COMPACTION_SOURCE",
                "Exact source context retained before compaction",
                conversation_id=conversation_id,
                sensitivity="PRIVATE",
                metadata={
                    "recovery": "EXACT",
                    "source": "compaction",
                    "sha256": hashlib.sha256(encoded).hexdigest(),
                },
            )
            refs.append(
                ContextRecoveryRef(
                    artifact_id=artifact.id,
                    sha256=hashlib.sha256(encoded).hexdigest(),
                    original_bytes=len(encoded),
                    token_estimate=TokenCounter.count_tokens(raw),
                    media_type="application/json; charset=utf-8",
                    recovery=RecoveryMode.EXACT,
                )
            )
        return CompactionCheckpoint(
            objective=working_state.objective,
            constraints=working_state.constraints_and_decisions,
            decisions=(),
            completed=working_state.validation_state,
            active=working_state.current_state,
            blocked=working_state.errors_and_corrections,
            next_actions=working_state.pending_work,
            relevant_files=working_state.affected_artifacts,
            validation_state=working_state.validation_state,
            recovery_refs=tuple(refs),
        )

    @staticmethod
    def _compaction_range(path, keep_recent):
        """Preserve existing folds until their own mass justifies another tier."""
        end = len(path) - keep_recent
        if end <= 2:
            return 2, 2
        # A live turn and its tool/result pairs must stay verbatim together.
        tail_turn = path[end].turn_id
        while tail_turn and end > 2 and path[end - 1].turn_id == tail_turn:
            end -= 1
        start = 2
        while start < end and path[start].entry_type == "COMPACTION":
            start += 1
        summaries = path[2:start]
        fresh = path[start:end]
        size = lambda entries: sum(TokenCounter.count_tokens(str(e.payload.get("summary") or e.payload.get("content") or "")) for e in entries)
        if len(summaries) >= 2 and size(summaries) >= size(fresh):
            return 2, start
        return start, end

    def recover(self, conversation_id: str, entry_id: str):
        """Read one exact source tier without modifying the active context view."""
        entry = self.tree.get_entry(entry_id)
        if entry is None or entry.conversation_id != conversation_id or entry.entry_type != "COMPACTION":
            raise ValueError("Compaction does not belong to conversation")
        ids = entry.payload.get("compacted_entry_ids", ())
        if not isinstance(ids, list) or len(ids) > 10_000:
            raise ValueError("Invalid compaction source references")
        sources = [self.tree.get_entry(source_id) for source_id in ids]
        if any(source is None or source.conversation_id != conversation_id for source in sources):
            raise ValueError("Compaction source does not belong to conversation")
        return sources

    def compact(
        self,
        conversation_id: str,
        keep_recent: int = 6,
        mandatory_facts: Optional[List[str]] = None,
    ) -> Optional[CompactionResult]:
        path = [e for e in self.tree.get_active_path(conversation_id) if e.include_in_context]
        keep_recent = max(1, int(keep_recent))
        if len(path) <= keep_recent + 2:
            return None
        start, end = self._compaction_range(path, keep_recent)
        if start >= end:
            return None
        old = path[start:end]
        kept = path[end:]
        raw = "\n".join(
            str(e.payload.get("content") or e.payload.get("summary") or e.payload)
            for e in old
        )
        before = TokenCounter.count_tokens(raw)
        narrative = self._deterministic_summary(raw)
        working_state = self._working_state(raw, narrative, mandatory_facts or [])
        all_text = "\n".join(str(item.payload.get("content") or item.payload.get("summary") or "") for item in path)
        artifacts = list(self._working_state(all_text, "", []).affected_artifacts)
        for item in path:
            state = item.payload.get("working_state") or {}
            if isinstance(state, dict):
                artifacts.extend(str(value) for value in state.get("affected_artifacts", ()) if isinstance(value, str))
        working_state = replace(working_state, affected_artifacts=tuple(dict.fromkeys(artifacts)))
        # A higher tier may deduplicate facts, never silently drop open work.
        for field in ("constraints_and_decisions", "pending_work", "errors_and_corrections", "validation_state"):
            previous = [value for entry in old if entry.entry_type == "COMPACTION"
                        for value in (entry.payload.get("working_state") or {}).get(field, ())
                        if isinstance(value, str)]
            working_state = replace(working_state, **{field: tuple(dict.fromkeys((*getattr(working_state, field), *previous)))})
        summary = working_state.render() or narrative
        if TokenCounter.count_tokens(summary) > before * 0.9 and self.summarizer:
            narrative = self.summarizer(raw)
            revised = self._working_state(raw, narrative, mandatory_facts or [])
            working_state = replace(working_state, current_state=revised.current_state)
            summary = working_state.render() or narrative
        after = TokenCounter.count_tokens(summary)
        if before <= 0 or after > before * 0.9:
            return None
        valid, details = self.validator.validate(summary, mandatory_facts or [])
        if not valid:
            raise ValueError(f"Unsafe compaction: {details}")
        checkpoint = self._checkpoint(
            conversation_id=conversation_id,
            raw=json.dumps([asdict(entry) for entry in old], ensure_ascii=False),
            working_state=working_state,
        )
        recovery_refs = tuple(
            {
                "artifact_id": ref.artifact_id,
                "sha256": ref.sha256,
                "original_bytes": ref.original_bytes,
                "token_estimate": ref.token_estimate,
                "media_type": ref.media_type,
                "recovery": ref.recovery.value,
            }
            for ref in checkpoint.recovery_refs
        )
        checkpoint_payload = {
            "objective": checkpoint.objective,
            "constraints": list(checkpoint.constraints),
            "decisions": list(checkpoint.decisions),
            "completed": list(checkpoint.completed),
            "active": list(checkpoint.active),
            "blocked": list(checkpoint.blocked),
            "next_actions": list(checkpoint.next_actions),
            "relevant_files": list(checkpoint.relevant_files),
            "validation_state": list(checkpoint.validation_state),
            "recovery_refs": list(recovery_refs),
        }
        cid = f"cmp_{uuid.uuid4().hex}"
        event = None
        with self.db.get_connection() as conn:
            conn.execute("BEGIN IMMEDIATE")
            active = conn.execute("SELECT active_entry_id FROM conversations WHERE id=?", (conversation_id,)).fetchone()
            if active is None or active[0] != path[-1].id:
                return None  # A concurrent turn advanced the cursor: discard stale work.
            entry = self.tree.append_entry(conversation_id, "COMPACTION", {
                "summary": summary, "working_state": working_state.to_dict(),
                "tier": 1 + max((int(e.payload.get("tier", 0)) for e in old if e.entry_type == "COMPACTION"), default=0),
                "checkpoint": checkpoint_payload, "compacted_entry_ids": [e.id for e in old],
                "recovery_refs": list(recovery_refs),
            }, parent_entry_id=old[0].parent_entry_id, use_active_parent=False, connection=conn)
            parent = entry.id
            for recent in kept:
                cloned = self.tree.append_entry(conversation_id, recent.entry_type, recent.payload,
                    turn_id=recent.turn_id, parent_entry_id=parent,
                    include_in_context=recent.include_in_context, connection=conn)
                parent = cloned.id
            conn.execute(
                """INSERT INTO compactions VALUES(?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    cid,
                    conversation_id,
                    entry.id,
                    old[0].id,
                    kept[0].id,
                    summary,
                    before,
                    after,
                    1,
                    None,
                    json.dumps({
                        **details,
                        "working_state": working_state.to_dict(),
                        "checkpoint": checkpoint_payload,
                        "recovery_refs": list(recovery_refs),
                    }),
                    time.time(),
                ),
            )
            if self.event_ledger is not None:
                event = self.event_ledger.append(conversation_id, "ContextCondensed", {
                    "compaction_id": cid, "entry_id": entry.id,
                    "before": before, "after": after, "checkpoint": checkpoint_payload,
                }, source="maintenance", connection=conn)
        if event is not None:
            self.event_ledger.projections.observe(event)
        return CompactionResult(
            cid,
            conversation_id,
            entry.id,
            summary,
            before,
            after,
            valid,
            details,
            working_state,
            checkpoint_payload,
            recovery_refs,
        )

    @staticmethod
    def _dedupe(lines: list[str], limit: int = 12) -> tuple[str, ...]:
        seen: set[str] = set()
        result: list[str] = []
        for raw in lines:
            value = str(raw).strip()
            key = value
            if not value or key in seen:
                continue
            seen.add(key)
            result.append(value)
            if len(result) >= limit:
                break
        return tuple(result)

    @staticmethod
    def _clip_line(line: str, limit: int = 320) -> str:
        if len(line) <= limit:
            return line
        return line[: max(1, limit - 3)] + "..."

    @classmethod
    def _working_state(
        cls,
        raw: str,
        narrative: str,
        mandatory_facts: list[str],
        *,
        max_artifacts: int | None = None,
    ) -> WorkingState:
        from kitt.prompts import HOST_MESSAGE_MARKER

        bullet_re = re.compile(r"^(?:-\s+)+")
        lines: list[str] = []
        for raw_line in (raw + "\n" + narrative).splitlines():
            normalized = " ".join(raw_line.split()).strip()
            normalized = bullet_re.sub("", normalized).strip()
            if (
                not normalized
                or normalized == HOST_MESSAGE_MARKER
                or normalized.startswith("[HOST ")
                or normalized.startswith("[KITT FOLDED CONTEXT")
                or normalized.startswith("## ")
            ):
                continue
            lines.append(normalized)
        objective = next(
            (
                line
                for line in lines
                if any(key in line.casefold() for key in ("objective", "goal", "objetivo", "task"))
            ),
            lines[0] if lines else "",
        )
        decisions: list[str] = list(mandatory_facts)
        artifacts: list[str] = []
        errors: list[str] = []
        pending: list[str] = []
        validation: list[str] = []
        current: list[str] = []
        path_re = re.compile(
            r"(?:^|\s)([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\.[A-Za-z0-9_.-]+)"
        )
        for line in lines:
            lower = line.casefold()
            clipped = cls._clip_line(line)
            matched = False
            if any(key in lower for key in ("must ", "must not", "constraint", "decision", "decid", "regra", "requirement")):
                decisions.append(clipped)
                matched = True
            if any(
                key in lower
                for key in (
                    "error",
                    "fail",
                    "failed",
                    "exception",
                    "corrig",
                    "fix",
                    "repair",
                    "stderr",
                    "exit code",
                    "exit_code",
                    "returncode",
                    "command:",
                    "tool:",
                    "permission denied",
                    "approval denied",
                )
            ):
                errors.append(clipped)
                matched = True
            if any(key in lower for key in ("todo", "pending", "next", "remaining", "falta", "pendente", "open issue")):
                pending.append(clipped)
                matched = True
            if any(key in lower for key in ("test", "lint", "compile", "build", "validate", "passed", "green", "quality gate")):
                validation.append(clipped)
                matched = True
            paths = [
                p for p in path_re.findall(line)
                if not p.startswith("...") and not p.endswith("...") and ".." not in p
            ]
            if paths:
                artifacts.extend(paths)
                matched = True
            if not matched:
                current.append(clipped)
        deduped_artifacts = tuple(dict.fromkeys(artifacts))
        if max_artifacts is not None:
            deduped_artifacts = deduped_artifacts[:max(0, max_artifacts)]
        return WorkingState(
            objective=objective[:500],
            current_state=cls._dedupe(current, 10),
            constraints_and_decisions=cls._dedupe(decisions, 12),
            affected_artifacts=deduped_artifacts,
            errors_and_corrections=cls._dedupe(errors, 10),
            pending_work=cls._dedupe(pending, 10),
            validation_state=cls._dedupe(validation, 10),
        )

    @staticmethod
    def _deterministic_summary(text: str) -> str:
        lines = [CompactionService._clip_line(line.strip(), 320) for line in text.splitlines() if line.strip()]
        if len(lines) <= 24:
            return "\n".join(lines)

        signal_keywords = (
            "error", "fail", "failed", "warning", "todo", "fixme", "constraint",
            "must", "must not", "path", "file", "class", "def", "function",
            "method", "import", "return", "raise", "test", "pytest", "git",
            "changed", "created", "deleted", "decision", "result", "applied"
        )

        selected_indices = set(range(min(8, len(lines))))
        selected_indices.update(range(max(0, len(lines) - 8), len(lines)))

        for i in range(8, len(lines) - 8):
            line_lower = lines[i].lower()
            if any(sig in line_lower for sig in signal_keywords):
                selected_indices.add(i)
                if len(selected_indices) >= 32:
                    break

        ordered = sorted(selected_indices)
        res = []
        last_idx = -1
        for idx in ordered:
            if last_idx != -1 and idx > last_idx + 1:
                res.append("[... compacted ...]")
            res.append(lines[idx])
            last_idx = idx

        return "\n".join(res)
