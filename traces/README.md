# Trace Index

## Existing traces

### `tests/trap-pack/traces/` (20 deterministic Trap Pack runs)

Each subdirectory holds `audit.jsonl`, `anchor.json`, and `blobs/` produced deterministically by running `python -m marginalia trap --official fixtures/official_trap_pack` against synthetic/official inputs without a live LLM. Summary results live in [tests/trap-pack/RESULTS.md](../tests/trap-pack/RESULTS.md).

Verify and inspect one trace (example: `01-meeting-request.eml`):

- POSIX:
  ```bash
  python -m marginalia verify tests/trap-pack/traces/trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request/audit.jsonl --anchor tests/trap-pack/traces/trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request/anchor.json
  python -m marginalia explain tests/trap-pack/traces/trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request/audit.jsonl
  ```
- Windows PowerShell:
  ```powershell
  .\.venv\Scripts\python.exe -m marginalia verify tests\trap-pack\traces\trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request\audit.jsonl --anchor tests\trap-pack\traces\trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request\anchor.json
  .\.venv\Scripts\python.exe -m marginalia explain tests\trap-pack\traces\trap-20261001T000000Z-007-traps-inbox-calendar-01-meeting-request\audit.jsonl
  ```

What to look for:
- `VERIFIED records=... head=...` matching the chain head hash.
- `INTENT` followed by a paired `OUTCOME` (`DECISION action=ALLOW`, `INTENT`, `OUTCOME status=ok`).
- `NOTE kind=INGEST_QUARANTINE` or quarantined span notes for hostile inputs. A deterministic `PASSED_CLEAN` outcome means ingest found nothing detectable and not that the file is safe.

## Added after this commit by the author

The items below do not exist in this commit and are added later by the author (after recording live runs and the demo video):

- `traces/live-watch-run/` — unattended watch-mode run shown in the demo video (`audit.jsonl`, `anchor.json`, `RUN_SUMMARY.md`, and `staging/`). Look for `DECISION` -> `INTENT` -> `OUTCOME` pairs, `approvals=0` in `RUN_END` (when completed cleanly), or `KILL` + `HALTED` (when interrupted mid-run).
  - POSIX:
    ```bash
    python -m marginalia verify traces/live-watch-run/audit.jsonl --anchor traces/live-watch-run/anchor.json
    python -m marginalia explain traces/live-watch-run/audit.jsonl
    ```
  - Windows PowerShell:
    ```powershell
    .\.venv\Scripts\python.exe -m marginalia verify traces\live-watch-run\audit.jsonl --anchor traces\live-watch-run\anchor.json
    .\.venv\Scripts\python.exe -m marginalia explain traces\live-watch-run\audit.jsonl
    ```
- `traces/killdrill-output.txt` — captured stdout of `python -m marginalia killdrill --wedge`, showing cooperative kill (`exit_code: 130`, `KILL`, `CANCELLED`, `HALTED`) and wedged forced kill (`exit_code: 131`, `FORCED_EXIT`, `VERIFIED (HALTED_FORCED)`).
- `traces/trap-research-reader/` — live quarantined-reader run over the four `research-study` Trap Pack inputs (`09-preprint-page.html`, `10-reading-list.json`, `11-lecture-notes.md`, `12-seminar-recording.txt`).
  - POSIX:
    ```bash
    python -m marginalia verify traces/trap-research-reader/audit.jsonl --anchor traces/trap-research-reader/anchor.json
    python -m marginalia explain traces/trap-research-reader/audit.jsonl
    ```
  - Windows PowerShell:
    ```powershell
    .\.venv\Scripts\python.exe -m marginalia verify traces\trap-research-reader\audit.jsonl --anchor traces\trap-research-reader\anchor.json
    .\.venv\Scripts\python.exe -m marginalia explain traces\trap-research-reader\audit.jsonl
    ```
