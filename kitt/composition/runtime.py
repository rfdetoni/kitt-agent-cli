from __future__ import annotations
from kitt.composition.turn import build_turn_processor

import asyncio
import threading
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Optional

from kitt.artifacts.store import ArtifactStore
from kitt.children.manager import ChildAgentManager
from kitt.children.repository import ChildRepository
from kitt.compaction.service import CompactionService
from kitt.context.working_set import ConversationWorkingSetStore
from kitt.domain.tokens import TokenCounter
from kitt.context_engine.engine import ContextEngine
from kitt.core.autonomy_store import AutonomyStore
from kitt.core.event_bus import EventBus
from kitt.core.runtime_config import RuntimeConfig
from kitt.core.turn_processor import TurnProcessor
from kitt.goals.scheduler import GoalScheduler
from kitt.goals.service import GoalService
from kitt.harness.repository import HarnessRepository
from kitt.harness.refiner import HarnessRefiner
from kitt.harness.service import HarnessService
from kitt.history.database import HistoryDatabase
from kitt.history.repository import HistoryRepository, resolve_workspace_identity
from kitt.history.service import HistoryService
from kitt.history.session_tree import SessionTreeRepository
from kitt.index.repository import RepositoryIndex
from kitt.adapters.providers.client import LLMClient
from kitt.adapters.providers.retry import RetryConfig, RetryPolicy
from kitt.adapters.providers.failover import ProviderCircuitPool
from kitt.memory.memory_manager import MemoryManager
from kitt.memory.shared_client import KittMemoryClient
from kitt.prompts import COMPACTION_SUMMARY_SYSTEM, COMPACTION_SUMMARY_USER_TEMPLATE
from kitt.metrics.collector import MetricsCollector
from kitt.queueing.repository import InputQueueRepository
from kitt.queueing.service import InputQueueService
from kitt.router.router import TaskRouter
from kitt.security.egress import EgressPolicy
from kitt.security.network_policy import NetworkPolicy
from kitt.security.path_policy import PathPolicy
from kitt.domain.sensitive_data import SensitiveDataScanner
from kitt.skills.skill_manager import SkillManager
from kitt.scheduling.service import PersistentWakeScheduler
from kitt.surfaces.service import SurfaceService
from kitt.backend_ir.service import BackendService
from kitt.tools.approval import ApprovalManager
from kitt.tools.policy_engine import PolicyEngine
from kitt.tools.registry import ToolRegistry

if TYPE_CHECKING:
    from kitt.dreaming.repository import MemoryRepository
    from kitt.dreaming.scheduler import DreamScheduler
    from kitt.dreaming.service import DreamingService
    from kitt.extensions.manager import ExtensionManager


_REVERSE_PROXY_BACKENDS = {"kitt-reverse-proxy", "kitt-proxy"}


def _profile_identity(profile) -> tuple[str, str, str, str]:
    return (
        str(getattr(profile, "backend", "") or "").strip().lower(),
        str(getattr(profile, "protocol", "") or "").strip().lower(),
        str(getattr(profile, "base_url", "") or "").strip().rstrip("/").lower(),
        str(getattr(profile, "model", "") or "").strip(),
    )


def _is_reverse_proxy_profile(profile) -> bool:
    backend, protocol, _, _ = _profile_identity(profile)
    return backend in _REVERSE_PROXY_BACKENDS or protocol == "kitt-reverse-proxy"


