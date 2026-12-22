"""Build a local training corpus exclusively from closed, host-verified goals.

Projection uses a positive field/value allowlist, not redact-and-copy. Prompts,
patches, file names, free-text evidence, command lines and tool output never
enter the corpus. The exporter makes no provider calls and does not train.
"""
from __future__ import annotations

import hashlib
import json
import tempfile
import uuid
from pathlib import Path

from kitt.domain.rescue_protocol import RESCUE_OPTIONS
from kitt.security.credentials import atomic_write_secure
from kitt.security.private_state import workspace_state_dir

SCHEMA = "kitt-verified-decisions/1"
_MAX_EVIDENCE = 256 * 1024
_FAMILIES = frozenset({"java", "jvm", "rust", "node", "python", "go", "dotnet", "swift", "dart", "native"})
_KINDS = frozenset({"compile", "test", "typecheck", "lint", "format"})
_EXTENSIONS = {
    ".py": "python", ".rs": "rust", ".java": "java", ".kt": "jvm",
    ".js": "node", ".jsx": "node", ".ts": "node", ".tsx": "node",
    ".go": "go", ".cs": "dotnet", ".swift": "swift", ".dart": "dart",
    ".c": "native", ".cpp": "native", ".h": "native",
}
_BACKENDS = frozenset({"bubblewrap", "docker", "broker"})


def _json(value) -> str:
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _digest(label: str, value: str) -> str:
    return hashlib.sha256(f"{SCHEMA}\0{label}\0{value}".encode()).hexdigest()


def _project(kind: str, encoded: str) -> dict | None:
    if kind not in {"task", "final"}:
        return None
    try:
        evidence = json.loads(encoded)
    except (ValueError, TypeError, RecursionError):
        return None
    if not isinstance(evidence, dict):
        return None
    verification = evidence.get("verification")
    host = evidence.get("host_checks")
    if (not isinstance(verification, dict) or verification.get("success") is not True
            or not isinstance(host, dict) or host.get("ok") is not True
            or not isinstance(host.get("steps"), list)):
        return None
    actions = set()
    for step in host["steps"][:12]:
        if not isinstance(step, dict):
            continue
        name, check = step.get("name"), step.get("kind")
        if not isinstance(name, str) or not isinstance(check, str):
            continue
        family = name.partition(".")[0]
        backend = step.get("isolated_backend")
        if (
            family in _FAMILIES and check in _KINDS
            and isinstance(backend, str) and backend in _BACKENDS
            and step.get("passed") is True and step.get("evidence_state") == "OUTCOME_SUPPORTED"
            and type(step.get("returncode")) is int and step["returncode"] == 0
        ):
            actions.add((family, check))
    if not actions:
        return None
    paths = evidence.get("changed_paths")
    paths = paths[:64] if isinstance(paths, list) else []
    languages = sorted({
        _EXTENSIONS[ext]
        for path in paths if isinstance(path, str) and len(path) <= 1024
        if (ext := Path(path).suffix.lower()) in _EXTENSIONS
    })
    example = {
        "instruction": "Select a local verification workflow for the coding task.",
        "input": {"task_kind": kind, "languages": languages,
                  "scope": "multiple_files" if len(paths) > 1 else ("one_file" if paths else "none")},
        "output": {"checks": [{"family": family, "kind": check} for family, check in sorted(actions)]},
    }
    # Optional rescue labels are emitted only for the fixed host protocol. Never
    # render a model's hypothesis description or accept a raw proposed patch.
    recovered = evidence.get("verified_rescue")
    if isinstance(recovered, dict):
        diagnostic, choice = recovered.get("diagnostic"), recovered.get("hypothesis")
        if (isinstance(diagnostic, str) and isinstance(choice, str)
                and choice in RESCUE_OPTIONS.get(diagnostic, ())):
            example["input"]["diagnostic"] = diagnostic
            example["output"]["hypothesis"] = choice
    return example


def export_verified_dataset(root_dir: str | Path, db, workspace_id: str, *, limit: int = 500) -> dict:
    """Write private trainer-neutral JSONL files plus a reproducibility manifest."""
    if not 1 <= limit <= 5000:
        raise ValueError("dataset limit must be between 1 and 5000")
    with db.get_connection() as conn:
        rows = conn.execute(
            """SELECT i.id,i.goal_id,i.kind,i.evidence_json
               FROM goal_contract_items i
               JOIN goals g ON g.id=i.goal_id
               JOIN conversations c ON c.id=g.conversation_id
               WHERE c.workspace_id=? AND g.state='SUCCEEDED' AND i.status='DONE'
                 AND length(CAST(i.evidence_json AS BLOB)) <= ?
               ORDER BY i.updated_at DESC,i.id ASC LIMIT ?""",
            (workspace_id, _MAX_EVIDENCE, limit),
        )
        splits: dict[str, dict[str, dict]] = {"train": {}, "test": {}}
        for row in rows:
            example = _project(row["kind"], row["evidence_json"])
            if example is None:
                continue
            goal = _digest("goal", row["goal_id"])
            split = "test" if int(goal[:4], 16) < 13107 else "train"
            signature = _digest("example", _json(example))
            provenance = {
                "source": "host_verified_goal_contract",
                "goal": goal,
                "item": _digest("item", row["id"]),
            }
            splits[split].setdefault(signature, {**example, "provenance": provenance})

    # The same goal never crosses the split. Keep a duplicate signature only
    # in test if it otherwise appears on both sides (no train leakage).
    for signature in splits["test"]:
        splits["train"].pop(signature, None)
    base = workspace_state_dir(root_dir, "learn", "datasets")
    destination = base / f"verified-{uuid.uuid4().hex}"
    manifest = {
        "schema": SCHEMA,
        "split_strategy": "goal_hash_80_20_then_cross_split_exact_deduplication",
        "scope": "closed_current_workspace_contracts_with_strong_offline_host_evidence",
        "includes_source_or_free_text": False,
        "training_started": False,
        "counts": {name: len(items) for name, items in splits.items()},
        "sha256": {},
    }
    with tempfile.TemporaryDirectory(prefix=".export-", dir=base) as staging:
        path = Path(staging)
        for name, items in splits.items():
            body = "".join(_json(items[key]) + "\n" for key in sorted(items))
            filename = f"{name}.jsonl"
            atomic_write_secure(path / filename, body)
            manifest["sha256"][filename] = hashlib.sha256(body.encode()).hexdigest()
        atomic_write_secure(path / "manifest.json", _json(manifest) + "\n")
        path.rename(destination)
    return {**manifest, "directory": str(destination)}
