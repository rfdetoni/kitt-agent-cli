# KITT TUI Architecture

## Purpose

The TUI is a retained, low-overhead presentation layer for the KITT control plane. It does not own execution policy, repository intelligence, context selection, provider routing or turn persistence. Those contracts remain in `KittRuntime`, `TurnEventBridge` and their existing services.

The refactor in Agent CLI 0.70.0 replaces the former monolithic UI implementation with single-responsibility modules while preserving internal KITT ecosystem contracts.

## Responsibility map

| Module | Responsibility |
| --- | --- |
| `kitt/interface/tui/app.py` | Lifecycle/orchestration, state ownership and thin compatibility wrappers |
| `kitt/interface/tui/controls.py` | Stable Buffer/Control construction and completion wiring |
| `kitt/interface/tui/layout.py` | Retained container tree and five logical modal surfaces |
| `kitt/interface/tui/scroll.py` | Central scroll registry and isolated wheel routing |
| `kitt/interface/tui/mouse.py` | Mouse event routing and semantic action activation |
| `kitt/interface/tui/interaction.py` | Local-cell hit regions, hover/press state and hit testing |
| `kitt/interface/tui/keymap.py` | Shortcut metadata/source of truth for discoverable actions |
| `kitt/interface/tui/keybindings.py` | prompt_toolkit binding installation and contextual bindings |
| `kitt/interface/tui/render/core.py` | Home, header, transcript, sidebar, status and toast projections |
| `kitt/interface/tui/render/overlays.py` | Modal/context projection functions |
| `kitt/interface/tui/command_dispatcher.py` | Slash-command dispatch |
| `kitt/interface/tui/model_service.py` | Model/profile application and discovery |
| `kitt/interface/tui/model_picker_state.py` | Model/role selection state and model badges |
| `kitt/interface/tui/provider_picker_state.py` | Provider protocol-template selection |
| `kitt/interface/tui/provider_catalog_state.py` | Provider ordering, favorites and custom-provider CRUD |
| `kitt/interface/tui/provider_popup_state.py` | Provider-popup navigation and mouse row mapping |
| `kitt/interface/tui/provider_flow.py` | Provider setup/authentication workflow |
| `kitt/interface/tui/navigation.py` | Palette/sidebar/context navigation actions |
| `kitt/interface/tui/runtime_actions.py` | UI-facing runtime/tool/workspace/approval actions |
| `kitt/interface/tui/reverse_proxy_panel.py` | Reverse-proxy control-center projection and user actions |
| `kitt/reverse_proxy/client.py` | Typed resident HTTP control client with bounded CLI bootstrap/fallback |

No extracted module introduces another application owner. `ModelSetupModel` is a compatibility facade composed from small selection behaviors; each behavior has one reason to change.

## Scroll invariant

Every potentially scrollable surface is registered in `ui.scrollable_windows`. A wheel event is bound to the window under the pointer and cannot mutate the vertical scroll of another registered window. Virtualized selectors advance their selected index through the same router.

Plain `FormattedTextControl` surfaces receive a synthetic cursor anchored to the requested scroll row. This prevents prompt_toolkit's cursor-visibility algorithm from resetting `Window.vertical_scroll` to row zero on the next render. The prompt still keeps its own buffer cursor and the transcript keeps its tail-follow cursor; neither is overwritten.

The prompt no longer delegates wheel events to the transcript. This is enforced by `tests/test_tui_scroll_routing.py`.

## Mouse policy

Mouse interaction is enabled by default for interactive overlays, but terminal mouse reporting stays disabled on the main transcript so native text selection/copy works without a mode switch. `F10` or `/mouse` can disable TUI mouse handling entirely when native selection is desired inside overlays too. The status bar exposes the configured mouse state permanently.

### OpenTUI-inspired interaction model

Agent CLI 0.72 adopts the interaction principles that fit the existing retained prompt_toolkit architecture without porting OpenTUI's renderer, Zig runtime or flexbox layer. Agent CLI 0.72.3 additionally requires actionable text controls to expose hover feedback without changing their cell geometry.

- `InteractionMap` is a lightweight local-cell hit grid rebuilt by the render function for each interactive surface.
- Visible rows and buttons register semantic action ids rather than embedding business logic in mouse handlers.
- Hover updates the same selected-index state used by keyboard navigation.
- Mouse down records the pressed target **without changing selection**; this keeps virtualized geometry stable until mouse up.
- Mouse up previews and activates only when it resolves to the same semantic target, avoiding both accidental drag-release activation and click loss caused by rerendered lists.
- Clicking a surface restores focus to that surface before activation.
- Action activation calls the same controller methods used by keybindings, keeping keyboard and mouse behavior equivalent.
- The interaction registry stores only visible hit regions, so memory and dispatch cost remain bounded by the rendered viewport.

