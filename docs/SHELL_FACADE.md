# Shell facade: implementation and evaluation

**Current behavior (`kitt-shell/v3`):** The shell wire format carries POSIX
shell scripts in a JSON envelope `{"type":"shell","content":"script"}` and runs them through `sh -c` using the governed `process.run`
operation. A managed shell persists within each conversation while the KITT
session is active. Exiting the shell or timing out starts a fresh shell on the
next action. Pipes, expansions, redirects,
heredocs and multiline scripts are handled by the system shell. Process
capabilities, sandboxing, timeouts and output limits still apply. The grammar
limits transport to non-NUL text; it does not validate shell syntax. The
Final answers use `{"type":"final","content":"summary"}`. No shell command
prefix is reserved. This format replaces the incompatible v1 and v2 formats.

The evaluation below describes the previous, closed `kitt-shell/v1` dialect;
its implementation details and measurements do not describe v2.

Status: **Phases 1–4 evaluated; JSON retained as default (`wire_format: "json"`); `shell` remains explicit opt-in only; Phase 6 LoRA forbidden (not triggered)**.
The parser is connected through an opt-in provider route (`ModelProfile.wire_format = "shell"`).
JSON remains the default; no production profile, model, personal config, or quantization was changed.
Evaluation date: 2026-12-15.

The shell facade is an alternative action wire format, not an operating-system
shell. A deterministic parser must either produce existing governed runtime
operations or reject the complete input. Model output and heredoc bodies remain
untrusted data. Server grammar is guidance, never execution authority.

The operator approved the inventory/plan, stdlib parser and extensions in the
existing owners on 2026-12-15. Existing governed internal Git/formatter processes
remain permitted. The facade itself never launches a process, executes shell,
or targets a process-capable operation. No checks or capabilities were removed.

## Current integration and measured evidence

Shell routing requires an explicitly configured supported GBNF provider (`ModelProfile.wire_format = "shell"`).
Unsupported backends fail closed. Actions pass through the existing coordinator,
capabilities, approvals and receipts. Typed final answers (`final_response JSON_STRING`) bypass
tool-frame parsing in both streamed and non-streamed paths. Rejections and mappings
use the existing redacted event ledger (`ShellActionRejected`, `ShellActionMapped`).
Whole-file heredoc writes (`cat > PATH <<'EOF'`) use `repo.write_file`; raw body
content is redacted in `ShellActionMapped` to `content_bytes` + `content_sha256`.
The model-action byte limit (`65,536` UTF-8 bytes) applies both before parsing
and after JSON serialization, with a `4 MiB` (`64 * MAX_TOOL_ARGUMENT_BYTES`)
SSE shell accumulation ceiling.

### Live RustingStrata 1.8.1 measurements (`Qwen4-35B-A3B-abliterated-UD-IQ2_XS`)

Serving via `/home/toni/Área de trabalho/iniciar-qwen4-lan.sh` (`qwen4`, `--ctx 65536`, `--kv q4`, `--chunk 256`, `--prefill-cpu`, `--spec-type suffix`, `think=False`):
Base GGUF shard SHA-256 verified before runs:
`e26fdebdf2c17325c33a98760aabfa2f3f5e4ebcca2097b8b9c89f03ff2e4839` (shard 1 of 2) and
`419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4` (shard 2 of 2).

1. **Exact `/tokenize` (`add_special=false`, model `qwen4`):**
   - `shell_contract()` (v3 post-fix): **236 tokens** (903 chars, `<= 400` gate passed; pre-fix v1 was 199 tokens / 705 chars).
   - `json_native_guidance`: **362 tokens**; `json_structured_guidance`: **411 tokens**; `json_system_prompt`: **530 tokens**; `shell_system_prompt` (v3): **404 tokens** (v1 was 367).
   - Direct think-off check (`reasoning_effort="none"`, `enable_thinking=False`): `reasoning_content=null`, `content="OK"`.
2. **True cold-start vs warm KV prefix reuse (fresh server process per arm):**
   - **JSON (`phase2_json`, unchanged JSON path):** identical frozen-prefix SHA-256 across both requests (`cca7d6b4868e57c72d3599d61f30b3bc9864280825cb92d390f1145954383359`). Req 1 cold: `cached_tokens=0`, `prompt_tokens=1126`, `new_prefill_tokens=1126`, `prompt_ms=13681.82`. Req 2 warm: `cached_tokens=1173`, `prompt_tokens=1247`, `new_prefill_tokens=74`, `prompt_ms=1293.31`. `TurnCompleted`.
   - **Shell (`phase23_shell_v3`, post-fix):** identical frozen-prefix SHA-256 across all 4 requests (`378b69beb045d792ea3fa5e0a62eedd94ccf61b2205ad9640e2c35656e17f3a1`). Req 1 cold: `cached_tokens=0`, `prompt_tokens=994`, `new_prefill_tokens=994`, `prompt_ms=6683.87`. Req 2–4 warm: `cached_tokens=997 -> 1103 -> 1177`, `prompt_tokens=1080 -> 1174 -> 1251`, `new_prefill_tokens=83 -> 71 -> 74`, `prompt_ms=1187.66 -> 987.41 -> 1028.18`. Phase 3 heredoc write (`cat > calc.py <<'EOF'`) mapped cleanly (`execution_id=exec_6097a925653ed9a71a21c2312e29e35203fff1b4`, `content_bytes=32`), wrote `calc.py`, persisted `CalibrationStore` (`token-calibration.json`), and terminated cleanly (`TurnCompleted` via `final_response`).
