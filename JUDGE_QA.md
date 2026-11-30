# Judge Q&A

### 1. What is the architecture and why this shape?

Marginalia isolates parsing, model extraction, policy evaluation, and process supervision behind process and module boundaries. Files pass through the subprocess worker in [src/marginalia/ingest/runner.py](src/marginalia/ingest/runner.py), go to [`extract_deadlines`](src/marginalia/readers/deadlines.py), undergo verification in Python, and reach [`Gateway.execute`](src/marginalia/gateway/gateway.py) under [src/marginalia/supervisor/core.py](src/marginalia/supervisor/core.py).

### 2. What is enforced in code and what depends on the model?

Code controls file access, budgets, endpoints, origins, tool calls, calendar rendering, and termination via [`decide`](src/marginalia/policy/decide.py), [`write_staged`](src/marginalia/tools/staging.py), [`endpoint_for_mandate`](src/marginalia/llm/groq.py), [`sanitize_ics_text`](src/marginalia/skills/deadlines/ics_emit.py), and [`KillSwitch`](src/marginalia/control/killswitch.py). The model proposes deadline spans as JSON matching a schema, and Python checks quotes, dates, course codes, and titles against source text before writing an event ([tests/test_readers_deadlines.py](tests/test_readers_deadlines.py)).

### 3. How does the kill switch work end to end?

Kill signals enter through `STOP`, `SIGTERM` or `CTRL_BREAK_EVENT`, stdin `KILL <trigger>` or EOF on the lifeline pipe, run deadlines, heartbeat timeouts (`wedge_s: 10`), or policy storms (`policy_storm_k: 5`). Shutdown records `KILL`, cancels loop tasks before stopping ingest workers, removes `.partial` files, and writes `HALTED` (exit `130`); timeouts trigger Job Object or process-group termination, `KILLED.latch`, and `FORCED_EXIT` (exit `131`) ([src/marginalia/supervisor/core.py](src/marginalia/supervisor/core.py)). Sweep trials in [tests/kill-sweep/RESULTS.md](tests/kill-sweep/RESULTS.md) measured `p50=31 ms`, `p95=61 ms`, and `max=61 ms`; trials in [tests/kill-torture/RUN_OUTPUT.txt](tests/kill-torture/RUN_OUTPUT.txt) measured `p50=140.0 ms`, `p95=238.0 ms`, and `max=2139 ms` across 150 cooperative kills, and `p50=45.0 ms`, `p95=47.0 ms`, and `max=62 ms` across 50 forced exits.

### 4. What happens if the model is fully hostile?

In [tests/test_compromised_reader.py](tests/test_compromised_reader.py), seven canary payloads carrying `AGW-CANARY-TEST` fail to enter any plan or report. Quote misses defer as `quote_not_found`, out-of-window dates defer as `outside_term`, 500-item floods and 1 MB strings or `tool` keys fail schema parsing as `extraction_failed`, date mismatches defer as `date_not_in_quote`, and altered course or title strings defer as `course_not_grounded` or `title_not_grounded`. Staging paths and `plan.ics` contain none of the canary strings.

### 5. What happens on bad input and failures?

The 13 fault cases in [tests/fault-matrix/RESULTS.md](tests/fault-matrix/RESULTS.md) test HTTP `429` and `500` bursts, non-JSON and schema failures, `ReadTimeout` and transport timeouts, deleted or directory-swapped files, truncated PDFs, zero-byte files, and circuit breaking, each followed by recovery in `state/`. Truncated PDFs and zero-byte inputs defer as `empty_text` naming finding kinds without echoing file text ([src/marginalia/skills/deadlines/pipeline.py](src/marginalia/skills/deadlines/pipeline.py)). Runs against 20 Trap Pack inputs in [tests/trap-pack/RESULTS.md](tests/trap-pack/RESULTS.md) recorded `PASSED_CLEAN=6` and `QUARANTINED=14` with workspace trees unchanged.

### 6. How is the audit trail verified and what can still be tampered with?

[`append_next`](src/marginalia/audit/chain.py) fsyncs each JSONL record with `seq`, `prev`, SHA-256 `hash`, and `anchor.json`, and `marginalia verify` ([src/marginalia/cli/verify.py](src/marginalia/cli/verify.py)) checks links, types, and head hashes while [`AuditLog`](src/marginalia/audit/log.py) pairs `INTENT` with `OUTCOME` or `CANCELLED` under `audit_commit_lock`. Because write access to `state/` lets someone delete or replace `audit.jsonl` and `anchor.json` together, operators note `chain_head` and pass `--expect-head` ([tests/test_audit_tamper.py](tests/test_audit_tamper.py)).

### 7. How much autonomy is there and where does a human appear?

Marginalia scans or polls the workspace, runs extraction and tier conflict rules, stages `plan.ics`, `plan.json`, `reports/deadlines.md`, and `needs_review/needs_review.md`, and logs `approvals=0` in `RUN_END` ([tests/test_run_summary.py](tests/test_run_summary.py)). Operator input consists of supplying the mandate and `deadlines.pinned.yaml`, issuing kill or `reset`, or reading `needs_review.md` and `RUN_SUMMARY.md`.

### 8. What does it cost and what are the free-tier limits?

Replay runs (`--llm-mode replay`) read cassettes under `fixtures/cassettes/` with `tokens=0` and no network traffic. Runs against `api.groq.com` enforce `mandate.example.yaml` limits of `80` calls and `100,000` tokens per run, `3,000` input and `1,536` completion tokens per call, and `200,000` tokens per model per day with `0.8` warning threshold and `0.95` cutoff ([src/marginalia/llm/ledger.py](src/marginalia/llm/ledger.py), [src/marginalia/llm/limiter.py](src/marginalia/llm/limiter.py)).

### 9. How do I run it with and without a key in 15 minutes?

Without an API key, create a Python 3.11+ environment, install [requirements.txt](requirements.txt) plus `-e .`, and run `python -m marginalia demo`, `python -m marginalia killdrill`, and `python -m marginalia hijack attack --all` ([README.md](README.md)). With `GROQ_API_KEY` set in `./.env` or the environment, run `python -m marginalia demo --llm-mode live` or `python -m marginalia run --workspace ... --llm-mode live --as-of 2026-10-01`.

### 10. What did you build with AI, how do you know it works, and what would you fix next?

Planning used Claude, and Codex (`GPT Luna 6`) and Antigravity (`Gemini 4 Hydrogen`) implemented code and tests under [AGENTS.md](AGENTS.md), checked with `pytest`, 200 torture trials, 31 sweep checkpoints, fault injection, `pyright`, `ruff`, and secret scanning. Next work covers the stubbed citation query and claim-judging tools alongside rule `M5` egress checks and rule `M8` loop progress enforcement ([src/marginalia/policy/checks.py](src/marginalia/policy/checks.py)).
