"""Bounded independent read-only calls; every child passes the normal host policy.

This is a host operation, not an extra model parser or approval bypass. Atomic
validation precedes any child execution. Results preserve request ordering.
"""
from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from kitt.runtime.models import SafeRuntimeResult
from kitt.security.workspace_scope import (
    WORKSPACE_SCOPE_REQUIRED, ScopedExternalReaderRequired, WorkspaceScopeRequired, require_workspace_path,
)
from kitt.runtime.argument_contracts import (
    BATCH_ALLOWED_OPERATIONS as _ALLOWED,
    BATCH_ID_PATTERN,
    BATCH_MAX_CALLS as _MAX_CALLS,
    BATCH_READ_DEFAULT_MAX_TOKENS,
    BATCH_READ_MAX_TOKENS,
    BATCH_READ_MAX_WINDOW_LINES,
    BATCH_SEARCH_DEFAULT_MAX_RESULTS,
    BATCH_SEARCH_DEFAULT_MAX_TOKENS,
    BATCH_SEARCH_MAX_QUERY_CHARS,
    BATCH_SEARCH_MAX_RESULTS,
    BATCH_SEARCH_MAX_TOKENS,
    READ_DEFAULT_WINDOW_LINES,
    POSITIONAL_DIGEST,
)
_ID = re.compile(BATCH_ID_PATTERN + r'\Z')
_MAX_RESULT_BYTES = 64 * 1024


