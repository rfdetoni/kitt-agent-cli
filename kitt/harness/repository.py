import hashlib
import json
import time
import uuid
from collections.abc import Iterator
from contextlib import contextmanager

from kitt.harness.models import HarnessEntry, RefinementProposal


class HarnessRepository:
    def __init__(self, db, *, _connection=None):
        self.db = db
        self._connection = _connection

    @contextmanager
    def _connect(self):
        if self._connection is not None:
            yield self._connection
        else:
            with self.db.get_connection() as connection:
                yield connection

    @contextmanager
    def transaction(self):
        """Serialize refinement transitions and commit their writes as one unit."""
        if self._connection is not None:
            raise RuntimeError("Nested harness transactions are not supported")
        with self.db.get_connection() as connection:
            connection.execute("BEGIN IMMEDIATE")
            yield HarnessRepository(self.db, _connection=connection)

    @staticmethod
    def _entry(r):
        d = dict(r)
        d["evidence"] = json.loads(d.pop("evidence_json"))
        return HarnessEntry(**d)

    def add(
        self,
        entry_kind,
        scope,
        name,
        content,
        created_by,
        workspace_id=None,
        conversation_id=None,
        evidence=None,
        confidence=1.0,
        supersedes_id=None,
    ):
        hid = f"h_{uuid.uuid4().hex}"
        digest = hashlib.sha256(content.encode()).hexdigest()
        now = time.time()
        with self._connect() as c:
            version = c.execute(
                "SELECT COALESCE(MAX(version),0)+1 FROM harness_entries WHERE scope=? AND name=?",
                (scope, name),
            ).fetchone()[0]
            c.execute(
                """INSERT INTO harness_entries(id,workspace_id,conversation_id,entry_kind,scope,name,
                content,evidence_json,confidence,status,version,supersedes_id,content_hash,created_at,created_by)
                VALUES(?,?,?,?,?,?,?,?,?,'ACTIVE',?,?,?,?,?)""",
                (
                    hid,
                    workspace_id,
                    conversation_id,
                    entry_kind,
                    scope,
                    name,
                    content,
                    json.dumps(evidence or {}),
                    max(0, min(confidence, 1)),
                    version,
                    supersedes_id,
                    digest,
                    now,
                    created_by,
                ),
            )
            if supersedes_id:
                c.execute(
                    "UPDATE harness_entries SET status='SUPERSEDED' WHERE id=?",
                    (supersedes_id,),
                )
        return self.get(hid)

    def get(self, hid):
        with self._connect() as c:
            r = c.execute("SELECT * FROM harness_entries WHERE id=?", (hid,)).fetchone()
            return self._entry(r) if r else None

    def set_status(self, hid: str, status: str) -> bool:
        if status not in {"ACTIVE", "SUPERSEDED", "DELETED"}:
            raise ValueError(f"Unsupported harness status: {status}")
        with self._connect() as c:
            cur = c.execute("UPDATE harness_entries SET status=? WHERE id=?", (status, hid))
            return cur.rowcount > 0

    def active(self, workspace_id=None, conversation_id=None) -> list[HarnessEntry]:
        with self.iter_active(workspace_id, conversation_id) as entries:
            return list(entries)

    @contextmanager
    def iter_active(
        self, workspace_id=None, conversation_id=None
    ) -> Iterator[Iterator[HarnessEntry]]:
        """Stream visible entries; absent IDs grant only unscoped visibility."""
        with self._connect() as c:
            cursor = c.execute(
                """SELECT * FROM harness_entries WHERE status='ACTIVE'
                   AND (workspace_id=? OR workspace_id IS NULL)
                   AND (conversation_id=? OR conversation_id IS NULL)
                   ORDER BY scope,name,version,id""",
                (workspace_id, conversation_id),
            )
            try:
                yield (self._entry(row) for row in cursor)
            finally:
                cursor.close()

    def save_proposal(self, conversation_id, proposal, before):
        rid = f"ref_{uuid.uuid4().hex}"
        now = time.time()
        with self._connect() as c:
            c.execute(
                """INSERT INTO harness_refinements
                (id,conversation_id,proposal_json,before_snapshot_json,state,created_at)
                VALUES(?,?,?,?, 'PROPOSED',?)""",
                (rid, conversation_id, json.dumps(proposal), json.dumps(before), now),
            )
        return rid

    def refinement(self, rid: str):
        with self._connect() as c:
            row = c.execute("SELECT * FROM harness_refinements WHERE id=?", (rid,)).fetchone()
        if not row:
            return None
        d = dict(row)
        return RefinementProposal(
            id=d["id"],
            conversation_id=d.get("conversation_id"),
            proposal=json.loads(d.get("proposal_json") or "{}"),
            before_snapshot=json.loads(d.get("before_snapshot_json") or "{}"),
            state=d["state"],
            created_at=d["created_at"],
            after_snapshot=(
                json.loads(d["after_snapshot_json"]) if d.get("after_snapshot_json") else None
            ),
        )

    def apply_proposal(self, rid, after):
        with self._connect() as c:
            cur = c.execute(
                """UPDATE harness_refinements
                   SET state='APPLIED',after_snapshot_json=?,applied_at=?
                   WHERE id=? AND state='PROPOSED'""",
                (json.dumps(after), time.time(), rid),
            )
            return cur.rowcount > 0

    def rollback(self, rid):
        with self._connect() as c:
            cur = c.execute(
                """UPDATE harness_refinements
                   SET state='ROLLED_BACK',rolled_back_at=?
                   WHERE id=? AND state='APPLIED'""",
                (time.time(), rid),
            )
            return cur.rowcount > 0
