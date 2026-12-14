import re

from kitt.domain.entities import SemanticTask, ContextPlan, TaskIntent
from kitt.context_filter.deterministic_extractor import DeterministicExtractor

_WORKSPACE_CREATION_VERBS = (
    "crie", "criar", "create", "build", "implemente", "implementar",
    "gere", "gerar", "construa", "adicione", "crea", "crear", "construye", "implementa", "agrega",
)
_WORKSPACE_CREATION_NOUNS = (
    "projeto", "project", "site", "app", "aplicação", "aplicacao",
    "pasta", "folder", "diretório", "diretorio", "directory",
    "arquivo", "file", "archivo", "fichero", "prueba", "backend", "frontend", "front end",
)
_WORKSPACE_MUTATION_VERBS = (
    *_WORKSPACE_CREATION_VERBS,
    "converta", "converter", "converta", "convert",
    "migre", "migrar", "migração", "migracao", "migrate",
    "troque", "trocar", "substitua", "substituir", "replace", "switch",
    "mova", "mover", "move", "porte", "portar", "port",
    "corrija", "corrigir", "altere", "alterar", "modifique", "modificar",
    "atualize", "atualizar", "edite", "editar", "refatore", "refatorar",
    "fix", "change", "modify", "update", "edit", "refactor",
    "corrige", "arregla", "modifica", "cambia", "actualiza", "edita", "refactoriza",
)
_WORKSPACE_MUTATION_NOUNS = (
    *_WORKSPACE_CREATION_NOUNS,
    "código", "codigo", "code", "build", "gradle", "maven", "pom.xml",
    "build.gradle", "dependência", "dependencia", "dependency", "dependencies",
)
_WORKSPACE_HOW_TO_PREFIXES = (
    "como ", "how ", "explique ", "explain ", "qual a forma de ",
    "qual é a forma de ", "qual e a forma de ", "como faço para ", "como faco para ", "cómo ", "como se ",
    "explica ", "explain ",
)

_CONTAINER_RUNTIME_TERMS = (
    "docker", "docker compose", "compose", "podman", "podman compose",
    "podman-compose", "kubernetes", "k8s", "kubectl", "helm",
    "container", "containers", "contêiner", "conteiner", "contêineres", "conteineres",
)
_CONTAINER_EXECUTION_WORDS = {
    "execute", "executar", "rode", "rodar", "suba", "subir", "inicie", "iniciar",
    "start", "up", "pare", "parar", "stop", "down", "reinicie", "reiniciar",
    "restart", "rebuild", "build", "teste", "testar", "test", "valide", "validar",
    "validate", "verifique", "verificar", "check", "status", "logs", "ps",
    "deploy", "aplique", "aplicar", "apply", "rollout", "scale",
}


def is_container_runtime_request(prompt: str) -> bool:
    """Detect imperative Docker/Podman/Kubernetes operations needing host execution."""
    text = prompt.lower().strip()
    if text.startswith(_WORKSPACE_HOW_TO_PREFIXES):
        return False
    words = set(re.findall(r"\b[\w-]+\b", text))
    return (
        any(term in text for term in _CONTAINER_RUNTIME_TERMS)
        and bool(words & _CONTAINER_EXECUTION_WORDS)
    )


def _container_technologies(prompt: str) -> list[str]:
    text = prompt.lower()
    technologies: list[str] = []
    if "docker" in text or ("compose" in text and "podman" not in text):
        technologies.append("docker")
    if "podman" in text:
        technologies.append("podman")
    if any(term in text for term in ("kubernetes", "k8s", "kubectl")):
        technologies.append("kubernetes")
    if "helm" in text:
        technologies.append("helm")
    return technologies


def is_workspace_creation_request(prompt: str) -> bool:
    """Detect explicit requests to create workspace/project content without an LLM.

    Imperative creation requests are mutations. Explanatory how-to questions such as
    "como criar um projeto Angular?" are deliberately read-only even though they
    contain the same creation verbs and nouns.
    """
    text = prompt.lower().strip()
    if text.startswith(_WORKSPACE_HOW_TO_PREFIXES):
        return False
    return (
        any(term in text for term in _WORKSPACE_CREATION_VERBS)
        and any(term in text for term in _WORKSPACE_CREATION_NOUNS)
    )


def is_workspace_mutation_request(prompt: str) -> bool:
    """Detect explicit workspace transformations that must stay execution-capable."""
    text = prompt.lower().strip()
    if text.startswith(_WORKSPACE_HOW_TO_PREFIXES):
        return False
    return (
        any(term in text for term in _WORKSPACE_MUTATION_VERBS)
        and any(term in text for term in _WORKSPACE_MUTATION_NOUNS)
    )


def _execution_actions(
    prompt_lower: str,
    intent: TaskIntent,
    creation_request: bool,
    container_runtime_request: bool = False,
) -> list[str]:
    """Build host-oriented steps while preserving stable semantic action markers."""
    if intent == 'ASK':
        return ['analyze', 'answer without changing the workspace']
    if container_runtime_request:
        return [
            'analyze',
            'run the requested container/orchestration command through governed host execution',
            'inspect command output and report the resulting runtime status',
        ]

    # ``analyze`` and ``edit`` are stable semantic markers consumed by existing
    # routing/completion logic. Keep them in addition to the richer execution
    # checklist so detailed planning does not silently change task semantics.
    actions = ['analyze', 'edit']

    if intent == 'PLAN':
        return ['analyze',
            'inspect the relevant workspace structure and existing implementation',
            'produce an ordered implementation checklist with target files, risks, and validation',
        ]

    actions.extend((
        'inspect the relevant workspace structure and existing implementation before changing files',
        'build an ordered execution checklist from the explicit user requirements and repository evidence',
    ))

    if creation_request:
        actions.append(
            'create and implement only the project scope explicitly requested by the user '
            'using host mutation tools'
        )
    else:
        actions.append('apply the requested workspace change using the available host mutation tools')

    actions.extend((
        'run the relevant build, test, lint, or check commands for every changed project scope',
        'review host tool results and fix remaining failures before reporting completion',
    ))
    return actions


