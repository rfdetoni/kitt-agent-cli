from __future__ import annotations

from kitt.security.private_state import kitt_home

import re
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Set

from kitt.skills.models import ExecutableSkillMetadata, SkillResult
from kitt.skills.validation import validate_skill_ast as validate_skill_ast

from kitt.security.capabilities import (
    validate_capabilities,
)


class ExecutableSkillRunner:
    """Discovers, loads, and securely runs executable skills."""

    def __init__(self, runtime: Any, timeout_seconds: float = 30.0):
        self.runtime = runtime
        self.timeout = timeout_seconds

    def parse_metadata(self, skill_dir: Path) -> Optional[ExecutableSkillMetadata]:
        skill_md = skill_dir / "SKILL.md"
        if not skill_md.exists():
            return None

        content = skill_md.read_text(encoding="utf-8", errors="ignore")
        match = re.match(r"^---\s*\n(.*?)\n---", content, re.DOTALL)
        meta_dict: Dict[str, Any] = {}
        capabilities: List[str] = []
        requires_approval: List[str] = []

        if match:
            lines = match.group(1).splitlines()
            current_list_key = None
            for line in lines:
                stripped = line.strip()
                if not stripped:
                    continue
                if stripped.startswith("- ") and current_list_key:
                    val = stripped[2:].strip().strip("\"'")
                    if current_list_key == "capabilities":
                        capabilities.append(val)
                    elif current_list_key == "requires_approval":
                        requires_approval.append(val)
                elif ":" in stripped:
                    k, v = stripped.split(":", 1)
                    k = k.strip().lower()
                    v = v.strip().strip("\"'")
                    current_list_key = k if not v else None
                    meta_dict[k] = v

        name = meta_dict.get("name", skill_dir.name)
        desc = meta_dict.get("description", "")
        version = meta_dict.get("version", "1.0.0")
        author = meta_dict.get("author", "Unknown")

        if capabilities:
            validate_capabilities(capabilities)

        is_executable = (skill_dir / "skill.py").exists()

        return ExecutableSkillMetadata(
            name=name,
            description=desc,
            version=version,
            author=author,
            capabilities=capabilities,
            requires_approval=requires_approval,
            path=skill_dir,
            is_executable=is_executable,
        )

    def execute(
        self,
        skill_name: str,
        arguments: Dict[str, Any],
        call_stack: Optional[Set[str]] = None,
        parent_capabilities: Optional[Set[str]] = None,
        security_context: Optional[Any] = None,
    ) -> SkillResult:
        start = time.perf_counter()
        skill_dir = self._find_skill_dir(skill_name)
        if not skill_dir:
            return SkillResult(
                success=False,
                error=f"Skill '{skill_name}' directory not found",
                duration_ms=(time.perf_counter() - start) * 1000,
            )

        meta = self.parse_metadata(skill_dir)
        if not meta or not meta.is_executable:
            return SkillResult(
                success=False,
                error=f"Skill '{skill_name}' is not an executable skill (missing skill.py or valid metadata)",
                duration_ms=(time.perf_counter() - start) * 1000,
            )

        # Enforce capability inheritance if nested
        if parent_capabilities is not None:
            effective_caps = set(meta.capabilities) & parent_capabilities
            meta.capabilities = list(effective_caps)

        if security_context is None:
            from kitt.security.context import ExecutionSecurityContext

            runtime_workspace = getattr(self.runtime, "workspace_id", "")
            runtime_conversation = getattr(self.runtime, "conversation_id", "")
            history = getattr(self.runtime, "history", None)
            if history is not None:
                conv = history.get_or_create_active()
                runtime_conversation = conv["id"]
                runtime_workspace = history.workspace_id
            security_context = ExecutionSecurityContext.create_user_context(
                workspace_id=runtime_workspace or "local",
                conversation_id=runtime_conversation or "skill_exec",
                capabilities=meta.capabilities,
            )

        py_file = skill_dir / "skill.py"
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")

            from kitt.skills.subprocess_sandbox import SubprocessSkillSandbox

            sandbox = SubprocessSkillSandbox(self.runtime, timeout_seconds=self.timeout)
            return sandbox.execute(
                skill_name=skill_name,
                source=source,
                arguments=arguments,
                capabilities=meta.capabilities,
                call_stack=call_stack,
                security_context=security_context,
            )
        except Exception as exc:
            dur = (time.perf_counter() - start) * 1000
            return SkillResult(
                success=False, error=f"Skill '{skill_name}' failed: {exc}", duration_ms=dur
            )

    def _find_skill_dir(self, skill_name: str) -> Optional[Path]:
        root_dir = getattr(
            self.runtime,
            "canonical_root",
            getattr(self.runtime, "root_path", getattr(self.runtime, "root", Path("."))),
        )
        candidates = [
            Path(root_dir) / ".kitt" / "skills" / skill_name,
            kitt_home() / "skills" / skill_name,
            Path(root_dir) / "skills" / skill_name,
            Path(root_dir) / "plugins" / skill_name / "skills" / skill_name,
        ]
        for c in candidates:
            if c.exists() and c.is_dir():
                return c
        return None
