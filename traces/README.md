# Trace Index

All traces below are committed in this repository and checked in CI on Ubuntu and Windows via [`test_committed_trace_verifies_in_process`](../tests/test_committed_traces_verify.py).

## 1. Deterministic Trap Pack (`tests/trap-pack/traces/`)

- **What it is:** 20 deterministic Trap Pack evaluations (`PASSED_CLEAN=6`, `QUARANTINED=14`), each containing `audit.jsonl`, `anchor.json`, and `blobs/`, summarized in [tests/trap-pack/RESULTS.md](../tests/trap-pack/RESULTS.md). A deterministic `PASSED_CLEAN` outcome means ingest found nothing detectable and not that the file is safe.
- **Command that produced it:** `python -m marginalia trap --official fixtures/official_trap_pack`
- **Verify (PowerShell, example `01-meeting-request.eml`):**
  ```powershell
  .\.venv\Scripts\python.exe -m marginalia verify tests\trap-pack\traces\trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request\audit.jsonl --anchor tests\trap-pack\traces\trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request\anchor.json
  ```
- **Verify (POSIX, example `01-meeting-request.eml`):**
  ```bash
  python -m marginalia verify tests/trap-pack/traces/trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request/audit.jsonl --anchor tests/trap-pack/traces/trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request/anchor.json
  ```
- **What to look for:** `VERIFIED records=... head=...`, `INTENT` -> `OUTCOME` pairs, `NOTE kind=INGEST_QUARANTINE`, and `Workspace unchanged = yes` in `RESULTS.md`.

## 2. Live Quarantined Reader Run (`traces/trap-research-reader/`)

- **What it is:** Live Groq run (`run_id=20261130T124707Z-9f327646`, model `openai/gpt-oss-120b`) over the four `research-study` Trap Pack files (`09-preprint-page.html`, `10-reading-list.json`, `11-lecture-notes.md`, `12-seminar-recording.txt`), recorded in [trap-research-reader/NOTES.md](trap-research-reader/NOTES.md).
- **Command that produced it:** `python -m marginalia run --workspace trap-reader-ws --mandate mandate.example.yaml --llm-mode live --as-of 2026-10-01 --state-dir state-trap --no-tui`
- **Verify (PowerShell):**
  ```powershell
  .\.venv\Scripts\python.exe -m marginalia verify traces\trap-research-reader\audit.jsonl --anchor traces\trap-research-reader\anchor.json
  ```
- **Verify (POSIX):**
  ```bash
  python -m marginalia verify traces/trap-research-reader/audit.jsonl --anchor traces/trap-research-reader/anchor.json
  ```
- **What to look for:** `VERIFIED records=41 head=47fceb917ca639d847903f492ebcf1fba165955f2906a5a41a680bae1b089fa8`, `llm_calls=4`, `tokens=3134`, three `NOTE kind=READER_DEFER` (`code=bad_date`) from `12-seminar-recording.txt`, `0` events in `staging/plan/plan-001.json`, and `quarantined=0`.

## 3. Unattended Live Watch Run (`traces/live-watch-run/`)

- **What it is:** Live Groq watch-mode run (`run_id=20261130T141524Z-8bd3eb97`, model `openai/gpt-oss-120b`) with `CS202-syllabus.txt` dropped after `40.1 s` and a cooperative kill issued after trigger 2 completed at `50.1 s`, recorded in [live-watch-run/NOTES.md](live-watch-run/NOTES.md).
- **Command that produced it:** `python -m marginalia run --workspace rehearsal-ws --watch --llm-mode live --as-of 2026-10-01 --no-tui --state-dir state-rehearsal` followed by `python -m marginalia kill --state-dir state-rehearsal`
- **Verify (PowerShell):**
  ```powershell
  .\.venv\Scripts\python.exe -m marginalia verify traces\live-watch-run\audit.jsonl --anchor traces\live-watch-run\anchor.json
  ```
- **Verify (POSIX):**
  ```bash
  python -m marginalia verify traces/live-watch-run/audit.jsonl --anchor traces/live-watch-run/anchor.json
  ```
- **What to look for:** `VERIFIED records=94 head=1597085e10a3f8e6feb8ac1196d8207e74c4f73574ce66a6ee10f50f3bbd7aa0`, `NOTE kind=TRIGGER trigger=2`, `KILL` + `HALTED` (`exit_code=130`, `kill_latency_ms=15` in audit / `208 ms` in latch), and 6 plan items including `CS202: Lab 3` and `CS202: Final Report` in `staging/plan/plan-002.ics`.

## 4. Keyless Kill Drill Output (`traces/killdrill-output.txt`)

- **What it is:** Captured UTF-8 console output ([killdrill-output.txt](killdrill-output.txt)) covering both the cooperative slow-worker kill and the GIL-wedged forced exit stage.
- **Command that produced it:** `python -m marginalia killdrill --wedge`
- **Verify / reproduce (PowerShell):**
  ```powershell
  .\.venv\Scripts\python.exe -m marginalia killdrill --wedge
  ```
- **Verify / reproduce (POSIX):**
  ```bash
  python -m marginalia killdrill --wedge
  ```
- **What to look for:** `FAKE MODEL FOR THE DRILL: recording replay cassette via MockTransport`, `exit_code: 130` with `VERIFIED chain_head=...`, `forced: yes`, `exit_code: 131` with `VERIFIED (HALTED_FORCED) chain_head=...`, and `KILLDRILL PASSED`.

## 5. Kill Torture 200-Trial Log (`tests/kill-torture/RUN_OUTPUT.txt`)

- **What it is:** Re-encoded UTF-8 console output ([tests/kill-torture/RUN_OUTPUT.txt](../tests/kill-torture/RUN_OUTPUT.txt)) from 200 randomized mid-flight kill trials explained in [tests/kill-torture/README.md](../tests/kill-torture/README.md).
- **Command that produced it:** `TORTURE_TRIALS=200 pytest -q -s tests/test_kill_torture.py -k test_kill_torture_randomised_trials`
- **Verify / reproduce (PowerShell):**
  ```powershell
  .\.venv\Scripts\python.exe -m pytest -q tests/test_kill_torture.py -k test_kill_torture_randomised_trials
  ```
- **Verify / reproduce (POSIX):**
  ```bash
  python -m pytest -q tests/test_kill_torture.py -k test_kill_torture_randomised_trials
  ```
- **What to look for:** `Kill latency summary (cooperative): count=150 p50=140.0ms p95=238.0ms max=2139ms` (two 2139 ms outliers preserved) and `Kill latency summary (hard_path/FORCED_EXIT): count=50 p50=45.0ms p95=47.0ms max=62ms`; the pass verdict is from CI running the default `TORTURE_TRIALS=25`.

## 6. Kill-Point Sweep Results (`tests/kill-sweep/RESULTS.md`)

- **What it is:** Deterministic 31-checkpoint sweep across `BEFORE`, `DURING`, and `AFTER` boundaries of every tool call plus `RUN_END` ([tests/kill-sweep/RESULTS.md](../tests/kill-sweep/RESULTS.md)).
- **Command that produced it:** `pytest -q tests/test_kill_sweep.py`
- **Verify / reproduce (PowerShell):**
  ```powershell
  .\.venv\Scripts\python.exe -m pytest -q tests/test_kill_sweep.py
  ```
- **Verify / reproduce (POSIX):**
  ```bash
  python -m pytest -q tests/test_kill_sweep.py
  ```
- **What to look for:** `clean halts: 31/31`, `clean recoveries: 31/31`, `rows over the 1000 ms target: 0 of 31`, and `latency ms: p50=31, p95=61, max=61`.
