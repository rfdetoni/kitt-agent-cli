"""Race-resistant filesystem read/write/list tool handlers."""
from __future__ import annotations

import codecs
import hashlib
import re
from bisect import bisect_right
from itertools import islice
from typing import Any, Dict

from kitt.domain.discovery import is_metadata_path
from kitt.security.workspace_fs import DEFAULT_MAX_FILE_BYTES, WorkspaceFileSystem
from kitt.security.workspace_scope import WorkspaceScopeRequired
from kitt.tools.handlers import ToolContext
from kitt.runtime.argument_contracts import MIN_OUTPUT_TOKENS, MAX_OUTPUT_TOKENS
from kitt.validation.generated_content import (
    GeneratedContentError,
    prepare_generated_content,
)


_READ_SCAN_BYTES = 64 * 1024
# Every separator in str.splitlines(), including CRLF as one separator.
_UNICODE_LINE_END = re.compile(rb"\r\n|[\n\r\v\f\x1c-\x1e]|\xc2\x85|\xe2\x80[\xa8\xa9]")
_NON_LF_LINE_ENDS = (
    b"\v", b"\f", b"\x1c", b"\x1d", b"\x1e", b"\xc2\x85", b"\xe2\x80\xa8", b"\xe2\x80\xa9",
)


def _validate_utf8(raw: bytes) -> None:
    if raw.isascii():
        return
    decoder = codecs.getincrementaldecoder("utf-8")()
    view = memoryview(raw)
    for offset in range(0, len(raw), _READ_SCAN_BYTES):
        end = offset + _READ_SCAN_BYTES
        decoder.decode(view[offset:end], final=end >= len(raw))


def _utf8_boundary(raw: bytes, offset: int) -> bool:
    return offset == len(raw) or raw[offset] & 0xC0 != 0x80


class _LinePositions:
    """Sparse (byte, line) checkpoints over the verified file snapshot."""

    def __init__(self, raw: bytes, *, lf_only: bool):
        self._raw = raw
        # CRLF needs no separate scan: its end is the LF byte's end.
        self._lf = lf_only or (
            (b"\r" not in raw or raw.count(b"\r") == raw.count(b"\r\n"))
            and not any(marker in raw for marker in _NON_LF_LINE_ENDS)
        )
        anchors = [(0, 0)]
        byte = line = 0
        if self._lf:
            for start in range(0, len(raw), _READ_SCAN_BYTES):
                end = min(start + _READ_SCAN_BYTES, len(raw))
                count = raw.count(b"\n", start, end)
                if count:
                    byte = raw.rfind(b"\n", start, end) + 1
                    line += count
                    anchors.append((byte, line))
        else:
            checkpoint = _READ_SCAN_BYTES
            for line, match in enumerate(_UNICODE_LINE_END.finditer(raw), start=1):
                byte = match.end()
                if byte >= checkpoint:
                    anchors.append((byte, line))
                    checkpoint = byte + _READ_SCAN_BYTES
            if byte != anchors[-1][0]:
                anchors.append((byte, line))
        if byte != len(raw):
            line += 1
            anchors.append((len(raw), line))
        self._anchors = anchors
        self.total = line

    def byte_at(self, line: int) -> int:
        byte, anchor = self._anchors[bisect_right(self._anchors, line, key=lambda item: item[1]) - 1]
        if line == anchor:
            return byte
        if self._lf:
            for _ in range(line - anchor):
                byte = self._raw.index(b"\n", byte) + 1
            return byte
        matches = _UNICODE_LINE_END.finditer(self._raw, byte)
        return next(islice(matches, line - anchor - 1, None)).end()

    def line_at(self, byte: int) -> tuple[int, bool]:
        start, line = self._anchors[bisect_right(self._anchors, byte, key=lambda item: item[0]) - 1]
        if byte == start:
            return line, True
        if self._lf:
            return line + self._raw.count(b"\n", start, byte), self._raw[byte - 1] == 10
        # One byte of lookahead keeps a cursor between CR and LF on the same line.
        for match in _UNICODE_LINE_END.finditer(self._raw, start, byte + 1):
            if match.end() > byte:
                break
            start = match.end()
            line += 1
        return line, byte == start


