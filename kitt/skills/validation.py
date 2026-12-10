"""Shared AST validation for host and isolated executable skill workers."""

import ast


# Security: AST verification of untrusted skill code
ALLOWED_MODULES = {"json", "math", "re"}

FORBIDDEN_CALLS = {
    "eval",
    "exec",
    "open",
    "compile",
    "__import__",
    "globals",
    "locals",
    "vars",
    "breakpoint",
    "input",
    "exit",
    "quit",
    "getattr",
    "setattr",
    "delattr",
}

FORBIDDEN_ATTRIBUTES = {
    "__subclasses__",
    "__bases__",
    "__globals__",
    "__code__",
    "__closure__",
    "__mro__",
    "__import__",
    "__builtins__",
    "__dict__",
}


def validate_skill_ast(source: str) -> None:
    """Statically validates that skill code does not use prohibited modules, calls, or reflection."""
    tree = ast.parse(source)

    for node in ast.walk(tree):
        # 1. Block prohibited imports
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod = alias.name.split(".")[0]
                if mod not in ALLOWED_MODULES:
                    raise PermissionError(
                        f"Blocked import: module '{mod}' is not allowed in executable skill"
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level or not node.module:
                raise PermissionError("Relative imports are not allowed in executable skills")
            if node.module:
                mod = node.module.split(".")[0]
                if mod not in ALLOWED_MODULES:
                    raise PermissionError(
                        f"Blocked import: module '{mod}' is not allowed in executable skill"
                    )

        # 2. Block prohibited function calls
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in FORBIDDEN_CALLS:
                raise PermissionError(
                    f"Call to prohibited function '{node.func.id}' blocked in executable skill"
                )

        # 3. Block dangerous attributes / reflection
        elif isinstance(node, ast.Attribute):
            if node.attr.startswith("_") or node.attr in FORBIDDEN_ATTRIBUTES:
                raise PermissionError(
                    f"Access to private/dangerous attribute '{node.attr}' blocked in executable skill"
                )
