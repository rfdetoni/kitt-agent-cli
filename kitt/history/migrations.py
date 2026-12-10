"""Canonical SQLite Schema V1 for K.I.T.T. Agent CLI (pre-1.0 modernized)."""
from __future__ import annotations

import logging
import sqlite3

logger = logging.getLogger(__name__)

CURRENT_SCHEMA_VERSION = 12

SCHEMA_V1_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS schema_info (
        version INTEGER PRIMARY KEY
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS workspaces (
        id TEXT PRIMARY KEY,
        canonical_path_hash TEXT NOT NULL UNIQUE,
        display_name TEXT NOT NULL,
        git_root TEXT,
        created_at REAL NOT NULL,
        last_opened_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversations (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        title TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'ACTIVE',
        parent_conversation_id TEXT,
        forked_from_turn_id TEXT,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_turn_at REAL,
        model_context_profile TEXT,
        model_execution_profile TEXT,
        compact_summary TEXT,
        summary_version INTEGER DEFAULT 0,
        history_enabled INTEGER DEFAULT 1,
        metadata_json TEXT,
        active_entry_id TEXT,
        active_generation INTEGER NOT NULL DEFAULT 0,
        context_policy_version INTEGER NOT NULL DEFAULT 1,
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS session_entries (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        parent_entry_id TEXT,
        turn_id TEXT,
        entry_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        include_in_context INTEGER NOT NULL DEFAULT 1,
        generation INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        content_hash TEXT NOT NULL,
        metadata_json TEXT,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(parent_entry_id) REFERENCES session_entries(id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS turns (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        ordinal INTEGER NOT NULL,
        state TEXT NOT NULL DEFAULT 'CREATED',
        mode TEXT NOT NULL DEFAULT 'auto',
        user_message_id TEXT,
        assistant_message_id TEXT,
        semantic_intent TEXT,
        risk TEXT,
        confidence REAL,
        started_at REAL NOT NULL,
        completed_at REAL,
        error_code TEXT,
        changeset_id TEXT,
        parent_turn_id TEXT,
        is_compacted INTEGER DEFAULT 0,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        UNIQUE(conversation_id, ordinal)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        created_at REAL NOT NULL,
        token_count INTEGER DEFAULT 0,
        token_count_method TEXT DEFAULT 'estimated',
        content_hash TEXT,
        is_compacted INTEGER DEFAULT 0,
        is_partial INTEGER DEFAULT 0,
        metadata_json TEXT,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS decisions (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        text TEXT NOT NULL,
        type TEXT NOT NULL,
        source_span TEXT,
        created_at REAL NOT NULL,
        active INTEGER DEFAULT 1,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS conversation_files (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        rel_path TEXT NOT NULL,
        relation TEXT NOT NULL,
        file_hash TEXT,
        created_at REAL NOT NULL,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS pending_actions (
        id TEXT PRIMARY KEY,
        approval_request_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        normalized_args_json TEXT NOT NULL,
        action_hash TEXT NOT NULL,
        source_response_sha256 TEXT NOT NULL,
        affected_paths_json TEXT NOT NULL,
        before_hashes_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        state TEXT NOT NULL DEFAULT 'pending',
        security_context_json TEXT DEFAULT '{}',
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS telemetry_events (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        route TEXT NOT NULL,
        start_time REAL NOT NULL,
        duration_ms REAL NOT NULL,
        input_tokens INTEGER DEFAULT 0,
        output_tokens INTEGER DEFAULT 0,
        tokens_saved INTEGER DEFAULT 0,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS daemon_events (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id TEXT NOT NULL,
        event_type TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        client_id TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS pairing_sessions (
        session_id TEXT PRIMARY KEY,
        token_hash TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        last_seen_at REAL NOT NULL,
        client_addr TEXT,
        user_agent TEXT,
        is_active INTEGER NOT NULL DEFAULT 1
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS artifacts (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT,
        turn_id TEXT,
        artifact_type TEXT NOT NULL,
        storage_kind TEXT NOT NULL,
        relative_storage_path TEXT,
        inline_content BLOB,
        summary TEXT NOT NULL,
        content_hash TEXT NOT NULL,
        size_bytes INTEGER NOT NULL,
        sensitivity TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL,
        pinned INTEGER NOT NULL DEFAULT 0,
        metadata_json TEXT,
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_entries (
        id TEXT PRIMARY KEY,
        workspace_id TEXT,
        conversation_id TEXT,
        entry_kind TEXT NOT NULL,
        scope TEXT NOT NULL,
        name TEXT NOT NULL,
        content TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        confidence REAL NOT NULL,
        status TEXT NOT NULL,
        version INTEGER NOT NULL,
        supersedes_id TEXT,
        content_hash TEXT NOT NULL,
        created_at REAL NOT NULL,
        created_by TEXT NOT NULL,
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_refinements (
        id TEXT PRIMARY KEY,
        conversation_id TEXT,
        proposal_json TEXT NOT NULL,
        before_snapshot_json TEXT NOT NULL,
        after_snapshot_json TEXT,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        applied_at REAL,
        rolled_back_at REAL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS goals (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        objective TEXT NOT NULL,
        state TEXT NOT NULL,
        token_budget INTEGER,
        max_turns INTEGER NOT NULL,
        max_wall_seconds INTEGER NOT NULL,
        tokens_used INTEGER NOT NULL DEFAULT 0,
        turns_used INTEGER NOT NULL DEFAULT 0,
        continuations_used INTEGER NOT NULL DEFAULT 0,
        success_criteria_json TEXT NOT NULL,
        started_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        completed_at REAL,
        last_error TEXT,
        scheduled_at REAL,
        next_run_at REAL,
        recurrence TEXT,
        heartbeat_enabled INTEGER DEFAULT 0,
        last_heartbeat_at REAL,
        heartbeat_interval_seconds INTEGER DEFAULT 60,
        resume_policy TEXT DEFAULT 'manual',
        retry_policy TEXT DEFAULT '{\"max_retries\": 3, \"retry_count\": 0}',
        owner_session_id TEXT,
        lease_id TEXT,
        lease_expires_at REAL,
        max_cost REAL DEFAULT 0.0,
        max_failures INTEGER DEFAULT 5,
        max_retries INTEGER DEFAULT 3,
        max_children INTEGER DEFAULT 5,
        failures_used INTEGER DEFAULT 0,
        retries_used INTEGER DEFAULT 0,
        lease_owner_id TEXT,
        lease_heartbeat_at REAL,
        cost_used REAL DEFAULT 0.0,
        children_used INTEGER DEFAULT 0,
        capabilities_json TEXT DEFAULT '[]',
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS quality_gates (
        id TEXT PRIMARY KEY,
        goal_id TEXT NOT NULL,
        argv_json TEXT NOT NULL,
        workspace_hash TEXT,
        last_exit_code INTEGER,
        last_output_artifact_id TEXT,
        last_run_at REAL,
        status TEXT NOT NULL,
        name TEXT DEFAULT 'QualityGate',
        timeout_seconds INTEGER DEFAULT 120,
        FOREIGN KEY(goal_id) REFERENCES goals(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS goal_contract_items (
        id TEXT PRIMARY KEY,
        goal_id TEXT NOT NULL,
        position INTEGER NOT NULL,
        local_id TEXT NOT NULL,
        kind TEXT NOT NULL DEFAULT 'task' CHECK(kind IN ('task','final')),
        title TEXT NOT NULL,
        prompt TEXT NOT NULL,
        validation_prompt TEXT NOT NULL,
        criteria_json TEXT NOT NULL,
        check_ids_json TEXT NOT NULL DEFAULT '[]',
        paths_json TEXT NOT NULL DEFAULT '[]',
        depends_on_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','RUNNING','DONE','BLOCKED')),
        attempts INTEGER NOT NULL DEFAULT 0,
        max_attempts INTEGER NOT NULL DEFAULT 5,
        last_feedback TEXT,
        evidence_json TEXT NOT NULL DEFAULT '{}',
        updated_at REAL NOT NULL,
        UNIQUE(goal_id, position),
        UNIQUE(goal_id, local_id),
        FOREIGN KEY(goal_id) REFERENCES goals(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_goal_contract_items_goal_status
    ON goal_contract_items(goal_id, status, position);
    """,
    """
    CREATE TABLE IF NOT EXISTS child_sessions (
        id TEXT PRIMARY KEY,
        parent_conversation_id TEXT NOT NULL,
        parent_turn_id TEXT NOT NULL,
        name TEXT NOT NULL,
        task TEXT NOT NULL,
        state TEXT NOT NULL,
        depth INTEGER NOT NULL,
        model_profile TEXT NOT NULL,
        allowed_paths_json TEXT NOT NULL,
        enabled_tools_json TEXT NOT NULL,
        token_budget INTEGER NOT NULL,
        tokens_used INTEGER NOT NULL DEFAULT 0,
        timeout_seconds INTEGER NOT NULL,
        result_artifact_id TEXT,
        error TEXT,
        created_at REAL NOT NULL,
        started_at REAL,
        completed_at REAL,
        current_task_id TEXT,
        task_started_at REAL,
        capabilities_json TEXT DEFAULT '[]',
        context_summary TEXT DEFAULT '',
        runtime_conversation_id TEXT,
        security_context_json TEXT DEFAULT '{}',
        budget_lease_json TEXT DEFAULT '{}',
        lineage_json TEXT DEFAULT '{}',
        FOREIGN KEY(parent_conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS child_messages (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        parent_id TEXT NOT NULL,
        child_id TEXT NOT NULL,
        sender_id TEXT NOT NULL,
        recipient_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'SENT',
        timestamp REAL NOT NULL,
        correlation_id TEXT,
        reply_to TEXT,
        trace_id TEXT,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS child_worktrees (
        child_id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        path TEXT NOT NULL,
        branch TEXT NOT NULL,
        base_ref TEXT NOT NULL,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_error TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS retained_child_agents (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        parent_conversation_id TEXT NOT NULL,
        role TEXT NOT NULL,
        capabilities_json TEXT NOT NULL,
        state TEXT NOT NULL,
        created_at REAL NOT NULL,
        last_active_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS executable_skills (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        name TEXT NOT NULL,
        code TEXT NOT NULL,
        schema_json TEXT NOT NULL,
        is_trusted INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        UNIQUE(workspace_id, name)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS scheduled_tasks (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        cron_expr TEXT,
        interval_seconds REAL,
        prompt TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'ACTIVE',
        last_run_at REAL,
        next_run_at REAL NOT NULL,
        created_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS approval_requests (
        approval_id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        workspace_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        arguments_hash TEXT NOT NULL,
        scope_json TEXT NOT NULL,
        risk_level TEXT NOT NULL,
        state TEXT NOT NULL CHECK (state IN ('PENDING','GRANTED','CONSUMED','DENIED','EXPIRED','FAILED')),
        nonce_hash TEXT NOT NULL,
        requested_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        decided_at TEXT,
        consumed_at TEXT,
        decision_source TEXT,
        failure_reason TEXT
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS remembered_approval_rules (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        workspace_id TEXT NOT NULL,
        tool_name TEXT NOT NULL,
        path_glob TEXT,
        decision TEXT NOT NULL,
        executable_identity TEXT,
        created_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS consumed_approval_nonces (
        nonce TEXT PRIMARY KEY,
        approval_id TEXT NOT NULL,
        consumed_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS compactions (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        entry_id TEXT NOT NULL,
        first_compacted_entry_id TEXT NOT NULL,
        first_kept_entry_id TEXT NOT NULL,
        summary TEXT NOT NULL,
        tokens_before INTEGER NOT NULL,
        tokens_after INTEGER NOT NULL,
        policy_version INTEGER NOT NULL,
        model_profile TEXT,
        validation_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(entry_id) REFERENCES session_entries(id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS queued_inputs (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        kind TEXT NOT NULL CHECK(kind IN ('STEERING','FOLLOW_UP')),
        content TEXT NOT NULL,
        position INTEGER NOT NULL,
        status TEXT NOT NULL,
        target_generation INTEGER NOT NULL,
        created_at REAL NOT NULL,
        delivered_at REAL,
        content_hash TEXT NOT NULL,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        UNIQUE(conversation_id, kind, position)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_attributions (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT,
        child_session_id TEXT,
        stage TEXT NOT NULL,
        provider TEXT,
        model TEXT,
        input_tokens INTEGER NOT NULL,
        output_tokens INTEGER NOT NULL,
        estimated INTEGER NOT NULL,
        duration_ms REAL NOT NULL,
        created_at REAL NOT NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS runtime_states (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        state_key TEXT NOT NULL,
        value_json TEXT NOT NULL,
        bytes_count INTEGER NOT NULL,
        ttl_seconds REAL,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        expires_at REAL,
        UNIQUE(workspace_id, conversation_id, state_key)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS edit_changesets (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        created_at REAL NOT NULL,
        description TEXT NOT NULL,
        state TEXT NOT NULL DEFAULT 'APPLIED'
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS edit_change_snapshots (
        changeset_id TEXT NOT NULL,
        relative_path TEXT NOT NULL,
        existed INTEGER NOT NULL,
        content TEXT,
        post_exists INTEGER NOT NULL DEFAULT 1,
        post_sha256 TEXT,
        post_content TEXT,
        PRIMARY KEY(changeset_id, relative_path),
        FOREIGN KEY(changeset_id) REFERENCES edit_changesets(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS coordination_leases (
        workspace_id TEXT NOT NULL,
        resource_id TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        mode TEXT NOT NULL CHECK(mode IN ('READ','WRITE')),
        intent TEXT NOT NULL,
        lease_token TEXT NOT NULL,
        acquired_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        PRIMARY KEY(workspace_id, resource_id, owner_id)
    );
    """,
    # Indices
    "CREATE INDEX IF NOT EXISTS idx_session_entries_conversation_generation ON session_entries(conversation_id, generation, created_at);",
    "CREATE INDEX IF NOT EXISTS idx_session_entries_parent ON session_entries(parent_entry_id);",
    "CREATE INDEX IF NOT EXISTS idx_daemon_events_session ON daemon_events(session_id, id ASC);",
    "CREATE INDEX IF NOT EXISTS idx_messages_conv_created ON messages(conversation_id, created_at DESC, id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_artifacts_conversation_created ON artifacts(conversation_id, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_child_sessions_parent ON child_sessions(parent_conversation_id, created_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_child_messages_conv ON child_messages(conversation_id, timestamp ASC);",
    "CREATE INDEX IF NOT EXISTS idx_queued_inputs_pending ON queued_inputs(conversation_id, status, kind, position);",
    "CREATE INDEX IF NOT EXISTS idx_approval_ws_state_req ON approval_requests(workspace_id, state, conversation_id, requested_at DESC);",
    "CREATE INDEX IF NOT EXISTS idx_pending_actions_app_req ON pending_actions(approval_request_id, state);",
    "CREATE INDEX IF NOT EXISTS idx_edit_changesets_ws_conv ON edit_changesets(workspace_id, conversation_id, created_at DESC, id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_edit_change_snapshots_changeset ON edit_change_snapshots(changeset_id, relative_path ASC);",
    "CREATE INDEX IF NOT EXISTS idx_coordination_leases_expiry ON coordination_leases(workspace_id, expires_at);",
]

SCHEMA_V2_STATEMENTS = [
    "CREATE INDEX IF NOT EXISTS idx_conversations_workspace_updated ON conversations(workspace_id, updated_at DESC, id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_conversation_start ON telemetry_events(conversation_id, start_time DESC, id DESC);",
    "CREATE INDEX IF NOT EXISTS idx_telemetry_route_start ON telemetry_events(route, start_time DESC, id DESC);",
]

SCHEMA_V3_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS edit_strategy_feedback (
        workspace_id TEXT NOT NULL,
        provider TEXT NOT NULL DEFAULT '',
        model TEXT NOT NULL DEFAULT '',
        language TEXT NOT NULL DEFAULT '',
        project_type TEXT NOT NULL DEFAULT '',
        strategy TEXT NOT NULL,
        attempts REAL NOT NULL DEFAULT 0,
        successes REAL NOT NULL DEFAULT 0,
        parse_failures REAL NOT NULL DEFAULT 0,
        apply_failures REAL NOT NULL DEFAULT 0,
        validation_failures REAL NOT NULL DEFAULT 0,
        repair_required REAL NOT NULL DEFAULT 0,
        rollbacks REAL NOT NULL DEFAULT 0,
        files_changed REAL NOT NULL DEFAULT 0,
        output_tokens REAL NOT NULL DEFAULT 0,
        latency_ms REAL NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY(workspace_id, provider, model, language, project_type, strategy),
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_edit_strategy_feedback_lookup
    ON edit_strategy_feedback(workspace_id, provider, model, language, project_type);
    """,
]

SCHEMA_V4_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS coordination_wait_queue (
        workspace_id TEXT NOT NULL,
        ticket_id TEXT NOT NULL,
        owner_id TEXT NOT NULL,
        resources_json TEXT NOT NULL,
        intent TEXT NOT NULL,
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        PRIMARY KEY(workspace_id, ticket_id)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_coordination_wait_queue_order
    ON coordination_wait_queue(workspace_id, created_at, ticket_id);
    """,
]


SCHEMA_V5_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS session_events (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT,
        episode_id TEXT,
        sequence INTEGER NOT NULL,
        event_type TEXT NOT NULL,
        parent_event_id TEXT,
        source TEXT NOT NULL DEFAULT 'kitt-agent-cli',
        durability TEXT NOT NULL DEFAULT 'DURABLE',
        payload_json TEXT NOT NULL,
        payload_hash TEXT NOT NULL,
        model_visible INTEGER NOT NULL DEFAULT 0,
        replayable INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        UNIQUE(conversation_id, sequence),
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS session_projection_cache (
        conversation_id TEXT NOT NULL,
        projection_key TEXT NOT NULL,
        projection_version INTEGER NOT NULL,
        sequence INTEGER NOT NULL,
        state_json TEXT NOT NULL,
        state_hash TEXT NOT NULL,
        updated_at REAL NOT NULL,
        PRIMARY KEY(conversation_id, projection_key, projection_version),
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS task_episodes (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        goal_id TEXT,
        objective TEXT NOT NULL,
        acceptance_json TEXT NOT NULL,
        state TEXT NOT NULL,
        started_at REAL NOT NULL,
        completed_at REAL,
        outcome_json TEXT,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS task_episode_turns (
        episode_id TEXT NOT NULL,
        turn_id TEXT NOT NULL UNIQUE,
        ordinal INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY(episode_id, turn_id),
        FOREIGN KEY(episode_id) REFERENCES task_episodes(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS evidence_records (
        id TEXT PRIMARY KEY,
        episode_id TEXT NOT NULL,
        dimension TEXT NOT NULL,
        check_id TEXT NOT NULL,
        state TEXT NOT NULL CHECK(state IN (
            'PRESENT','WIRED','EXERCISED','OUTCOME_SUPPORTED',
            'MISSING','UNOBSERVED','NOT_APPLICABLE'
        )),
        result TEXT NOT NULL DEFAULT '',
        evidence_refs_json TEXT NOT NULL,
        finding_refs_json TEXT NOT NULL,
        metadata_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        UNIQUE(episode_id, dimension, check_id),
        FOREIGN KEY(episode_id) REFERENCES task_episodes(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS episode_deliverables (
        id TEXT PRIMARY KEY,
        episode_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        path TEXT NOT NULL,
        content_hash TEXT,
        created_at REAL NOT NULL,
        FOREIGN KEY(episode_id) REFERENCES task_episodes(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS runtime_invariant_results (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT NOT NULL,
        invariant_name TEXT NOT NULL,
        ok INTEGER NOT NULL,
        critical INTEGER NOT NULL DEFAULT 0,
        detail TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_snapshots (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        conversation_id TEXT,
        snapshot_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE SET NULL
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_materialization_receipts (
        id TEXT PRIMARY KEY,
        snapshot_id TEXT NOT NULL,
        component_kind TEXT NOT NULL,
        component_id TEXT NOT NULL,
        requested INTEGER NOT NULL,
        resolved INTEGER NOT NULL,
        materialized INTEGER NOT NULL,
        mechanism TEXT NOT NULL,
        detail_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        FOREIGN KEY(snapshot_id) REFERENCES harness_snapshots(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_interventions (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        source_episode_id TEXT,
        asset_type TEXT NOT NULL,
        asset_ref TEXT NOT NULL,
        owner TEXT NOT NULL,
        proposal_json TEXT NOT NULL,
        state TEXT NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        applied_at REAL,
        compared_at REAL,
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
        FOREIGN KEY(source_episode_id) REFERENCES task_episodes(id) ON DELETE SET NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_events_conversation_sequence
    ON session_events(conversation_id, sequence);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_events_turn
    ON session_events(conversation_id, turn_id, sequence);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_events_type_sequence
    ON session_events(conversation_id, event_type, sequence DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_task_episodes_conversation_state
    ON task_episodes(conversation_id, state, started_at DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_episode_deliverables_episode
    ON episode_deliverables(episode_id, created_at);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_runtime_invariants_turn
    ON runtime_invariant_results(conversation_id, turn_id, created_at);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_harness_snapshots_workspace
    ON harness_snapshots(workspace_id, created_at DESC);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_harness_interventions_workspace
    ON harness_interventions(workspace_id, created_at DESC);
    """,
]


SCHEMA_V6_STATEMENTS = [
    """
    CREATE TABLE IF NOT EXISTS harness_presets (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        name TEXT NOT NULL,
        revision INTEGER NOT NULL,
        content_hash TEXT NOT NULL,
        payload_json TEXT NOT NULL,
        is_active INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL,
        UNIQUE(workspace_id, name, revision),
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE UNIQUE INDEX IF NOT EXISTS idx_harness_presets_content
    ON harness_presets(workspace_id, name, content_hash);
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_harness_presets_active
    ON harness_presets(workspace_id, is_active, created_at DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_component_snapshots (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        snapshot_hash TEXT NOT NULL,
        components_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(workspace_id, snapshot_hash),
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_experiments (
        id TEXT PRIMARY KEY,
        workspace_id TEXT NOT NULL,
        intervention_id TEXT,
        name TEXT NOT NULL,
        task_json TEXT NOT NULL,
        baseline_snapshot_id TEXT NOT NULL,
        candidate_snapshot_id TEXT NOT NULL,
        primary_metric_json TEXT NOT NULL,
        guardrail_metric_json TEXT NOT NULL,
        state TEXT NOT NULL,
        result_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL,
        completed_at REAL,
        FOREIGN KEY(workspace_id) REFERENCES workspaces(id) ON DELETE CASCADE,
        FOREIGN KEY(intervention_id) REFERENCES harness_interventions(id) ON DELETE SET NULL,
        FOREIGN KEY(baseline_snapshot_id) REFERENCES harness_snapshots(id),
        FOREIGN KEY(candidate_snapshot_id) REFERENCES harness_snapshots(id)
    );
    """,
    """
    CREATE TABLE IF NOT EXISTS harness_experiment_arms (
        experiment_id TEXT NOT NULL,
        arm TEXT NOT NULL,
        snapshot_id TEXT NOT NULL,
        workspace_path TEXT NOT NULL,
        state TEXT NOT NULL,
        metrics_json TEXT NOT NULL,
        evidence_json TEXT NOT NULL,
        started_at REAL NOT NULL,
        completed_at REAL,
        PRIMARY KEY(experiment_id, arm),
        FOREIGN KEY(experiment_id) REFERENCES harness_experiments(id) ON DELETE CASCADE,
        FOREIGN KEY(snapshot_id) REFERENCES harness_snapshots(id)
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_harness_experiments_workspace
    ON harness_experiments(workspace_id, created_at DESC);
    """,
    """
    CREATE TABLE IF NOT EXISTS session_replay_goldens (
        id TEXT PRIMARY KEY,
        conversation_id TEXT NOT NULL,
        turn_id TEXT,
        name TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        request_count INTEGER NOT NULL,
        payload_json TEXT NOT NULL,
        created_at REAL NOT NULL,
        UNIQUE(conversation_id, name),
        FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE,
        FOREIGN KEY(turn_id) REFERENCES turns(id) ON DELETE SET NULL
    );
    """,
    """
    CREATE INDEX IF NOT EXISTS idx_session_replay_goldens_conversation
    ON session_replay_goldens(conversation_id, created_at DESC);
    """,
]



CURRENT_SCHEMA_STATEMENTS = [
    *SCHEMA_V1_STATEMENTS,
    *SCHEMA_V2_STATEMENTS,
    *SCHEMA_V3_STATEMENTS,
    *SCHEMA_V4_STATEMENTS,
    *SCHEMA_V5_STATEMENTS,
    *SCHEMA_V6_STATEMENTS,
]

# Schema 7 moved semantic memory out of the Agent database. Keep this as an
# incremental migration so existing pre-1.0 workspaces can advance without
# discarding unrelated history/session state.
SCHEMA_V7_STATEMENTS = [
    "DROP TABLE IF EXISTS memory_evidence;",
    "DROP TABLE IF EXISTS dream_runs;",
    "DROP TABLE IF EXISTS native_memory_vectors;",
    "DROP TABLE IF EXISTS knowledge_links;",
    "DROP TABLE IF EXISTS knowledge_concepts;",
    "DROP TABLE IF EXISTS correction_memories;",
    "DROP TABLE IF EXISTS memories;",
]

SCHEMA_V10_APPROVAL_RULES_STATEMENT = """
CREATE TABLE IF NOT EXISTS remembered_approval_rules (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    workspace_id TEXT NOT NULL,
    tool_name TEXT NOT NULL,
    path_glob TEXT,
    decision TEXT NOT NULL,
    executable_identity TEXT,
    created_at REAL NOT NULL
);
"""


class IncompatibleSchemaError(RuntimeError):
    """Raised when an incompatible database schema is detected."""


class MigrationRunner:
    """Manage transactional upgrades of the persistent Agent SQLite schema."""

    def __init__(self):
        self.target_version = CURRENT_SCHEMA_VERSION

    def _ensure_event_query_index(self, conn):
        if self._table_exists(conn, "session_events"):
            with conn:
                conn.execute("CREATE INDEX IF NOT EXISTS idx_session_events_type_sequence "
                             "ON session_events(conversation_id,event_type,sequence DESC)")

    def get_current_version(self, conn: sqlite3.Connection) -> int:
        cur = conn.cursor()
        cur.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='schema_info';"
        )
        if not cur.fetchone():
            return 0
        cur.execute("SELECT version FROM schema_info LIMIT 1;")
        row = cur.fetchone()
        return int(row[0]) if row else 0

    @staticmethod
    def _table_exists(conn: sqlite3.Connection, table: str) -> bool:
        row = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1;",
            (table,),
        ).fetchone()
        return row is not None

    @staticmethod
    def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
        if not MigrationRunner._table_exists(conn, table):
            return set()
        return {
            str(row[1])
            for row in conn.execute(f'PRAGMA table_info("{table}");').fetchall()
        }

    @staticmethod
    def _set_version(conn: sqlite3.Connection, version: int) -> None:
        conn.execute("DELETE FROM schema_info;")
        conn.execute("INSERT INTO schema_info (version) VALUES (?);", (version,))

    @classmethod
    def _add_column_if_missing(
        cls,
        conn: sqlite3.Connection,
        table: str,
        column: str,
        definition: str,
    ) -> None:
        if column in cls._columns(conn, table):
            return
        conn.execute(f'ALTER TABLE "{table}" ADD COLUMN "{column}" {definition};')

    def _migrate_7_to_8(self, conn: sqlite3.Connection) -> None:
        # Schema 8 promoted the durable session ledger to a typed event ledger.
        self._add_column_if_missing(conn, "session_events", "parent_event_id", "TEXT")
        self._add_column_if_missing(
            conn,
            "session_events",
            "source",
            "TEXT NOT NULL DEFAULT 'kitt-agent-cli'",
        )
        self._add_column_if_missing(
            conn,
            "session_events",
            "durability",
            "TEXT NOT NULL DEFAULT 'DURABLE'",
        )

    def _migrate_8_to_9(self, conn: sqlite3.Connection) -> None:
        self._add_column_if_missing(
            conn,
            "child_sessions",
            "budget_lease_json",
            "TEXT DEFAULT '{}'",
        )
        self._add_column_if_missing(
            conn,
            "child_sessions",
            "lineage_json",
            "TEXT DEFAULT '{}'",
        )

    def _migrate_9_to_10(self, conn: sqlite3.Connection) -> None:
        # Schema 10 scopes remembered approvals by workspace/executable. Legacy
        # rows were global and cannot be safely assigned to a workspace, so only
        # that cache is invalidated while all conversation/history state remains.
        columns = self._columns(conn, "remembered_approval_rules")
        if not columns:
            conn.execute(SCHEMA_V10_APPROVAL_RULES_STATEMENT)
            return
        if "workspace_id" not in columns:
            conn.execute("DROP TABLE remembered_approval_rules;")
            conn.execute(SCHEMA_V10_APPROVAL_RULES_STATEMENT)
            return
        self._add_column_if_missing(
            conn,
            "remembered_approval_rules",
            "executable_identity",
            "TEXT",
        )

    def _migrate_10_to_11(self, conn: sqlite3.Connection) -> None:
        # Evidence v2 extends existing records without introducing a second ledger.
        self._add_column_if_missing(
            conn,
            "evidence_records",
            "metadata_json",
            "TEXT NOT NULL DEFAULT '{}'",
        )

    def _migrate_11_to_12(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """CREATE TABLE IF NOT EXISTS goal_contract_items (
                id TEXT PRIMARY KEY,
                goal_id TEXT NOT NULL,
                position INTEGER NOT NULL,
                local_id TEXT NOT NULL,
                kind TEXT NOT NULL DEFAULT 'task' CHECK(kind IN ('task','final')),
                title TEXT NOT NULL,
                prompt TEXT NOT NULL,
                validation_prompt TEXT NOT NULL,
                criteria_json TEXT NOT NULL,
                check_ids_json TEXT NOT NULL DEFAULT '[]',
                paths_json TEXT NOT NULL DEFAULT '[]',
                depends_on_json TEXT NOT NULL DEFAULT '[]',
                status TEXT NOT NULL DEFAULT 'PENDING' CHECK(status IN ('PENDING','RUNNING','DONE','BLOCKED')),
                attempts INTEGER NOT NULL DEFAULT 0,
                max_attempts INTEGER NOT NULL DEFAULT 5,
                last_feedback TEXT,
                evidence_json TEXT NOT NULL DEFAULT '{}',
                updated_at REAL NOT NULL,
                UNIQUE(goal_id, position),
                UNIQUE(goal_id, local_id),
                FOREIGN KEY(goal_id) REFERENCES goals(id) ON DELETE CASCADE
            );"""
        )
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_goal_contract_items_goal_status
               ON goal_contract_items(goal_id, status, position);"""
        )

    def migrate(self, conn: sqlite3.Connection) -> None:
        current_version = self.get_current_version(conn)
        if current_version == self.target_version:
            # Additive query index: no persisted data or wire-schema change.
            self._ensure_event_query_index(conn)
            return
        if current_version > self.target_version:
            raise IncompatibleSchemaError(
                f"Database schema version {current_version} is newer than supported "
                f"version {self.target_version}. Upgrade K.I.T.T. before opening this state."
            )
        if current_version < 0:
            raise IncompatibleSchemaError(
                f"Invalid database schema version {current_version}."
            )

        # Fresh databases are materialized directly from the canonical current
        # schema. Existing databases follow incremental, idempotent migrations.
        if current_version == 0:
            with conn:
                for statement in CURRENT_SCHEMA_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, self.target_version)
            logger.info(
                "Initialized KITT SQLite schema version %s",
                self.target_version,
            )
            return

        if current_version < 1 or current_version > 11:
            raise IncompatibleSchemaError(
                f"State schema version {current_version} is unsupported; supported "
                f"upgrade range is 1..{self.target_version}."
            )

        if current_version == 1:
            with conn:
                for statement in SCHEMA_V2_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, 2)
            current_version = 2
            logger.info("Migrated KITT SQLite schema to version 2")

        if current_version == 2:
            with conn:
                for statement in SCHEMA_V3_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, 3)
            current_version = 3
            logger.info("Migrated KITT SQLite schema to version 3")

        if current_version == 3:
            with conn:
                for statement in SCHEMA_V4_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, 4)
            current_version = 4
            logger.info("Migrated KITT SQLite schema to version 4")

        if current_version == 4:
            with conn:
                for statement in SCHEMA_V5_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, 5)
            current_version = 5
            logger.info("Migrated KITT SQLite schema to version 5")

        if current_version == 5:
            with conn:
                for statement in SCHEMA_V6_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, 6)
            current_version = 6
            logger.info("Migrated KITT SQLite schema to version 6")

        if current_version == 6:
            with conn:
                for statement in SCHEMA_V7_STATEMENTS:
                    conn.execute(statement)
                self._set_version(conn, 7)
            current_version = 7
            logger.info(
                "Migrated KITT SQLite schema to version 7 (external memory authority)"
            )

        if current_version == 7:
            with conn:
                self._migrate_7_to_8(conn)
                self._set_version(conn, 8)
            current_version = 8
            logger.info("Migrated KITT SQLite schema to version 8")

        if current_version == 8:
            with conn:
                self._migrate_8_to_9(conn)
                self._set_version(conn, 9)
            current_version = 9
            logger.info("Migrated KITT SQLite schema to version 9")

        if current_version == 9:
            with conn:
                self._migrate_9_to_10(conn)
                self._set_version(conn, 10)
            current_version = 10
            logger.info(
                "Migrated KITT SQLite schema to version 10; legacy global "
                "remembered approval rules were invalidated when required"
            )

        if current_version == 10:
            with conn:
                self._migrate_10_to_11(conn)
                self._set_version(conn, 11)
            current_version = 11
            logger.info("Migrated KITT SQLite schema to version 11 (Evidence v2 metadata)")

        if current_version == 11:
            with conn:
                self._migrate_11_to_12(conn)
                self._set_version(conn, 12)
            current_version = 12
            logger.info("Migrated KITT SQLite schema to version 12 (goal contracts)")

        if current_version != self.target_version:
            raise IncompatibleSchemaError(
                f"State schema version {current_version} did not reach target "
                f"{self.target_version}."
            )
        self._ensure_event_query_index(conn)
