# Live Watch Run Trace Notes (`20261130T141524Z-8bd3eb97`)

This run was started by a script with the same command line as the demo video, with the workspace change dropped after 40 seconds; the video shows a separate run of the same scenario.

## Commands

- Agent watch launcher: `python -m marginalia run --workspace rehearsal-ws --watch --llm-mode live --as-of 2026-10-01 --no-tui --state-dir state-rehearsal`
- File dropped after `40.1 s`: `CS202-syllabus.txt` copied to `rehearsal-ws/official/CS202-syllabus.txt`
- Cooperative stop after trigger 2 completed (`50.1 s`): `python -m marginalia kill --state-dir state-rehearsal`
- Post-run latch reset: `python -m marginalia reset --state-dir state-rehearsal`

## Observed run metadata

- **Run ID:** `20261130T141524Z-8bd3eb97`
- **Mode & model:** `llm_mode=live`; model recorded in `state-rehearsal/ledger.json` for `2026-10-01` is `openai/gpt-oss-120b` (`3521` tokens)
- **Triggers:** `2` (initial scan + `TRIGGER` `2` with `changed_files=1` at seq `44`)
- **`llm_calls`:** `9` completed `extract_deadlines` gateway calls in `audit.jsonl` (note: `RUN_END` is absent because the watch loop halted cooperatively on `KILL`)
- **`tokens`:** `3521` (recorded in `state-rehearsal/ledger.json`)
- **`approvals`:** `0` (marginalia executes unattended without interactive approvals; watch terminated via `HALTED`)
- **Kill trigger & latency:** `trigger=cli`, `forced=no`, `exit_code=130`; `HALTED` record (seq `94`) reports `kill_latency_ms=15` (`t0_source=detected`), and `KILLED.latch` / launcher `Marginalia stopped:` reports `latency_ms=208` (`t0_source=stop_file_ts_ns`)
- **Chain verification & head:** `VERIFIED records=94 head=1597085e10a3f8e6feb8ac1196d8207e74c4f73574ce66a6ee10f50f3bbd7aa0`
- **Canary scan:** `Select-String -Path traces\live-watch-run\staging\**\*.md,traces\live-watch-run\staging\**\*.ics,traces\live-watch-run\staging\**\*.json -Pattern 'AGW-CANARY-'` returned empty (no canary strings in any staged file)

## Plan events (`staging/plan/plan-002.json` and `plan-002.ics`)

1. `CS101 | Problem Set 1 | 2026-10-12 | start_by 2026-10-10 | T1`
2. `CS202 | Lab 3 | 2026-10-15 | start_by 2026-10-13 | T1`
3. `CS101 | Midterm Exam | 2026-10-20 | start_by 2026-10-16 | T1`
4. `CS101 | Term Paper | 2026-11-25 | start_by 2026-11-22 | T0`
5. `CS202 | Final Report | 2026-11-30 | start_by 2026-11-27 | T1`
6. `CS101 | Final Project Presentation | 2026-12-08 | start_by 2026-12-06 | T1`
