"""Agent-owned classification of workspace file mutations."""

from typing import Any


FILE_MUTATIONS = frozenset(
    {"write_file", "apply_patch", "move", "rename", "delete", "create_directory"}
)


def is_file_mutation(name: str, args: dict[str, Any]) -> bool:
    return name in FILE_MUTATIONS or (
        name == "kitt_runtime"
        and str(args.get("operation") or "")
        in {
            "repo.edit_symbol",
            "patch.apply",
            "repo.write_file",
            "repo.move",
            "repo.rename",
            "repo.delete",
            "repo.create_directory",
        }
    )