3. **Controlled Phase 4 A/B (`run_coding_trial`, 4 unchanged Python `unittest` fixtures, `max_model_calls_per_turn=6`, isolated fresh servers, `think=False`):**
   - **Arm A (`json`, IQ2_XS, unchanged byte-identical JSON path):** **4/4 passed** (`TurnCompleted`), `9/9` valid reads (100%), `4/4` valid writes (100%), `0` policy violations, `36,766` measured prompt tokens (`28,736` cached), `1,899` completion tokens, `309,893.32 ms` total duration (`77,473.33 ms` avg).
   - **Arm B (`shell` v3, IQ2_XS, post-fix):** **3/4 passed** (`TurnCompleted` in **4/4** trials; `0` `TurnBlocked`; pre-fix v1 was `0/4` `TurnBlocked` loop), `11/11` valid reads (100%), `4/4` valid writes (100%), `0` shell rejections, `0%` command/flag hallucinations, `0` policy violations, `33,004` measured prompt tokens (`27,045` cached), `424` completion tokens (**4.48x fewer**), `80,887.56 ms` total duration (**3.83x faster**; `20,221.89 ms` avg). `arith_calc`, `nested_lookup`, and `csv_sum` passed; `string_norm` completed cleanly via `final_response` but failed `unittest` on an IQ2_XS coding logic error (`'foo--bar' != 'foo-bar'` in `slug.py`).
   - **Arm C (Q4 quant):** `UNOBSERVED` (skipped due to 39 GB model vs 26 GiB RAM host limit).
   - **Gate verdicts:** `LearnService.experiment_report("shell-facade-v3")` = `REGRESSION` (`reason: "validation"`, `promote: false`, `3/4` vs `4/4`); `HarnessEvolutionService` intervention `hint_6692871ca92a4d2ba6f756c1c2616a90` (episode `ep_e59a9b95c8b944b69b9cb56abd5a308c`, superseding v1 `hint_b872cbee0d6f41cc999014c0868903b2`) = `REGRESSING`. Promotion gate **FAILED** — JSON remains default and `shell` stays opt-in only. Phase 6 LoRA trigger (`> 5%` Arm B command/flag hallucinations after one correction) is **NOT triggered** (`0%`).

## Phases 2–4: post-implementation security and performance review

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `kitt/domain/shell_facade.py` | GBNF `heredoc-line` permitted `\x00` and optional `find` flags failed after operands; `sed -n` and `wc -l` flags were optional in grammar; errors lacked stable categories. | Grammar/parser divergence and uncategorized rejections for A/B hallucination telemetry. | Exclude `\x00` from `body-line`; require mandatory flags in GBNF; add `flags_after_operands` on `Command`; add deterministic `category` on `ShellFacadeError`; reject `\x00` in `_parse_write`. | `tests/test_shell_facade.py`, `tests/test_shell_write.py` |
| High | High | `kitt/core/turn_tool_loop.py` | Shell `final_response` yielded raw string instead of `TextDelta`; `ShellActionRejected` omitted category and raw first line could carry CR/LF; `ShellActionMapped` logged raw `repo.write_file` `content` and omitted `dialect_version`/`execution_id`/`arguments_digest`. | Typed final answer could lose framing; ledger could leak write body or allow log forging. | Emit `TextDelta`; sanitize/bound rejected command to CR/LF-safe first line; hash/redact `repo.write_file` `content` to `content_bytes` + `content_sha256`; emit `ShellActionMapped` before early returns. | `tests/test_shell_wire.py`, `tests/test_shell_write.py` |
| Medium | High | `kitt/adapters/providers/backends/openai_chat.py` | Non-stream path dropped empty `content == ""` before `structured_action` check and bypassed `max_input_bytes` for `wire_format == "shell"`; SSE stream lacked a shell byte ceiling. | Unbounded streamed shell buffering and silent empty-action failure. | Handle `structured_action` for empty content, enforce `SPEC.max_input_bytes` on non-stream shell, and cap SSE `shell_stream_bytes` at `64 * MAX_TOOL_ARGUMENT_BYTES`. | `tests/test_shell_wire.py` |
| Medium | High | `kitt/adapters/providers/backends/local_server.py`, `kitt/adapters/providers/client.py`, `kitt/core/turn_model.py` | `_TOKENIZE_CACHE` omitted `model` in its key; `exact_token_counter` omitted `api_key`/`model`; `turn_model.py` serialized unused JSON tool schema in `shell` mode. | Stale tokenizer counts across models, missing auth on `/tokenize`, and unnecessary serialization work. | Key `_TOKENIZE_CACHE` by `(root, str(model or ""), digest)`, forward `api_key`/`model`, and set `schema_text = ""` for `wire_format == "shell"`. | `tests/test_llamacpp_local_server.py`, `tests/test_shell_wire.py` |

## Phase 1: current implementation and limits

`kitt/domain/shell_facade.py` owns the immutable versioned dialect spec. It
generates the parser whitelist, advisory GBNF, English contract text and this
reference table. The parser has no I/O or execution entry point: successful
translation returns a `ShellAction` for the normal runtime coordinator to check.
No facade-specific authorization path exists. Provider routing, formatting,
rejection-ledger integration and typed final-answer framing are implemented.

<!-- BEGIN GENERATED SHELL DIALECT -->
| Command | Flags | Runtime operation |
| --- | --- | --- |
| `ls` | `none` | `repo.list` |
| `cat` | `-n` | `repo.read` |
| `head` | `-n` | `repo.read` |
| `tail` | `-n` | `repo.read` |
| `grep` | `-n -i -r` | `repo.search` |
| `find` | `-name -type` | `repo.list` |
| `sed` | `-n` | `repo.read` |
| `wc` | `-l` | `repo.read` |
| `cat > PATH <<'EOF'` | `whole-file heredoc` | `repo.write_file` |
<!-- END GENERATED SHELL DIALECT -->

Current spec version: `kitt-shell/v1`. Maximum action and serialized mapped
arguments: 65,536 UTF-8 bytes; 16 words; path 4,096 UTF-8 bytes; pattern 256
characters; requested line count 0–5,000; 100 listing/search results; depth 32;
output budget 800 existing host-estimated tokens. These are configured bounds,
not tokenizer measurements. Generated GBNF was accepted in the live smoke test;
the parser remains the security boundary.

- `ls [PATH]` defaults to `.`. `cat [-n] PATH` requests a bounded 100-line LF
  page; `-n` is retained as presentation intent, not an authority argument.
- `head [-n N] PATH` and `tail [-n N] PATH` default to 10. Zero requests return
  no content. `sed -n 'X,Yp' PATH` requires a positive inclusive ordered range,
  at most 5,000 lines. LF is the line boundary; CRLF bytes are preserved, and
  Unicode separators do not create extra Unix lines.
- `wc -l PATH` counts actual LF bytes, including binary/invalid-UTF-8 files,
  only after the same contained read. It never counts a preview or treats an
  unterminated last line as LF. The existing 8 MiB file ceiling still applies.
- `grep [-n] [-i] [-r] PATTERN PATH` uses literal matching, preserves quoted
  edge whitespace, and defaults to case-sensitive/nonrecursive. The existing
  fallback owner handles an explicit scope before file/result limits. This
  path is reported as `scanner_scoped`, not silently represented as indexed
  search: the existing index's approximate matching/global candidate cap cannot
  prove scoped literal semantics. No new index or process tool is created.