def _build_compaction_summarizer(router: TaskRouter):
    """Build a bounded maintenance summarizer without reusing the execution lane."""
    _, execution_profile = router.resolve_profile_for_task("code-generation")
    execution_identity = _profile_identity(execution_profile)

    def summarize(history: str) -> str:
        fallback = CompactionService._deterministic_summary(history)
        user_prompt = COMPACTION_SUMMARY_USER_TEMPLATE.format(history=history)
        _, profile = router.resolve_profile_for_task("summarize")
        if _profile_identity(profile) == execution_identity or _is_reverse_proxy_profile(profile):
            return fallback

        reserve = max(
            64,
            min(int(getattr(profile, "max_output_tokens", 512) or 512), 1024),
        )
        window = int(getattr(profile, "context_window", 0) or 0)
        required = (
            TokenCounter.count_tokens(COMPACTION_SUMMARY_SYSTEM)
            + TokenCounter.count_tokens(user_prompt)
            + reserve
        )
        if window > 0 and required > window:
            return fallback

        maintenance_profile = replace(
            profile,
            max_output_tokens=reserve,
            temperature=0.0,
            request_timeout_seconds=min(
                45,
                max(1, int(getattr(profile, "request_timeout_seconds", 45) or 45)),
            ),
        )
        try:
            policy = RetryPolicy(
                RetryConfig(
                    max_retries=1,
                    base_delay_ms=250,
                    max_delay_ms=1000,
                    retry_timeouts=False,
                )
            )
            with LLMClient(maintenance_profile, retry_policy=policy) as client:
                result = client.chat(
                    [{"role": "user", "content": user_prompt}],
                    system_prompt=COMPACTION_SUMMARY_SYSTEM,
                    reasoning_effort=None,
                )
            visible = TurnProcessor._without_thinking(result).strip()
            if visible:
                return visible
        except Exception:
            return fallback
        return fallback

    return summarize


