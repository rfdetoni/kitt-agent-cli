"""DreamingService: Orchestrates the 4 phases of Dreaming Mode (ORIENT, GATHER, CONSOLIDATE, PRUNE & INDEX)."""
from __future__ import annotations

from dataclasses import replace
import json
import re
import time
import uuid
from pathlib import Path
from typing import Callable, List, Optional, Dict, Any, Set

from kitt.dreaming.models import (
    DreamResult,
    DreamRun,
    DreamSnapshot,
    MemoryEvidence,
    MemoryRecord,
)
from kitt.dreaming.orient import DreamOrientPhase
from kitt.dreaming.gather import DreamGatherPhase
from kitt.dreaming.consolidate import DreamConsolidatePhase
from kitt.dreaming.validator import DreamValidator
from kitt.dreaming.prune_index import DreamPruneAndIndexPhase
from kitt.dreaming.repository import MemoryRepository
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository
from kitt.history.session_tree import SessionTreeRepository
from kitt.adapters.providers.client import LLMClient
from kitt.security.egress import EgressPolicy
import threading


_QUORUM_KINDS = frozenset({"TECHNICAL_FACT", "WORKING_PATTERN", "FAILED_APPROACH"})
_WORKING_CMD_RE = re.compile(r"^Prefer `([^`\n]{2,120})` instead of `([^`\n]{2,120})`")


def _load_metadata(raw: str) -> Dict[str, Any]:
    try:
        parsed = json.loads(raw or "{}")
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _dump_metadata(data: Dict[str, Any]) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False)


def _merge_sessions(existing: object, new_ids: Set[str], limit: int = 32) -> List[str]:
    merged: Set[str] = set()
    if isinstance(existing, (list, tuple)):
        merged.update(str(x).strip() for x in existing if str(x or "").strip())
    merged.update(str(x).strip() for x in new_ids if str(x or "").strip())
    return sorted(merged)[:limit]


def _entry_session_map(snapshot: DreamSnapshot) -> Dict[str, str]:
    mapping: Dict[str, str] = {}
    for entry in snapshot.recent_entries:
        if entry.entry_id and entry.conversation_id:
            mapping[entry.entry_id] = entry.conversation_id
    for session in snapshot.recent_sessions:
        for eid in session.entry_ids:
            if eid and session.conversation_id:
                mapping.setdefault(eid, session.conversation_id)
    return mapping


def _status_for_memory(
    kind: str,
    confidence: float,
    min_confidence: float,
    confirmed_count: int,
    min_confirmations: int,
) -> str:
    if confidence < min_confidence:
        return "CANDIDATE"
    if kind in _QUORUM_KINDS and confirmed_count < min_confirmations:
        return "CANDIDATE"
    return "ACTIVE"


def _working_command_for(text: str) -> str:
    match = _WORKING_CMD_RE.match(str(text or "").strip())
    return match.group(1).strip() if match else ""