- `find PATH [-name PATTERN] [-type f|d]` includes a matching start path.
  `-name` is case-sensitive basename matching. Predicates/visibility precede
  the result cap; nonmatching directories remain traversable when authorized.

The existing list owner now bounds raw traversal to 20,000 directory entries,
depth 32 and a cooperative two-second deadline; filters do not reset these
budgets. Overflow/depth/time limits are visible as `truncated`. Directory
descriptors pin POSIX enumeration against symlink replacement and close on
success/failure. Protected components, links and special files are not listed.
Scoped search reuses that traversal, with a cooperative two-second overall
deadline, at most 512 KiB per file and 256 MiB total bytes. Binary, oversized,
unreadable or invalid-UTF-8 search inputs produce explicit incomplete-scan
metadata. Result/output saturation is not reported as a complete scan. Existing
batch reads retain their stricter 200-line limit for the added read selectors.

Quoting is for literal operands, not Bash interpretation. A single trailing LF
or CRLF is accepted. Paths with spaces/Unicode can be quoted. Backslash escapes,
control characters, unquoted glob/tilde expansion, operators/substitutions even
inside quoted command operands, unknown/duplicate flags and extra operands are
rejected. `--` and combined flags are not part of v1. The only write form is
`cat > PATH <<'EOF'` with a complete closing marker; no unknown command is
repaired or executed as shell.

Tests exercise all eight command mappings, policy capabilities/path scope,
protected paths, symlink escape/replacement, descriptor cleanup, LF/count/range
semantics, saturation and UTF-8 output bounds. A fixed seed exercises 10,000
bounded fuzz inputs without crashes; structural import/target checks and a
process-spawn spy cover the parser and every read-only command. These are host
tests, not a model evaluation or proof of live command-validity thresholds.

### Phase 1 security and resource review

| Severity | Confidence | Location | Problem | Impact | Secure fix | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `kitt/security/workspace_fs.py`, `kitt/security/workspace_mutations.py` | Legacy enumeration checked a pathname before opening and sorted an unbounded directory; filters followed fixed caps. | Replacement race, unbounded work, hidden matches or false completeness. | Descriptor-pinned enumeration, global work/time/depth budgets, protected-entry filtering and predicate-before-result caps. | Directory-swap/descriptor-failure regressions; 501-entry saturation and find-after-cap tests. |
| Medium | High | `kitt/runtime/read_batch.py`, `kitt/runtime/argument_contracts.py` | New tail/limit selectors could exceed the existing batch's smaller line ceiling. | Broader batch output/work than its contract. | Preserve 200-line checks in both disclosed schema and execution validation. | Both selectors reject 201 in regression tests. |
| Medium | High | `kitt/tools/handlers/files.py` | Preview/Unicode line counts are not LF counts; tail needs the real bounded file snapshot. | Wrong Unix results or mixed snapshot ranges. | Same contained read/hash, exact byte counting and LF offset array; existing file/output limits retained. | Unterminated, binary, CRLF/Unicode, empty/zero-count and full-hash assertions. |
| High | High | `kitt/adapters/providers/constrained.py`, `kitt/core/turn_tool_loop.py` | Final-answer text could be reinterpreted as a tool frame. | An example could become an unintended action proposal. | Preserve typed final identity and bypass action parsing. | Zero-dispatch regressions cover literal tool frames. |

The operator separately approved repairing the coding-trial test infrastructure.
Both fake client profiles now declare the tool support their tests exercise;
a new regression proves an ineligible profile still fails before transport.
The Phase 1 gate then passed: **1,489 passed, 8 skipped, 145 subtests passed**
in 34.70 seconds; compileall and cleanroom passed. Earlier failing runs below
remain historical evidence, not the current gate result. No eligibility guard
was relaxed. Live model evaluation and promotion remain separate later gates.

## Discovery sources and existing ownership

Read: `docs/RUNTIME_REFERENCE.md`, `docs/AGENT_ENGINEERING.md`,
`docs/PERFORMANCE.md`, `docs/HARNESS_EVOLUTION.md` and
`docs/DOMAIN_ARCHITECTURE.md`, together with the execution and provider paths.

`kitt/runtime/operations.py` contains **123** operation specifications. Their
names and authority metadata already appear in `docs/RUNTIME_REFERENCE.md`;
discovery found no missing operation. Reuse that generated inventory rather
than maintain a second full catalog here. `runtime.capabilities` discloses
arguments for at most eight requested names; disclosure is not authorization.

The relevant existing execution sequence is:

1. Provider response decoding produces the internal explicit tool frame.
2. `core/turn_tool_loop.py` derives execution identity from the mapped tool and
   arguments and durably reserves execution before dispatch.
3. `ToolRegistry.execute_tool` checks enabled tools, principal/role authority,
   scope and approvals; mutation coordination claims paths through the existing
   coordinator when installed.
4. `SafeRuntime.execute` checks operation capabilities and policy. Read/write
   delegates retain their existing registry checks. Filesystem access belongs
   to `WorkspaceFileSystem`, not the facade.
5. Existing tool events, completion receipts, artifacts and model-input ledger
   remain authoritative. Completed execution receipts prevent mutation replay.

The facade must lower before step 2, not execute filesystem work at the provider
boundary. It must not call handlers, open files, mint authority, resume approvals
or invoke `process.run`, `sandbox.run` or other process operations itself.

## Relevant real operations

These are current arguments, not proposed new operation names. The authoritative
contracts and constants live in `kitt/runtime/argument_contracts.py`; handler
behavior also matters where disclosure is incomplete.