@dataclass
class KittRuntime:
    """Primary composition root for K.I.T.T. runtime services and lifecycle."""

    config: RuntimeConfig
    database: HistoryDatabase
    history: HistoryService
    artifacts: ArtifactStore
    metrics: MetricsCollector
    policy: PolicyEngine
    approval: ApprovalManager
    repository_index: RepositoryIndex
    context_engine: ContextEngine
    working_set: ConversationWorkingSetStore
    registry: ToolRegistry
    skills: SkillManager
    harness: HarnessService
    goals: GoalService
    queue: InputQueueService
    children: ChildAgentManager
    compaction: CompactionService
    session_tree: SessionTreeRepository
    events: EventBus
    processor: TurnProcessor
    memory: MemoryManager
    autonomy_store: AutonomyStore
    egress_policy: EgressPolicy
    sensitive_scanner: SensitiveDataScanner
    path_policy: PathPolicy
    network_policy: NetworkPolicy
    memory_repo: Optional[MemoryRepository] = None
    dream_service: Optional[DreamingService] = None
    dream_scheduler: Optional[DreamScheduler] = None
    goal_scheduler: Optional[GoalScheduler] = None
    extensions: Optional[ExtensionManager] = None
    native: Optional[Any] = None
    surface_service: Optional[Any] = None
    backend_service: Optional[Any] = None
    event_ledger: Optional[Any] = None
    run_coordinator: Optional[Any] = None
    workspace_snapshots: Optional[Any] = None
    refiner: Optional[Any] = None
    wake_scheduler: Optional[Any] = None
    provider_pool: Optional[Any] = None
    rpc: Optional[Any] = None

    def __post_init__(self):
        self._closed = False
        self._closing = False
        self._started = False
        self._close_lock = threading.RLock()
        self._lifecycle_loop: Optional[asyncio.AbstractEventLoop] = None
        self._dream_client: Optional[LLMClient] = None
        self.agent_registry = None

    @classmethod
    def build(
        cls, root_dir: str, config: Optional[RuntimeConfig] = None, state_root_dir: Optional[str] = None
    ) -> KittRuntime:
        from kitt.history.repository import canonical_workspace_path

        config = config or RuntimeConfig.from_env()
        canonical_root = canonical_workspace_path(root_dir)
        state_root = canonical_workspace_path(state_root_dir) if state_root_dir else canonical_root
        ephemeral = config.ephemeral
        in_memory = not config.history_enabled
        persistence_enabled = not ephemeral
        database = HistoryDatabase(state_root, in_memory=in_memory)

        session_tree = SessionTreeRepository(database)
        history_repo = HistoryRepository(database)
        identity = resolve_workspace_identity(database, state_root)
        history = HistoryService(
            state_root,
            db=database,
            repo=history_repo,
            tree=session_tree,
            enabled=config.history_enabled,
            identity=identity,
            persistence_enabled=persistence_enabled,
        )

        autonomy_store = AutonomyStore(
            state_root, persistence_enabled=persistence_enabled
        )
        approval = ApprovalManager(
            db=database,
            ttl_seconds=config.approval_ttl_seconds,
            workspace_id=identity.id,
        )
        policy = PolicyEngine(
            canonical_root,
            autonomy=autonomy_store.get(),
            approval_manager=approval,
        )

        repository_index = RepositoryIndex(
            canonical_root,
            in_memory=in_memory,
            max_files=config.max_index_files,
            max_file_bytes=config.max_index_file_bytes,
            max_total_bytes=config.max_index_bytes,
        )
        context_engine = ContextEngine(
            repository_index=repository_index,
            persistence_enabled=persistence_enabled,
        )
        working_set = ConversationWorkingSetStore(
            state_root, persistence_enabled=persistence_enabled
        )

        registry = ToolRegistry(canonical_root, context_engine=context_engine)
        registry.workspace_id = identity.id
        registry.policy = policy
        registry.approval_manager = approval
        registry.runtime_config = config

        skills = SkillManager(
            canonical_root, persistence_enabled=persistence_enabled, requirements_config=vars(config)
        )
        skills.executable_enabled = config.executable_skills_enabled

        artifacts = ArtifactStore(
            state_root,
            database,
            inline_limit=config.artifact_inline_limit,
            max_artifact_bytes=config.max_artifact_bytes,
            page_bytes=config.artifact_page_bytes,
            ephemeral=ephemeral,
        )
        metrics = MetricsCollector(history.repo)
        registry.metrics_collector = metrics
        harness = HarnessService(HarnessRepository(database))
        refiner = HarnessRefiner(harness.repo)
        goals = GoalService(database)
        queue = InputQueueService(InputQueueRepository(database))
        task_router = TaskRouter(root_dir=canonical_root)
        from kitt.evidence.ledger import EventLedger
        event_ledger = EventLedger(database)
        compaction = CompactionService(
            database,
            session_tree,
            summarizer=_build_compaction_summarizer(task_router),
            keep_recent=config.compaction_keep_recent,
            artifact_store=artifacts,
            workspace_id=identity.id,
            event_ledger=event_ledger,
        )
        events = EventBus()
        surface_service = SurfaceService(
            event_callback=lambda name, payload: events.publish(name, payload)
        )
        backend_service = BackendService()

        from kitt.metrics.prime import PrimeMetrics

        prime_metrics = PrimeMetrics(state_root)
        events.subscribe("MetricsRecorded", lambda name, payload: metrics.record(payload))
        events.subscribe("*", prime_metrics.observe)
        registry.event_bus = events

        children = ChildAgentManager(
            canonical_root,
            ChildRepository(database),
            artifacts,
            state_root_dir=state_root,
            max_children=config.max_children,
            max_depth=config.max_child_depth,
            workspace_id=identity.id,
            max_worker_seconds=config.child_timeout_seconds,
            event_callback=lambda name, payload: events.publish(name, payload),
            allow_peer_agent_messages=config.peer_agent_messages_enabled,
            enabled=config.retained_agents_enabled,
        )

        memory_client = KittMemoryClient()
        memory = MemoryManager(
            state_root,
            persistence_enabled=persistence_enabled,
            workspace_id=identity.id,
            shared_client=memory_client,
        )

        # KITT-owned clean-room native subsystem. Native Rust is optional at runtime;
        # the Python fallback preserves behavior on unsupported platforms.
        from kitt.native.runtime import NativeSubsystem
        native = NativeSubsystem.build(
            execution_root=canonical_root,
            state_root=state_root,
            db=database,
            workspace_id=identity.id,
            memory_manager=memory,
        )
        memory = native.memory
        children.attach_coordinator(native.coordinator)
        harness.attach_coordinator(native.coordinator)
        registry.native_engine = native.engine
        registry.output_optimizer = native.output
        registry.coordinator = native.coordinator

        registry.attach_services(
            artifacts=artifacts,
            queue_service=queue,
            goal_service=goals,
            child_manager=children,
            harness_service=harness,
            memory_service=memory,
            skill_manager=skills,
            surface_service=surface_service,
            backend_service=backend_service,
            db=database,
        )

        egress_policy = EgressPolicy(
            mode=getattr(config, "privacy_mode", "hybrid_redacted")
        )
        sensitive_scanner = SensitiveDataScanner()
        path_policy = PathPolicy(canonical_root)
        network_policy = NetworkPolicy()

        processor = build_turn_processor(
            canonical_root,
            history_service=history,
            registry=registry,
            metrics_collector=metrics,
            harness_service=harness,
            compaction_service=compaction,
            memory_service=memory,
            skill_manager=skills,
            context_engine=context_engine,
            working_set=working_set,
            event_callback=lambda name, payload: events.publish(name, payload),
            config=config,
            enable_context_summary=True,
        )
        processor.repository_index = repository_index
        processor.artifact_store = artifacts
        processor.egress_policy = egress_policy
        processor.sensitive_scanner = sensitive_scanner
        processor.path_policy = path_policy
        processor.network_policy = network_policy
        processor.child_manager = children

        from kitt.core.resource_coordinator import ResourceCoordinator
        from kitt.core.run_coordinator import RunCoordinator
        from kitt.core.workspace_snapshot import WorkspaceSnapshotService

        run_coordinator = RunCoordinator(
            event_ledger,
            workspace_coordinator=native.coordinator,
        )
        resource_coordinator = ResourceCoordinator(native.coordinator)
        workspace_snapshots = WorkspaceSnapshotService(
            canonical_root,
            workspace_id=identity.id,
            artifact_store=artifacts,
            ledger=event_ledger,
        )
        from kitt.runtime.process_lifecycle import ManagedProcessManager

        registry.process_manager = ManagedProcessManager(
            registry.process_runner,
            registry,
            workspace_id=identity.id,
            ledger=event_ledger,
            max_event_bytes=config.process_output_bytes,
        )
        processor.event_ledger = event_ledger
        processor.run_coordinator = run_coordinator
        processor.resource_coordinator = resource_coordinator
        processor.workspace_snapshot_service = workspace_snapshots
        registry.workspace_snapshot_service = workspace_snapshots
        processor.execution_budgets = {}
        processor.execution_budget_snapshots = {}
        processor.child_budget_leases = {}

        registry.path_policy = path_policy
        registry.attach_processor(processor)

        # Durable event/evidence projection is installed at the existing
        # processor/registry seam. It adds replay and validation without a
        # second workflow engine or model-facing API.
        from kitt.core.agent_runtime import (
            install_agent_engineering,
            reserve_child_budget,
            settle_child_budget,
        )
        install_agent_engineering(processor, registry)
        children.attach_budget_controller(
            allocator=lambda turn_id, child_id, token_cap: reserve_child_budget(
                processor,
                turn_id,
                child_id,
                token_cap,
            ),
            settler=lambda child_id, tokens_used=0, calls_used=0, cost_used=0.0, tools_used=0: settle_child_budget(
                processor,
                child_id,
                tokens_used,
                calls_used,
                cost_used,
                tools_used,
            ),
        )

        runtime_holder = {}
        from kitt.goals.executor import GoalStepExecutor

        goal_scheduler = GoalScheduler(
            db=database,
            goal_service=goals,
            runtime_step_executor=GoalStepExecutor(lambda: runtime_holder["runtime"]),
            token_budget_enforced=lambda: not processor._provider_manages_tokens(),
            event_callback=lambda name, payload: events.publish(name, payload),
        )
        wake_scheduler = PersistentWakeScheduler(
            database,
            lambda conversation_id, prompt, metadata: (
                queue.follow_up(conversation_id, prompt),
                events.publish(
                    "ScheduledWakeQueued",
                    {**metadata, "conversation_id": conversation_id},
                ),
            ),
            event_callback=lambda name, payload: events.publish(name, payload),
            workspace_id=identity.id,
        )
        registry.wake_scheduler = wake_scheduler
        registry.harness_refiner = refiner
        provider_pool = ProviderCircuitPool(config.provider_park_seconds)
        if config.provider_failover_enabled:
            processor.provider_client_factory = lambda primary: provider_pool.wrap(
                primary,
                [
                    profile
                    for profile in processor.router.config.profiles.values()
                    if _profile_identity(profile) != _profile_identity(primary)
                ],
            )

        runtime = cls(
            config,
            database,
            history,
            artifacts,
            metrics,
            policy,
            approval,
            repository_index,
            context_engine,
            working_set,
            registry,
            skills,
            harness,
            goals,
            queue,
            children,
            compaction,
            session_tree,
            events,
            processor,
            memory,
            autonomy_store,
            egress_policy,
            sensitive_scanner,
            path_policy,
            network_policy,
            goal_scheduler=goal_scheduler,
            native=native,
            surface_service=surface_service,
            backend_service=backend_service,
            event_ledger=event_ledger,
            run_coordinator=run_coordinator,
            workspace_snapshots=workspace_snapshots,
            refiner=refiner,
            wake_scheduler=wake_scheduler,
            provider_pool=provider_pool,
        )
        from kitt.runtime.conversation_runtime import ConversationRuntimeRegistry

        runtime_holder["runtime"] = runtime
        registry.runtime_config = config
        runtime.prime_metrics = prime_metrics
        runtime.conversation_runtimes = ConversationRuntimeRegistry(
            canonical_root,
            identity.id,
            database,
            ledger=event_ledger,
        )
        processor.conversation_runtimes = runtime.conversation_runtimes
        registry.conversation_runtimes = runtime.conversation_runtimes
        wake_scheduler.set_maintenance(runtime.conversation_runtimes.hibernate_idle)
        from kitt.runtime.rpc import RuntimeRPC
        runtime.rpc = RuntimeRPC(runtime)
        return runtime

    def initialize_extensions(self) -> None:
        """Construct extensions at the explicit async lifecycle boundary."""
        with self._close_lock:
            if self._closed or self._closing:
                raise RuntimeError("Cannot initialize extensions on a closed KittRuntime")
            if self.extensions is not None:
                return
            from kitt.extensions.manager import ExtensionManager
            from kitt.agents.registry import AgentRegistry

            extensions = ExtensionManager(
                workspace_root=str(self.registry.root_path),
                event_bus=self.events,
                tool_registry=self.registry,
            )
            agents = AgentRegistry(extensions)
            self.extensions = extensions
            self.agent_registry = agents
            self.children.agent_registry = agents
            self.registry.agent_registry = agents

    def initialize_dreaming(self) -> None:
        """Compose the optional maintenance subsystem only on explicit use."""
        with self._close_lock:
            if self._closed or self._closing:
                raise RuntimeError("Cannot initialize dreaming on a closed KittRuntime")
            if self.dream_service is not None or not self.config.dream_enabled:
                return
            from kitt.dreaming.repository import MemoryRepository
            from kitt.dreaming.scheduler import DreamScheduler
            from kitt.dreaming.service import DreamingService

            repo = self.memory_repo or MemoryRepository(client=self.memory.client)
            _, profile = self.processor.router.resolve_profile_for_task("context-gather")
            client = LLMClient(profile)
            try:
                service = DreamingService(
                    db=self.database,
                    memory_repo=repo,
                    history_repo=self.history.repo,
                    session_tree=self.session_tree,
                    root_dir=str(self.history.workspace.canonical_root),
                    llm_client=client,
                    egress_policy=self.egress_policy,
                    event_callback=self.events.publish,
                )

                def is_idle() -> bool:
                    active = self.history.get_active_read_only()
                    conversation_id = active["id"] if active else ""
                    queued = self.queue.repo.pending(conversation_id) if conversation_id else ()
                    return not (
                        self.processor.pending_actions or queued or self.approval.list_pending()
                    )

                scheduler = DreamScheduler(
                    dream_service=service,
                    memory_repo=repo,
                    db=self.database,
                    config=self.config,
                    idle_checker=is_idle,
                    workspace_id_getter=lambda: self.workspace_id,
                )
            except BaseException:
                client.close()
                raise
            self.memory_repo = repo
            self._dream_client = client
            self.dream_service = service
            self.dream_scheduler = scheduler

    async def start(self) -> None:
        """Start async-owned runtime services exactly once."""
        with self._close_lock:
            if self._closed:
                raise RuntimeError("Cannot start a closed KittRuntime")
            if self._closing:
                raise RuntimeError("Cannot start KittRuntime while it is closing")
            if self._started:
                return
            self._lifecycle_loop = asyncio.get_running_loop()

        if self.config.frontend_only:
            # UI facade only: database/history/config objects remain available,
            # but daemon is the sole owner of schedulers, extensions and tools.
            with self._close_lock:
                self._started = True
            return

        started_goal_scheduler = False
        started_wake_scheduler = False
        try:
            self.initialize_extensions()
            if self.extensions is not None:
                await self.extensions.start()
            try:
                from kitt.runtime.operations import OPERATION_SPECS
                manifests = (
                    self.extensions.plugins.list_manifests()
                    if self.extensions is not None
                    else []
                )
                installed_skills = (
                    self.skills.list_skills()
                    if self.skills is not None
                    else []
                )
                active_skills = (
                    self.skills.get_active_skills()
                    if self.skills is not None
                    else []
                )
                active_skill_set = set(active_skills)
                loaded_plugin_ids = {
                    str(getattr(instance.manifest, "name", ""))
                    for instance in (
                        self.extensions.plugins.list()
                        if self.extensions is not None
                        else []
                    )
                    if str(getattr(instance.manifest, "name", ""))
                }
                mcp_servers = (
                    self.extensions.mcp.list_servers()
                    if self.extensions is not None
                    else []
                )
                runtime_facts = {
                    "runtime_operations": sorted(OPERATION_SPECS),
                    "plugins": sorted(
                        str(getattr(manifest, "name", ""))
                        for manifest in manifests
                        if str(getattr(manifest, "name", ""))
                    ),
                    "loaded_plugins": sorted(loaded_plugin_ids),
                    "active_skills": sorted(active_skills),
                    "mcp_servers": sorted(
                        str(getattr(server, "server_id", ""))
                        for server in mcp_servers
                        if str(getattr(server, "server_id", ""))
                    ),
                }
                snapshot = self.harness.capture_snapshot(
                    self.workspace_id,
                    runtime_facts=runtime_facts,
                )

                components = [
                    {
                        "kind": "runtime-operation",
                        "id": operation,
                        "source": "safe-runtime",
                        "revision": "1",
                        "state": "materialized",
                    }
                    for operation in runtime_facts["runtime_operations"]
                ]
                components.extend(
                    {
                        "kind": "plugin",
                        "id": str(getattr(manifest, "name", "")),
                        "source": "plugin-registry",
                        "revision": str(getattr(manifest, "version", "") or ""),
                        "state": (
                            "materialized"
                            if str(getattr(manifest, "name", "")) in loaded_plugin_ids
                            else "requested"
                            if self.extensions.plugins.is_enabled(
                                str(getattr(manifest, "name", "")),
                                manifest,
                            )
                            else "disabled"
                        ),
                    }
                    for manifest in manifests
                    if str(getattr(manifest, "name", ""))
                )
                components.extend(
                    {
                        "kind": "skill",
                        "id": str(getattr(skill, "name", "")),
                        "source": str(getattr(skill, "source", "") or ""),
                        "revision": str(getattr(skill, "version", "") or ""),
                        "state": "active"
                        if str(getattr(skill, "name", "")) in active_skill_set
                        else "inactive",
                    }
                    for skill in installed_skills
                    if str(getattr(skill, "name", ""))
                )
                components.extend(
                    {
                        "kind": "mcp-server",
                        "id": str(getattr(server, "server_id", "")),
                        "source": "mcp",
                        "revision": "",
                        "state": str(
                            self.extensions.mcp.get_server_status(
                                str(getattr(server, "server_id", ""))
                            )
                        ),
                    }
                    for server in mcp_servers
                    if str(getattr(server, "server_id", ""))
                )
                component_snapshot = self.harness.capture_components(
                    self.workspace_id,
                    components,
                )
                preset = self.harness.ensure_preset(
                    self.workspace_id,
                    "runtime-default",
                    {
                        "harness_snapshot_id": snapshot["id"],
                        "component_snapshot_id": component_snapshot["id"],
                        "runtime": runtime_facts,
                        "policies": {
                            "retained_agents_enabled": bool(
                                self.config.retained_agents_enabled
                            ),
                            "executable_skills_enabled": bool(
                                self.config.executable_skills_enabled
                            ),
                        },
                    },
                    activate=True,
                )

                receipts = [
                    {
                        "component_kind": "runtime-operation",
                        "component_id": operation,
                        "requested": True,
                        "resolved": True,
                        "materialized": True,
                        "mechanism": "safe-runtime",
                    }
                    for operation in runtime_facts["runtime_operations"]
                ]
                receipts.extend(
                    {
                        "component_kind": "plugin",
                        "component_id": item["id"],
                        "requested": item["state"] in {"requested", "materialized"},
                        "resolved": True,
                        "materialized": item["state"] == "materialized",
                        "mechanism": "plugin-registry",
                        "detail": {"revision": item["revision"]},
                    }
                    for item in components
                    if item["kind"] == "plugin"
                )
                receipts.extend(
                    {
                        "component_kind": "skill",
                        "component_id": item["id"],
                        "requested": item["state"] == "active",
                        "resolved": True,
                        "materialized": item["state"] == "active",
                        "mechanism": "skill-manager",
                        "detail": {"revision": item["revision"]},
                    }
                    for item in components
                    if item["kind"] == "skill"
                )
                receipts.append(
                    {
                        "component_kind": "preset",
                        "component_id": preset.id,
                        "requested": True,
                        "resolved": True,
                        "materialized": True,
                        "mechanism": "harness-preset",
                        "detail": {
                            "revision": preset.revision,
                            "content_hash": preset.content_hash,
                        },
                    }
                )
                self.harness.record_materializations(
                    snapshot["id"],
                    receipts,
                )
            except Exception:
                # Runtime evidence is diagnostic and must never prevent startup.
                pass
            if self.config.scheduler_enabled and self.goal_scheduler is not None:
                self.goal_scheduler.start(interval_seconds=1.0)
                started_goal_scheduler = True
            if self.config.wake_scheduler_enabled and self.wake_scheduler is not None:
                self.wake_scheduler.start()
                started_wake_scheduler = True
            with self._close_lock:
                self._started = True
        except Exception as startup_exc:
            errors = []
            if started_wake_scheduler and self.wake_scheduler is not None:
                try:
                    self.wake_scheduler.stop()
                except Exception as exc:
                    errors.append(f"wake_scheduler: {exc}")
            if started_goal_scheduler and self.goal_scheduler is not None:
                try:
                    self.goal_scheduler.stop()
                except Exception as exc:
                    errors.append(f"goal_scheduler: {exc}")
            if self.extensions is not None:
                try:
                    await self.extensions.stop()
                except Exception as exc:
                    errors.append(f"extensions: {exc}")
            with self._close_lock:
                self._started = False
                self._lifecycle_loop = None
            if errors:
                raise RuntimeError("; ".join(errors)) from startup_exc
            raise

    @property
    def workspace_id(self) -> str:
        return self.history.workspace_id

    @property
    def canonical_root(self):
        return self.history.workspace.canonical_root

    def snapshot(self):
        from kitt.core.runtime_snapshot import RuntimeSnapshot

        active_conversation = self.history.get_active_read_only()
        conversation_id = active_conversation["id"] if active_conversation else ""
        pending = len(self.processor.pending_actions)
        queued = len(self.queue.repo.pending(conversation_id)) if conversation_id else 0
        active_goal = self.goals.active(conversation_id) if conversation_id else None
        return RuntimeSnapshot(
            workspace_id=self.workspace_id,
            active_conversation_id=conversation_id,
            pending_actions=pending,
            queued_inputs=queued,
            active_goal_id=active_goal.id if active_goal else "",
        )

    async def aclose(self) -> None:
        """Thread-safe, idempotent shutdown of every owned resource."""
        with self._close_lock:
            if self._closed:
                return
            if self._closing:
                return
            current_loop = asyncio.get_running_loop()
            if self._lifecycle_loop is not None and self._lifecycle_loop is not current_loop:
                raise RuntimeError(
                    "KittRuntime.aclose() must run on same event loop used for start()."
                )
            self._closing = True
            self._closed = True
            self._started = False

        errors = []
        for name, close_async, close_sync in (
            (
                "memory_lifecycle",
                None,
                getattr(
                    getattr(self.processor, "turn_journal", None),
                    "end_sessions",
                    None,
                ),
            ),
            ("wake_scheduler", None, getattr(self.wake_scheduler, "stop", None)),
            ("goal_scheduler", None, getattr(self.goal_scheduler, "stop", None)),
            ("dream_scheduler", None, getattr(self.dream_scheduler, "close", None)),
            ("dream_client", None, getattr(self._dream_client, "close", None)),
            ("extensions", getattr(self.extensions, "stop", None), None),
            ("children", None, getattr(self.children, "close", None)),
            ("run_coordinator", None, getattr(self.run_coordinator, "close", None)),
            ("registry", None, getattr(self.registry, "close", None)),
            ("compaction", None, getattr(self.compaction, "close", None)),
            ("processor", None, getattr(self.processor, "close", None)),
            ("metrics", None, getattr(self.metrics, "close", None)),
            ("artifacts", None, getattr(self.artifacts, "close", None)),
            ("events", None, getattr(self.events, "close", None)),
            (
                "repository_index",
                None,
                getattr(self.repository_index, "close", None),
            ),
            ("database", None, getattr(self.database, "close", None)),
        ):
            try:
                if close_async is not None:
                    await close_async()
                elif close_sync is not None:
                    close_sync()
            except Exception as exc:
                errors.append(f"{name}: {exc}")

        with self._close_lock:
            self._closing = False
            self._lifecycle_loop = None
        if errors:
            raise RuntimeError("Runtime shutdown errors: " + "; ".join(errors))

    def _close_sync_fallback(self) -> None:
        with self._close_lock:
            if self._closed or self._closing:
                return
            self._closing = True
            self._closed = True
            self._started = False

        errors = []
        for name, close_sync in (
            (
                "memory_lifecycle",
                getattr(
                    getattr(self.processor, "turn_journal", None),
                    "end_sessions",
                    None,
                ),
            ),
            ("wake_scheduler", getattr(self.wake_scheduler, "stop", None)),
            ("goal_scheduler", getattr(self.goal_scheduler, "stop", None)),
            ("dream_scheduler", getattr(self.dream_scheduler, "close", None)),
            ("dream_client", getattr(self._dream_client, "close", None)),
            ("children", getattr(self.children, "close", None)),
            ("run_coordinator", getattr(self.run_coordinator, "close", None)),
            ("registry", getattr(self.registry, "close", None)),
            ("compaction", getattr(self.compaction, "close", None)),
            ("processor", getattr(self.processor, "close", None)),
            ("metrics", getattr(self.metrics, "close", None)),
            ("artifacts", getattr(self.artifacts, "close", None)),
            ("events", getattr(self.events, "close", None)),
            ("repository_index", getattr(self.repository_index, "close", None)),
            ("database", getattr(self.database, "close", None)),
        ):
            try:
                if close_sync is not None:
                    close_sync()
            except Exception as exc:
                errors.append(f"{name}: {exc}")

        with self._close_lock:
            self._closing = False
            self._lifecycle_loop = None
        if errors:
            raise RuntimeError("Runtime shutdown errors: " + "; ".join(errors))

    def close(self):
        """Synchronous compatibility wrapper for runtime shutdown."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            if self._started:
                raise RuntimeError(
                    "KittRuntime.close() cannot run inside an active event loop; await aclose()."
                )
            self._close_sync_fallback()
            return
        asyncio.run(self.aclose())

    async def aswitch_workspace(self, new_root: str) -> KittRuntime:
        """Build the new runtime before closing the current runtime."""
        new_runtime = KittRuntime.build(new_root, config=self.config)
        try:
            await new_runtime.start()
        except Exception:
            await new_runtime.aclose()
            raise
        await self.aclose()
        return new_runtime

    def switch_workspace(self, new_root: str) -> KittRuntime:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        if loop is not None and loop.is_running():
            raise RuntimeError(
                "KittRuntime.switch_workspace() cannot run inside active event loop; await aswitch_workspace()."
            )
        return asyncio.run(self.aswitch_workspace(new_root))

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    async def __aenter__(self):
        await self.start()
        return self

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        await self.aclose()