def execute_read_batch(
    runtime: Any,
    arguments: dict[str, Any],
    *,
    turn_id: str,
    origin: str,
    capabilities: set[str],
    security_context: Any,
) -> SafeRuntimeResult:
    raw_calls = arguments.get('calls')
    if not isinstance(raw_calls, list) or not 1 <= len(raw_calls) <= _MAX_CALLS:
        return SafeRuntimeResult(False, 'repo.batch_read', error='calls must contain 1..8 entries')
    positional = set(arguments) == {'calls', 'schema_digest'}
    if positional:
        if arguments['schema_digest'] != POSITIONAL_DIGEST:
            return SafeRuntimeResult(False, 'repo.batch_read', error='unknown positional schema digest')
        if any(not isinstance(row, dict) or set(row) != {'id', 'operation', 'path'} for row in raw_calls):
            return SafeRuntimeResult(False, 'repo.batch_read', error='positional rows do not match host schema')
        raw_calls = [{'id': row['id'], 'operation': row['operation'],
                      'arguments': {'path': row['path']}} for row in raw_calls]
    elif set(arguments) != {'calls'}:
        return SafeRuntimeResult(False, 'repo.batch_read', error='unknown batch fields')

    prepared: list[tuple[str, str, dict[str, Any]]] = []
    ids: set[str] = set()
    for raw in raw_calls:
        if not isinstance(raw, dict) or set(raw) != {'id', 'operation', 'arguments'}:
            return SafeRuntimeResult(False, 'repo.batch_read', error='invalid batch entry')
        identifier, operation, child_args = raw['id'], raw['operation'], raw['arguments']
        if not isinstance(identifier, str) or not _ID.fullmatch(identifier) or identifier in ids:
            return SafeRuntimeResult(False, 'repo.batch_read', error='invalid or duplicate call id (unique 1..64 chars, starts with a letter; letters/digits/_/- only)')
        if not isinstance(operation, str) or operation not in _ALLOWED:
            return SafeRuntimeResult(False, 'repo.batch_read', error='batch permits only repo.read/repo.list/repo.search')
        if not isinstance(child_args, dict):
            return SafeRuntimeResult(False, 'repo.batch_read', error='call arguments must be objects')
        # Strict per-call token/window bounds also bound memory and response size.
        if operation == 'repo.read':
            if not isinstance(child_args.get('path'), str) or not child_args['path']:
                return SafeRuntimeResult(False, 'repo.batch_read', error='repo.read requires path')
            try:
                max_tokens = int(child_args.get('max_tokens', BATCH_READ_DEFAULT_MAX_TOKENS))
                start_line = int(child_args.get('start_line', 1))
                end_line = int(child_args.get('end_line', start_line + READ_DEFAULT_WINDOW_LINES - 1))
                if any(not 0 <= int(child_args[key]) <= BATCH_READ_MAX_WINDOW_LINES
                       for key in ('limit_lines', 'tail_lines') if key in child_args):
                    return SafeRuntimeResult(False, 'repo.batch_read', error='read limits exceeded')
            except (ValueError, TypeError):
                return SafeRuntimeResult(False, 'repo.batch_read', error='invalid read bounds')
            if not 1 <= max_tokens <= BATCH_READ_MAX_TOKENS or start_line < 1 or end_line < start_line or end_line - start_line >= BATCH_READ_MAX_WINDOW_LINES:
                return SafeRuntimeResult(False, 'repo.batch_read', error='read limits exceeded')
        if operation == 'repo.search':
            query = child_args.get('query', child_args.get('pattern'))
            if not isinstance(query, str) or not query.strip() or not 1 <= len(query) <= BATCH_SEARCH_MAX_QUERY_CHARS:
                return SafeRuntimeResult(False, 'repo.batch_read', error='repo.search requires a 1..256-character query')
            try:
                max_tokens = int(child_args.get('max_tokens', child_args.get('token_budget', BATCH_SEARCH_DEFAULT_MAX_TOKENS)))
                max_results = int(child_args.get('max_results', child_args.get('limit', BATCH_SEARCH_DEFAULT_MAX_RESULTS)))
            except (ValueError, TypeError):
                return SafeRuntimeResult(False, 'repo.batch_read', error='invalid repo.search bounds')
            if not (1 <= max_tokens <= BATCH_SEARCH_MAX_TOKENS and 1 <= max_results <= BATCH_SEARCH_MAX_RESULTS):
                return SafeRuntimeResult(False, 'repo.batch_read', error='repo.search limits exceeded')
            child_args = dict(child_args)
            child_args['max_tokens'] = max_tokens
            child_args['max_results'] = max_results
        try:
            require_workspace_path(runtime.root, child_args.get('path'))
        except WorkspaceScopeRequired:
            if operation == 'repo.read':
                from kitt.security.external_files import requested_external_file

                try:
                    exact = requested_external_file(runtime.root, child_args.get('path'))
                except PermissionError:
                    exact = None
                if exact is not None:
                    exc = ScopedExternalReaderRequired(str(exact))
            return SafeRuntimeResult(False, 'repo.batch_read', error=str(exc), metadata=exc.metadata)
        ids.add(identifier)
        prepared.append((identifier, operation, dict(child_args)))

    def invoke(call: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
        identifier, operation, child_args = call
        result = runtime.execute(
            operation, child_args, turn_id=turn_id, origin=origin,
            effective_capabilities=capabilities, security_context=security_context,
        )
        # No grants are forwarded: any unexpected approval is a rejected read.
        return {
            'id': identifier, 'operation': operation,
            'success': bool(result.success and not result.requires_approval),
            'data': result.data if result.success and not result.requires_approval else None,
            'error': result.error if not result.success or result.requires_approval else None,
            **({'workspace_scope_required': True}
               if (result.metadata or {}).get('failure_kind') == WORKSPACE_SCOPE_REQUIRED else {}),
        }

    # Only disjoint read operations are permitted; there are no writes, nested
    # batches, calls with side effects or model-controlled executor functions.
    with ThreadPoolExecutor(max_workers=min(4, len(prepared))) as pool:
        rows = list(pool.map(invoke, prepared))
    if blocked := next((row for row in rows if row.get('workspace_scope_required')), None):
        return SafeRuntimeResult(
            False, 'repo.batch_read', error=blocked['error'],
            metadata={"failure_kind": WORKSPACE_SCOPE_REQUIRED, "retry_same_command": False},
        )
    try:
        result_size = len(json.dumps(rows, ensure_ascii=False, default=str).encode('utf-8'))
    except (TypeError, ValueError):
        return SafeRuntimeResult(False, 'repo.batch_read', error='batch result not serializable')
    if result_size > _MAX_RESULT_BYTES:
        return SafeRuntimeResult(False, 'repo.batch_read', error='batch response exceeds 64 KiB')
    failed = [row for row in rows if not row['success']]
    # Preserve successful siblings without masking failures. Return exact IDs
    # and bounded reasons so the agent can change only the failed operations.
    error = None
    if failed:
        details = '; '.join(
            f"{row['id']}: {str(row['error'] or 'read failed')[:180]}"
            for row in failed[:4]
        )
        error = (
            f"{len(failed)}/{len(rows)} independent reads failed ({details}). "
            "Reuse successful results; retry only failed IDs with corrected paths, "
            "ranges or context handles."
        )
    return SafeRuntimeResult(
        not failed,
        'repo.batch_read',
        data={'calls': rows},
        error=error,
        metadata={
            'calls': len(rows), 'parallel': min(4, len(rows)),
            'succeeded': len(rows) - len(failed),
            'failed_ids': [row['id'] for row in failed],
        },
    )