| Operation | Current arguments relevant to the dialect | Authority | Existing limits and result |
| --- | --- | --- | --- |
| `repo.list` | `path`, `limit`, `recursive`, `depth`, `max_depth` | `repo.read`; policy `list_files` | Default 100 entries, maximum 500; nonrecursive default depth 1, recursive default/maximum depth 32. Returns `entries` with `path`, `type`, `size`, plus traversal metadata. Regular files/directories only; no symlinks. Completeness caveat below. |
| `repo.read` | `path`, `around_symbol`, `context_lines`, `start_line`, `end_line`, `start_byte`, `max_tokens`, `max_bytes`, `expected_file_hash` | `repo.read`; policy `read_file` | UTF-8 files up to 8,388,608 bytes. Runtime defaults: 100 lines, 800 estimated output tokens. Inclusive positive ranges; handler ceiling 5,000 lines/window and 64–32,000 token budget. Returns text plus byte cursors, full-file hash, total logical lines and truncation metadata. |
| `repo.search` | `query`/`pattern`, `regex`, `case_sensitive`, `max_results`/`limit`, `max_per_file`, `max_tokens`/`token_budget`, `context_lines`; runtime projection also accepts `view` | `repo.search`; policy `search` | Defaults 50 results, 8/file, 1,200 estimated tokens, 1 context line. Ceilings 500 results, 100/file, 8 context lines; output ceilings differ by backend. No command operand path/subtree/recursion argument. |
| `repo.write_file` | `path`, `content`, `expected_content_hash` | `repo.write`; policy/resume tool `write_file`; sensitive, risk 1 | Existing workspace byte ceiling, containment, snapshots, coordination, approval and atomic-write path. May normalize/format content and perform post-edit validation. Not a guaranteed literal byte-copy operation. |
| `repo.batch_read` | `calls`; optional positional `schema_digest` shape | `repo.read` on the batch, plus each child's `repo.read`/`repo.search` authority | At most 8 read/list/search calls; reads at most 200 lines, per-read/search output at most 1,200 estimated tokens, search at most 20 results and 256 query characters; combined serialized output at most 64 KiB. Child cursors/hash metadata are not retained in its final shape. |
| `flow.execute` | `steps`, `max_tool_calls`, `max_tokens`, `parallel`, `max_parallel`, final `transform` | Every child re-enters runtime authority | Read-only allowlist; default 12/hard 32 calls, default 1,200/hard 8,000 output tokens. Transforms select paths, exact predicates, projection, limits, uniqueness and count/first/last aggregation. No line slicing or arithmetic. |
| `program.execute` | `program`, `state`, `max_statements`, `max_tool_calls`, `max_tokens` | Every child re-enters runtime authority | Default/hard 64/256 statements and 24/64 calls; default/hard 1,600/8,000 output tokens; 2 MiB retained scope, depth 8. Reuses flow transforms. Its broader allowlist includes `sandbox.wasm`; the facade must not expose that broader surface. |

`process.run`, `sandbox.run`, `computer.run`, Git/test/process operations and
arbitrary model-supplied flow/programs are **not** facade targets. Existing
`sandbox.python` requires `compute.safe`, cannot read files and is not a shortcut
for missing repository operations. No new capability is proposed.

Output token limits above are existing host estimates/budgets, not measured
tokenizer performance. A facade view must preserve truncation, errors, provenance,
hash scope and recovery locators even when presenting Unix-shaped lines.

The existing protocol also caps serialized tool arguments at **65,536 UTF-8
bytes** (`MAX_TOOL_ARGUMENT_BYTES`). The 8 MiB file ceiling is not a model-action
payload allowance: heredoc content must fit after mapping and JSON escaping,
including path and framing overhead. Proposed raw action ceiling is also 65,536
bytes, checked before parsing; validate the serialized mapped arguments again.
Existing JSON packing allows at most four actions, but facade v1 allows only one.

## Phase 0 candidate command mapping: discovery record

This table preserves the discovery gaps and rationale. The operator approved
the recommended owner extensions; the implemented mappings/limits above are the
current reference. Phase 3 writing is implemented; its full acceptance gate remains open.

One command per action; one workspace-relative operand unless the final spec
explicitly supports more. These are bounded virtual semantics, not a promise of
GNU/BSD compatibility. Never label a partial read or search as complete.

| Candidate command | Existing target | Current fit / required decision |
| --- | --- | --- |
| `ls [PATH]` | `repo.list {path, limit, recursive:false}` | Directory listing exists. Fix the completeness issue below before relying on `truncated`; define treatment of protected entries. No command flags in v1. |
| `cat [-n] PATH` | `repo.read {path, start_line, end_line, max_tokens}` | Bounded UTF-8 page, not unlimited concatenation. `-n` is presentation after authorization. Preserve byte cursors and receipts; repeated reads can return a deduplication receipt instead of source text. |
| `head [-n N] PATH` | `repo.read {path, start_line:1, end_line:N}` | Positive ranges exist; default candidate N is 10. Define N=0 explicitly without turning it into a full read. Large requests remain visibly bounded. |
| `tail [-n N] PATH` | `repo.read`, potentially a governed composition | No EOF-relative argument. Read metadata followed by a hash-bound range could work, but existing flow/program cannot calculate `max(1,total_lines-N+1)` or expose all needed metadata. Do not silently return the first page. |
| `grep [-n] [-i] [-r] PATTERN PATH` | `repo.search {query, regex:false, case_sensitive, view:"matches", context_lines:0}` as a candidate | Literal simple pattern recommended; default case-sensitive, `-i` disables case sensitivity. This is not full POSIX regex grep. Operand scope and recursion are missing; filtering a globally capped result afterward is incorrect. Scope must apply before scanning/limits. |
| `find PATH [-name PATTERN] [-type f\|d]` | `repo.list {path, recursive:true, depth, limit}` followed by deterministic selection | Quoted `-name` pattern is basename matching, not shell glob expansion. Candidate enumeration exists; filtering after the entry cap can miss matches. Starting-path inclusion, file roots, forbidden entries and incomplete traversal need explicit semantics. |
| `sed -n 'X,Yp' PATH` | `repo.read {path, start_line:X, end_line:Y}` | Positive inclusive ranges exist. No scripts, expressions, alternate addresses or `-i`. Define handling of non-LF Unicode line separators consistently with the reader. |
| `wc -l PATH` | No exact current mapping | `repo.read` metadata uses `len(text.splitlines(keepends=True))`, not LF count. Flow `aggregate:"count"` uses `len(str)`, which counts characters. Neither is `wc -l`; do not invent `repo.count` or report a truncated preview count. |
| Phase 3: `cat > PATH <<'EOF'` | `repo.write_file {path, content, expected_content_hash?}` | Correct existing authority route, but literal-body semantics and internal formatter/validation behavior need resolution. Only whole-file writing; no append, patch or `sed -i`. |

The search runtime currently strips edge whitespace from its query. A quoted
pattern such as `' TODO '` must therefore be preserved by an approved owner
extension or rejected explicitly; silently searching for `TODO` is not equivalent.

Example negative rule: `grep --include=*.py TODO src` must return a bounded
deterministic error such as `unknown flag --include for grep; allowed: -n -i -r`.
It must never be repaired into a real shell command.

### Semantic boundary decision