def _fs(ctx: ToolContext) -> WorkspaceFileSystem:
    return WorkspaceFileSystem(ctx.registry.root_path, max_file_bytes=DEFAULT_MAX_FILE_BYTES)


def _scope(ctx: ToolContext, relative: str) -> str:
    if ctx.security_context is not None:
        ctx.security_context.assert_path_allowed(relative)
    return relative


def _token_budget(args: Dict[str, Any], default: int) -> int:
    try:
        value = int(args.get("max_tokens", default) or default)
    except (TypeError, ValueError):
        value = default
    return max(MIN_OUTPUT_TOKENS, min(value, MAX_OUTPUT_TOKENS))


class ListFilesHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        rel = str(args.get("path", ".") or ".")
        try:
            limit = max(1, min(int(args.get("limit", 100) or 100), 500))
        except (TypeError, ValueError):
            limit = 100
        max_tokens = _token_budget(args, 600)

        try:
            fs = _fs(ctx)
            relative_dir = fs.relative(rel)
            security = ctx.security_context
            if (
                security is not None
                and not security.allows_path(relative_dir)
                and not security.is_ancestor_of_allowed_path(relative_dir)
            ):
                return ToolResult(
                    False,
                    "",
                    f"Path '{relative_dir}' is outside the principal path scope",
                )

            # WorkspaceFileSystem remains the canonical trust boundary.
            # For a scoped principal, never enumerate an ancestor directory and
            # then filter a fixed prefix: that can miss an allowed file after
            # the scan cap and can leak work proportional to unrelated entries.
            path_scoped = security is not None and security.is_path_scoped
            explicit_metadata = is_metadata_path(relative_dir)

            def discover(path):
                return explicit_metadata or not is_metadata_path(path)

            if path_scoped and not security.allows_path(relative_dir):
                visible: list[str] = []
                for scope in sorted(security.path_scope or (), key=str.casefold):
                    parent = scope.rsplit("/", 1)[0] if "/" in scope else "."
                    if parent != relative_dir or not discover(scope):
                        continue
                    try:
                        if fs.exists_regular(scope):
                            visible.append(_scope(ctx, scope))
                    except (FileNotFoundError, OSError, PermissionError):
                        continue
                scan_saturated = False
            else:
                scan_limit = min(500, limit + 1)
                scanned = fs.list_regular_files(rel, limit=scan_limit, path_allowed=discover)
                visible = []
                for item in scanned:
                    try:
                        visible.append(_scope(ctx, item))
                    except PermissionError:
                        continue
                scan_saturated = len(scanned) >= scan_limit

            bounded_candidates = visible[:limit]
            files: list[str] = []
            byte_budget = max_tokens * 4
            bytes_used = 0
            for item in bounded_candidates:
                extra = len(item.encode("utf-8")) + (1 if files else 0)
                if files and bytes_used + extra > byte_budget:
                    break
                files.append(item)
                bytes_used += extra

            hidden_by_budget = len(bounded_candidates) - len(files)
            more_visible = len(visible) > limit
            truncated = hidden_by_budget > 0 or more_visible or (scan_saturated and not path_scoped)

            output = "\n".join(files)
            if truncated:
                suffix = "[KITT listing bounded; narrow path or increase limit/max_tokens]"
                output = f"{output}\n{suffix}" if output else suffix

            raw_listing = "\n".join(bounded_candidates)
            raw_tokens = (len(raw_listing.encode("utf-8")) + 3) // 4
            output_tokens = (len(output.encode("utf-8")) + 3) // 4
            return ToolResult(
                True,
                output,
                bytes_count=len(output.encode("utf-8")),
                truncated=truncated,
                metadata={
                    "method": "workspace_fs",
                    "output_family": "listing",
                    "estimated_tokens": output_tokens,
                    "raw_estimated_tokens": raw_tokens,
                    "output_estimated_tokens": output_tokens,
                    "tokens_saved": max(0, raw_tokens - output_tokens),
                    "visible_returned": len(files),
                    "scope_bounded": path_scoped,
                    "scan_saturated": scan_saturated if not path_scoped else None,
                },
            )
        except WorkspaceScopeRequired:
            raise
        except Exception as exc:
            return ToolResult(False, "", f"Directory access denied: {exc}")


class ReadFileHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        rel = str(args.get("path", "") or "")
        around_symbol = str(args.get("around_symbol", "") or "")
        if around_symbol and ctx.registry.repository_index is not None:
            symbol = ctx.registry.repository_index.find_symbol_location(
                around_symbol, rel or None
            )
            if not symbol:
                return ToolResult(False, "", f"Symbol not found: {around_symbol}")
            rel = symbol["path"]
            try:
                context_lines = max(0, min(int(args.get("context_lines", 20)), 200))
            except (TypeError, ValueError):
                context_lines = 20
            args["start_line"] = max(1, int(symbol["start_line"]) - context_lines)
            args["end_line"] = int(symbol["end_line"]) + context_lines

        max_tokens = _token_budget(args, 1200)
        try:
            requested_max = int(args.get("max_bytes", 0) or 0)
        except (TypeError, ValueError):
            requested_max = 0
        requested_max = max(0, min(requested_max, DEFAULT_MAX_FILE_BYTES))

        try:
            start_value = args.get("start_line")
            start_line = max(1, int(start_value if start_value is not None else 1))
            end_value = args.get("end_line")
            end_line = int(end_value) if end_value is not None else None
        except (TypeError, ValueError):
            return ToolResult(False, "", "Invalid start_line/end_line")
        if end_line is not None and end_line < start_line:
            return ToolResult(False, "", "end_line must be >= start_line")

        file_prefix_only = False
        encoding_lossy = False
        try:
            fs = _fs(ctx)
            relative = _scope(ctx, fs.relative(rel))
            # Keep WorkspaceFileSystem as the single filesystem trust boundary.
            # Read at the repository file-size limit; max_bytes below is an
            # output cap, matching the model-facing schema.
            try:
                data = fs.read(relative, max_bytes=DEFAULT_MAX_FILE_BYTES)
            except ValueError as size_exc:
                if "exceeds" in str(size_exc).casefold() and "tail_lines" not in args and args.get("count_lines") is not True:
                    req_start_byte = int(args.get("start_byte", 0) or 0)
                    if req_start_byte < DEFAULT_MAX_FILE_BYTES:
                        data = fs.read_prefix(relative, max_bytes=DEFAULT_MAX_FILE_BYTES)
                        file_prefix_only = not data.complete
                    else:
                        raise
                else:
                    raise
        except WorkspaceScopeRequired:
            raise
        except Exception as exc:
            return ToolResult(False, "", f"File access denied: {exc}")

        try:
            if args.get("count_lines") is True:
                count = data.content.count(b"\n")
                output = f"{count} {relative}"
                if len(output.encode("utf-8")) > max_tokens * 4:
                    raise ValueError("Output budget cannot fit the count and path")
                return ToolResult(True, output, bytes_count=len(output.encode("utf-8")), metadata={
                    "method": "workspace_fs", "output_family": "read",
                    "path": relative, "newline_count": count, "file_size": data.size,
                    "mtime_ns": data.mtime_ns, "full_file_hash": data.sha256,
                    "content_hash": hashlib.sha256(output.encode("utf-8")).hexdigest(),
                    "hash_scope": "returned_count",
                })
            if b"\x00" in data.content[:8192]:
                return ToolResult(
                    False,
                    "",
                    f"Binary file cannot be read as text: {relative} ({data.size} bytes).",
                )
            raw_bytes = data.content
            try:
                _validate_utf8(raw_bytes)
            except UnicodeDecodeError:
                if "start_byte" in args:
                    # Preserve the strict decoder's absolute error position.
                    raw_bytes.decode("utf-8")
                raw_bytes = raw_bytes.decode("utf-8", errors="replace").encode("utf-8")
                encoding_lossy = True
            line_mode = args.get("line_mode")
            if line_mode not in (None, "lf"):
                raise ValueError("line_mode must be lf; omit line_mode for normal reads")
            positions = _LinePositions(raw_bytes, lf_only=line_mode == "lf")
            total_lines = positions.total
            if "tail_lines" in args:
                count = int(args["tail_lines"])
                if not 0 <= count <= 5000:
                    raise ValueError("tail_lines must be between 0 and 5000")
                start_line = max(1, total_lines - count + 1)
                end_line = total_lines
            elif "limit_lines" in args:
                count = int(args["limit_lines"])
                if not 0 <= count <= 5000:
                    raise ValueError("limit_lines must be between 0 and 5000")
                end_line = start_line + count - 1
            start = min(start_line - 1, total_lines)
            start_byte = int(args["start_byte"]) if "start_byte" in args else positions.byte_at(start)
            if not 0 <= start_byte <= len(raw_bytes):
                raise ValueError("start_byte outside the file")
            if not _utf8_boundary(raw_bytes, start_byte):
                raise ValueError("start_byte must be on a UTF-8 character boundary")
            expected_hash = args.get("expected_file_hash")
            if expected_hash is not None and expected_hash != data.sha256:
                raise ValueError("File changed since the previous page")
            if "start_byte" in args:
                start, _ = positions.line_at(start_byte)
            end = min(end_line if end_line is not None else start + 200, start + 5000, total_lines)
            selected_end = max(start_byte, positions.byte_at(end))
            byte_budget = min(max_tokens * 4, requested_max or DEFAULT_MAX_FILE_BYTES)
            stop_byte = min(selected_end, start_byte + byte_budget)
            while not _utf8_boundary(raw_bytes, stop_byte):
                stop_byte -= 1
            if stop_byte == start_byte and stop_byte < selected_end:
                raise ValueError("Output budget cannot fit the next UTF-8 character")
            chunk = raw_bytes[start_byte:stop_byte]
            output = chunk.decode("utf-8")
            end, on_boundary = positions.line_at(stop_byte)
            partial_line = not on_boundary
            returned_end = end + int(partial_line)
            truncated = stop_byte < len(raw_bytes) or file_prefix_only
            next_start_line = returned_end + 1 if truncated and not partial_line else None
            raw_tokens = (selected_end - start_byte + 3) // 4
            output_tokens = (stop_byte - start_byte + 3) // 4
        except (UnicodeDecodeError, ValueError, TypeError) as exc:
            return ToolResult(False, "", f"Invalid file read: {exc}")
        meta = {
            "method": "workspace_fs", "output_family": "read",
            "content_hash": hashlib.sha256(chunk).hexdigest(), "hash_scope": "returned_range",
            "path": relative, "start_line": start + 1, "end_line": returned_end,
            "start_byte": start_byte, "next_start_byte": stop_byte if truncated else None,
            "file_size": data.size, "mtime_ns": data.mtime_ns, "full_file_hash": data.sha256,
            "total_lines": total_lines, "omitted_lines": max(0, total_lines - returned_end),
            "next_start_line": next_start_line, "partial_line_truncated": partial_line,
            "estimated_tokens": output_tokens, "raw_estimated_tokens": raw_tokens,
            "output_estimated_tokens": output_tokens, "tokens_saved": max(0, raw_tokens - output_tokens),
        }
        if file_prefix_only:
            meta["file_prefix_only"] = True
        if encoding_lossy:
            meta["encoding_lossy"] = True
        return ToolResult(True, output, bytes_count=len(chunk), truncated=truncated, metadata=meta)


class CreateDirectoryHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        requested = str(args.get("path", "") or "").strip()
        if not requested:
            return ToolResult(False, "", "Argument 'path' is required.")
        try:
            fs = _fs(ctx)
            relative = _scope(ctx, fs.relative(requested))
            existed = fs.is_safe_directory(relative)
            directory = fs.create_directory(relative, parents=True, exist_ok=True)
        except WorkspaceScopeRequired:
            raise
        except (OSError, PermissionError, ValueError) as exc:
            return ToolResult(False, "", f"Workspace directory creation refused: {exc}")
        return ToolResult(
            True,
            (
                f"Directory {directory} already exists; no changes made."
                if existed else f"Created directory {directory}."
            ),
            metadata={
                "path": directory,
                "created": not existed,
                "changed_paths": [] if existed else [directory],
            },
        )


class WriteFileHandler:
    def execute(self, args: Dict[str, Any], ctx: ToolContext):
        from kitt.tools.models import ToolResult

        rel = str(args.get("path", "") or args.get("file", "") or "").strip()
        if not rel:
            return ToolResult(
                False,
                "",
                "Argument 'path' is required for write_file. "
                "For repo.write_file use arguments {path, content}; retry the write instead of returning manual save commands.",
            )
        if "content" not in args:
            return ToolResult(
                False,
                "",
                "Argument 'content' is required for write_file. "
                "For repo.write_file use arguments {path, content}.",
            )
        content = args.get("content")
        if not isinstance(content, str):
            return ToolResult(False, "", "write_file content must be a string")
        if len(content.encode("utf-8")) > DEFAULT_MAX_FILE_BYTES:
            return ToolResult(False, "", f"write_file content exceeds {DEFAULT_MAX_FILE_BYTES} bytes")

        fs = _fs(ctx)
        try:
            relative = _scope(ctx, fs.relative(rel))
            try:
                before = fs.read(relative)
                existed = True
                before_hash = before.sha256
                before_content = before.content.decode("utf-8")
            except FileNotFoundError:
                existed = False
                before_hash = None
                before_content = None

            supplied_hash = args.get("expected_content_hash")
            if supplied_hash is not None and supplied_hash != before_hash:
                return ToolResult(False, "", "expected_content_hash mismatch")

            try:
                formatting_engine = getattr(ctx.registry, "formatting_engine", None)
                prepared = (
                    formatting_engine.prepare_content(
                        relative,
                        content,
                        existing_content=before_content,
                    )
                    if formatting_engine is not None
                    else prepare_generated_content(
                        relative,
                        content,
                        existing_content=before_content,
                    )
                )
            except GeneratedContentError as exc:
                return ToolResult(
                    False,
                    "",
                    "Generated content quality gate rejected the write: "
                    f"{exc}. Retry repo.write_file with normal language/project "
                    "indentation and line breaks.",
                )
            content = prepared.content
            verified_hash = getattr(ctx, "verified_content_hash", None)
            if verified_hash is not None and hashlib.sha256(content.encode("utf-8")).hexdigest() != verified_hash:
                return ToolResult(False, "", "Prepared bytes differ from the isolated verification result.")
            if len(content.encode("utf-8")) > DEFAULT_MAX_FILE_BYTES:
                return ToolResult(
                    False,
                    "",
                    f"formatted write_file content exceeds {DEFAULT_MAX_FILE_BYTES} bytes",
                )

            from kitt.domain.entities import FileSnapshot
            from kitt.edit_format.transaction import workspace_mutation_lock

            with workspace_mutation_lock(ctx.registry.root_path):
                digest = fs.atomic_write(
                    relative,
                    content,
                    expected_exists=existed,
                    expected_sha256=before_hash if existed else None,
                    max_bytes=DEFAULT_MAX_FILE_BYTES,
                    preserve_mode=verified_hash is not None,
                )
                formatting_details = {}
                if formatting_engine is not None and verified_hash is None:
                    formatting_details = formatting_engine.format_paths([relative]).get(
                        relative, {}
                    )
                    final_data = fs.read(relative, max_bytes=DEFAULT_MAX_FILE_BYTES)
                    content = final_data.content.decode("utf-8", errors="strict")
                    digest = final_data.sha256
                try:
                    changeset = ctx.registry.applier.tracker.record_changeset(
                        description=f"write_file {relative}",
                        snapshots=[FileSnapshot(relative, existed, before_content)],
                        workspace_id=ctx.workspace_id,
                        conversation_id=ctx.conversation_id,
                        turn_id=ctx.turn_id,
                        post_hashes={relative: digest},
                        post_exists={relative: True},
                        post_contents={relative: content},
                    )
                except Exception:
                    if existed:
                        fs.atomic_write(relative, before_content or "", expected_exists=True, expected_sha256=digest)
                    else:
                        fs.unlink(relative, expected_exists=True, expected_sha256=digest)
                    raise
        except WorkspaceScopeRequired:
            raise
        except Exception as exc:
            return ToolResult(False, "", f"Workspace write refused: {exc}")

        ctx.registry._refresh_index([relative])
        return ToolResult(
            True,
            f"Successfully wrote {len(content.encode('utf-8'))} bytes to {relative}.",
            metadata={
                "content_hash": digest,
                "path": relative,
                "changeset": changeset,
                "formatting": {
                    "normalized": prepared.normalized or bool(formatting_details.get("healed")),
                    "strategy": formatting_details.get("strategy") or prepared.strategy,
                    "language": formatting_details.get("language") or prepared.language,
                    "formatter": formatting_details.get("formatter"),
                    "contract": ".kitt/formatting.json",
                    "healed": bool(formatting_details.get("healed")) or prepared.normalized,
                },
            },
        )
