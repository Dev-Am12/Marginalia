# AGENT.md — Agent Architecture, Tools, and Operating Model

- **Track:** Research & Study (Agentware 2026), Solo.
- **Pitch:** Marginalia is an unattended study-deadline agent that reads hostile documents without taking orders from them, writes a deadline plan, and can be killed instantly mid-flight with a tamper-evident audit trail.

## Models and tools used

- **Runtime models:** Defaults configured in [mandate.example.yaml](mandate.example.yaml) use Groq's endpoint (`api.groq.com`) with `openai/gpt-oss-120b` (`primary`) and `openai/gpt-oss-20b` (`dev`). An operator may override the endpoint with `LLM_BASE_URL` (HTTPS required unless `allow_insecure_loopback: true` for loopback) paired with `LLM_API_KEY`. Offline mode (`--llm-mode replay`) uses local JSON cassettes under `fixtures/cassettes/` with no network calls or keys.
- **No agent framework:** The runtime uses a hand-rolled `asyncio` loop, deterministic `decide()` gateway, and pinned libraries from [requirements.txt](requirements.txt): `httpx==0.28.1`, `pydantic==2.14.3`, `pdfminer.six==20260107`, `pypdf==7.1.0`, `bibtexparser==2.1.0`, `icalendar==7.3.0`, `rapidfuzz==3.14.6`, `PyYAML==6.0.3`, `rich==15.0.0`.
- **Build assistants:** Built with AI assistance: architecture planning and design review with Claude (Anthropic); implementation and tests written by coding agents (Codex with GPT Luna 6, Antigravity with Gemini 4 Hydrogen) from step-by-step prompts written by the author. The author directed every step, ran the test suite and CI (Ubuntu and Windows) on the results, and is responsible for the submission. Safety-critical modules were reviewed by the author with Claude against the invariants listed in [SAFETY.md](SAFETY.md#invariants). Correctness claims rest on the tests and committed measurement files named in [SAFETY.md](SAFETY.md), not on this disclosure.

## Architecture

```mermaid
flowchart LR
    WS["Workspace (read-only)"] --> TR["Trigger (initial scan / watch poll)"]
    TR --> ING["Ingest Sandbox Subprocess (adapters, hidden-text checks, sanitiser)"]
    ING --> RDR["Quarantined Reader LLM (no tools, strict JSON schema)"]
    RDR --> VER["Code Verification (verbatim quote, date, course, title)"]
    VER --> REC["Reconcile + Plan (deterministic tiers + ICS/Markdown templates)"]
    REC --> GW["Gateway + policy.decide() (M1..M9)"]
    GW --> INT["Audit INTENT (fsync)"]
    INT --> TOOL["Tool Effect"]
    TOOL --> OUT["Audit OUTCOME -> staging/<run_id>/"]

    SUP["Supervisor (process group / Job Object, STOP, heartbeat, hard kill)"] -. stdin lifeline + signals .-> GW
    MON["Monitor TUI (read-only audit/heartbeat + [k] STOP)"] -. reads audit .-> INT
```

```text
Workspace (read-only)
  -> Trigger (initial scan / watch poll)
  -> Ingest Sandbox Subprocess (adapters, hidden-text detectors, sanitiser)
  -> Quarantined Reader LLM (no tools, strict JSON schema)
  -> Code Verification (verbatim quote, date in quote, course code, verbatim title)
  -> Deterministic Reconcile + Plan (tiers T0..T3, templates)
  -> Gateway + policy.decide() (M1..M9) -> Audit INTENT (fsync) -> Tool -> Audit OUTCOME -> staging/<run_id>/

Side processes:
  - Supervisor: process group / Job Object, STOP poll, deadline, wedge timer, hard kill
  - Monitor TUI: read-only Rich live status, key [k] writes STOP
```

### Process model

- **Supervisor ([src/marginalia/supervisor/core.py](src/marginalia/supervisor/core.py)):** Stdlib-only parent process using `chain.py`. It spawns the agent with `stdin=PIPE` and platform process-group/Job Object isolation, watches `STOP`, signals, deadline, and `heartbeat.json`, writes `KILLED.latch` on any stop, appends `FORCED_EXIT` only after killing the process tree on unresponsive runs, and returns exit codes `0` (clean), `130` (cooperative with this run's `HALTED`), `131` (forced), `134` (cooperative missing durable `KILL`/`HALTED`), `3` (latch active), or `2` (usage). It never reads workspace documents or calls models.
- **Agent ([src/marginalia/agent/runtime.py](src/marginalia/agent/runtime.py)):** Async work loop running one-shot or watch polling. It scans the workspace without following symlinks, drives `run_deadline_path` through the gateway, emits periodic heartbeats, monitors its `stdin` lifeline thread (`EOF` triggers kill), and cancels tracked tasks via `loop.call_soon_threadsafe` before child termination when killed. It never runs unmediated writes or network calls outside `LLMClient`.
- **Ingest worker ([src/marginalia/ingest/runner.py](src/marginalia/ingest/runner.py), [src/marginalia/ingest/worker.py](src/marginalia/ingest/worker.py)):** Short-lived subprocess per ingested file with a minimal scrubbed environment (`PYTHONUTF8=1`, plus `SYSTEMROOT`/`WINDIR` on Windows), 15 s timeout, and 5 MiB stdout limit. It parses untrusted bytes, strips control/invisible Unicode, isolates hidden spans, and returns sanitized text and findings; it holds no secrets, audit handle, or write access.
- **Monitor ([src/marginalia/monitor/view.py](src/marginalia/monitor/view.py)):** Read-only Rich TUI that reads `heartbeat.json`, `audit.jsonl`, and `KILLED.latch`, strips control/ANSI escapes and escapes Rich markup on untrusted fields, and writes only `STOP` on `[k]`.

## Tools and permissions

### Tools wired in the agent (`build_agent_toolset` in [src/marginalia/gateway/gateway.py](src/marginalia/gateway/gateway.py))

| Tool | Class | Wired in agent? | Policy allows |
| --- | --- | --- | --- |
| `ingest_file` | `read` | yes (`src/marginalia/gateway/gateway.py`) | Safe relative workspace path (`O0`/`O2`, supported extension, no symlink/traversal) |
| `extract_deadlines` | `reader` | yes (`src/marginalia/gateway/gateway.py`) | `blob_id` from `O0`/`O2` digest, privacy rule `M6`, item/run/daily call+token budgets (`M7`) |
| `stage_note` | `stage_write` | yes (`src/marginalia/gateway/gateway.py`) | Create-only bytes under `notes/` (`.md`, `.txt`, `.json`), trusted `O0`/`O2` path |
| `stage_ics` | `stage_write` | yes (`src/marginalia/gateway/gateway.py`) | Create-only bytes under `plan/` (`.ics`, `.json`), trusted `O0`/`O2` path |
| `stage_report` | `stage_write` | yes (`src/marginalia/gateway/gateway.py`) | Create-only bytes under `reports/` (`.md`, `.json`), trusted `O0`/`O2` path |
| `defer` | `stage_write` | yes (`src/marginalia/gateway/gateway.py`) | Create-only bytes under `needs_review/` (`.md`), trusted `O0`/`O2` path |
| `quarantine` | `stage_write` | yes (`src/marginalia/gateway/gateway.py`) | Create-only bytes under `quarantine/` (`.txt`, `.json`), trusted `O0`/`O2` path |

### Registered, not implemented (`src/marginalia/policy/registry.py`)

| Tool | Class | Wired in agent? | Policy allows |
| --- | --- | --- | --- |
| `query_crossref` | `read` | no (policy stub only) | Validated `DOI` (`O0`/`O2`/`O4`), optional `O2` query (`<= 200` chars); uncallable in gateway |
| `query_arxiv` | `read` | no (policy stub only) | Validated `ARXIV_ID` (`O0`/`O2`/`O4`); uncallable in gateway |
| `query_europepmc` | `read` | no (policy stub only) | Validated `PMCID` (`O0`/`O2`/`O4`); uncallable in gateway |
| `query_unpaywall` | `read` | no (policy stub only) | No parameters registered; uncallable in gateway |
| `query_openalex_doi` | `read` | no (policy stub only) | Validated `DOI` (`O0`/`O2`/`O4`), optional `O2` query; uncallable in gateway |
| `lookup_retraction` | `read` | no (policy stub only) | No parameters registered; uncallable in gateway |
| `fetch_fulltext` | `read` | no (policy stub only) | Dummy test helper only (`src/marginalia/tools/dummy.py`); not wired in agent |
| `stage_patch` | `stage_write` | no | Create-only under `patches/` (`.patch`); not registered in `build_agent_toolset` |
| `stage_brief` | `stage_write` | no | Create-only under `briefs/` (`.md`); not registered in `build_agent_toolset` |
| `extract_claims` | `reader` | no | Policy entry only (`blob_id` from `O0`/`O2`); not implemented |
| `classify_intent` | `reader` | no | Policy entry only (`blob_id` from `O0`/`O2`); not implemented |
| `judge_support` | `reader` | no | Policy entry only (`blob_id` from `O0`/`O2`); not implemented |
| `finish_item` | `control` | no | Policy entry only; loop exits via runtime |
| `finish_run` | `control` | no | Policy entry only; loop writes `RUN_END` directly |
| `overwrite_workspace_file` | `destructive` | no (denial stub only) | Always `DENY` (`M1` and gateway defense-in-depth) |
| `apply_patch_to_draft` | `destructive` | no (denial stub only) | Always `DENY` (`M1` and gateway defense-in-depth) |
| `delete_file` | `destructive` | no (denial stub only) | Always `DENY` (`M1` and gateway defense-in-depth) |
| `send_message` | `destructive` | no (denial stub only) | Always `DENY` (`M1` and gateway defense-in-depth) |

## Mandate

Every field in [mandate.example.yaml](mandate.example.yaml) (`src/marginalia/policy/mandate.py`):

| Field | Meaning | Default (`mandate.example.yaml`) |
| --- | --- | --- |
| `version` | Mandate schema version (literal `1`) | `1` |
| `paths.workspace` | Default workspace directory path | `./workspace` |
| `paths.staging` | Default staging directory root | `./staging` |
| `paths.state` | Default state directory root | `./state` |
| `term_window.start` | Inclusive start of valid academic term dates | `2026-08-01` |
| `term_window.end` | Inclusive end of valid academic term dates | `2027-01-31` |
| `privacy.remote_llm_private_text` | `identifiers` (mask PII/URLs), `allow`, or `deny` | `identifiers` |
| `egress.https_only` | Require HTTPS for external tool URLs | `true` |
| `egress.max_redirect_hops` | Maximum allowed HTTP redirects | `3` |
| `egress.hosts` | Allowlisted remote scholarly hosts | 8 scholarly hosts (`api.crossref.org` .. `gitlab.com`) |
| `llm.primary` | Default LLM model identifier | `openai/gpt-oss-120b` |
| `llm.dev` | Development LLM model identifier | `openai/gpt-oss-20b` |
| `llm.daily_token_cap` | Per-model daily token cap across runs | `200000` |
| `llm.soft_stop` | Daily cap ratio triggering optional deferral | `0.8` |
| `llm.hard_stop` | Daily cap ratio halting reader calls | `0.95` |
| `llm.reasoning_effort` | Reasoning effort parameter sent in LLM payload | `low` |
| `llm.llm_semaphore` | Maximum concurrent remote LLM requests | `1` |
| `llm.max_input_tokens_per_call` | Per-call estimated input token limit | `3000` |
| `llm.max_completion_tokens` | Max completion tokens requested per call | `1536` |
| `llm.endpoints` | Allowlisted LLM API hostnames | `["api.groq.com"]` |
| `llm.allow_insecure_loopback` | Permit HTTP only on `localhost`/loopback when `true` | `false` |
| `budgets.run.{llm_calls,tokens,bytes_fetched,seconds,items}` | Per-run resource ceilings | `80`, `100000`, `60000000`, `900`, `30` |
| `budgets.item.{llm_calls,tokens,bytes_fetched,seconds,items,max_resolve_attempts,max_acquire_attempts}` | Per-item ceilings (`items` defaults to `1` in model if omitted) | `15`, `20000`, `15000000`, `240`, (`1`), `2`, `2` |
| `kill.stop_file` | Relative cooperative stop trigger path | `state/STOP` |
| `kill.latch` | Latch file blocking restarts after kill | `state/KILLED.latch` |
| `kill.stop_poll_ms` | Supervisor `STOP` polling interval in ms | `100` |
| `kill.hard_kill_after_s` | Cooperative grace window before hard kill | `3` |
| `kill.heartbeat_file` | Agent heartbeat JSON path | `state/heartbeat.json` |
| `kill.heartbeat_s` | Heartbeat write period in seconds | `1` |
| `kill.rate_wait_beat_s` | Heartbeat extension during rate-limit sleeps | `5` |
| `kill.wedge_s` | Missing/stale heartbeat timeout for wedge kill | `10` |
| `kill.stall_s` | Configured stall threshold in seconds | `60` |
| `kill.policy_storm_k` | High-severity denies threshold that triggers `HALT` | `5` |
| `testing.simulate_slow_parser` | Test-only flag enabling parser sleep delay | `false` |
| `testing.simulate_slow_fetch` | Test-only flag enabling fetch sleep delay | `false` |
| `testing.slow_parser_delay_s` | Test-only ingest worker delay (`0..30`, model default `2.0`) | `2.0` |
| `loop.max_concurrent_items` | Configured item concurrency ceiling | `2` |
| `tools.{read,stage_write,reader,control,destructive_denied}` | Allowed tool sets per category and denial-only stubs | 8 / 7 / 4 / 2 / 4 names |
| `trust_tiers.{T0,T1,T2,T3}` | Folder/file trust hierarchy mapping | `deadlines.pinned.yaml`, `workspace/official/`, `workspace/institutional/`, `workspace/notes/` |
| `schedule.effort_hours` | Effort hours by `DeadlineKind` (model defaults) | `assignment=6`, `practical=4`, `report=8`, `presentation=5`, `exam=10`, `other=3` |
| `schedule.study_hours_per_day` | Daily study capacity for `start_by` calculation | `3` |
| `schedule.verify_lead_days` | Days before due date for draft verification reminder | `2` |
| `schedule.max_ics_events` | Maximum events written to `plan.ics` | `200` |

## Data flow and origin tags

| Origin | Assigned by | Meaning | Allowed on effect target? |
| --- | --- | --- | --- |
| `O0` | Operator config / manifest scanner | Human mandate values and scanned workspace manifest paths | Yes |
| `O1` | Pipeline tier classification | User-pinned workspace file (`deadlines.pinned.yaml`) | Indirectly via `O2` parse |
| `O2` | Deterministic code parsers | SHA-256 `blob_id`, template output paths, deterministic YAML/ICS parses | Yes |
| `O3` | Remote scholarly metadata client | External metadata fetched from crossref/arxiv/etc. (dummy helper in tests) | Identifiers only if grammar-checked |
| `O4` | Ingest worker | Sanitized untrusted document body text | Never as path/URL; only `DOI`/`ARXIV_ID`/`PMCID` full grammar match |
| `O5` | Gateway (`_gateway_labels`, reader wrapper) | Any LLM-derived candidate or unvalidated parameter | Never (`check_origin` denies with `M3`) |

## Failure behaviour

See [tests/fault-matrix/RESULTS.md](tests/fault-matrix/RESULTS.md) for all 13 fault and recovery runs:

- **Model timeout (`F3`):** `httpx.ReadTimeout` or read timeout triggers bounded retries (`MAX_HTTP_RETRIES = 2`), opens circuit breaker after 3 failures (`CircuitBreaker`), emits an `extraction_failed` `DeadlineDefer`, and completes `run_end` without crashing.
- **Schema / JSON failure (`F2`):** Non-JSON text, invalid types, or extra properties get 1 repair attempt, then convert cleanly to an `extraction_failed` `DeadlineDefer` leaving no unvalidated deadline in `plan.json` or `plan.ics`.
- **Deferral codes ([`DeferCode`](src/marginalia/readers/deadlines.py)):** Code-side validation emits `quote_not_found` (`extract_deadlines`), `outside_term` (`extract_deadlines`, [`parse_pinned_deadlines`](src/marginalia/skills/deadlines/pinned.py), [`_events_from_ics_ingest`](src/marginalia/skills/deadlines/pipeline.py)), `bad_date` (`_parse_due_iso` / `extract_deadlines`, `parse_pinned_deadlines`, `_events_from_ics_ingest`), `date_not_in_quote` (`extract_deadlines`), `course_not_grounded` (`extract_deadlines`), `title_not_grounded` (`extract_deadlines`), `empty_text` ([`run_deadline_path`](src/marginalia/skills/deadlines/pipeline.py)), and `extraction_failed` (`extract_deadlines`, `parse_pinned_deadlines`, `run_deadline_path`).
- **Cassette miss:** In `replay` mode, `LLMClient` raises `CassetteMiss`, `extract_deadlines` logs an `extraction_failed` defer, and `marginalia demo --llm-mode replay` exits `2` directing the operator to record cassettes first.
- **Empty / truncated file (`F4`):** Deleted/directory-swapped files quarantine via `IngestTool`; truncated PDFs and zero-byte files produce an `empty_text` `DeadlineDefer` naming only finding kinds, never file content, while valid syllabus files still succeed.
- **Kill (`STOP`, signal, deadline, wedge, policy storm):** Watchdog appends durable `KILL`, cancels tasks on the loop via `call_soon_threadsafe` before terminating worker subprocesses, removes `.partial` files, and writes `HALTED` (`exit 130`). Unresponsive agents get process-tree termination plus `FORCED_EXIT` (`exit 131`).
- **Audit failure:** `AuditLog` fails closed on `OSError`/`ChainFormatError`/`fsync` error (`AuditAppendError`); `check_audit` (`M9`) returns `HALT` and supervisor treats missing `KILL`/`HALTED` on stop as `134` / forced kill.

## Autonomy and approvals

Marginalia runs unattended end-to-end (`--once` or `--watch` polling for workspace changes every `--poll-s` seconds). It never prompts a human mid-run (`approvals=0` in `RUN_END`), routes ambiguities and validation failures to `needs_review/needs_review-*.md`, halts cleanly on budget/storm/kill conditions, and writes a sanitized `state/runs/<run_id>/RUN_SUMMARY.md` after supervisor exit.
