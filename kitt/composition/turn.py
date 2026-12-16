"""Assemble turn services; the coordinator only receives ready collaborators."""

from __future__ import annotations

from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from kitt.adapters.providers.client import LLMClient
from kitt.context.working_set import ConversationWorkingSetStore
from kitt.context_filter.context_resolver import ContextResolver
from kitt.context_filter.deterministic_extractor import DeterministicExtractor
from kitt.context_engine.engine import ContextEngine
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_processor import TurnProcessor
from kitt.edit_format.parser import PatchParser
from kitt.edit_format.strategy import EditStrategySelector, EditStrategyTracker
from kitt.memory.memory_manager import MemoryManager
from kitt.index.repository import RepositoryIndex
from kitt.router.policy import RoutingPolicy
from kitt.router.router import TaskRouter
from kitt.skills.discovery import SkillDiscovery
from kitt.skills.loader import ProgressiveSkillLoader
from kitt.skills.skill_manager import SkillManager
from kitt.tools.build_detector import BuildDetector
from kitt.tools.log_reducer import LogReducer
from kitt.tools.registry import ToolRegistry
from kitt.tools.surface_selector import ToolSurfaceSelector


def build_turn_processor(
    root_dir: str = ".",
    context_client: Any = None,
    execution_client: Any = None,
    event_callback: Callable | None = None,
    history_service: Any = None,
    registry: Any = None,
    metrics_collector: Any = None,
    harness_service: Any = None,
    compaction_service: Any = None,
    memory_service: Any = None,
    skill_manager: Any = None,
    context_engine: Any = None,
    working_set: Any = None,
    config: RuntimeConfig | None = None,
    workspace_id: str | None = None,
    enable_context_summary: bool = False,
) -> TurnProcessor:
    root = Path(root_dir).resolve()
    config = config if config is not None else RuntimeConfig()
    registry_engine = getattr(registry, "context_engine", None)
    if (
        context_engine is not None
        and registry_engine is not None
        and context_engine is not registry_engine
    ):
        raise ValueError("Turn services must share one ContextEngine")

    router = TaskRouter(root_dir=str(root))
    memory = (
        memory_service
        if memory_service is not None
        else MemoryManager(root_dir=str(root), persistence_enabled=config.persistence_enabled)
    )
    skills = (
        skill_manager
        if skill_manager is not None
        else SkillManager(
            root_dir=str(root),
            persistence_enabled=config.persistence_enabled,
            requirements_config=vars(config),
        )
    )

    cleanup = ExitStack()
    try:
        if registry is None and context_engine is None:
            index = RepositoryIndex(root, in_memory=not config.persistence_enabled)
            cleanup.callback(index.close)
            context_engine = ContextEngine(
                repository_index=index, persistence_enabled=config.persistence_enabled
            )
            cleanup.callback(context_engine.close)
        if registry is None:
            registry = ToolRegistry(root_dir=str(root), context_engine=context_engine)
            cleanup.callback(registry.close)
        context_engine = (
            context_engine
            if context_engine is not None
            else getattr(registry, "context_engine", None)
        )
        if context_engine is None:
            raise ValueError("Turn services require a ContextEngine")
        if working_set is None:
            working_set = ConversationWorkingSetStore(
                root_dir=str(root), persistence_enabled=config.persistence_enabled
            )
        tracker = EditStrategyTracker()
        if history_service is not None and hasattr(history_service, "repo"):
            tracker.bind_repository(history_service.repo)
        processor = TurnProcessor(
            root_dir=str(root),
            config=config,
            router=router,
            routing_policy=RoutingPolicy(),
            memory_service=memory,
            skill_manager=skills,
            context_engine=context_engine,
            working_set=working_set,
            registry=registry,
            context_resolver=ContextResolver(root_dir=str(root)),
            deterministic_extractor=DeterministicExtractor(),
            skill_discovery=SkillDiscovery(
                manager=skills,
                max_roots=config.skill_discovery_max_roots,
                max_depth=config.skill_discovery_max_depth,
                max_files=config.skill_discovery_max_files,
                max_file_bytes=config.skill_discovery_max_file_bytes,
                max_total_bytes=config.skill_discovery_max_total_bytes,
            ),
            skill_loader=ProgressiveSkillLoader(),
            diff_parser=PatchParser(),
            edit_strategy_selector=EditStrategySelector(),
            edit_strategy_tracker=tracker,
            build_detector=BuildDetector(root_dir=str(root)),
            log_reducer=LogReducer(),
            surface_selector=ToolSurfaceSelector(),
            model_client_factory=LLMClient,
            dispose=cleanup.close,
            context_client=context_client,
            execution_client=execution_client,
            event_callback=event_callback,
            history_service=history_service,
            metrics_collector=metrics_collector,
            harness_service=harness_service,
            compaction_service=compaction_service,
            workspace_id=workspace_id,
            enable_context_summary=enable_context_summary,
        )
        if getattr(registry, "process_manager", None) is None:
            from kitt.runtime.process_lifecycle import ManagedProcessManager
            registry.process_manager = ManagedProcessManager(
                registry.process_runner, registry, workspace_id=processor.workspace_id,
                max_event_bytes=config.process_output_bytes,
            )
        return processor
    except BaseException:
        cleanup.close()
        raise
