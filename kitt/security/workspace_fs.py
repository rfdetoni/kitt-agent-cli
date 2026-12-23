"""Race-resistant workspace file I/O shared by tools, indexing and context retrieval."""
from __future__ import annotations

import errno
import hashlib
import os
import secrets
import stat
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from kitt.security.control_plane import is_private_toolchain_path
from kitt.security.workspace_scope import WorkspaceScopeRequired

FORBIDDEN_PARTS = frozenset({".git", ".env"})
from kitt.domain.entities import DEFAULT_MAX_FILE_BYTES
# Streaming checks do not relax the 8 MiB limit on in-memory file reads.
MAX_STREAM_VERIFY_BYTES = 512 * 1024 * 1024
STREAM_VERIFY_CHUNK_BYTES = 1024 * 1024


@dataclass(frozen=True)
class WorkspaceFileStat:
    rel_path: str
    size: int
    mtime_ns: int
    change_stamp: str = ""


@dataclass(frozen=True)
class WorkspaceFileHash:
    rel_path: str
    size: int
    mtime_ns: int
    sha256: str


@dataclass(frozen=True)
class WorkspaceFileData:
    rel_path: str
    content: bytes
    size: int
    mtime_ns: int
    sha256: str
    complete: bool = True
    change_stamp: str = ""


class WorkspaceNonRegularFile(PermissionError):
    """The requested path exists but is not an indexable regular file."""


def _file_change_stamp(st: os.stat_result) -> str:
    # ctime and identity invalidate same-size/timestamp-restored replacements.
    # This is a cache hint; only SHA-256 of the read bytes is a content digest.
    return f"{st.st_dev}:{st.st_ino}:{st.st_ctime_ns}"