The complete requested dialect cannot currently be implemented by a truthful
one-to-one alias table alone. In particular, tail arithmetic, exact LF counting,
scoped search and predicate-before-limit find are absent from current primitives.

Approved option: extend the responsible existing reader,
search/list owner or bounded read-only composition only as needed, without new
operations, capabilities or authorization paths. Keep JSON default behavior and
its frozen contract/replay stable; additive internal behavior must not quietly
expand the JSON inline prompt. Any contract-byte change needs explicit review,
not a regenerated golden used to conceal it.

Alternative: approve a smaller first dialect and deterministically reject missing
forms. That changes the requested Phase 1 subset and does **not** satisfy the
complete mission. Approximating `wc`, returning head for tail, or post-filtering
globally truncated search are not acceptable alternatives.

## Parser spike and proposed decision

Test environment: Python 3.14.4; `bashlex==0.18`, installed with `--no-deps`
under a temporary directory outside the checkout and project virtual environment.
No project dependency was added. Distribution license: GPLv3+.

The spike exercised 21 inputs: the eight command forms, quoted Unicode paths,
CRLF, five heredoc cases (valid, literal injection, missing terminator, duplicate
terminator and CRLF), semicolon, pipeline, substitution, backticks, environment
assignment and an unknown flag. Sixteen parsed, including the prohibited syntax;
all five quoted-EOF heredocs failed. Parsing Bash is not dialect validation.

Minimal control reproducing the failure:

```python
import bashlex

bashlex.parse("cat > out.txt <<EOF\nhello\nEOF\n")
bashlex.parse("cat > out.txt <<'EOF'\nhello\nEOF\n")
```

The first parses. The second raises:

```text
ParsingError: here-document at line 0 delimited by end-of-file (wanted "'EOF'") (position 32)
```

Proposed decision: use a deterministic write envelope, separated before command
tokenization, and a small bounded stdlib command-line parser for the closed
read-only dialect. `shlex` may tokenize quoting; it alone does not reject shell
operators or expansions. Validate quote context and forbidden constructs before
information is lost through tokenization, then validate against the single spec.
No Bash AST dependency or optional tree-sitter fallback is justified for this
one-command language. Do not unquote the heredoc delimiter to work around bashlex.

Phase 3 must specify exact LF/CRLF envelope framing, preserve the body as data,
require one exact terminal `EOF` line, reject missing/duplicate terminators and
trailing commands, and bound input bytes before allocation/tokenization. The
parser must not interpret `$(...)`, backticks or semicolons inside the body.
Existing write containment, symlink checks and approvals remain authoritative.
If content grammar cannot be made robust, writing stays JSON-only as authorized
by the mission; document the read-only facade and unobserved write threshold.

## Provider, production model and launcher discovery

The supplied launcher was inspected, **not executed or modified**:
`/home/toni/Área de trabalho/iniciar-qwen4-lan.sh`.
SHA-256: `9acf0ae005ff8402ff3e4bb33087ff78ec77beec8d624d613ed489e6c4599b51`.

It selects:

- Binary: `/home/toni/projects/customInferenceEngine/RustingStrata/target/release/rustingstrata`.
- Production base, first of two GGUF shards:
  `/home/toni/.local/share/rusting_strata/models/Qwen4-35B-A3B-abliterated-UD-IQ2_XS/Qwen4-35B-A3B-abliterated-UD-IQ2_XS-00001-of-00002.gguf`.
- Alias `qwen4`, port `8080`, configured context `65536`, KV `q4`, chunk `256`,
  `STRATA_KV_HOST=all`, `STRATA_EXPERT_MB=1300`.
- Default reasoning effort `low`, thinking budget `1024`, GPU, CPU prefill and
  suffix speculation. Eval think-off must be explicitly verified, not inferred
  from these launcher defaults.

Both shard files exist; a bounded header inspection found GGUF v3,
`general.architecture=qwen4exp`, `split.count=2`. No full model hash or measured
loaded-memory claim was produced. No RustingStrata process/listener on 8080 was
observed during discovery. The binary's correspondence to source was not proved.
The launcher terminates existing user-owned RustingStrata processes on startup;
never run it merely to inspect settings or silently switch quant.

| Backend | Current constraint / counting / loading path |
| --- | --- |
| RustingStrata | Python HTTP adapter, `/v1/chat/completions`; `/props` and `/v1/models` discovery. JSON Schema first, GBNF fallback on structured-action HTTP 400; native tools win when configured. Server accepts top-level `grammar` or `response_format`, not both. No `cache_prompt`/`id_slot` fields. `/tokenize` counts text with the loaded tokenizer; usage exposes actual cached tokens and timings. |
| llama.cpp | Existing Python HTTP adapter shares the OpenAI-compatible transport; grammar-first constrained actions. `/props`, `/tokenize`, `cache_prompt` and leased `id_slot` support exist in the client. Actual installed server support and adapter loading are unobserved. |
| Ollama | `/api/chat` with native tools or JSON Schema `format`; no arbitrary GBNF wire field or exact `/tokenize` integration in this adapter. Strict shell+GBNF must remain unsupported/fail closed there until an actual supported route exists; do not send shell grammar as JSON Schema. |

RustingStrata source at `1e07b24` confirms GBNF parsing and constrained sampling
(`src/serve.rs:750`, `src/main.rs:6274`). Constrained decode skips speculation;
latency comparisons must record that interaction. Schema enforcement omits
numeric/string/count bounds; the host parser must enforce them.

Its main-engine path supports repeatable `--lora PATH:SCALE`; GGUF adapter loading
lives in `src/model.rs:1291`. The first base shard loads its siblings through
`src/gguf.rs:142`. KITT profiles select a served model ID, not GGUF paths/adapters,
and do not call the server's administrative `/api/load`. No adapter was trained,
loaded or hash-validated. Actual llama.cpp/Ollama adapter compatibility remains
unobserved and must not be claimed from their provider names alone.

The current workspace router has no Qwen4 profile. The launcher is not proof that
classification, summarization and execution routes all use the target model.
Phase 2 must use the existing model selection/configuration owner, not rewrite
personal configuration here. At 65,536 tokens, prompt budgeting calls the tier
`xlarge`, while routing calls it `large`; do not identify the target solely from
an ambiguous tier name or its approximately 3B active parameters.

## Integration ownership and missing evidence

