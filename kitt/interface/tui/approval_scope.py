"""Present narrow approval actions without exposing their internal binding data."""
from __future__ import annotations

from kitt.security.workspace_scope import EXTERNAL_WRITE

PROJECT_PREPARE = "project.prepare"

def is_external_write(tool_name: object) -> bool:
    return tool_name == EXTERNAL_WRITE


def external_write_path(args: object) -> str:
    path = args.get("path") if isinstance(args, dict) else None
    if not isinstance(path, str) or not path:
        return "(unknown path)"
    return repr(path)


def project_prepare_details(args: object) -> tuple[str, ...]:
    """Display the concrete host proposal, never a generic tool or raw approval payload."""
    if not isinstance(args, dict) or args.get("network") is not True:
        return ()
    toolchain, project, cache = args.get("toolchain"), args.get("project"), args.get("cache")
    if not all(isinstance(value, str) and value.strip() for value in (toolchain, project, cache)):
        return ()
    argv, offline_argv = args.get("argv"), args.get("offline_argv")
    if not all(isinstance(values, list) and values
               and all(isinstance(value, str) and value.strip() for value in values)
               for values in (argv, offline_argv)):
        return ()
    bootstrap = toolchain == "npm" and offline_argv[:1] == ["npx"]
    # repr quotes whitespace and escapes terminal control characters in paths.
    return (
        f"Ferramenta de build: {toolchain!r}",
        f"Projeto relativo ao workspace: {project!r}",
        f"Cache local: {cache!r}",
        *(("O npm baixa pacotes do registro público, sem scripts; o gerador roda apenas sem rede.",)
          if bootstrap else ("O npm pode recriar node_modules no workspace.",) if toolchain == "npm" else ()),
        *(("Go: proxy.golang.org e sum.golang.org; cópias temporárias de go.mod e go.sum.",) if toolchain == "go" else ()),
        "Preparar dependências com rede: " + " ".join(map(repr, argv)),
        ("Se a preparação passar, executar o gerador sem rede: " if bootstrap else
         "Se a preparação passar, verificar sem rede: ") + " ".join(map(repr, offline_argv)),
    )