class DeterministicFallbackPlanner:
    """Generates conservative, deterministic SemanticTask and ContextPlan without LLM calls."""

    def __init__(self):
        self.extractor = DeterministicExtractor()

    def generate_task(self, prompt: str) -> SemanticTask:
        paths = self.extractor.extract_paths(prompt)
        symbols = self.extractor.extract_symbols(prompt)
        constraints = self.extractor.extract_constraints(prompt)

        # Missing evidence of a mutation must not make the completion guard demand one.
        intent: TaskIntent = 'ASK'
        prompt_lower = prompt.lower()
        creation_request = is_workspace_creation_request(prompt)
        mutation_request = is_workspace_mutation_request(prompt)
        container_runtime_request = is_container_runtime_request(prompt)
        direct_execution = container_runtime_request or any(kw in prompt_lower for kw in (
            "crie o arquivo", "crie um arquivo", "crie a pasta", "crie uma pasta",
            "crie o diretório", "crie um diretório", "execute", "rode",
        ))
        conversational_request = any(word in prompt_lower for word in (
            'explique', 'explica', 'explain', 'diga', 'responda', 'como ', 'cómo ', 'how ', 'por que', 'porque', '?',
        ))
        read_only_prefix = prompt_lower.strip().startswith((
            "explique ", "explica ", "explain ", "revisa ", "review ",
            "revise ", "descreva ", "describe ", "não crie ", "nao crie ",
            "no crees ", "do not create ", "don't create ",
        ))
        if (creation_request or mutation_request) and not read_only_prefix:
            # Creation is the primary workspace intent even when the same request also
            # asks to run tests/builds afterward. Validation is a completion step, not
            # a reason to downgrade the execution route to validate-diff.
            intent = 'IMPLEMENT'
        elif container_runtime_request:
            # Container lifecycle/inspection commands are operational execution, not
            # conversational chat. TEST maps to an execution-capable route without
            # granting repository-write authority that the request did not ask for.
            intent = 'TEST'
        elif (
            (not paths and not symbols and not direct_execution)
            or prompt_lower.strip() in {'oi', 'olá', 'ola', 'hello', 'hi'}
            or conversational_request
        ):
            intent = 'ASK'
        elif re.search(r'(?<!\w)(?:test|tests|testing|unittest|pytest|teste|testes|testar)(?!\w)', prompt_lower):
            intent = 'TEST'
        elif 'debug' in prompt_lower or 'fix' in prompt_lower or 'bug' in prompt_lower:
            intent = 'DEBUG'
        elif 'refactor' in prompt_lower or 'clean' in prompt_lower:
            intent = 'REFACTOR'
        elif re.search(r'\b(?:review|revisa|revise|revisar)\b', prompt_lower):
            intent = 'REVIEW'
        elif 'doc' in prompt_lower or 'readme' in prompt_lower:
            intent = 'DOCUMENT'
        elif 'plan' in prompt_lower:
            intent = 'PLAN'

        goal = prompt.strip()[:300]
        actions = _execution_actions(
            prompt_lower,
            intent,
            creation_request,
            container_runtime_request=container_runtime_request,
        )
        validation_hints = []
        if intent == 'TEST':
            validation_hints = [
                'run the requested host/container command and inspect its result'
                if container_runtime_request
                else 'run the requested tests and inspect their results'
            ]
        elif intent not in {'ASK', 'PLAN'}:
            validation_hints = [
                'run relevant build, test, lint, or check commands for every changed project scope'
            ]

        return SemanticTask(
            original_prompt=prompt,
            intent=intent,
            goal=goal,
            actions=actions,
            symbols=symbols,
            paths=paths,
            technologies=_container_technologies(prompt),
            constraints=constraints,
            validation_hints=validation_hints,
            risk='LOW',
            confidence=1.0
        )

    def generate_plan(self, task: SemanticTask) -> ContextPlan:
        if task.intent in {'ASK', 'PLAN', 'REVIEW'}:
            return ContextPlan(
                search_queries=list(dict.fromkeys([*task.paths, *task.symbols])),
                candidate_symbols=task.symbols,
                preferred_paths=task.paths,
                enabled_tools=['read_file', 'search', 'repository_map', 'artifact_read'],
                confidence=task.confidence,
                include_original_prompt=True,
            )
        container_runtime = task.intent == 'TEST' and any(
            tech in {"docker", "podman", "kubernetes", "helm"}
            for tech in task.technologies
        )
        if container_runtime:
            return ContextPlan(
                search_queries=task.symbols + task.paths,
                candidate_symbols=task.symbols,
                preferred_paths=task.paths,
                enabled_tools=[
                    "read_file", "search", "run_command", "repository_map",
                    "artifact_read", "artifact_store",
                ],
                instruction_modules=task.technologies,
                validation_commands=task.validation_hints,
                confidence=1.0,
            )
        tools = [
            "create_directory",
            "write_file",
            "apply_patch",
            "read_file",
            "search",
            "run_command",
            "repository_map",
            "python_compute",
            "artifact_read",
            "artifact_store",
        ]
        return ContextPlan(
            search_queries=task.symbols + task.paths,
            candidate_symbols=task.symbols,
            preferred_paths=task.paths,
            enabled_tools=tools,
            validation_commands=task.validation_hints,
            confidence=1.0
        )