class DreamingService:
    """Consolidates cross-session history into durable, validated, minimal semantic memory."""

    def __init__(
        self,
        db: HistoryDatabase,
        memory_repo: MemoryRepository,
        history_repo: HistoryRepository,
        session_tree: SessionTreeRepository,
        root_dir: Optional[Path] = None,
        llm_client: Optional[LLMClient] = None,
        egress_policy: Optional[EgressPolicy] = None,
        event_callback: Optional[Callable[[str, Dict[str, Any]], None]] = None,
        min_confidence_commit: float = 0.90,
        min_confidence_candidate: float = 0.70,
        min_confirmations: int = 3,
    ):
        self.db = db
        self.memory_repo = memory_repo
        self.history_repo = history_repo
        self.session_tree = session_tree
        self.root_dir = root_dir
        self.llm_client = llm_client
        self.egress_policy = egress_policy
        self.event_callback = event_callback
        self.min_confidence_commit = min_confidence_commit
        self.min_confidence_candidate = min_confidence_candidate
        self.min_confirmations = max(1, int(min_confirmations))

        # Phases
        self.orient_phase = DreamOrientPhase(db, memory_repo, history_repo, session_tree)
        self.gather_phase = DreamGatherPhase()
        self.consolidate_phase = DreamConsolidatePhase(llm_client=llm_client, egress_policy=egress_policy)
        self.validator = DreamValidator(
            min_confidence_commit=min_confidence_commit,
            min_confidence_candidate=min_confidence_candidate,
        )
        self.prune_phase = DreamPruneAndIndexPhase(memory_repo)
        self._cancel_event = threading.Event()

    def cancel(self) -> None:
        self._cancel_event.set()

    def is_cancelled(self) -> bool:
        return self._cancel_event.is_set()

    def _check_cancelled(self, phase_name: str = "") -> None:
        if self._cancel_event.is_set():
            raise InterruptedError(f"Dreaming cancelled{f' at {phase_name}' if phase_name else ''}")

    def dream(
        self,
        workspace_id: str,
        dry_run: bool = False,
    ) -> DreamResult:
        """Executes a full dream cycle: ORIENT -> GATHER -> CONSOLIDATE -> VALIDATE -> PRUNE & INDEX."""
        self._check_cancelled("before start")
        self._cancel_event.clear()
        dream_run_id = f"dream_{uuid.uuid4().hex[:12]}"
        started_at = time.time()
        self._emit("DreamStarted", {"run_id": dream_run_id, "workspace_id": workspace_id, "dry_run": dry_run})

        try:
            # Phase 1: ORIENT
            self._check_cancelled("before ORIENT")
            snapshot = self.orient_phase.orient(workspace_id)
            self._check_cancelled("after ORIENT")
            self._emit("DreamPhaseCompleted", {"run_id": dream_run_id, "phase": "ORIENT", "sessions": len(snapshot.recent_sessions)})

            # Phase 2: GATHER SIGNAL
            self._check_cancelled("before GATHER")
            signals = self.gather_phase.gather(snapshot)
            self._check_cancelled("after GATHER")
            self._emit("DreamPhaseCompleted", {"run_id": dream_run_id, "phase": "GATHER", "signals": len(signals)})

            # Phase 3: CONSOLIDATE
            self._check_cancelled("before CONSOLIDATE")
            plan = self.consolidate_phase.consolidate(snapshot, signals)
            self._check_cancelled("after CONSOLIDATE")
            self._emit("DreamPhaseCompleted", {"run_id": dream_run_id, "phase": "CONSOLIDATE", "proposals": len(plan.operations)})

            # Validation
            self._check_cancelled("before VALIDATE")
            accepted_ops, rejected_ops = self.validator.validate_plan(plan, snapshot)
            self._check_cancelled("after VALIDATE")
            self._emit("DreamPhaseCompleted", {"run_id": dream_run_id, "phase": "VALIDATE", "accepted": len(accepted_ops), "rejected": len(rejected_ops)})

            # Prepare mutations
            new_memories: List[MemoryRecord] = []
            op_updated_memories: List[MemoryRecord] = []
            new_evidence: List[MemoryEvidence] = []
            existing_by_id = {m.id: m for m in snapshot.memories}
            entry_to_session = _entry_session_map(snapshot)

            added_count = 0
            merged_count = 0
            superseded_count = 0
            archived_count = 0

            for op in accepted_ops:
                op_now = time.time()
                op_sessions = {entry_to_session[e] for e in op.source_entry_ids if e in entry_to_session}

                if op.operation == "ADD":
                    mem_id = f"mem_{uuid.uuid4().hex[:12]}"
                    kind = op.proposed_kind or "TECHNICAL_FACT"
                    sessions = _merge_sessions([], op_sessions)
                    status = _status_for_memory(
                        kind, op.confidence, self.min_confidence_commit,
                        len(sessions), self.min_confirmations,
                    )
                    meta: Dict[str, Any] = {"confirmed_sessions": sessions}
                    w_cmd = _working_command_for(op.proposed_content or "")
                    if w_cmd:
                        meta["working_command"] = w_cmd
                    new_mem = MemoryRecord(
                        id=mem_id,
                        workspace_id=workspace_id,
                        kind=kind,
                        content=op.proposed_content or "",
                        normalized_content=(op.proposed_content or "").strip(),
                        status=status,  # type: ignore[arg-type]
                        importance=0.6,
                        confidence=op.confidence,
                        created_at=op_now,
                        updated_at=op_now,
                        valid_from=op_now if status == "ACTIVE" else None,
                        metadata_json=_dump_metadata(meta),
                    )
                    new_memories.append(new_mem)
                    added_count += 1

                    for eid in op.source_entry_ids:
                        new_evidence.append(
                            MemoryEvidence(
                                id=f"ev_{uuid.uuid4().hex[:12]}",
                                memory_id=mem_id,
                                workspace_id=workspace_id,
                                session_entry_id=eid,
                                conversation_id=entry_to_session.get(eid),
                                source_kind="dream_consolidation",
                                evidence_text=op.proposed_content or "",
                                created_at=op_now,
                            )
                        )

                elif op.operation == "SUPERSEDE":
                    new_mem_id = f"mem_{uuid.uuid4().hex[:12]}"
                    superseded_id = op.source_memory_ids[0] if op.source_memory_ids else None
                    carried_sessions: List[str] = []
                    if superseded_id and superseded_id in existing_by_id:
                        old_mem = existing_by_id[superseded_id]
                        carried_sessions = _merge_sessions(
                            _load_metadata(old_mem.metadata_json).get("confirmed_sessions"),
                            set(),
                        )
                        op_updated_memories.append(
                            replace(
                                old_mem,
                                status="SUPERSEDED",
                                updated_at=op_now,
                                valid_until=op_now,
                            )
                        )
                        superseded_count += 1

                    kind = op.proposed_kind or "TECHNICAL_FACT"
                    sessions = _merge_sessions(carried_sessions, op_sessions)
                    status = _status_for_memory(
                        kind, op.confidence, self.min_confidence_commit,
                        len(sessions), self.min_confirmations,
                    )
                    meta = {"confirmed_sessions": sessions}
                    w_cmd = _working_command_for(op.proposed_content or "")
                    if w_cmd:
                        meta["working_command"] = w_cmd
                    new_mem = MemoryRecord(
                        id=new_mem_id,
                        workspace_id=workspace_id,
                        kind=kind,
                        content=op.proposed_content or "",
                        normalized_content=(op.proposed_content or "").strip(),
                        status=status,  # type: ignore[arg-type]
                        importance=0.7,
                        confidence=op.confidence,
                        created_at=op_now,
                        updated_at=op_now,
                        valid_from=op_now if status == "ACTIVE" else None,
                        supersedes_id=superseded_id,
                        metadata_json=_dump_metadata(meta),
                    )
                    new_memories.append(new_mem)
                    added_count += 1

                    for eid in op.source_entry_ids:
                        new_evidence.append(
                            MemoryEvidence(
                                id=f"ev_{uuid.uuid4().hex[:12]}",
                                memory_id=new_mem_id,
                                workspace_id=workspace_id,
                                session_entry_id=eid,
                                conversation_id=entry_to_session.get(eid),
                                source_kind="dream_supersession",
                                evidence_text=op.proposed_content or "",
                                created_at=op_now,
                            )
                        )

                elif op.operation == "MERGE":
                    new_mem_id = f"mem_{uuid.uuid4().hex[:12]}"
                    carried_sessions = []
                    for mid in op.source_memory_ids:
                        if mid in existing_by_id:
                            old_mem = existing_by_id[mid]
                            carried_sessions = _merge_sessions(
                                carried_sessions,
                                set(_merge_sessions(_load_metadata(old_mem.metadata_json).get("confirmed_sessions"), set())),
                            )
                            op_updated_memories.append(
                                replace(
                                    old_mem,
                                    status="SUPERSEDED",
                                    updated_at=op_now,
                                    valid_until=op_now,
                                )
                            )
                            merged_count += 1

                    kind = op.proposed_kind or "TECHNICAL_FACT"
                    sessions = _merge_sessions(carried_sessions, op_sessions)
                    status = _status_for_memory(
                        kind, op.confidence, self.min_confidence_commit,
                        len(sessions), self.min_confirmations,
                    )
                    meta = {"confirmed_sessions": sessions}
                    w_cmd = _working_command_for(op.proposed_content or "")
                    if w_cmd:
                        meta["working_command"] = w_cmd
                    new_mem = MemoryRecord(
                        id=new_mem_id,
                        workspace_id=workspace_id,
                        kind=kind,
                        content=op.proposed_content or "",
                        normalized_content=(op.proposed_content or "").strip(),
                        status=status,  # type: ignore[arg-type]
                        importance=0.8,
                        confidence=op.confidence,
                        created_at=op_now,
                        updated_at=op_now,
                        valid_from=op_now if status == "ACTIVE" else None,
                        metadata_json=_dump_metadata(meta),
                    )
                    new_memories.append(new_mem)
                    added_count += 1

                elif op.operation == "KEEP":
                    for mid in op.source_memory_ids:
                        mem = existing_by_id.get(mid)
                        if mem is None or mem.status != "CANDIDATE":
                            continue
                        meta = _load_metadata(mem.metadata_json)
                        prev_sessions = _merge_sessions(meta.get("confirmed_sessions"), set())
                        sessions = _merge_sessions(prev_sessions, op_sessions)
                        next_conf = max(mem.confidence, op.confidence)
                        new_status = _status_for_memory(
                            mem.kind, next_conf, self.min_confidence_commit,
                            len(sessions), self.min_confirmations,
                        )
                        if sessions != prev_sessions or new_status != mem.status:
                            meta["confirmed_sessions"] = sessions
                            updated = replace(
                                mem,
                                status=new_status,  # type: ignore[arg-type]
                                confidence=next_conf,
                                updated_at=op_now,
                                valid_from=op_now if (new_status == "ACTIVE" and mem.valid_from is None) else mem.valid_from,
                                metadata_json=_dump_metadata(meta),
                            )
                            existing_by_id[mid] = updated
                            op_updated_memories.append(updated)

            # Contradiction auto-demotion: archive active learned command facts
            # when a recent session failed with that command and did not recover.
            superseded_ids = {m.id for m in op_updated_memories if m.status == "SUPERSEDED"}
            demote_now = time.time()
            for mem in snapshot.memories:
                if (
                    mem.status != "ACTIVE"
                    or mem.pinned
                    or mem.id in superseded_ids
                    or mem.kind not in {"WORKING_PATTERN", "TECHNICAL_FACT"}
                ):
                    continue
                meta = _load_metadata(mem.metadata_json)
                w_cmd = str(meta.get("working_command") or "").strip() or _working_command_for(mem.normalized_content)
                if not w_cmd:
                    continue
                cmd_needle = w_cmd.casefold()
                for session in snapshot.recent_sessions:
                    failed = any(cmd_needle in str(f or "").casefold() for f in session.failures)
                    recovered = any(cmd_needle in str(v or "").casefold() for v in session.validations)
                    if failed and not recovered:
                        meta["demoted_reason"] = "contradicted_by_session_failure"
                        meta["contradicted_session"] = session.conversation_id
                        op_updated_memories.append(
                            replace(
                                mem,
                                status="ARCHIVED",
                                updated_at=demote_now,
                                valid_until=demote_now,
                                metadata_json=_dump_metadata(meta),
                            )
                        )
                        archived_count += 1
                        break

            # Phase 4: PRUNE & INDEX
            self._check_cancelled("before PRUNE")
            pruned_records, _projection = self.prune_phase.prune_and_index(
                workspace_id, snapshot, root_dir=self.root_dir, dry_run=dry_run
            )
            self._check_cancelled("after PRUNE")

            # Mutation Precedence: SUPERSEDE/MERGE > ARCHIVE > others
            mutations_by_id: Dict[str, MemoryRecord] = {}
            for mem in op_updated_memories:
                mutations_by_id[mem.id] = mem

            for pr in pruned_records:
                if pr.id not in mutations_by_id:
                    mutations_by_id[pr.id] = pr
                    if pr.status == "ARCHIVED":
                        archived_count += 1
                elif mutations_by_id[pr.id].status not in ("SUPERSEDED", "ARCHIVED"):
                    mutations_by_id[pr.id] = pr
                    if pr.status == "ARCHIVED":
                        archived_count += 1

            final_updated_memories = list(mutations_by_id.values())

            finished_at = time.time()
            dream_run = DreamRun(
                id=dream_run_id,
                workspace_id=workspace_id,
                started_at=started_at,
                finished_at=finished_at,
                status="COMPLETED",
                sessions_scanned=len(snapshot.recent_sessions),
                entries_scanned=len(snapshot.recent_entries),
                signals_found=len(signals),
                memories_added=added_count,
                memories_merged=merged_count,
                memories_superseded=superseded_count,
                memories_archived=archived_count,
                model=getattr(self.consolidate_phase, "model_name", "deterministic"),
                input_tokens=0,
                output_tokens=0,
                dry_run=dry_run,
            )

            # Atomic commit if not dry_run
            if not dry_run:
                self._check_cancelled("before COMMIT")
                self._emit("DreamCommitStarted", {"run_id": dream_run_id, "workspace_id": workspace_id})
                self.memory_repo.commit_dream(
                    workspace_id=workspace_id,
                    dream_run=dream_run,
                    new_memories=new_memories,
                    updated_memories=final_updated_memories,
                    new_evidence=new_evidence,
                )
                self._emit("DreamCommitCompleted", {"run_id": dream_run_id, "workspace_id": workspace_id})
                try:
                    self.memory_repo.rebuild_materialized_view(workspace_id, root_dir=self.root_dir)
                except Exception as proj_err:
                    self._emit("DreamProjectionFailed", {"run_id": dream_run_id, "error": str(proj_err)})

            result = DreamResult(
                run=dream_run,
                plan=plan,
                snapshot=snapshot,
                accepted_operations=accepted_ops,
                rejected_operations=rejected_ops,
            )

            self._emit("DreamCompleted", {
                "run_id": dream_run_id,
                "added": added_count,
                "merged": merged_count,
                "superseded": superseded_count,
                "archived": archived_count,
                "dry_run": dry_run,
            })
            return result

        except Exception as exc:
            finished_at = time.time()
            failed_run = DreamRun(
                id=dream_run_id,
                workspace_id=workspace_id,
                started_at=started_at,
                finished_at=finished_at,
                status="CANCELLED" if isinstance(exc, InterruptedError) else "FAILED",
                sessions_scanned=0,
                entries_scanned=0,
                signals_found=0,
                memories_added=0,
                memories_merged=0,
                memories_superseded=0,
                memories_archived=0,
                model="",
                input_tokens=0,
                output_tokens=0,
                failure_reason=str(exc),
                dry_run=dry_run,
            )
            if not dry_run:
                try:
                    self.memory_repo.record_dream_run(failed_run)
                except Exception:
                    pass
            self._emit("DreamFailed", {"run_id": dream_run_id, "error": str(exc)})
            raise

    def _emit(self, name: str, payload: Dict[str, Any]) -> None:
        if self.event_callback:
            try:
                self.event_callback(name, payload)
            except Exception:
                pass
