from __future__ import annotations

import json
from typing import Any


_KIND_MAP = {
    "prompt": "PROMPT",
    "memory": "KNOWLEDGE",
    "knowledge": "KNOWLEDGE",
    "skill": "SKILL",
    "subagent": "SUBAGENT",
}
_SCOPE_MAP = {
    "local": "SESSION",
    "session": "SESSION",
    "conversation": "SESSION",
    "global": "WORKSPACE",
    "workspace": "WORKSPACE",
}
_ACTIONS = {"create", "update", "delete"}

_REFINEMENT_SYSTEM = """You refine KITT's editable continual harness from trajectory evidence.
Return JSON only. Never rewrite the immutable system prompt. Prefer the smallest
evidence-backed change. Allowed kinds: prompt, memory, skill, subagent. Allowed
actions: create, update, delete. Session-local changes are preferred unless the
lesson is clearly reusable across future sessions."""


class HarnessRefiner:
    """Reviewable continual-harness planner with explicit preview/apply/rollback."""

    MAX_EDITS = 8
    MAX_CONTENT_CHARS = 12_000

    def __init__(self, repository):
        self.repo = repository

    @staticmethod
    def _extract_json(text: str) -> dict[str, Any]:
        raw = str(text or "").strip()
        fence = chr(96) * 3
        if raw.startswith(fence):
            raw = raw.split("\n", 1)[1] if "\n" in raw else raw[3:]
            raw = raw.rsplit(fence, 1)[0].strip()
            if raw.startswith("json"):
                raw = raw[4:].lstrip()
        start, end = raw.find("{"), raw.rfind("}")
        if start < 0 or end <= start:
            raise ValueError("refinement model did not return a JSON object")
        value = json.loads(raw[start : end + 1])
        if not isinstance(value, dict):
            raise ValueError("refinement proposal must be a JSON object")
        return value

    def _normalize(self, proposal: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(proposal, dict):
            raise ValueError("proposal must be an object")
        edits = proposal.get("edits", [])
        if not isinstance(edits, list):
            raise ValueError("proposal.edits must be an array")
        if len(edits) > self.MAX_EDITS:
            raise ValueError(f"proposal exceeds {self.MAX_EDITS} edits")
        normalized = []
        targets = set()
        for raw in edits:
            if not isinstance(raw, dict):
                raise ValueError("each refinement edit must be an object")
            action = str(raw.get("action") or "").strip().lower()
            kind = str(raw.get("kind") or "").strip().lower()
            scope = str(raw.get("scope") or "session").strip().lower()
            if action not in _ACTIONS:
                raise ValueError(f"unsupported refinement action: {action!r}")
            if kind not in _KIND_MAP:
                raise ValueError(f"unsupported refinement kind: {kind!r}")
            if scope not in _SCOPE_MAP:
                raise ValueError(f"unsupported refinement scope: {scope!r}")
            target_id = str(raw.get("id") or "").strip() or None
            if target_id:
                if action == "create":
                    raise ValueError("create must not specify an existing entry id")
                if target_id in targets:
                    raise ValueError("a refinement must not edit the same entry twice")
                targets.add(target_id)
            name = str(raw.get("name") or raw.get("title") or "").strip()
            content = str(raw.get("content") or "")
            if action in {"update", "delete"} and not target_id:
                raise ValueError(f"{action} requires id")
            if action != "delete":
                if not name:
                    raise ValueError(f"{action} requires name")
                if not content.strip():
                    raise ValueError(f"{action} requires content")
                if len(content) > self.MAX_CONTENT_CHARS:
                    raise ValueError("refinement content exceeds bound")
            evidence = raw.get("evidence") if isinstance(raw.get("evidence"), dict) else {}
            normalized.append(
                {
                    "action": action,
                    "kind": _KIND_MAP[kind],
                    "scope": _SCOPE_MAP[scope],
                    "id": target_id,
                    "name": name,
                    "content": content,
                    "evidence": evidence,
                }
            )
        return {
            "summary": str(proposal.get("summary") or "").strip(),
            "rationale": str(proposal.get("rationale") or "").strip(),
            "expected_outcome": str(
                proposal.get("expected_outcome") or proposal.get("expectedOutcome") or ""
            ).strip(),
            "edits": normalized,
        }

    def plan_with_model(self, model_client, *, trajectory: str, active_entries=None):
        context = {
            "trajectory": str(trajectory)[-48_000:],
            "active_harness": list(active_entries or [])[:64],
            "output_contract": {
                "summary": "string",
                "rationale": "string",
                "expected_outcome": "string",
                "edits": [
                    {
                        "action": "create|update|delete",
                        "kind": "prompt|memory|skill|subagent",
                        "id": "required for update/delete",
                        "name": "required for create/update",
                        "content": "required for create/update",
                        "scope": "session|workspace",
                        "evidence": {},
                    }
                ],
            },
        }
        response = model_client.chat(
            [{"role": "user", "content": json.dumps(context, ensure_ascii=False)}],
            system_prompt=_REFINEMENT_SYSTEM,
            response_format={"type": "json_object"},
        )
        return self._normalize(self._extract_json(response))

    def preview(self, proposal, *, workspace_id: str, conversation_id: str | None):
        if not isinstance(workspace_id, str) or not workspace_id.strip():
            raise ValueError("refinement requires a workspace_id")
        normalized = self._normalize(proposal)
        active = self.repo.active(workspace_id, conversation_id)
        by_id = {entry.id: entry for entry in active}
        preview = []
        for edit in normalized["edits"]:
            target = by_id.get(edit["id"]) if edit["id"] else None
            if edit["action"] in {"update", "delete"} and target is None:
                raise ValueError(f"harness entry not active or out of scope: {edit['id']}")
            if target is not None and target.workspace_id != workspace_id:
                raise PermissionError("cannot modify an inherited harness entry")
            if edit["action"] != "delete" and edit["scope"] == "SESSION" and not conversation_id:
                raise ValueError("session refinement requires a conversation_id")
            preview.append(
                {
                    **edit,
                    "before": (
                        {
                            "id": target.id,
                            "kind": target.entry_kind,
                            "scope": target.scope,
                            "name": target.name,
                            "content": target.content,
                            "version": target.version,
                        }
                        if target
                        else None
                    ),
                }
            )
        return {
            "proposal": normalized,
            "workspace_id": workspace_id,
            "conversation_id": conversation_id,
            "edits": preview,
        }

    def prepare(self, proposal, *, workspace_id: str, conversation_id: str | None):
        preview = self.preview(
            proposal,
            workspace_id=workspace_id,
            conversation_id=conversation_id,
        )
        before = {
            "workspace_id": workspace_id,
            "conversation_id": conversation_id,
            "entries": [item["before"] for item in preview["edits"] if item["before"]],
        }
        rid = self.repo.save_proposal(conversation_id, preview["proposal"], before)
        return rid, preview

    def apply(self, proposal_id, *, workspace_id=None):
        with self.repo.transaction() as repo:
            record = repo.refinement(proposal_id)
            if record is None:
                raise ValueError("unknown refinement proposal")
            self._check_workspace(record, workspace_id)
            if record.state != "PROPOSED":
                raise ValueError(f"refinement is not applicable from state {record.state}")
            scope = record.before_snapshot
            preview = HarnessRefiner(repo).preview(
                record.proposal,
                workspace_id=scope.get("workspace_id"),
                conversation_id=scope.get("conversation_id"),
            )
            current = [item["before"] for item in preview["edits"] if item["before"]]
            if current != scope.get("entries", []):
                raise ValueError("harness entries changed since preview; prepare a new refinement")
            created_ids = []
            deactivated_ids = []
            for edit in preview["edits"]:
                target_id = edit["id"]
                if edit["action"] == "delete":
                    repo.set_status(target_id, "DELETED")
                else:
                    entry = repo.add(
                        edit["kind"],
                        edit["scope"],
                        edit["name"],
                        edit["content"],
                        "refiner",
                        workspace_id=scope["workspace_id"],
                        conversation_id=scope.get("conversation_id")
                        if edit["scope"] == "SESSION"
                        else None,
                        evidence=edit["evidence"],
                        supersedes_id=target_id,
                    )
                    created_ids.append(entry.id)
                if target_id:
                    deactivated_ids.append(target_id)
            after = {
                "created_ids": created_ids,
                "deactivated_ids": deactivated_ids,
                "workspace_id": scope["workspace_id"],
                "conversation_id": scope.get("conversation_id"),
            }
            if not repo.apply_proposal(proposal_id, after):
                raise RuntimeError("refinement state changed before apply")
            return after

    @staticmethod
    def _check_workspace(record, workspace_id):
        if workspace_id is not None and record.before_snapshot.get("workspace_id") != workspace_id:
            raise PermissionError("refinement proposal is outside the active workspace")

    def rollback(self, proposal_id, *, workspace_id=None):
        with self.repo.transaction() as repo:
            record = repo.refinement(proposal_id)
            if record is None:
                raise ValueError("unknown refinement proposal")
            self._check_workspace(record, workspace_id)
            if record.state != "APPLIED":
                raise ValueError(f"refinement is not rollbackable from state {record.state}")
            after = record.after_snapshot or {}
            for ids, expected in (
                (after.get("created_ids", []), {"ACTIVE"}),
                (after.get("deactivated_ids", []), {"DELETED", "SUPERSEDED"}),
            ):
                for hid in ids:
                    entry = repo.get(hid)
                    if (
                        entry is None
                        or entry.workspace_id != record.before_snapshot.get("workspace_id")
                        or entry.status not in expected
                    ):
                        raise ValueError("harness entries changed since apply; rollback refused")
            for hid in after.get("created_ids", []):
                repo.set_status(hid, "DELETED")
            for hid in after.get("deactivated_ids", []):
                repo.set_status(hid, "ACTIVE")
            if not repo.rollback(proposal_id):
                raise RuntimeError("refinement state changed before rollback")
            return True
