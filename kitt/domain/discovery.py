"""Repository discovery policy, separate from file access authorization."""
from pathlib import PurePosixPath


def is_metadata_path(path: object) -> bool:
    """Exclude KITT's runtime state at any depth, including a same-named directory."""
    return any(
        part.casefold() in {".kitt", ".kitt-router.json", ".kitt-toolchain-cache"}
        for part in PurePosixPath(str(path).replace("\\", "/")).parts
    )