This design is inspired by OpenTUI's rendered-cell hit testing, one-focused-renderable model and mouse/keyboard parity, but is independently implemented in Python and adds no OpenTUI dependency.

## Modal architecture

The physical layout uses exactly five retained `Float` surfaces rather than one Float per task:

1. approval/security modal;
2. command palette;
3. model/provider wizard;
4. contextual panel;
5. toast/notice.

Prompt completion remains one of the five implementation Floats. Responsive sidebar and notices are inline retained containers, so they add no modal surface.

The model wizard keeps model selection, provider selection/addition, endpoint setup and authentication inside one retained modal surface. The contextual panel hosts conversation picker, timeline, diff, agents, autonomy, KITT Reverse Proxy and help; Left/Right switches tabs without allocating a new overlay frame.

## Keyboard discovery

`Ctrl+P` is the main discovery mechanism. Direct `Ctrl+X` chords are restricted to the frequent actions New Conversation, Sidebar and Agents. F4, F10 and F12 remain dedicated mode/mouse/model controls. Command Palette labels are derived from `KeyMap` when a command has a direct shortcut.

Context-specific keys are captured into the same runtime key map so active bindings cannot become invisible to introspection, while only intentional user-facing shortcuts are shown as global help.

## Performance invariants

- Controls and Windows are constructed once and retained.
- Rendering is functional over existing state; invalidation never rebuilds controls.
- Context-tab switching mutates the active overlay frame in place instead of pushing/popping a new frame.
- Scroll dispatch is O(1) to the target control; it does not scan panels.
- No animation task is created when animation is disabled or the terminal is dumb; idle/home rendering does not continuously invalidate the screen.
- Blocking work stays on the existing bounded UI executor rather than the render/event loop.
- TUI construction performs no reverse-proxy network probe; provider availability is resolved lazily on use.
- The bounded UI executor uses two workers, sufficient for interactive blocking calls without reserving a wider pool.
- The refactor adds no runtime dependency.

## Compatibility

The TUI preserves method-level contracts consumed by KITT runtime/bridge/command modules through thin `KittUIApp` wrappers. No protocol, daemon, native, assistant-runtime, memory or reverse-proxy interface changed in 0.70.0, so sibling KITT repositories do not require a compatibility bump for this UI-only change.


## Architectural regression guards

`tests/test_tui_architecture_boundaries.py` makes the structural limits executable:

- `KittUIApp` stays at or below 500 source lines;
- `layout.py` stays at or below five physical `Float` surfaces;
- global `Ctrl+X` chords stay capped at three;
- model/provider selection behaviors stay below 200 lines each.

These are guardrails, not style metrics: crossing one means a new responsibility should be extracted rather than appended to an existing owner.


## Retained-text hygiene — Agent CLI 0.72.2

Modal projections that return plain strings are sanitized before they enter prompt_toolkit. Raw CSI/ANSI escape sequences are never used as styling inside retained controls; prompt_toolkit style classes remain the renderer-owned styling mechanism. This prevents artifacts such as `^[`, `^[[0m` and other escape bytes from appearing as modal content.

The Reverse Proxy context tab is part of the same retained contextual Float. `/reverse-proxy` opens that surface first, displays a loading state, and only then performs the control-plane snapshot refresh so subprocess latency cannot make the command appear inert.


## Hover geometry invariant — Agent CLI 0.72.3

Hover feedback must never change the start column or visible width of a registered hit region. Reverse Proxy text actions therefore use same-length label transformations for hover state. This keeps the semantic target stable across repaint and preserves the press/release invariant.

## Performance lifecycle — Agent CLI 0.73.0

The retained renderer remains capped at the existing redraw cadence, but stable transcript blocks now keep cached formatted fragments. Cache keys include the fields that affect projection and are replaced in place as streaming blocks change, so long transcripts no longer redo formatting work for every unchanged block.

The local `TurnEventBridge` remains backed by a bounded thread-safe queue, but its async consumer is event-driven. Producer threads wake the owning asyncio loop with `call_soon_threadsafe`; there is no 10 ms empty-queue polling loop. This keeps cancellation, backpressure and generation guards intact while reducing idle CPU during long provider waits.

## Transcript virtualization — Agent CLI 0.74.0

The transcript keeps its existing retained state and 500-block production retention cap, but rendering no longer requires projecting the entire retained list. Normal follow-tail operation renders a bounded recent block window. Scrolling upward expands that window in bounded chunks; Ctrl+Home requests the complete retained view and End returns to the compact tail window.

Stable formatted fragments remain cached per monotonic block id. Cache pruning is amortized instead of scanning every retained block on every frame. The renderer therefore scales with the visible/expanded window rather than historical session length during normal operation.

