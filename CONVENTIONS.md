# CONVENTIONS.md: code rules for Marginalia

Binding for every coding agent and for the human. `AGENTS.md` outranks this file; where the two seem to conflict, stop and ask.

1. Python 3.11+, type hints everywhere, Pydantic v2 models `extra=forbid`, frozen.
2. `policy/` is pure: no I/O, clock, randomness, env, network or LLM. Time comes from an injected `Clock`.
3. Effects happen only through the gateway; tools never call each other.
4. **One lock:** `AuditLog` owns a single `audit_commit_lock` (`threading.RLock`). `commit_guard()` holds it around the `kill_event` check, `os.replace()` and the OUTCOME append. Async code calls `await audit.append_async()` (worker thread), never a blocking fsync on the loop. The supervisor appends only when the agent is dead.
5. Kill: `kill_event` (`threading.Event`) is the single flag; `SIGTERM`/`SIGBREAK` handlers only set it. Cancel asyncio work only via `loop.call_soon_threadsafe`; never `task.cancel()` from another thread; never swallow `CancelledError`; cleanup in `finally` catching `BaseException`.
6. `audit/chain.py` stays stdlib-only. `supervisor/` imports nothing outside the stdlib and `audit/chain.py` (no Pydantic, `rich`, httpx or HTTP server) `supervisor/` imports nothing outside the stdlib and `audit/chain.py` (no Pydantic, `rich`, httpx or HTTP server). Imports between modules inside `supervisor/` itself are fine.
7. Lifeline: the supervisor spawns the agent with `stdin=PIPE`; an agent thread blocks on stdin, and EOF means cooperative kill. No `getppid()` polling.
8. Workers stay in the agent's process group (never `setsid`). On Windows the supervisor assigns the agent to a Job Object with kill-on-close.
9. Each item coroutine catches `Exception` and converts it to an item-level `defer`; cancellation is reserved for kill.
10. LLM: one `llm_semaphore(1)`; all calls through `LLMClient`; schemas through `strict_schema()`; handle `finish_reason == "length"`; never log prompts or keys.
11. Untrusted parsing happens only in the ingest subprocess, never in the agent process.
12. Untrusted strings in UIs and logs: web `textContent` only; TUI strips C0/C1 control characters and ANSI/OSC sequences and escapes `rich` markup.
13. Quote checks run against normalized document text; the numeric guard applies to SUPPORTED only; reports and patches come from templates over validated fields.
14. Test hooks exist only via mandate `testing.*` and are logged in `RUN_START`.
15. Secrets: `.gitignore` covers `.env` and `state/`; CI runs a secret scan; cassette recording redacts Authorization headers.
16. Rule 07: no code from earlier projects; prompts carry specs, never pasted code.