class WorkspaceFileSystem:
    """Single filesystem trust boundary for a KITT workspace.

    Relative paths only are accepted. Reads and mutations refuse parent traversal,
    protected path components, symlinks/reparse traversal and non-regular files.
    POSIX operations use ``dir_fd`` + ``O_NOFOLLOW`` to reduce TOCTOU exposure.
    """

    def __init__(
        self, root_dir: str | Path, max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
        *, regular_file_owner: int | None = None, host_toolchain_state: bool = False,
    ):
        self.root = Path(root_dir).expanduser().resolve()
        self.max_file_bytes = max(1024, int(max_file_bytes))
        self._regular_file_owner = regular_file_owner
        self._host_toolchain_state = host_toolchain_state

    def _assert_owner(self, st: os.stat_result) -> None:
        if self._regular_file_owner is not None and (
            st.st_uid != self._regular_file_owner or st.st_nlink != 1
        ):
            raise PermissionError("External target must be a user-owned file with exactly one link")

    def _normalize(self, rel: str | Path) -> tuple[str, ...]:
        raw = str(rel or "").replace("\\", "/")
        path = Path(raw)
        if path.is_absolute():
            raise PermissionError("Absolute workspace paths are forbidden")
        parts = tuple(part for part in path.parts if part not in {"", "."})
        if any(part == ".." for part in parts):
            raise PermissionError("Parent traversal is forbidden")
        if not self._host_toolchain_state and is_private_toolchain_path(raw):
            raise PermissionError("KITT toolchain settings are operator-only, not agent files")
        for part in parts:
            if part == ".git":
                raise PermissionError(
                    "Protected workspace path component: .git. "
                    "Direct .git file access is unavailable; use a policy-controlled "
                    "process.run Git command with argv (for example ['git', 'status'] "
                    "or ['git', 'rev-parse', '--git-dir']) and cwd set to the repository."
                )
            if part in FORBIDDEN_PARTS or part.startswith(".env"):
                raise PermissionError(f"Protected workspace path component: {part}")
        return parts

    def relative(self, rel: str | Path) -> str:
        parts = self._normalize(rel)
        return "/".join(parts) if parts else "."

    def absolute_lexical(self, rel: str | Path) -> Path:
        """Return a lexical workspace path after normalization, without following it."""
        return self.root.joinpath(*self._normalize(rel))

    @staticmethod
    def _windows_reparse_point(st: os.stat_result) -> bool:
        """Return True for symlinks, junctions and other Windows reparse points."""
        attributes = int(getattr(st, "st_file_attributes", 0))
        reparse_flag = int(getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400))
        return bool(attributes & reparse_flag)

    def _windows_path(self, parts: tuple[str, ...], *, allow_missing: bool = False) -> Path:
        target = self.root.joinpath(*parts)
        current = self.root
        for part in parts:
            current = current / part
            try:
                current_st = current.lstat()
            except FileNotFoundError:
                continue
            if self._windows_reparse_point(current_st):
                raise WorkspaceScopeRequired("/".join(parts), symlink=True)
        resolved_parent = target.parent.resolve(strict=False)
        if not resolved_parent.is_relative_to(self.root):
            raise PermissionError("Workspace containment violation")
        if not allow_missing:
            try:
                target.lstat()
            except FileNotFoundError as exc:
                raise FileNotFoundError(str(target)) from exc
        return target

    def _open_root_fd(self) -> int:
        flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
        flags |= int(getattr(os, "O_CLOEXEC", 0))
        return os.open(str(self.root), flags)

    @staticmethod
    def _raise_for_symlink(exc: OSError, fd: int, name: str, parts: tuple[str, ...]) -> None:
        if exc.errno in (errno.ELOOP, errno.EMLINK):
            raise WorkspaceScopeRequired("/".join(parts), symlink=True) from exc
        if exc.errno == errno.ENOTDIR:
            # O_DIRECTORY | O_NOFOLLOW can report ENOTDIR for a symlink.
            # Inspect the entry itself relative to the pinned directory FD.
            try:
                mode = os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode
            except OSError:
                return
            if stat.S_ISLNK(mode):
                raise WorkspaceScopeRequired("/".join(parts), symlink=True) from exc

    def _open_parent_posix(self, parts: tuple[str, ...], create: bool) -> tuple[int, str]:
        if not parts:
            raise IsADirectoryError("Workspace root is not a file")
        fd = self._open_root_fd()
        try:
            for component in parts[:-1]:
                flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
                flags |= int(getattr(os, "O_NOFOLLOW", 0))
                flags |= int(getattr(os, "O_CLOEXEC", 0))
                try:
                    next_fd = os.open(component, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not create:
                        raise
                    os.mkdir(component, 0o755, dir_fd=fd)
                    next_fd = os.open(component, flags, dir_fd=fd)
                except OSError as exc:
                    self._raise_for_symlink(exc, fd, component, parts)
                    raise
                st = os.fstat(next_fd)
                if not stat.S_ISDIR(st.st_mode):
                    os.close(next_fd)
                    raise PermissionError(f"Workspace component is not a directory: {component}")
                os.close(fd)
                fd = next_fd
            return fd, parts[-1]
        except Exception:
            os.close(fd)
            raise

    def _open_regular_posix(self, parts: tuple[str, ...], *, nonblocking: bool = False) -> tuple[int, int]:
        parent_fd, name = self._open_parent_posix(parts, create=False)
        flags = os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_CLOEXEC", 0))
        if nonblocking:
            flags |= int(getattr(os, "O_NONBLOCK", 0))
        try:
            fd = os.open(name, flags, dir_fd=parent_fd)
        except OSError as exc:
            try:
                self._raise_for_symlink(exc, parent_fd, name, parts)
            finally:
                os.close(parent_fd)
            raise
        except Exception:
            os.close(parent_fd)
            raise
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise WorkspaceNonRegularFile("Workspace target must be a regular file")
            self._assert_owner(st)
        except Exception:
            os.close(fd)
            os.close(parent_fd)
            raise
        return parent_fd, fd

    @staticmethod
    def _read_fd(fd: int, max_bytes: int, *, allow_prefix: bool = False) -> bytes:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise WorkspaceNonRegularFile("Workspace target must be a regular file")
        if not allow_prefix and st.st_size > max_bytes:
            raise ValueError(f"Workspace file exceeds {max_bytes} bytes")
        chunks: list[bytes] = []
        total = 0
        target = min(st.st_size, max_bytes) if allow_prefix else st.st_size
        while total < target:
            chunk = os.read(fd, min(64 * 1024, target - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
        if not allow_prefix and total > max_bytes:
            raise ValueError(f"Workspace file exceeds {max_bytes} bytes")
        return b"".join(chunks)

    def stat_regular(self, rel: str | Path) -> WorkspaceFileStat:
        parts = self._normalize(rel)
        rel_path = "/".join(parts)
        if os.name == "nt":
            target = self._windows_path(parts)
            st = target.lstat()
            if self._windows_reparse_point(st) or not stat.S_ISREG(st.st_mode):
                raise WorkspaceNonRegularFile("Workspace target must be a regular file")
            return WorkspaceFileStat(rel_path, st.st_size, st.st_mtime_ns, _file_change_stamp(st))

        parent_fd, fd = self._open_regular_posix(parts, nonblocking=True)
        try:
            st = os.fstat(fd)
            return WorkspaceFileStat(rel_path, st.st_size, st.st_mtime_ns, _file_change_stamp(st))
        finally:
            os.close(fd)
            os.close(parent_fd)

    def hash_regular(
        self, rel: str | Path, *, max_bytes: int = MAX_STREAM_VERIFY_BYTES
    ) -> WorkspaceFileHash:
        """Read an entire regular file in 1 MiB blocks without buffering it.

        Paths use the same protected-component and no-symlink checks as read().
        The open file and its workspace name must still refer to the same
        stable inode after the pass. A normal SHA-256 pass is not an atomic
        snapshot against malicious concurrent byte changes; callers needing a
        durable proof must use an immutable snapshot or a pinned expected hash.
        """
        parts = self._normalize(rel)
        if not parts:
            raise IsADirectoryError("Workspace root is not a file")
        limit = min(MAX_STREAM_VERIFY_BYTES, max(0, int(max_bytes)))
        rel_path = "/".join(parts)

        def _stable(before: os.stat_result, after: os.stat_result) -> bool:
            return (
                before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns,
                before.st_ctime_ns
            ) == (
                after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns,
                after.st_ctime_ns
            )

        def _digest(handle_fd: int) -> tuple[os.stat_result, str]:
            before = os.fstat(handle_fd)
            if not stat.S_ISREG(before.st_mode):
                raise WorkspaceNonRegularFile("Workspace target must be a regular file")
            if before.st_size > limit:
                raise ValueError(f"Workspace streaming verification exceeds {limit} bytes")
            digester = hashlib.sha256()
            total = 0
            while total <= limit:
                block = os.read(handle_fd, min(STREAM_VERIFY_CHUNK_BYTES, limit + 1 - total))
                if not block:
                    break
                total += len(block)
                digester.update(block)
            after = os.fstat(handle_fd)
            if total != before.st_size or total > limit or not _stable(before, after):
                raise PermissionError("Workspace file changed during streaming verification")
            return before, digester.hexdigest()

        if os.name == "nt":
            target = self._windows_path(parts)
            prior = target.lstat()
            if self._windows_reparse_point(prior) or not stat.S_ISREG(prior.st_mode):
                raise PermissionError("Workspace target must be a regular non-reparse file")
            flags = os.O_RDONLY | int(getattr(os, "O_BINARY", 0))
            handle_fd = os.open(target, flags)
            try:
                opened = os.fstat(handle_fd)
                if not _stable(prior, opened):
                    raise PermissionError("Workspace file changed before streaming verification")
                start, checksum = _digest(handle_fd)
                after_name = target.lstat()
                if self._windows_reparse_point(after_name) or not _stable(start, after_name):
                    raise PermissionError("Workspace file replaced during streaming verification")
            finally:
                os.close(handle_fd)
        else:
            parent_fd, handle_fd = self._open_regular_posix(parts, nonblocking=True)
            try:
                start, checksum = _digest(handle_fd)
                after_name = os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False)
                if not _stable(start, after_name):
                    raise PermissionError("Workspace file replaced during streaming verification")
            finally:
                os.close(handle_fd)
                os.close(parent_fd)
        return WorkspaceFileHash(
            rel_path=rel_path, size=start.st_size,
            mtime_ns=start.st_mtime_ns, sha256=checksum,
        )

    def create_directory(
        self, rel: str | Path, *, parents: bool = True, exist_ok: bool = True
    ) -> str:
        """Create a real directory inside the workspace without invoking a shell."""
        parts = self._normalize(rel)
        rel_path = "/".join(parts) if parts else "."
        if not parts:
            if exist_ok:
                return rel_path
            raise FileExistsError(str(self.root))

        if os.name == "nt":
            current = self.root
            for index, component in enumerate(parts):
                current = current / component
                final = index == len(parts) - 1
                created = False
                try:
                    st = current.lstat()
                except FileNotFoundError:
                    if not parents and not final:
                        raise
                    current.mkdir()
                    created = True
                    st = current.lstat()
                if self._windows_reparse_point(st) or not stat.S_ISDIR(st.st_mode):
                    raise PermissionError(
                        f"Workspace directory traversal refused: {current}"
                    )
                if final and not created and not exist_ok:
                    raise FileExistsError(str(current))
            return rel_path

        fd = self._open_root_fd()
        try:
            for index, component in enumerate(parts):
                final = index == len(parts) - 1
                flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
                flags |= int(getattr(os, "O_NOFOLLOW", 0))
                flags |= int(getattr(os, "O_CLOEXEC", 0))
                created = False
                try:
                    next_fd = os.open(component, flags, dir_fd=fd)
                except FileNotFoundError:
                    if not parents and not final:
                        raise
                    os.mkdir(component, 0o755, dir_fd=fd)
                    created = True
                    next_fd = os.open(component, flags, dir_fd=fd)
                except OSError as exc:
                    self._raise_for_symlink(exc, fd, component, parts)
                    raise
                try:
                    if not stat.S_ISDIR(os.fstat(next_fd).st_mode):
                        raise PermissionError(
                            f"Workspace component is not a directory: {component}"
                        )
                    if final and not created and not exist_ok:
                        raise FileExistsError(component)
                except Exception:
                    os.close(next_fd)
                    raise
                os.close(fd)
                fd = next_fd
            return rel_path
        finally:
            os.close(fd)

    def is_safe_directory(self, rel: str | Path) -> bool:
        """Return True only when every path component is a real directory."""
        try:
            parts = self._normalize(rel)
        except PermissionError:
            return False
        if not parts:
            return True

        if os.name == "nt":
            try:
                target = self._windows_path(parts)
                st = target.lstat()
            except (FileNotFoundError, OSError, PermissionError):
                return False
            return not self._windows_reparse_point(st) and stat.S_ISDIR(st.st_mode)

        fd = self._open_root_fd()
        try:
            for component in parts:
                flags = os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
                flags |= int(getattr(os, "O_NOFOLLOW", 0))
                flags |= int(getattr(os, "O_CLOEXEC", 0))
                try:
                    next_fd = os.open(component, flags, dir_fd=fd)
                except OSError:
                    return False
                os.close(fd)
                fd = next_fd
            return stat.S_ISDIR(os.fstat(fd).st_mode)
        finally:
            os.close(fd)

    def _read_common(self, rel: str | Path, limit: int, *, allow_prefix: bool) -> WorkspaceFileData:
        parts = self._normalize(rel)
        rel_path = "/".join(parts)
        if os.name == "nt":
            target = self._windows_path(parts)
            before = target.lstat()
            if not stat.S_ISREG(before.st_mode):
                raise WorkspaceNonRegularFile("Workspace target must be a regular file")
            if not allow_prefix and before.st_size > limit:
                raise ValueError(f"Workspace file exceeds {limit} bytes")
            with target.open("rb") as handle:
                content = handle.read(limit if allow_prefix else limit + 1)
            if not allow_prefix and len(content) > limit:
                raise ValueError(f"Workspace file exceeds {limit} bytes")
            after = target.lstat()
            if (before.st_size, before.st_mtime_ns, _file_change_stamp(before)) != (
                after.st_size, after.st_mtime_ns, _file_change_stamp(after),
            ):
                raise PermissionError("Workspace file changed while reading")
            st = after
        else:
            parent_fd, fd = self._open_regular_posix(parts, nonblocking=True)
            try:
                before = os.fstat(fd)
                content = self._read_fd(fd, limit, allow_prefix=allow_prefix)
                after = os.fstat(fd)
                if (before.st_size, before.st_mtime_ns, _file_change_stamp(before)) != (
                    after.st_size, after.st_mtime_ns, _file_change_stamp(after),
                ):
                    raise PermissionError("Workspace file changed while reading")
                st = after
            finally:
                os.close(fd)
                os.close(parent_fd)

        complete = len(content) >= st.st_size
        return WorkspaceFileData(
            rel_path=rel_path,
            content=content,
            size=st.st_size,
            mtime_ns=st.st_mtime_ns,
            sha256=hashlib.sha256(content).hexdigest(),
            complete=complete,
            change_stamp=_file_change_stamp(st),
        )

    def read(self, rel: str | Path, *, max_bytes: int | None = None) -> WorkspaceFileData:
        limit = min(self.max_file_bytes, max_bytes or self.max_file_bytes)
        return self._read_common(rel, limit, allow_prefix=False)

    def read_prefix(self, rel: str | Path, *, max_bytes: int) -> WorkspaceFileData:
        limit = max(1, min(self.max_file_bytes, int(max_bytes)))
        return self._read_common(rel, limit, allow_prefix=True)

    def read_text(
        self,
        rel: str | Path,
        *,
        max_bytes: int | None = None,
        errors: str = "ignore",
    ) -> tuple[str, WorkspaceFileData]:
        data = self.read(rel, max_bytes=max_bytes)
        return data.content.decode("utf-8", errors=errors), data

    def exists_regular(self, rel: str | Path) -> bool:
        try:
            self.stat_regular(rel)
            return True
        except (FileNotFoundError, IsADirectoryError, PermissionError, OSError):
            return False

    def atomic_write(
        self,
        rel: str | Path,
        content: bytes | str,
        *,
        expected_sha256: str | None = None,
        expected_exists: bool | None = None,
        max_bytes: int | None = None,
        preserve_mode: bool = False,
    ) -> str:
        parts = self._normalize(rel)
        payload = content.encode("utf-8") if isinstance(content, str) else bytes(content)
        limit = min(self.max_file_bytes, max_bytes or self.max_file_bytes)
        if len(payload) > limit:
            raise ValueError(f"Workspace write exceeds {limit} bytes")
        digest = hashlib.sha256(payload).hexdigest()

        if os.name == "nt":
            target = self._windows_path(parts, allow_missing=True)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._windows_path(parts, allow_missing=True)
            try:
                validated_st = target.lstat()
                target_exists = True
            except FileNotFoundError:
                validated_st = None
                target_exists = False
            if expected_exists is True and not target_exists:
                raise ValueError("expected file to exist")
            if expected_exists is False and target_exists:
                raise ValueError("expected file to remain absent")
            if target_exists:
                assert validated_st is not None
                if self._windows_reparse_point(validated_st) or not stat.S_ISREG(validated_st.st_mode):
                    raise PermissionError("Refusing unsafe workspace write target")
                if expected_sha256 is not None and self.read(rel).sha256 != expected_sha256:
                    raise ValueError("expected_content_hash mismatch")
            elif expected_sha256 is not None:
                raise ValueError("expected_content_hash mismatch")
            tmp = target.parent / f".{target.name}.{secrets.token_hex(8)}.tmp"
            try:
                with tmp.open("xb") as handle:
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())

                # Revalidate optimistic-concurrency preconditions immediately
                # before the replace. This cannot make Windows rename conditional,
                # but it closes the broad validation-to-commit window.
                if expected_exists is True or expected_sha256 is not None:
                    try:
                        final_st = target.lstat()
                    except FileNotFoundError as exc:
                        raise ValueError("workspace target changed before write") from exc
                    if self._windows_reparse_point(final_st) or not stat.S_ISREG(final_st.st_mode):
                        raise PermissionError("Refusing unsafe workspace replace target")
                    if validated_st is not None:
                        old_ino = int(getattr(validated_st, "st_ino", 0))
                        new_ino = int(getattr(final_st, "st_ino", 0))
                        if old_ino and new_ino and old_ino != new_ino:
                            raise ValueError("workspace target identity changed before write")
                    if expected_sha256 is not None and self.read(rel).sha256 != expected_sha256:
                        raise ValueError("expected_content_hash mismatch")

                if expected_exists is False:
                    os.rename(tmp, target)
                else:
                    os.replace(tmp, target)
            finally:
                try:
                    tmp.unlink(missing_ok=True)
                except OSError:
                    pass
            return digest

        parent_fd, name = self._open_parent_posix(parts, create=self._regular_file_owner is None)
        temp_name = f".{name}.{secrets.token_hex(8)}.tmp"
        temp_fd = -1
        try:
            try:
                current_fd = os.open(
                    name,
                    os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0))
                    | int(getattr(os, "O_NONBLOCK", 0)) | int(getattr(os, "O_CLOEXEC", 0)),
                    dir_fd=parent_fd,
                )
            except FileNotFoundError:
                current_fd = None
            current_exists = current_fd is not None
            if expected_exists is True and not current_exists:
                if current_fd is not None:
                    os.close(current_fd)
                raise ValueError("expected file to exist")
            if expected_exists is False and current_exists:
                if current_fd is not None:
                    os.close(current_fd)
                raise ValueError("expected file to remain absent")
            current_st = None
            if current_fd is not None:
                try:
                    current_st = os.fstat(current_fd)
                    if not stat.S_ISREG(current_st.st_mode):
                        raise PermissionError("Refusing non-regular workspace write target")
                    self._assert_owner(current_st)
                    if expected_sha256 is not None:
                        current = self._read_fd(current_fd, limit)
                        if hashlib.sha256(current).hexdigest() != expected_sha256:
                            raise ValueError("expected_content_hash mismatch")
                finally:
                    os.close(current_fd)
            elif expected_sha256 is not None:
                raise ValueError("expected_content_hash mismatch")

            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | int(getattr(os, "O_CLOEXEC", 0))
            temp_fd = os.open(temp_name, flags, 0o600, dir_fd=parent_fd)
            offset = 0
            while offset < len(payload):
                written = os.write(temp_fd, payload[offset:])
                if written <= 0:
                    raise OSError("Short workspace write")
                offset += written
            if (preserve_mode or self._regular_file_owner is not None) and current_st is not None:
                os.fchmod(temp_fd, current_st.st_mode & 0o777)
            os.fsync(temp_fd)
            os.close(temp_fd)
            temp_fd = -1

            try:
                final_st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError:
                final_st = None
            if final_st is not None:
                if not stat.S_ISREG(final_st.st_mode):
                    raise PermissionError("Refusing unsafe workspace replace target")
                self._assert_owner(final_st)

            has_precondition = expected_exists is not None or expected_sha256 is not None
            if has_precondition and current_st is not None:
                if final_st is None:
                    raise ValueError("workspace target changed before write")
                if (current_st.st_dev, current_st.st_ino) != (final_st.st_dev, final_st.st_ino):
                    raise ValueError("workspace target identity changed before write")
                if preserve_mode and (current_st.st_mode & 0o777) != (final_st.st_mode & 0o777):
                    raise ValueError("workspace target permissions changed before write")
                if expected_sha256 is not None:
                    verify_fd = os.open(
                        name,
                        os.O_RDONLY
                        | int(getattr(os, "O_NOFOLLOW", 0))
                        | int(getattr(os, "O_NONBLOCK", 0))
                        | int(getattr(os, "O_CLOEXEC", 0)),
                        dir_fd=parent_fd,
                    )
                    try:
                        verify_st = os.fstat(verify_fd)
                        if not stat.S_ISREG(verify_st.st_mode):
                            raise PermissionError("Refusing unsafe workspace replace target")
                        self._assert_owner(verify_st)
                        if (verify_st.st_dev, verify_st.st_ino) != (
                            current_st.st_dev,
                            current_st.st_ino,
                        ):
                            raise ValueError("workspace target identity changed before write")
                        verify_bytes = self._read_fd(verify_fd, limit)
                        if hashlib.sha256(verify_bytes).hexdigest() != expected_sha256:
                            raise ValueError("expected_content_hash mismatch")
                    finally:
                        os.close(verify_fd)

            if expected_exists is False:
                os.link(
                    temp_name,
                    name,
                    src_dir_fd=parent_fd,
                    dst_dir_fd=parent_fd,
                    follow_symlinks=False,
                )
                os.unlink(temp_name, dir_fd=parent_fd)
            else:
                os.replace(temp_name, name, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
            os.fsync(parent_fd)
            return digest
        finally:
            if temp_fd >= 0:
                os.close(temp_fd)
            try:
                os.unlink(temp_name, dir_fd=parent_fd)
            except FileNotFoundError:
                pass
            except OSError:
                pass
            os.close(parent_fd)

    def unlink(
        self,
        rel: str | Path,
        *,
        expected_sha256: str | None = None,
        expected_exists: bool | None = True,
    ) -> bool:
        parts = self._normalize(rel)
        if os.name == "nt":
            target = self._windows_path(parts, allow_missing=True)
            try:
                st = target.lstat()
                exists = True
            except FileNotFoundError:
                st = None
                exists = False
            if expected_exists is True and not exists:
                raise ValueError("expected file to exist")
            if expected_exists is False and exists:
                raise ValueError("expected file to remain absent")
            if not exists:
                return False
            assert st is not None
            if self._windows_reparse_point(st) or not stat.S_ISREG(st.st_mode):
                raise PermissionError("Only regular workspace files may be deleted")
            if expected_sha256 is not None and self.read(rel).sha256 != expected_sha256:
                raise ValueError("expected_content_hash mismatch")

            # Revalidate immediately before unlink so a swapped regular target
            # does not silently satisfy an earlier hash check.
            try:
                final_st = target.lstat()
            except FileNotFoundError as exc:
                raise ValueError("workspace target changed before delete") from exc
            if self._windows_reparse_point(final_st) or not stat.S_ISREG(final_st.st_mode):
                raise PermissionError("Only regular workspace files may be deleted")
            old_ino = int(getattr(st, "st_ino", 0))
            new_ino = int(getattr(final_st, "st_ino", 0))
            if old_ino and new_ino and old_ino != new_ino:
                raise ValueError("workspace target identity changed before delete")
            if expected_sha256 is not None and self.read(rel).sha256 != expected_sha256:
                raise ValueError("expected_content_hash mismatch")
            target.unlink()
            return True
        parent_fd, name = self._open_parent_posix(parts, create=False)
        try:
            try:
                fd = os.open(
                    name,
                    os.O_RDONLY | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_CLOEXEC", 0)),
                    dir_fd=parent_fd,
                )
            except FileNotFoundError as exc:
                if expected_exists is True:
                    raise ValueError("expected file to exist") from exc
                return False
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise PermissionError("Only regular workspace files may be deleted")
                if expected_exists is False:
                    raise ValueError("expected file to remain absent")
                if expected_sha256 is not None:
                    current = self._read_fd(fd, self.max_file_bytes)
                    if hashlib.sha256(current).hexdigest() != expected_sha256:
                        raise ValueError("expected_content_hash mismatch")
            finally:
                os.close(fd)

            try:
                final_st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
            except FileNotFoundError as exc:
                raise ValueError("workspace target changed before delete") from exc
            if not stat.S_ISREG(final_st.st_mode):
                raise PermissionError("Only regular workspace files may be deleted")
            if (st.st_dev, st.st_ino) != (final_st.st_dev, final_st.st_ino):
                raise ValueError("workspace target identity changed before delete")
            if expected_sha256 is not None:
                verify_fd = os.open(
                    name,
                    os.O_RDONLY
                    | int(getattr(os, "O_NOFOLLOW", 0))
                    | int(getattr(os, "O_CLOEXEC", 0)),
                    dir_fd=parent_fd,
                )
                try:
                    verify_st = os.fstat(verify_fd)
                    if (verify_st.st_dev, verify_st.st_ino) != (st.st_dev, st.st_ino):
                        raise ValueError("workspace target identity changed before delete")
                    verify_bytes = self._read_fd(verify_fd, self.max_file_bytes)
                    if hashlib.sha256(verify_bytes).hexdigest() != expected_sha256:
                        raise ValueError("expected_content_hash mismatch")
                finally:
                    os.close(verify_fd)
            os.unlink(name, dir_fd=parent_fd)
            os.fsync(parent_fd)
            return True
        finally:
            os.close(parent_fd)

    def scan_directory(
        self, rel: str | Path = ".", *, limit: int = 20_000,
        deadline: float | None = None,
    ) -> dict:
        """Bound raw directory work and retain the no-follow filesystem boundary."""
        parts = self._normalize(rel)
        relative = "/".join(parts)
        bounded = max(1, min(int(limit), 20_000))
        descriptor = None
        if os.name == "nt":
            target = self._windows_path(parts)
            if not self.is_safe_directory(rel):
                raise NotADirectoryError(str(rel))
        else:
            descriptor = self._open_root_fd()
            try:
                for component in parts:
                    next_descriptor = os.open(
                        component,
                        os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
                        | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_CLOEXEC", 0)),
                        dir_fd=descriptor,
                    )
                    os.close(descriptor)
                    descriptor = next_descriptor
            except BaseException:
                os.close(descriptor)
                raise
            target = descriptor
        entries = []
        scanned = 0
        truncated = False
        try:
            with os.scandir(target) as iterator:
                for entry in iterator:
                    if scanned >= bounded or deadline is not None and time.monotonic() >= deadline:
                        truncated = True
                        break
                    scanned += 1
                    path = f"{relative}/{entry.name}" if relative else entry.name
                    try:
                        if self.relative(path) != path:
                            continue
                        entry_stat = entry.stat(follow_symlinks=False)
                    except (FileNotFoundError, PermissionError):
                        continue
                    if self._windows_reparse_point(entry_stat):
                        continue
                    if stat.S_ISDIR(entry_stat.st_mode):
                        kind = "directory"
                    elif stat.S_ISREG(entry_stat.st_mode):
                        kind = "file"
                    else:
                        continue
                    entries.append({
                        "path": path, "type": kind,
                        "size": entry_stat.st_size if kind == "file" else None,
                    })
        finally:
            if descriptor is not None:
                os.close(descriptor)
        entries.sort(key=lambda item: (item["path"].casefold(), item["path"]))
        return {"entries": entries, "truncated": truncated, "scanned": scanned}

    def list_regular_files(self, rel: str | Path = ".", *, limit: int = 100,
                           path_allowed: Callable[[str], bool] | None = None) -> list[str]:
        parts = self._normalize(rel)
        base_rel = "/".join(parts)
        if os.name == "nt":
            target = self._windows_path(parts) if parts else self.root
            if not target.is_dir():
                raise NotADirectoryError(str(target))
            results = []
            for entry in sorted(target.iterdir(), key=lambda item: item.name.casefold()):
                candidate = f"{base_rel}/{entry.name}".strip("/")
                if (path_allowed is not None and not path_allowed(candidate)) or is_private_toolchain_path(candidate) or entry.is_symlink() or not entry.is_file():
                    continue
                results.append(candidate)
                if len(results) >= limit:
                    break
            return results

        fd = self._open_root_fd()
        try:
            for component in parts:
                try:
                    next_fd = os.open(
                        component,
                        os.O_RDONLY | int(getattr(os, "O_DIRECTORY", 0))
                        | int(getattr(os, "O_NOFOLLOW", 0)) | int(getattr(os, "O_CLOEXEC", 0)),
                        dir_fd=fd,
                    )
                except OSError as exc:
                    self._raise_for_symlink(exc, fd, component, parts)
                    raise
                os.close(fd)
                fd = next_fd
            results = []
            for name in sorted(os.listdir(fd), key=str.casefold):
                try:
                    st = os.stat(name, dir_fd=fd, follow_symlinks=False)
                except FileNotFoundError:
                    continue
                candidate = f"{base_rel}/{name}".strip("/")
                if (stat.S_ISREG(st.st_mode) and not is_private_toolchain_path(candidate)
                        and (path_allowed is None or path_allowed(candidate))):
                    results.append(candidate)
                    if len(results) >= limit:
                        break
            return results
        finally:
            os.close(fd)
