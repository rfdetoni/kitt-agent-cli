from __future__ import annotations

import fnmatch
import math
import re
from collections import Counter
from typing import Any, Iterable, List



_WORD_RE = re.compile(r"[a-z0-9_+./#-]{2,}", re.I)
_PATH_RE = re.compile(r"(?:^|\s)([\w@.+-]+(?:/[\w@.+-]+)+\.[a-zA-Z0-9]{1,12})(?=$|\s|[,;:)])")
_CORE_ALWAYS = frozenset({"caveman", "ponytail"})


class ProgressiveSkillLoader:
    """Select bounded skill metadata; bodies are read through skill.call."""

    @staticmethod
    def _terms(value: str) -> set[str]:
        return {term.lower() for term in _WORD_RE.findall(value or "")}

    @staticmethod
    def _paths(prompt: str) -> tuple[str, ...]:
        paths: list[str] = []
        for match in _PATH_RE.findall(prompt or ""):
            clean = match.strip().replace("\\", "/")
            if clean and clean not in paths:
                paths.append(clean)
        return tuple(paths[:32])

    def _score(
        self,
        skill: Any,
        prompt_lower: str,
        prompt_terms: set[str],
        paths: tuple[str, ...],
        df: Counter,
        num_docs: int,
    ) -> float:
        name = str(getattr(skill, "name", "")).lower()
        if not getattr(skill, "active", True) or not getattr(skill, "trusted", True):
            return float("-inf")

        always = bool(getattr(skill, "always_apply", False)) or name in _CORE_ALWAYS
        score = 1000.0 if always else 0.0
        priority = max(-1000, min(1000, int(getattr(skill, "priority", 0) or 0)))
        score += priority / 100.0

        if name and (name in prompt_lower or f"/{name}" in prompt_lower or f"@{name}" in prompt_lower):
            score += 200.0

        globs = tuple(getattr(skill, "globs", ()) or ())
        if globs and paths:
            matches = sum(
                1
                for path in paths
                if any(fnmatch.fnmatch(path, pattern) for pattern in globs)
            )
            score += matches * 25.0

        indexed_text = " ".join(
            (
                name,
                str(getattr(skill, "description", "")),
                " ".join(getattr(skill, "keywords", ()) or ()),
                str(getattr(skill, "body_hint", "")),
            )
        )
        terms = self._terms(indexed_text)
        keywords = {str(item).lower() for item in (getattr(skill, "keywords", ()) or ())}
        for word in prompt_terms.intersection(terms):
            idf = math.log((num_docs + 1.0) / (df[word] + 0.5)) + 1.0
            score += idf
            if word in name:
                score += 2.0 * idf
            if word in keywords:
                score += 3.0 * idf
        return score

    def _dependency_order(
        self,
        chosen: Iterable[Any],
        by_name: dict[str, Any],
        max_items: int,
    ) -> list[Any]:
        ordered: list[Any] = []
        visiting: set[str] = set()
        visited: set[str] = set()

        def visit(skill: Any) -> None:
            name = str(getattr(skill, "name", ""))
            if not name or name in visited or len(ordered) >= max_items:
                return
            if name in visiting:
                return
            visiting.add(name)
            for dep_name in getattr(skill, "depends_on", ()) or ():
                dep = by_name.get(str(dep_name))
                if dep is not None and getattr(dep, "active", True) and getattr(dep, "trusted", True):
                    visit(dep)
            visiting.discard(name)
            visited.add(name)
            if len(ordered) < max_items:
                ordered.append(skill)

        for skill in chosen:
            visit(skill)
        return ordered

    def select(self, skills: List[Any], prompt: str, max_skills: int = 3) -> List[Any]:
        eligible = [
            skill
            for skill in skills
            if getattr(skill, "active", True) and getattr(skill, "trusted", True)
        ]
        if not eligible:
            return []

        max_skills = max(1, min(int(max_skills), 32))
        prompt_lower = (prompt or "").lower()
        prompt_terms = self._terms(prompt_lower)
        paths = self._paths(prompt or "")
        num_docs = len(eligible)

        df: Counter = Counter()
        for skill in eligible:
            indexed = " ".join(
                (
                    str(getattr(skill, "name", "")),
                    str(getattr(skill, "description", "")),
                    " ".join(getattr(skill, "keywords", ()) or ()),
                    str(getattr(skill, "body_hint", "")),
                )
            )
            for term in self._terms(indexed):
                df[term] += 1

        scored: list[tuple[float, int, str, Any]] = []
        for skill in eligible:
            score = self._score(skill, prompt_lower, prompt_terms, paths, df, num_docs)
            name = str(getattr(skill, "name", "")).lower()
            always = bool(getattr(skill, "always_apply", False)) or name in _CORE_ALWAYS
            if score > 0 or always:
                scored.append(
                    (
                        score,
                        int(getattr(skill, "priority", 0) or 0),
                        str(getattr(skill, "name", "")),
                        skill,
                    )
                )
        scored.sort(key=lambda item: (-item[0], -item[1], item[2]))

        by_name = {str(getattr(skill, "name", "")): skill for skill in eligible}
        # Dependencies are supporting instructions, not primary selections. Let
        # them expand the primary set without displacing the task-specific skill.
        dependency_cap = min(32, max_skills + 8)
        ordered = self._dependency_order(
            (item[3] for item in scored[:max_skills]),
            by_name,
            dependency_cap,
        )
        if not ordered:
            return []

        return ordered