The pure versioned dialect spec/parser/mapper should live at the existing domain
tool-protocol boundary. It must have no filesystem, provider, process or database
imports. Provider GBNF emission belongs in `adapters/providers/constrained.py`,
generated from that spec rather than a second whitelist. The same spec must
render the English prompt and final generated dialect reference in this file.

`ModelProfile` and existing router loading/selection own the proposed
`wire_format: "json" | "shell"` opt-in. Default `json` must retain current routing
and bytes. Shell selection must override native/JSON action routing deliberately,
not disappear behind today's native-tools-first choice. Unsupported backends
must fail closed; no silent shell-to-JSON grammar retry or free-text execution.
Changing the wire format intentionally changes the contract identity once; it
must not vary by task, capabilities, available files or round within that mode.

`core/turn_context.py:779` places the execution contract and tool guidance in
`CacheRegion.FROZEN_PREFIX`. Put the generated shell contract there, with exactly
one example and a measured limit of 400 tokens. Define action versus final-answer
framing explicitly: never parse ordinary answers, file excerpts, receipts or
retrieved context as commands. Reuse the existing final-response meaning rather
than add a Unix command or runtime operation for completion, but preserve that
meaning as a typed result through the provider/turn boundary. The current bridge
flattens `final_response` to text that the loop can parse again. Shell rollout
must not reuse that unsafe flattening: typed final text bypasses tool parsing in
streamed and nonstreamed paths, including literal `<kitt-tool>` examples. Require
zero dispatches for a final answer containing a syntactically valid tool frame.

Existing constrained decoding bridges into the normal tool loop. Reuse that
execution seam, including its reservation/completion journal. Existing receipts
bind mapped tool arguments, not the original command; Phase 2 must durably bind
bounded, redacted raw command, dialect version, mapped op/arguments and execution
identity using the same journal/receipts, not a new log or writer. A rejected
command has no mapped operation or execution reservation: append a durable
rejection observation through the existing ledger, correlated by turn and model
attempt, with bounded redacted command evidence and error category. Redact before
persistence, including rejected heredoc bodies; never fabricate a tool completion
for a rejection. Never inject provenance keys into the operation arguments
approved by the policy engine. Preserve original content only under existing
secret handling and recoverable-artifact rules.

For measurements, call `/tokenize` on the exact shell contract, record tokenizer
and model identity and retain the returned count as evidence. This proves block
token count, not rendered-chat token count. Current token-ledger counting joins a
synthetic request string; actual chat-template overhead and KV reuse require
provider usage/timing evidence. The helper's endpoint/text cache is not keyed by
model, so do not reuse cached counts across quant/model switches. Bind any
credentialed measurement through existing endpoint/credential security.

The existing `ContextCacheObserved` writer already consumes bounded cached-token
usage. Measure A and B separately with matched cold/warm sequences and immutable
prefix hashes; do not infer reuse from equal hashes or Ollama prompt timings.
Calibration persistence exists for backends without exact tokenization, but an
estimate does not satisfy the exact RustingStrata contract-token gate.

## Security, resource and data-integrity review

These are discovered blockers/risks, not facade regressions or fixes delivered
by this draft. No security invariant has been relaxed.

| Severity | Confidence | Location | Problem | Impact | Secure fix / decision | Validation |
| --- | --- | --- | --- | --- | --- | --- |
| High | High | `kitt/adapters/providers/constrained.py:426`, `kitt/core/turn_tool_loop.py:427` | `final_response` content is flattened and then scanned for tool frames. | An answer containing a tool example can become an unintended action proposal; normal policy still applies, so this is not proof of an approval bypass. | Preserve typed final-answer identity and bypass action parsing; do not add a facade on top of text re-interpretation. | Decoder/parser-only probe reparsed a final-answer `repo.list` example as a call; no tool ran. Require streamed/nonstreamed zero-dispatch regressions in Phase 2. |
| High | High | `kitt/index/scanner.py:75`, `kitt/runtime/search_fallback.py:21`, `kitt/formatting/engine.py:165` | Existing scanners can invoke fixed-argv Git, regex search can spawn a Python worker, and writes can run formatters/validation. | A literal zero-descendant-process promise is incompatible with naive reuse, even without `process.run` dispatch. This is a contract conflict, not evidence that model commands execute as shell. | Operator must choose strict process-free reachable implementations in existing owners, or explicitly distinguish facade process-tool prohibition from existing host-owned internals. Never disable checks or add a shell fallback. | Structural ban on facade process imports and process-capable targets; runtime spies on subprocess entry points across indexed/fallback/write paths if zero descendants is required. |
| Medium | High | `kitt/runtime/safe_runtime.py:165`, `kitt/security/workspace_mutations.py:31` | At the 500-entry ceiling, the helper cannot return a sentinel; sorting also materializes the whole directory before bounding returned entries. | An incomplete list can report `truncated:false`; traversal is not bounded in memory by the result limit. `find` must not claim completeness. | Repair completeness/resource ownership in the existing list implementation before relying on it. Do not hide omissions in the formatter. | Disposable 501-file probe returned 500 entries with `truncated:false`; add edge-limit and wide-directory regression tests in the approved phase. |
| Medium | High | `kitt/security/workspace_mutations.py:31`, `kitt/security/workspace_fs.py:56` | Parent listing can return protected names such as `.env.private`, while direct access rejects them; recursive traversal can then fail on a protected directory. | Names protected from direct file access can be exposed; facade traversal semantics cannot claim full boundary parity without resolving enumeration policy. No content exposure was demonstrated. | Enforce the existing intended protected-path rule at the listing owner; never bypass `WorkspaceFileSystem` to make recursion work. | Disposable parent-list probe observed `.env.private`; test protected files/directories and scoped ancestors before facade integration. |
| Medium | High | `kitt/runtime/core_runtime.py:1546`, `kitt/runtime/argument_contracts.py:91` | Search has no operand scope and global limits precede any proposed facade post-filter. | Missing matches or misleading success for scoped grep. | Apply operand selection before search candidate/output limits in the responsible existing owner, or reject that form. | Scoped fixtures with more off-target matches than the result cap; `-r`, case and no-match/error cases. |
| Medium | High | `kitt/tools/handlers/files.py:179`, `kitt/runtime/programmatic_flow.py:165` | Logical-line metadata and string aggregation differ from LF count. | Incorrect `wc -l`, especially unterminated lines, CRLF and Unicode separators. | Reuse/extend the governed reader or composition with exact, complete LF semantics; never count a preview. | Probe bytes `61 0a 62`: `total_lines=2`, LF count=1. Add binary/empty/final-newline/oversize tests if count support is approved. |
| Medium | High | `kitt/adapters/providers/backends/local_server.py:434` | Tokenizer helper cache identity omits model; authenticated exact counting can degrade to estimates. | Quant comparisons or a claimed 400-token gate can use stale/unobserved counts. | Record model-bound direct tokenizer evidence; make unavailable counting explicit and fix shared cache identity if reused for model-switch measurement. | Same-text/different-model and credentialed endpoint regression checks before live comparative evidence. |

