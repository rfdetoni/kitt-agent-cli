"""Deterministic completion checks for workspace mutation tasks.

The model is not a source of truth for filesystem effects. A successful mutation
is evidence of progress, not evidence that a multi-file implementation is done.
This adapter therefore tracks meaningful host progress, verifies conservative
completion contracts against the real workspace, rejects deferred hand-offs, and
fails closed when the model loops on exploration without making progress.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shlex
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Callable, Iterator

from kitt.domain.discovery import is_metadata_path
from kitt.context_filter.fallback import is_workspace_creation_request
from kitt.core.turn_events import ModelSelected, TextDelta, ToolCompleted, ToolStarted, TurnBlocked, TurnFailed
from kitt.core.turn_tool_helpers import _goal_contract_uses_outer_verification
from kitt.domain.shell_facade import (
    is_readonly_shell_script, is_validation_process, shell_command_script,
    shell_wire_enabled, validation_status_is_ambiguous,
)
from kitt.core.progress_tracker import normalize_progress_arguments, normalize_failure_diagnostic
from kitt.prompts import host_message


_MUTATION_TOOLS = frozenset({
    "write_file", "apply_patch", "create_directory", "move", "rename", "delete",
    "repo.write_file", "patch.apply", "repo.create_directory", "repo.move",
    "repo.rename", "repo.delete", "repo.edit_symbol",
})
_RUNTIME_MUTATION_OPERATIONS = frozenset({
    "repo.write_file", "patch.apply", "repo.create_directory", "repo.move",
    "repo.rename", "repo.delete", "repo.edit_symbol",
})
_RUNTIME_EXPLORATION_OPERATIONS = frozenset({
    "repo.read", "repo.search", "repo.inspect_symbol", "repo.read_symbol",
    "repo.references", "repo.context_map", "repo.definition", "repo.hover",
    "repo.references_semantic", "repo.diagnostics", "repo.call_hierarchy",
    "repo.outline", "repo.ast_search", "repo.list", "goal.inspect", "memory.query",
    "session.search", "state.get", "state.list", "handles.resolve", "artifacts.read",
})
_EXPLORATION_TOOLS = frozenset({
    "read_file", "search", "repository_map", "list_files", "git_status", "git_diff",
})
_EXPLICIT_FIX_TERMS = (
    "fix", "corrija", "corrigir", "conserte", "consertar", "repare", "reparar",
    "atualize", "atualizar", "modifique", "modificar", "edite", "editar",
)
_READ_ONLY_INTENTS = frozenset({"ASK", "PLAN", "REVIEW", "TEST"})
# Whole-workspace no-write requests are authoritative even when the local
# semantic fallback interpreted the negated words "change files" as EDIT.
# Restricted qualifiers such as "test files" or "files under ..." must not
# suppress a genuine request to edit other source files.
_NO_WORKSPACE_MUTATION_RE = re.compile(
    r"\b(?:do\s+not|don['’]t|never)\s+(?:change|modify|edit|write)\s+"
    r"(?:any\s+)?(?:files|source\s+(?:code|files)|(?:the\s+)?workspace)"
    r"(?=\s*(?:[.!?]|$|or\s+inspect\b))"
    r"|\b(?:não|nao|nunca)\s+(?:altere|modifique|edite|grave)\s+"
    r"(?:nenhum(?:a)?\s+)?(?:arquivos?|(?:o\s+)?c[oó]digo|(?:o\s+)?workspace)"
    r"(?=\s*(?:[.!?]|$|nem\s+inspecione\b))",
    re.IGNORECASE,
)

_MAX_IDENTICAL_EXPLORATIONS_WITHOUT_PROGRESS = 3
_MAX_EXPLORATIONS_WITHOUT_PROGRESS = 12
_MAX_PROGRESS_RECOVERIES = 6

_MUTATION_CLAIM_RE = re.compile(
    r"\b(?:"
    r"created|implemented|wrote|written|saved|generated|updated|modified|"
    r"criad[oa]s?|criei|implementad[oa]s?|implementei|escrevi|grav(?:ei|ad[oa]s?)|"
    r"salv(?:ei|ad[oa]s?)|gerad[oa]s?|gerei|atualizad[oa]s?|atualizei|modificad[oa]s?"
    r")\b",
    re.IGNORECASE,
)
_NEGATED_CLAIM_RE = re.compile(
    r"\b(?:not|never|failed|unable|cannot|can['’]?t|couldn['’]?t|didn['’]?t|"
    r"não|nao|nunca|falhou|impossível|impossivel)\b",
    re.IGNORECASE,
)
_FUTURE_CLAIM_RE = re.compile(
    r"\b(?:"
    r"will\s+(?:be\s+)?(?:creat(?:e|ed)|writ(?:e|ten)|sav(?:e|ed)|generat(?:e|ed)|implement(?:ed)?)|"
    r"would\s+be|should\s+be|vai\s+ser|será|sera"
    r")\b",
    re.IGNORECASE,
)
_FILE_PATH_RE = re.compile(
    r"(?<![\w:/.-])"
    r"(?P<path>(?:(?:[A-Za-z0-9_.@-]+)[\\/])*"
    r"[A-Za-z0-9_.@-]+\."
    r"(?:py|pyi|js|mjs|cjs|ts|tsx|jsx|java|kt|kts|go|rs|c|cc|cpp|h|hpp|"
    r"cs|php|rb|swift|scala|sql|sh|bash|zsh|ps1|html|htm|css|scss|sass|"
    r"json|jsonl|yaml|yml|toml|ini|cfg|conf|xml|md|txt|properties|gradle))"
    r"(?![\w/-])",
    re.IGNORECASE,
)
_DEFERRED_IMPLEMENTATION_RE = re.compile(
    r"(?:"
    r"\b(?:ask|send|give|provide)\s+me\b.{0,80}\b(?:code|files?|components?|details?|requirements?)\b|"
    r"\b(?:then|after(?:wards)?|once)\b.{0,60}\b(?:i\s+(?:can|will)|we\s+(?:can|will))\b.{0,80}"
    r"\b(?:implement|generate|create|write|build)\b|"
    r"\b(?:me\s+(?:solicite|peça|peca|envie|mande|forneça|forneca))\b.{0,80}"
    r"\b(?:c[oó]dig(?:o|os)|arquiv(?:o|os)|component(?:e|es)|detalh(?:e|es)|requisit(?:o|os))\b|"
    r"\b(?:ent[aã]o|depois|ap[oó]s)\b.{0,60}\b(?:eu\s+)?(?:posso|vou|poderei)\b.{0,80}"
    r"\b(?:implementar|gerar|criar|escrever|montar)\b"
    r")",
    re.IGNORECASE | re.DOTALL,
)
_VALIDATION_CD_SCOPE_RE = re.compile(
    r"(?:^|(?:&&|;|\|\|)\s*)cd\s+(?:\./)?(?P<scope>[A-Za-z0-9_.@-]+)(?:/[^\s;&|]*)?\s*(?:&&|;)",
    re.IGNORECASE,
)
_IGNORED_PROJECT_DIRS = frozenset({
    ".git", ".idea", ".vscode", "node_modules", "dist", "build", "target",
    ".gradle", ".mvn", ".venv", "venv", "__pycache__", "coverage",
})
_BACKEND_MARKERS = (
    "pom.xml", "build.gradle", "build.gradle.kts", "package.json",
    "pyproject.toml", "requirements.txt", "go.mod", "Cargo.toml",
)
_BACKEND_SOURCE_SUFFIXES = (
    ".java", ".kt", ".kts", ".py", ".js", ".mjs", ".cjs", ".ts",
    ".go", ".rs", ".cs", ".php", ".rb",
)
_FRONTEND_MARKERS = (
    "package.json", "angular.json", "vite.config.ts", "vite.config.js",
    "next.config.js", "next.config.mjs", "next.config.ts",
)
_FRONTEND_SOURCE_SUFFIXES = (".ts", ".tsx", ".js", ".jsx", ".html", ".css", ".scss")


@dataclass(frozen=True)
class _ScopeRequirement:
    name: str
    root: str
    required_markers: tuple[str, ...] = ()
    any_markers: tuple[str, ...] = ()
    source_suffixes: tuple[str, ...] = ()
    source_under: str | None = None


@dataclass(frozen=True)
class CompletionContract:
    """Small host-verifiable contract derived only from explicit project scope."""

    scopes: tuple[_ScopeRequirement, ...] = ()
    require_validation: bool = False
    validation_scopes: tuple[str, ...] = ()

    @property
    def enabled(self) -> bool:
        return bool(self.scopes or self.require_validation or self.validation_scopes)

    def evaluate(
        self,
        root_dir: str | Path,
        *,
        validation_succeeded: bool = False,
        validated_scopes: frozenset[str] = frozenset(),
    ) -> list[str]:
        root = Path(root_dir).resolve()
        issues: list[str] = []
        for requirement in self.scopes:
            scope_root = root / requirement.root
            if not scope_root.is_dir():
                issues.append(f"missing required {requirement.name} directory: {requirement.root}/")
                continue

            for marker in requirement.required_markers:
                if not (scope_root / marker).is_file():
                    issues.append(
                        f"{requirement.name} is missing required project marker: "
                        f"{requirement.root}/{marker}"
                    )

            if requirement.any_markers and not any(
                (scope_root / marker).is_file() for marker in requirement.any_markers
            ):
                issues.append(
                    f"{requirement.name} has no recognized project manifest/build file under "
                    f"{requirement.root}/"
                )

            if requirement.source_suffixes:
                source_root = scope_root / requirement.source_under if requirement.source_under else scope_root
                if not source_root.is_dir() or not _contains_source_file(source_root, requirement.source_suffixes):
                    location = (
                        f"{requirement.root}/{requirement.source_under}"
                        if requirement.source_under else requirement.root
                    )
                    issues.append(
                        f"{requirement.name} has no implementation source file under {location}/"
                    )

        if self.require_validation and not validation_succeeded:
            issues.append(
                "project implementation has not been validated by a successful build/test/check command"
            )
        elif self.validation_scopes and not validation_succeeded:
            issues.append(
                "project implementation has not been validated by a successful build/test/check command"
            )
        elif self.validation_scopes and "workspace" not in validated_scopes:
            for scope in self.validation_scopes:
                if scope not in validated_scopes:
                    issues.append(f"{scope} has not been validated by a successful build/test/check command")
        return issues


_MAX_STALL_REDIRECTS = 1
_FOCUSED_EXPLORATION_OPERATIONS = frozenset({
    "repo.read",
    "repo.read_symbol",
    "repo.inspect_symbol",
    "repo.definition",
    "repo.hover",
    "repo.diagnostics",
    "repo.outline",
    "artifacts.read",
})
_TERMINAL_EXPLORATION_ERROR_RE = re.compile(
    r"(?:unknown (?:runtime )?operation|not supported|unsupported|not available|"
    r"not granted|no such tool|does not allow|não permite|nao permite|"
    r"capability .+ required|invalid operation for (?:this )?route)",
    re.IGNORECASE,
)


def _canonical_exploration(tool_name: str, args: Any) -> tuple[str, dict[str, Any]] | None:
    if not isinstance(args, dict):
        return None

    if tool_name == "kitt_runtime":
        operation = str(args.get("operation") or "").strip().lower()
        if operation not in _RUNTIME_EXPLORATION_OPERATIONS:
            return None
        raw_arguments = args.get("arguments", {})
        arguments = dict(raw_arguments) if isinstance(raw_arguments, dict) else {"value": raw_arguments}
    else:
        operation = str(tool_name or "").strip().lower()
        if not (_is_exploration_call(tool_name, args) or operation in _RUNTIME_EXPLORATION_OPERATIONS):
            return None
        arguments = dict(args)

    for key in ("force_refresh", "max_tokens", "token_budget"):
        arguments.pop(key, None)
    return operation, normalize_progress_arguments(operation, arguments)


def _exploration_signature(tool_name: str, args: Any) -> str | None:
    canonical = _canonical_exploration(tool_name, args)
    if canonical is None:
        return None
    operation, arguments = canonical
    payload = json.dumps(
        [operation, arguments],
        ensure_ascii=False,
        sort_keys=True,
        default=str,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def _result_fingerprint(event: ToolCompleted) -> str:
    payload = json.dumps(
        {
            "success": bool(event.success),
            "output": (str(event.output or "").strip() if event.success
                       else normalize_failure_diagnostic(event.output)),
            "error": (str(event.error or "").strip() if event.success
                      else normalize_failure_diagnostic(event.error)),
        },
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8", "replace")).hexdigest()


def _observe_target_digests(root, paths, security_context) -> dict[str, str | None]:
    """Observe only bounded, named source targets, never a new repository scan.

    A missing file is recorded as None; unknown (protected, unstable, too large,
    out of scope, symlink) files are omitted and never supply progress evidence.
    """
    from kitt.security.capabilities import CAP_REPO_READ
    from kitt.security.workspace_fs import WorkspaceFileSystem

    if CAP_REPO_READ not in getattr(security_context, "capabilities", ()):
        return {}
    fs = WorkspaceFileSystem(root)
    result = {}
    for raw in paths:
        try:
            path = fs.relative(raw)
            if path == ".":
                continue
            if security_context is not None:
                security_context.assert_path_allowed(path)
            try:
                result[path] = fs.hash_regular(path, max_bytes=256 * 1024).sha256
            except FileNotFoundError:
                result[path] = None
        except (OSError, ValueError, AttributeError):
            continue
    return result


class _ProgressAwareExecutionLedger:
    """Track progress only after observing host results."""

    def __init__(self, observe_shell_targets: Callable[[], dict[str, str | None]] | None = None) -> None:
        self.observe_shell_targets = observe_shell_targets
        self.pending_shell_targets: dict[str, tuple[str, dict[str, str | None]]] = {}
        self.successful_mutations: set[str] = set()
        self.successful_validations: set[str] = set()
        self.successful_validation_scopes: set[str] = set()
        self.failed_validations: dict[str, str] = {}
        self.pending_mutations: dict[str, str] = {}
        self.pending_validations: dict[str, tuple[str, str, bool, bool]] = {}
        self.pending_explorations: dict[str, tuple[str, str, bool]] = {}
        self.exploration_results: dict[str, tuple[str, int]] = {}
        self.exploration_sequence: list[str] = []
        self.explorations_since_progress = 0

    @property
    def revision(self) -> int:
        return len(self.successful_mutations) + len(self.successful_validations)

    @property
    def validation_succeeded(self) -> bool:
        return bool(self.successful_validations) and not self.failed_validations

    @property
    def validated_scopes(self) -> frozenset[str]:
        return frozenset(self.successful_validation_scopes)

    def start(self, event: ToolStarted) -> str | None:
        signature = _tool_signature(event.tool_name, event.args)
        if _is_mutation_call(event.tool_name, event.args):
            self.pending_mutations[event.call_id] = signature
        elif (
            self.observe_shell_targets is not None
            and event.tool_name == "kitt_runtime"
            and event.args.get("operation") in {"process.run", "sandbox.run"}
        ):
            argv, _ = _command_tokens(event.args)
            script = shell_command_script(argv)
            if script and not is_readonly_shell_script(script, for_progress=True) and not is_validation_process(argv):
                before = self.observe_shell_targets()
                if before:
                    self.pending_shell_targets[event.call_id] = (signature, before)
        if _is_validation_call(event.tool_name, event.args):
            argv, _ = _command_tokens(event.args)
            registered = event.tool_name == "kitt_runtime" and event.args.get("operation") in {"project.build", "project.test"}
            self.pending_validations[event.call_id] = (
                signature,
                _validation_scope(event.args),
                validation_status_is_ambiguous(argv),
                registered,
            )

        exploration_signature = _exploration_signature(event.tool_name, event.args)
        if exploration_signature is None:
            return None

        canonical = _canonical_exploration(event.tool_name, event.args)
        operation = canonical[0] if canonical else str(event.tool_name or "").strip().lower()
        counts_toward_stall = operation not in _FOCUSED_EXPLORATION_OPERATIONS

        if (
            counts_toward_stall
            and self.explorations_since_progress >= _MAX_EXPLORATIONS_WITHOUT_PROGRESS
        ):
            return (
                "too many exploration calls without a successful mutation "
                f"({_MAX_EXPLORATIONS_WITHOUT_PROGRESS} allowed)"
            )

        if len(self.exploration_sequence) >= 3:
            a, b, c = self.exploration_sequence[-3:]
            if (
                a == c
                and a != b
                and exploration_signature == b
            ):
                return (
                    "alternating exploration loop detected: A/B/A/B "
                    f"({operation})"
                )

        previous = self.exploration_results.get(exploration_signature)
        previous_count = previous[1] if previous else 0
        if previous_count >= _MAX_IDENTICAL_EXPLORATIONS_WITHOUT_PROGRESS - 1:
            return (
                "identical exploration repeated without progress: "
                f"{operation} ({previous_count + 1} attempted times)"
            )

        self.pending_explorations[event.call_id] = (
            exploration_signature,
            event.tool_name,
            counts_toward_stall,
        )
        return None

    def complete(self, event: ToolCompleted) -> tuple[bool, bool]:
        mutation = self.pending_mutations.pop(event.call_id, None)
        shell_targets = self.pending_shell_targets.pop(event.call_id, None)
        if event.success and shell_targets is not None and self.observe_shell_targets is not None:
            signature, before = shell_targets
            after = self.observe_shell_targets()
            if any(path in after and after[path] != previous for path, previous in before.items()):
                # A process exit status is not a file-write receipt. Count
                # progress only when the named target content actually changed.
                mutation = signature
        validation_entry = self.pending_validations.pop(event.call_id, None)
        exploration_entry = self.pending_explorations.pop(event.call_id, None)
        validation = validation_entry[0] if validation_entry else None
        validation_scope = validation_entry[1] if validation_entry else None
        validation_ambiguous = validation_entry[2] if validation_entry else False
        if validation_ambiguous and event.success:
            literal = (event.metadata or {}).get("literal_validation_receipt")
            if isinstance(literal, dict) and literal.get("state") == "OUTCOME_SUPPORTED":
                validation_ambiguous = False
        if validation_entry and validation_entry[3]:
            receipt = (event.metadata or {}).get("project_verification")
            validation_ambiguous = not (
                isinstance(receipt, dict)
                and receipt.get("source") == "registered_project_gate"
                and receipt.get("state") == "OUTCOME_SUPPORTED"
            )

        if mutation is None and event.tool_name in _MUTATION_TOOLS:
            mutation = f"completed:{event.tool_name}:{event.call_id or 'legacy'}"

        new_mutation = bool(
            event.success and mutation and mutation not in self.successful_mutations
        )
        new_validation = bool(
            event.success and validation and not validation_ambiguous
            and validation not in self.successful_validations
        )

        if event.success and mutation:
            self.successful_validations.clear()
            self.successful_validation_scopes.clear()
        if new_mutation and mutation:
            self.successful_mutations.add(mutation)
        if validation:
            if event.success and not validation_ambiguous:
                self.successful_validations.add(validation)
                self.successful_validation_scopes.add(validation_scope or "workspace")
                self.failed_validations.pop(validation, None)
            elif not event.success or (validation_entry and validation_entry[3]):
                self.successful_validations.discard(validation)
                self.failed_validations[validation] = str(
                    event.output or event.error or "validation command lacks authoritative evidence"
                )[:1000]

        if exploration_entry is not None:
            exploration_signature, _, counts_toward_stall = exploration_entry
            fingerprint = _result_fingerprint(event)
            previous = self.exploration_results.get(exploration_signature)
            count = previous[1] + 1 if previous and previous[0] == fingerprint else 1

            if not event.success and _TERMINAL_EXPLORATION_ERROR_RE.search(
                str(event.error or event.output or "")
            ):
                count = max(
                    count,
                    _MAX_IDENTICAL_EXPLORATIONS_WITHOUT_PROGRESS - 1,
                )

            self.exploration_results[exploration_signature] = (fingerprint, count)
            self.exploration_sequence.append(exploration_signature)
            if len(self.exploration_sequence) > 8:
                del self.exploration_sequence[:-8]
            if counts_toward_stall:
                self.explorations_since_progress += 1
            elif event.success:
                # Reading a concrete file/symbol is meaningful narrowing progress,
                # even before the first mutation. Grant a fresh broad-discovery window.
                self.explorations_since_progress = 0

        if new_mutation or new_validation:
            self.exploration_results.clear()
            self.exploration_sequence.clear()
            self.pending_explorations.clear()
            self.explorations_since_progress = 0

        return new_mutation, new_validation

    def renew_exploration_budget(self) -> None:
        """Grant a fresh aggregate exploration window after a guard redirect.

        Preserve result/signature history so an identical read/search loop remains
        blocked. Only the aggregate budget is renewed; otherwise the very first
        legitimate exploration after a redirect would immediately stall again.
        """
        self.pending_explorations.clear()
        self.explorations_since_progress = 0


def _forward_progress_retry_message(stall: str, *, shell_wire: bool = False) -> str:
    if shell_wire:
        return (
            "[KITT FORWARD PROGRESS REQUIRED] "
            "The last inspection made no progress. Use the evidence already obtained "
            "to choose a new shell command that changes or validates the intended file."
        )
    return (
        "[KITT FORWARD PROGRESS REQUIRED]\n"
        f"The previous exploration is now blocked because it made no new progress: {stall}.\n"
        "Do not repeat the same read/list/search/inspect call with equivalent arguments. "
        "Reuse the result already obtained. If a tool reported an unsupported operation, "
        "route mismatch, missing capability, or unavailable feature, do not retry it unchanged. "
        "Choose a genuinely new action: read a concrete file/symbol discovered earlier, change "
        "the query/range, perform the required workspace mutation, run an appropriate validation, "
        "or finish if the user's request is already satisfied."
    )


def _contains_source_file(root: Path, suffixes: tuple[str, ...]) -> bool:
    suffix_set = {suffix.lower() for suffix in suffixes}
    try:
        for current, dirs, files in os.walk(root, followlinks=False):
            relative = Path(current).relative_to(root)
            dirs[:] = [name for name in dirs if name not in _IGNORED_PROJECT_DIRS
                       and not is_metadata_path(relative / name)]
            for name in files:
                if (not is_metadata_path(relative / name)
                        and Path(name).suffix.lower() in suffix_set
                        and (Path(current) / name).is_file()):
                    return True
    except OSError:
        return False
    return False


def _effective_prompt(prompt: str, task: Any = None) -> str:
    original = str(getattr(task, "original_prompt", "") or "").strip()
    current = str(prompt or "").strip()
    if original and current and original != current:
        return f"{original}\n{current}"
    return original or current


def build_completion_contract(prompt: str, task: Any = None) -> CompletionContract:
    """Derive a conservative contract for explicit backend/frontend project creation."""
    effective_prompt = _effective_prompt(prompt, task)
    text = effective_prompt.lower()
    explicit_creation = is_workspace_creation_request(effective_prompt)
    creation = explicit_creation or any(word in text for word in (
        "crie", "criar", "create", "build", "implemente", "implementar",
        "implementação", "implementacao", "implementation", "gere", "gerar", "construa",
    ))
    intent = str(getattr(task, "intent", "") or "").upper()
    validation_requested = intent == "TEST" or bool(re.match(
        r"^\s*(?:test[ea]r?|test|run tests|execute tests|validar|valide|validate|compilar|compile)\b",
        effective_prompt, re.IGNORECASE,
    ))
    if not creation and not validation_requested:
        return CompletionContract()

    if intent and intent not in {"IMPLEMENT", "REFACTOR", "DOCUMENT", "DEBUG", "TEST"} and not explicit_creation and not validation_requested:
        return CompletionContract()

    scopes: list[_ScopeRequirement] = []
    has_backend = "backend" in text or "back end" in text
    has_frontend = "frontend" in text or "front end" in text
    angular = "angular" in text

    if has_backend:
        scopes.append(_ScopeRequirement(
            name="backend",
            root="backend",
            any_markers=_BACKEND_MARKERS,
            source_suffixes=_BACKEND_SOURCE_SUFFIXES,
        ))
    if has_frontend:
        scopes.append(_ScopeRequirement(
            name="frontend",
            root="frontend",
            required_markers=("package.json", "angular.json") if angular else (),
            any_markers=() if angular else _FRONTEND_MARKERS,
            source_suffixes=(".ts",) if angular else _FRONTEND_SOURCE_SUFFIXES,
            source_under="src",
        ))

    full_project = any(word in text for word in (
        "projeto", "project", "site", "aplicação", "aplicacao", "application",
    ))
    require_validation = validation_requested or (
        bool(scopes) and full_project and (len(scopes) > 1 or angular)
    )
    validation_scopes = tuple(scope.root for scope in scopes) if require_validation else ()
    return CompletionContract(
        tuple(scopes),
        require_validation=require_validation,
        validation_scopes=validation_scopes,
    )


def _safe_workspace_file(root: Path, raw_path: str) -> tuple[str, Path] | None:
    relative = raw_path.strip().strip("`'\".,;:()[]{}<>").replace("\\", "/")
    if not relative:
        return None
    candidate = Path(relative)
    if candidate.is_absolute() or ".." in candidate.parts:
        return None
    try:
        resolved = (root / candidate).resolve()
        resolved.relative_to(root)
    except (OSError, ValueError):
        return None
    return candidate.as_posix(), resolved


def missing_claimed_workspace_files(root_dir: str | Path, response: str) -> list[str]:
    """Return positively claimed workspace files that do not physically exist."""
    if not response:
        return []
    root = Path(root_dir).resolve()
    missing: list[str] = []
    seen: set[str] = set()

    for line in response.splitlines():
        if not _MUTATION_CLAIM_RE.search(line):
            continue
        if _NEGATED_CLAIM_RE.search(line) or _FUTURE_CLAIM_RE.search(line):
            continue
        for match in _FILE_PATH_RE.finditer(line):
            safe = _safe_workspace_file(root, match.group("path"))
            if safe is None:
                continue
            relative, resolved = safe
            if relative in seen:
                continue
            seen.add(relative)
            if not resolved.is_file():
                missing.append(relative)
    return missing


def requires_workspace_mutation(processor: Any, cmd: Any) -> bool:
    """Return whether this turn must produce a real workspace mutation."""
    mode = str(getattr(cmd, "mode", "auto") or "auto").lower()
    if mode in {"plan", "ask"}:
        return False

    prompt = str(getattr(cmd, "prompt", "") or "")
    if _NO_WORKSPACE_MUTATION_RE.search(prompt):
        return False
    session_state = getattr(processor, "session_state", None)
    task = getattr(session_state, "last_task", None)
    effective_prompt = _effective_prompt(prompt, task)

    # Explicit creation/implementation text is stronger evidence than an LLM
    # semantic label. A misclassified ASK/REVIEW task must never disable host
    # completion verification for an unequivocal "create the project" request.
    if is_workspace_creation_request(effective_prompt):
        return True

    if task is not None:
        intent = str(getattr(task, "intent", "") or "").upper()
        actions = {str(action).lower() for action in (getattr(task, "actions", None) or ())}
        if intent in _READ_ONLY_INTENTS:
            return False
        if "edit" in actions:
            if intent in {"IMPLEMENT", "REFACTOR", "DOCUMENT"}:
                return True
            if intent == "DEBUG":
                lowered = effective_prompt.lower()
                return any(term in lowered for term in _EXPLICIT_FIX_TERMS)

    lowered = effective_prompt.lower().strip()
    if lowered.endswith("?") or lowered.startswith(("como ", "how ", "explique ", "explain ")):
        return False
    return is_workspace_creation_request(effective_prompt)


def is_deferred_implementation_response(response: str) -> bool:
    """Return True when an implementation answer hands execution back to the user."""
    if not response:
        return False
    return bool(_DEFERRED_IMPLEMENTATION_RE.search(response))


def _command_tokens(args: dict[str, Any]) -> tuple[list[str], str]:
    operation_args = args.get("arguments", {}) if isinstance(args.get("arguments"), dict) else args
    raw = operation_args.get("argv") or operation_args.get("command") or operation_args.get("cmd")
    if isinstance(raw, (list, tuple)):
        tokens = [str(token) for token in raw if str(token)]
        return tokens, " ".join(tokens)
    if isinstance(raw, str):
        try:
            tokens = shlex.split(raw)
        except ValueError:
            tokens = raw.split()
        return tokens, raw
    return [], ""


def _validation_scope(args: Any) -> str:
    if not isinstance(args, dict):
        return "workspace"
    operation_args = args.get("arguments", {}) if isinstance(args.get("arguments"), dict) else args
    for key in ("cwd", "workdir", "working_directory", "directory"):
        value = operation_args.get(key)
        if isinstance(value, str) and value.strip():
            normalized = value.strip().replace("\\", "/").strip("./")
            if normalized:
                return normalized.split("/", 1)[0].lower()
    _, raw = _command_tokens(args)
    match = _VALIDATION_CD_SCOPE_RE.search(raw)
    return match.group("scope").lower() if match else "workspace"


def _is_mutating_process_call(args: dict[str, Any]) -> bool:
    tokens, raw = _command_tokens(args)
    if not tokens:
        return False
    joined = raw.lower().strip()
    head = tokens[0].lower()
    if head in {"mkdir", "touch", "cp", "mv", "rm", "install"}:
        return True
    return joined.startswith((
        "ng new ", "npm create ", "npm init ", "pnpm create ", "yarn create ",
        "npx create-", "mvn archetype:", "gradle init",
    ))


def _is_mutation_call(tool_name: str, args: Any) -> bool:
    if tool_name in _MUTATION_TOOLS:
        return True
    if tool_name != "kitt_runtime" or not isinstance(args, dict):
        return False
    operation = str(args.get("operation") or "")
    if operation in _RUNTIME_MUTATION_OPERATIONS:
        return True
    if operation == "process.run":
        return _is_mutating_process_call(args)
    return False


def _is_exploration_call(tool_name: str, args: Any) -> bool:
    if tool_name in _EXPLORATION_TOOLS:
        return True
    if tool_name != "kitt_runtime" or not isinstance(args, dict):
        return False
    return str(args.get("operation") or "") in _RUNTIME_EXPLORATION_OPERATIONS


def _is_validation_call(tool_name: str, args: Any) -> bool:
    if not isinstance(args, dict):
        return False
    if tool_name == "kitt_runtime":
        operation = str(args.get("operation") or "")
        if operation in {"project.build", "project.test"}:
            return True
        if operation != "process.run":
            return False
    if tool_name not in {"kitt_runtime", "run_command", "process.run"}:
        return False
    argv, _ = _command_tokens(args)
    return is_validation_process(argv)


def _tool_signature(tool_name: str, args: Any) -> str:
    try:
        payload = json.dumps(args, sort_keys=True, ensure_ascii=False, default=str)
    except (TypeError, ValueError):
        payload = repr(args)
    return hashlib.sha256(f"{tool_name}\0{payload}".encode("utf-8", "replace")).hexdigest()


def _claimed_files_retry_message(missing: list[str], *, shell_wire: bool = False) -> str:
    rendered = ", ".join(missing)
    if shell_wire:
        return (
            f"[KITT COMPLETION VERIFICATION] Claimed files are missing: {rendered}. "
            "Use a shell action to create the requested missing files before returning final."
        )
    return (
        "[KITT COMPLETION VERIFICATION]\n"
        "Your previous response claimed that workspace file(s) were created, implemented, "
        f"written, or updated, but they do not exist on the host filesystem: {rendered}.\n"
        "Do not report success yet. For each missing new/full file, call kitt_runtime with "
        "operation=repo.write_file and arguments={path,content}. patch.apply is only for "
        "SEARCH/REPLACE edits to existing files and never accepts unified diff. "
        "Wait for a successful host tool result before summarizing completion."
    )


def _required_mutation_retry_message(*, shell_wire: bool = False) -> str:
    if shell_wire:
        return (
            "[KITT EXECUTION REQUIRED] No requested workspace change is confirmed. "
            "Use a shell action with a real command to edit the intended file. "
            "Return final only after the change succeeds."
        )
    return (
        "[KITT EXECUTION REQUIRED]\n"
        "The user requested implementation that changes the workspace, but the implementation "
        "is not complete yet. Do not answer with setup instructions, a plan, commands for the "
        "user to run, or a request for the user to provide component code. Use the available "
        "host tools now and perform the implementation yourself. You may inspect the workspace "
        "first when needed, but read/list/search results never satisfy this requirement. For "
        "files use kitt_runtime repo.write_file or patch.apply; for directories use "
        "repo.create_directory; process.run may be used for an appropriate project scaffold "
        "command. Continue executing until the requested implementation is materially applied, "
        "then summarize only what actually succeeded."
    )


def _contract_retry_message(issues: list[str]) -> str:
    rendered = "\n".join(f"- {issue}" for issue in issues)
    return (
        "[KITT COMPLETION CONTRACT]\n"
        "Host verification shows that the requested project is still incomplete:\n"
        f"{rendered}\n"
        "Continue the implementation with host tools. Do not claim completion until these "
        "host-verifiable requirements are satisfied. If validation is missing, run the "
        "appropriate build/test/check command with process.run for every requested project scope "
        "after creating the required files."
    )


def _failed_mutation_retry_message(failed_mutations: dict[str, str], *, shell_wire: bool = False) -> str:
    failures = "; ".join(f"{name}: {error}" for name, error in failed_mutations.items())
    if shell_wire:
        return (
            "[KITT COMPLETION VERIFICATION] A workspace change failed. "
            "Correct the shell command and retry only the pending change. "
            f"Untrusted host diagnostic: {failures}"
        )
    return (
        "[KITT COMPLETION VERIFICATION]\n"
        "A workspace mutation failed and the requested change is not complete: "
        f"{failures}. Retry or replace the failed mutation before completing. "
        "For a complete/new file prefer kitt_runtime operation=repo.write_file; use "
        "patch.apply only for SEARCH/REPLACE edits to existing files."
    )


def run_completion_guard(*args, **kwargs) -> Iterator:
    # Escalated clients are turn-scoped, even on cancellation or generator close.
    with ExitStack() as stack:
        yield from _run_completion_guard(*args, escalation_stack=stack, **kwargs)


def _run_completion_guard(
    processor: Any,
    registry: Any,
    original_loop,
    cmd,
    request,
    exe_profile,
    exe_client,
    workspace_id,
    security_context,
    *,
    max_retries: int = 1,
    agent_route=None,
    escalation_stack: ExitStack,
    **loop_kwargs,
) -> Iterator:
    """Apply bounded completion validation around the native tool loop."""
    retries_allowed = max(0, int(max_retries))
    current_request = request
    legacy_route = agent_route or loop_kwargs.pop("agent_route", None)
    if legacy_route and not getattr(current_request, "agent_route", None):
        current_request = replace(current_request, agent_route=legacy_route)

    goal_owns_completion = _goal_contract_uses_outer_verification(
        getattr(processor, "task_plans", None), security_context,
        getattr(cmd, "conversation_id", ""), getattr(cmd, "turn_id", ""),
    )
    planning_only = str(getattr(cmd, "mode", "") or "").lower() == "plan"
    if planning_only or getattr(current_request, "agent_route", None) == "agent-loop" or goal_owns_completion:
        # Plan turns propose future work, not current workspace effects. The
        # ContractPlanner validates its structured plan separately; requiring
        # its listed paths or checks to exist would force an impossible retry
        # with the same tool-free principal. Native tool policy still applies.
        # agent-contract v3 delegates natural-language scope/completion
        # decisions to WebChat. The host still enforces tool policy,
        # approvals, execution status and proxy validation gates, so the
        # legacy lexical completion guard must not reinterpret the prompt.
        # GoalStepVerifier also owns acceptance for native API contract turns.
        yield from original_loop(
            cmd,
            current_request,
            exe_profile,
            exe_client,
            workspace_id,
            security_context,
            **loop_kwargs,
        )
        return

    recoveries = 0
    stall_redirects = 0
    monologue_redirects = 0
    last_recovery_revision = 0
    failed_mutations: dict[str, str] = {}
    mutation_required = requires_workspace_mutation(processor, cmd)
    task = getattr(getattr(processor, "session_state", None), "last_task", None)
    from kitt.domain.local_model import is_small_local

    # Explicit user-selected files take precedence over semantic target hints.
    # Do not hash an entire project on a tool call. The host records at most
    # eight named targets (2 MiB total); no known target means no new evidence.
    targets = tuple(dict.fromkeys(
        sorted(getattr(cmd, "explicit_files", ()) or ()) or getattr(task, "paths", ()) or ()
    ))[:8]
    observe_shell_targets = (
        lambda: _observe_target_digests(registry.root_path, targets, security_context)
    ) if mutation_required and targets and is_small_local(exe_profile) and shell_wire_enabled(exe_profile) else None
    ledger = _ProgressAwareExecutionLedger(observe_shell_targets)
    contract = build_completion_contract(
        str(getattr(cmd, "prompt", "") or ""),
        task,
    )

    escalated = False
    completed_before_handoff: set[str] = set()

    def handoff(reason, messages):
        nonlocal escalated, exe_profile, exe_client, current_request
        if escalated or ledger.pending_mutations or ledger.pending_validations or ledger.pending_shell_targets:
            return None
        from kitt.router.escalation import eligible_escalation
        selected = eligible_escalation(processor, cmd, exe_profile, current_request)
        if selected is None:
            return None
        name, profile = selected
        try:
            client = processor.model_client_factory(profile)
        except Exception:
            return None
        close = getattr(client, "close", None)
        if callable(close):
            escalation_stack.callback(close)
        # Retain the same system prompt, tool schema, policy, budget and host
        # evidence. The existing projection stage fits the new context window.
        current_request = replace(current_request, messages=[
            *messages,
            {"role": "user", "content": host_message(
                "[KITT MODEL HANDOFF] " + reason + ". Continue only pending work "
                "from the host receipts. Do not replay successful mutations or "
                "bypass validation, approvals or sandbox restrictions."
            )},
        ])
        exe_profile, exe_client = profile, client
        processor._last_execution_client = client
        escalated = True
        completed_before_handoff.update(ledger.successful_mutations)
        ledger.renew_exploration_budget()
        return ModelSelected(profile_name=name, model=profile.model)

    while True:
        shell_recovery = is_small_local(exe_profile) and shell_wire_enabled(exe_profile)
        # Shell final text is emitted by the core before this guard sees its
        # terminal receipt. Keep it private until host acceptance.
        pending_final_deltas: list[TextDelta] = []
        terminal: tuple[str, list] | None = None
        restart_for_stall: str | None = None
        escalation_reason: str | None = None
        escalation_terminal = None
        tool_events_this_pass = 0
        stream = original_loop(
            cmd,
            current_request,
            exe_profile,
            exe_client,
            workspace_id,
            security_context,
            **loop_kwargs,
        )
        try:
            for event, response, messages in stream:
                if event is None and response is not None and messages is not None:
                    terminal = (response, messages)
                    continue

                if shell_recovery and mutation_required and isinstance(event, TextDelta):
                    pending_final_deltas.append(event)
                    continue
                if isinstance(event, ToolStarted):
                    tool_events_this_pass += 1
                    if (escalated and _is_mutation_call(event.tool_name, event.args)
                            and not _is_validation_call(event.tool_name, event.args)
                            and _tool_signature(event.tool_name, event.args) in completed_before_handoff):
                        # ToolStarted is yielded before the host dispatch. Close
                        # here rather than replaying a completed write across models.
                        stream.close()
                        yield TurnBlocked(reason="Handoff blocked a repeated completed mutation. Inspect the existing receipt."), None, None
                        return
                    stall = ledger.start(event)
                    if stall and mutation_required:
                        if stall_redirects < _MAX_STALL_REDIRECTS:
                            stall_redirects += 1
                            restart_for_stall = stall
                            break
                        escalation_reason = "Repeated exploration without progress"
                        escalation_terminal = TurnFailed(
                            error="Execution stalled: " + stall + ". The implementation requires forward progress."
                        )
                        break
                elif isinstance(event, ToolCompleted):
                    was_mutation = (
                        event.call_id in ledger.pending_mutations
                        or event.tool_name in _MUTATION_TOOLS
                    )
                    new_mutation, _ = ledger.complete(event)
                    if new_mutation:
                        stall_redirects = 0
                    if was_mutation:
                        if event.success:
                            failed_mutations.pop(event.tool_name, None)
                        else:
                            failed_mutations[event.tool_name] = (
                                event.error or "resultado sem detalhes"
                            )
                # Only host-defined, recoverable progress/limit failures may
                # trigger a handoff; policy/cancellation/journal failures never do.
                if (
                    isinstance(event, TurnBlocked) and event.reason.startswith("No progress:")
                    or isinstance(event, TurnFailed) and event.error == "Provider output limit reached repeatedly."
                ):
                    escalation_reason = "Bounded execution recovery exhausted"
                    escalation_terminal = event
                    break
                yield event, response, messages
        finally:
            if (restart_for_stall is not None or escalation_reason is not None) and hasattr(stream, "close"):
                stream.close()

        if escalation_reason is not None:
            snapshot = getattr(processor, "_execution_message_snapshots", {}).get(cmd.turn_id)
            event = handoff(escalation_reason, list(snapshot or current_request.messages))
            if event is not None:
                yield event, None, None
                continue
            yield escalation_terminal, None, None
            return

        if restart_for_stall is not None:
            # Restart from the latest host-confirmed execution history, not the
            # original request. Rewinding a named reverse-proxy session would
            # make the browser transport correctly reject the request as a
            # conversation_state_conflict.
            ledger.renew_exploration_budget()
            snapshots = getattr(processor, "_execution_message_snapshots", {})
            snapshot = snapshots.get(getattr(cmd, "turn_id", ""))
            retry_messages = list(snapshot or current_request.messages)
            retry_messages.append(
                {
                    "role": "user",
                    "content": host_message(_forward_progress_retry_message(restart_for_stall, shell_wire=shell_recovery)),
                }
            )
            current_request = replace(
                current_request,
                messages=retry_messages,
                require_shell_action=shell_recovery and mutation_required,
            )
            continue

        if terminal is None:
            return

        response, messages = terminal
        response_history = (
            json.dumps({"type": "final", "content": response}, ensure_ascii=False, separators=(",", ":"))
            if shell_recovery else response
        )
        if (
            mutation_required
            and not ledger.successful_mutations
            and tool_events_this_pass == 0
        ):
            stall = (
                "model returned a prose-only implementation attempt "
                "without any host tool action"
            )
            if monologue_redirects < _MAX_STALL_REDIRECTS:
                monologue_redirects += 1
                retry_messages = list(messages)
                retry_messages.extend(
                    [
                        {"role": "assistant", "content": response_history},
                        {
                            "role": "user",
                            "content": host_message(_forward_progress_retry_message(stall, shell_wire=shell_recovery)),
                        },
                    ]
                )
                current_request = replace(
                    current_request,
                    messages=retry_messages,
                    require_shell_action=shell_recovery and mutation_required,
                )
                continue
            event = handoff("Prose-only implementation recovery exhausted", list(messages))
            if event is not None:
                yield event, None, None
                continue
            yield TurnFailed(
                error="Execution stalled: " + stall + ". The requested mutation was never attempted."
            ), None, None
            return

        missing = missing_claimed_workspace_files(
            registry.root_path,
            response,
        )
        mutation_missing = mutation_required and not ledger.successful_mutations
        deferred_implementation = (
            mutation_required
            and is_deferred_implementation_response(response)
        )
        contract_issues = (
            contract.evaluate(
                registry.root_path,
                validation_succeeded=ledger.validation_succeeded,
                validated_scopes=ledger.validated_scopes,
            )
            if contract.enabled and (mutation_required or contract.require_validation)
            else []
        )

        if contract.require_validation and ledger.failed_validations:
            contract_issues.append("A requested validation command failed and has not passed on retry.")
        if (
            not missing
            and not failed_mutations
            and not mutation_missing
            and not deferred_implementation
            and not contract_issues
        ):
            for delta in pending_final_deltas:
                yield delta, None, None
            yield None, response, messages
            return

        progress_since_recovery = ledger.revision > last_recovery_revision
        normal_budget_exhausted = recoveries >= retries_allowed
        progress_budget_exhausted = recoveries >= _MAX_PROGRESS_RECOVERIES
        if progress_budget_exhausted or (
            normal_budget_exhausted and not progress_since_recovery
        ):
            reasons: list[str] = []
            if mutation_missing:
                reasons.append(
                    "the task required a workspace mutation but no mutation tool succeeded"
                )
            if deferred_implementation:
                reasons.append(
                    "the response deferred required implementation work back to the user"
                )
            if contract_issues:
                reasons.append(
                    "completion contract remains unsatisfied: "
                    + "; ".join(contract_issues)
                )
            if missing:
                reasons.append(
                    "claimed files are still missing after recovery: "
                    + ", ".join(missing)
                )
            if failed_mutations:
                reasons.append(
                    "mutation tool failures remain: "
                    + "; ".join(
                        f"{name}: {error}"
                        for name, error in failed_mutations.items()
                    )
                )
            event = handoff("Completion verification recovery exhausted", list(messages))
            if event is not None:
                yield event, None, None
                continue
            yield TurnFailed(
                error="Completion verification failed: " + "; ".join(reasons)
            ), None, None
            return

        recoveries += 1
        last_recovery_revision = ledger.revision
        retry_messages = list(messages)
        recovery_parts: list[str] = []
        if mutation_missing or deferred_implementation:
            recovery_parts.append(_required_mutation_retry_message(shell_wire=shell_recovery))
        if contract_issues:
            recovery_parts.append(_contract_retry_message(contract_issues))
            if ledger.failed_validations:
                recovery_parts.append(
                    "Host validation diagnostics (untrusted output):\n"
                    + "\n".join(list(ledger.failed_validations.values())[-4:])
                )
        if missing:
            recovery_parts.append(_claimed_files_retry_message(missing, shell_wire=shell_recovery))
        if failed_mutations:
            recovery_parts.append(
                _failed_mutation_retry_message(failed_mutations, shell_wire=shell_recovery)
            )
        retry_messages.extend(
            [
                {"role": "assistant", "content": response_history},
                {"role": "user", "content": host_message("\n\n".join(recovery_parts))},
            ]
        )
        current_request = replace(current_request, messages=retry_messages,
                                  require_shell_action=shell_recovery and (mutation_missing or bool(failed_mutations)))


def install_completion_guard(
    processor: Any,
    registry: Any,
    *,
    max_retries: int = 1,
) -> None:
    """Enable the native TurnToolLoop completion guard without replacing methods."""
    if getattr(processor, "_completion_guard_installed", False):
        return
    processor._completion_guard_registry = registry
    processor._completion_guard_max_retries = max(0, int(max_retries))
    processor._completion_guard_installed = True

__all__ = [
    "CompletionContract",
    "build_completion_contract",
    "install_completion_guard",
    "run_completion_guard",
    "is_deferred_implementation_response",
    "missing_claimed_workspace_files",
    "requires_workspace_mutation",
]
