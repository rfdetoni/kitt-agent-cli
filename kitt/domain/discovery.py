"""Repository discovery policy, separate from file access authorization."""
import re
import shlex
from pathlib import Path, PurePosixPath

_METADATA_NAMES = {".kitt", ".kitt-router.json", ".kitt-toolchain-cache"}
_METADATA_REFERENCE = re.compile(
    r"(?<![\w.-])(?:\.kitt-router\.json|\.kitt-toolchain-cache|\.kitt)(?![\w.-])",
    re.IGNORECASE,
)


def is_metadata_path(path: object) -> bool:
    """Exclude KITT's runtime state at any depth, including a same-named directory."""
    return any(
        part.casefold() in _METADATA_NAMES
        for part in PurePosixPath(str(path).replace("\\", "/")).parts
    )


def requests_metadata(text: str, paths=()) -> bool:
    """A literal operator request or selected metadata file overrides discovery defaults."""
    value = str(text or "")
    # Diagnostics that name KITT's own history, logs or configuration may
    # identify the relevant file by purpose rather than a literal path.
    diagnostic = (
        bool(re.search(r"\bk[.]?i[.]?t[.]?t\b", value, re.IGNORECASE))
        and bool(re.search(r"\b(?:logs?|hist[oó]ri(?:a|co)|history|config\w*|artifacts?|artefatos?)\b", value, re.IGNORECASE))
    )
    return diagnostic or bool(_METADATA_REFERENCE.search(value)) or any(
        is_metadata_path(path) for path in paths
    )


def metadata_only_workspace(root: Path) -> bool:
    """Cheap positive observation, never an inference from an incomplete index."""
    try:
        for entry in root.iterdir():
            if entry.name != ".git" and not is_metadata_path(entry.name):
                return False
    except OSError:
        return False
    return True


def inspects_metadata(script: str) -> bool:
    """Recognize direct model-generated metadata inspection, not access policy.

    Shell exclusions, text arguments, source-writing scripts and unknown
    syntax are not discovery targets. No command is edited or authorized.
    """
    if (not script or len(script) > 8192
            or any(mark in script for mark in ("\n", "\r", "$(", "`"))):
        return False
    try:
        lexer = shlex.shlex(script, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        tokens = list(lexer)
    except ValueError:
        return False

    # Handle literal shell read commands only. Arbitrary scripts are not
    # interpreted, except for a clear Node filesystem read with a literal
    # internal path (the common small-model self-inspection drift).
    segments = [[]]
    for token in tokens:
        if token in {";", "&&", "||", "|"}:
            segments.append([])
        else:
            segments[-1].append(token)

    # Classify every segment before declaring a pure discovery proposal.
    # If any part is ambiguous or writes, do not intercept the script.
    targets = [_inspection_target(segment) for segment in segments]
    return all(target is not None for target in targets) and any(targets)


def _inspection_target(segment: list[str]) -> bool | None:
    if not segment or any(token.startswith((">", "<", "&")) for token in segment):
        return None
    command, *args = segment
    if command == "find":
        if any(arg in {"-delete", "-fprint", "-fprint0", "-fprintf", "-fls",
                       "-exec", "-execdir", "-ok", "-okdir"} for arg in args):
            return None
        roots = []
        for arg in args:
            if arg.startswith(("-", "!", "(")):
                break
            roots.append(arg)
        return any(is_metadata_path(arg) for arg in roots)
    if command in {"ls", "cat", "head", "tail", "stat", "file", "du", "wc"}:
        return any(not arg.startswith("-") and is_metadata_path(arg) for arg in args)
    if command == "pwd":
        return False
    if command == "sort":
        return None if any(arg.startswith(("-o", "--output")) for arg in args) else False
    if command == "node" and len(args) == 2 and args[0] in {"-e", "--eval"}:
        code = args[1]
        # Deliberately recognize only the small-model fs-read shapes. A
        # different module, unknown callable or write leaves the script
        # untouched; this is not a JavaScript parser or sandbox.
        calls = set(re.findall(r"\b([A-Za-z_$][\w$]*)\s*\(", code))
        allowed = {"require", "readFileSync", "readdirSync", "log", "toString",
                   "slice", "indexOf", "parse", "stringify", "max", "join",
                   "push", "map", "for", "if", "while"}
        if (not calls.intersection({"readFileSync", "readdirSync"})
                or not calls <= allowed
                or re.findall(r"""\brequire\(\s*['"]([^'"]+)['"]\s*\)""", code) != ["fs"]):
            return None
        return bool(re.search(
            r"""['"](?:\./)?(?:\.kitt(?:/|['"])|\.kitt-router\.json['"]|\.kitt-toolchain-cache(?:/|['"]))""",
            code,
        ))
    return None