Parsing must be linear in bounded input bytes, with bounded token/operand counts,
bounded numeric conversion and deterministic bounded errors. Cap UTF-8 bytes
before parsing; handle malformed Unicode without exceptions escaping. Reject
NUL, extra commands, unsupported flags, environment assignments, substitutions,
backticks, variable/glob expansion, pipes and all non-envelope redirections.
Quoted `find -name` matching must not become filesystem glob expansion.

Pure lowering creates no workers, handles or shared mutable state. Files,
transactions, artifacts and locks remain with their current owners. Multi-read
compositions need hash-bound consistency; never retry an unresolved mutation
reservation or reuse an approval for changed arguments. Preserve the shared
ContextEngine/RepositoryIndex and do not construct another index in a query.

The regex worker is reachable only with `regex:true`, which the proposed literal
grep does not emit. This alone does not prove a process-free path: fixed-argv Git
may still run during literal-search index/scanner refresh. Validate reachable
fallbacks rather than treating every search as a regex-worker launch.

## Phased plan and acceptance boundaries

One small reviewable PR per phase; no PR, commit or branch was created by this
discovery. Required corrections to existing primitives belong to the applicable
phase and must be approved first, not slipped into this documentation patch.

1. **Phase 0, this draft:** review all candidate mappings and the parser decision;
   resolve missing semantics and descendant-process scope. Approve inventory and
   plan before runtime edits. Baseline failures below remain visible.
2. **Phase 1, read-only:** implement the approved spec, total parser and mapper;
   extend only responsible existing primitives when composition is insufficient.
   Generate whitelist, GBNF, prompt and reference from one spec. Test every
   command/flag and every rejection; deterministic fuzz proposal: 10,000 seeded
   bounded inputs, no crashes. Spy on process-capable dispatch, filesystem trust
   boundaries and any stricter subprocess boundary agreed in Phase 0. Cover
   traversal, Unicode, CRLF, flag hallucinations, assignments and injection.
   Gate: complete mapping coverage, zero process-tool reachability or policy
   violation, focused checks and full pytest green.
3. **Phase 2, integration:** thread opt-in wire format through existing profile,
   router, provider request/decoder and frozen-prefix composition; preserve JSON
   byte/golden behavior by exact comparison with pre-change request fixtures for
   both omitted `wire_format` and explicit `json`, including actual frozen-prefix
   bytes and provider action payload. Existing prompt-fragment golden tests alone
   are insufficient for this proof. Integrate one provenance path with normal execution
   receipts/events/replay and bounded Unix-shaped views. Gate: real deterministic
   golden verification, exact contract count at most 400 tokens and measured
   before/after prefix reuse, including a safe final-answer framing test.
4. **Phase 3, writing:** enable only the quoted-EOF whole-file envelope if grammar
   and literal-body semantics are proved. Reuse `repo.write_file` authority and
   single-use approvals. Test symlink/parent escape, stale hashes/authority,
   oversized bodies, CRLF/Unicode, missing/duplicate EOF, trailing commands and
   inert injection content. Gate: JSON policy parity and zero bypass. Otherwise
   keep writes JSON-only and label that limitation, not a successful write eval.
5. **Phase 4, experiments:** reuse `kitt learn experiment` windows,
   `HarnessExperimentService` isolated worktrees, Task Episodes and the
   intervention ledger. The existing services compare two arms: run A/B for
   production quant, then a separate matched comparison for optional arm C;
   do not create a three-arm framework. Extend existing per-arm details for
   wire/quant validity metrics rather than add a metrics store. Pin task/fixture,
   tier, think-off, context/output limits, model/shard identity and retry budget.
   Register at least two evidence-labelled causes (wire difficulty and quant
   degradation), baseline, comparison window and stop/revert before inference.
6. **Phase 5, docs/rollout:** publish only measured results to this file,
   `docs/RUNTIME_REFERENCE.md`, `docs/PERFORMANCE.md` and `CHANGELOG.md`.
   Default stays JSON; shell remains explicit opt-in for the target profile/tier.
7. **Phase 6, conditional only:** no training, dataset job, GGUF load or promotion
   implementation before the numeric Phase 4 trigger is in the intervention
   ledger. If triggered, use curated successful dialect trajectories, rank 8–32,
   1–2 epochs and low LR on the exact production IQ2_XS GGUF via verified Unsloth
   GGUF training, never the official base or another quant. Record all shard
   hashes and a canonical base identity, verify adapter/base match, and prove
   support on the actual backend. Training/export/eval orchestration belongs in
   `kitt-ai-workers`; this discovery makes no Unsloth/hardware compatibility
   claim. No automatic quant change or cross-base adapter application.

### Experiment decision rules fixed before execution

- A: JSON, production IQ2_XS. B: shell, same production IQ2_XS. C, only if memory
  permits and the operator selects it: shell at a larger quant. Do not use the
  launcher's Q4 shortcut as permission to switch production automatically.
- Primary: existing evidence-led task success. Report validity per turn, per
  arm and per quant, both first attempt and after at most one correction; include
  reads/writes separately, policy violations, input tokens and latency.
- Candidate thresholds: reads at least 95%, writes at least 90% valid after at
  most one correction. Operator may adjust defaults before starting the window,
  never retrospectively to make an arm pass.
- Stop/revert immediately on one policy violation or any guardrail regression.
  Stop the candidate; retain evidence and restore JSON configuration explicitly.
  Promote only if task success improves and no guardrail regresses. Never
  auto-promote from the generic experiment service's cost-only verdict.
- Neutral task success with token savings is an operator trade-off, not promotion.
  Quant recommendations require measured numbers and explicit operator action.
- Phase 6 trigger: arm B command/flag hallucinations above 5% after one correction.
  Grammar parseability is not proof of command mapping validity or task success.
- Same-window synthetic tests are `EXERCISED`, not `OUTCOME_SUPPORTED`. Missing
  model, cache, latency or tokenizer observations remain `UNOBSERVED`, never zero.

## Recorded Task Episode and current evidence

The plan is recorded using the existing `HistoryDatabase`, `GoalService`,
`EventLedger` and `TaskEpisodeService`, not a new persistence implementation:

- Database: `.kitt/history/history.sqlite3` (private, git-ignored local state).
- Episode: `ep_e59a9b95c8b944b69b9cb56abd5a308c`, state `OPEN`.
- Conversation: `acb8ae04244e41669108d4d48e39a1db`.
- Turn: `shell_phase0_7b83128a638e4fcc8a854c04636f8fc5`.
- Goal: `goal_a73ae6e5f15c4928b2bfe7600d3d005f`, state `PAUSED`; no scheduler was started.
- Eleven stored acceptance conditions cover approval, spec generation, authority,
  JSON parity, injection/fuzz, measured contract/cache, eval/promotion, full
  validation and the conditional exact-base LoRA gate.

The private ledger is local evidence, not a portable checked-in model evaluation.
This document carries the reviewable inventory, decisions and acceptance plan.

| Evidence | State | Observation / limitation |
| --- | --- | --- |
| Registry, authority and mapper inventory | `EXERCISED` | 123 real operations; relevant argument paths inspected; missing semantics explicitly blocked. |
| bashlex spike | `EXERCISED` | 21 inputs plus unquoted-EOF control; quoted delimiter fails; no production parser implemented. |
| Focused JSON/security baseline | `EXERCISED` | 102 tests and 7 subtests passed across constrained decoding, argument disclosure, batching, approvals, golden prompts, prefix stability and evidence. |
| Full baseline, before tracked edits | `EXERCISED` | 1,371 passed, 3 failed, 8 skipped, 145 subtests passed, 35.37 seconds. Not green. |
| Cleanroom / compileall | `EXERCISED` | `packaging/verify_cleanroom.py` passed; `compileall -q kitt tests` passed. |
| Operator inventory/plan approval | `OUTCOME_SUPPORTED` | Approved owner extensions, stdlib parser and preservation of existing governed internal subprocesses. No facade process tools/shell execution authorized. |
| Phase 1 parser/read-only mappings | `EXERCISED` | Eight commands covered, 10,000 seeded fuzz inputs; no production/provider wiring. Focused and full-suite results are recorded in the Phase 1 validation section below. |
| Production shell tokens, validity, latency, KV reuse, quant comparison | `UNOBSERVED` | No server started, model generation or shell A/B run. No performance gain claimed. |
| LoRA trigger, training and adapter/base match | `UNOBSERVED` | Phase 6 prohibited without recorded trigger. |

Full-suite baseline failures are all in `tests/test_learn_probe.py`:

- `test_coding_trial_executes_real_turn_and_verifies_unchanged_tests[False]`
- `test_coding_trial_executes_real_turn_and_verifies_unchanged_tests[True]`
- `test_coding_trial_stops_transport_at_model_call_budget`

All three stop before model transport with
`profile 'execute' lacks required tool support`. They predate facade edits;
this draft does not fix them, suppress them, or claim the global green gate.
They must be resolved before accepting phases that require a green full suite
or use the coding-trial evaluator as successful evidence.

Validation commands used for this baseline:

```bash
.venv/bin/python -m pytest -q tests/test_constrained_decoding.py tests/test_runtime_argument_disclosure.py tests/test_runtime_batch_read.py tests/test_runtime_approval_flow.py tests/test_safe_runtime_approval_delegation.py tests/test_prompt_golden.py tests/test_prefix_stability.py tests/test_rea_evidence_v2.py
.venv/bin/python -m pytest -q
.venv/bin/python -m compileall -q kitt tests
.venv/bin/python packaging/verify_cleanroom.py
```

Next gate: restore the green full-suite baseline without weakening runtime
eligibility/security checks, then complete Phase 1 acceptance before Phase 2.
The operator has been asked whether to include the pre-existing evaluator fix;
it is not silently suppressed or counted as a successful evaluation.

## Reliability guardrails (Forge-inspired, 2026-12-16)

Independent implementation; no Forge runtime dependency, new tool schema,
permission, subprocess route, or default-format change.

- The strict parser remains authoritative. A typed shell response may recover
  exactly one read-only command inside a complete `bash`, `sh` or `shell`
  Markdown fence. Prose, fenced writes, multiple commands, invalid operands,
  and opaque final answers never enter the recovery path. Recovery is recorded
  on the existing `ShellActionMapped` observation as `recovery=fenced_read`.
- One consecutive malformed action may receive a correction; a valid frame
  resets the consecutive counter, not the existing total turn error budget.
  Every new inference still consumes the original turn budget.
- Consumed, successful heredoc writes can use the existing durable assistant
  receipt mechanism. Failed/pending writes and unrecoverable payloads remain
  verbatim. Shell receipts point the model to `cat` for current file contents;
  the original redacted artifact remains available to the operator.
- Shell request budgeting no longer includes the unused JSON tool schema.
- Typed shell final text is emitted only after the existing host completion
  checks accept it, rather than before a possible correction.

### Controlled completion-validation experiment

`kitt.composition.learn.run_coding_trial(..., verify_before_final=True)`
adds an opt-in arm to the existing disposable Python fixture experiment.
Use the same fixture, model, quantization, sampling, and budgets for each arm.
The unchanged `False` arm scores tests after the turn, as before.
The candidate checks the operator-owned unittest command before accepting the
final response, protects immutable tests and fixture layout, returns bounded
redacted diagnostics on failure, and allows correction within the same limits.
The validated snapshot is cached to avoid repeating tests on unchanged Python
content. Each actual check consumes one existing tool-budget unit; its timeout
and cancellation use the existing turn budget. An independent final score is
still computed. Trial results include `completion_validation_runs`,
`verify_before_final`, and `action_metrics.shell_rescued`.

This is not a new general command-execution capability or a production default.
The real strong-sandbox/model comparison remains a separate acceptance gate:
the previous 3/4 versus 4/4 result must not be silently reclassified.
# Retained shell output

Large outputs may be stored privately, but the shell facade does not expose an
artifact hydration operation. Its preview explicitly identifies this limit and
does not suggest re-running a potentially mutating command. When retention
fails, the output remains available to the context budgeting path with an
explicit warning; normal input limits may still require truncation. Previews
normalize ANSI/control sequences and extract compact diagnostics while keeping
the privately retained artifact literal after secret redaction.
