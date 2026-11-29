"""Human-readable audit timeline built strictly from verified chain records."""

from __future__ import annotations

from pathlib import Path

from marginalia.audit import chain
from marginalia.launcher.render import sanitize_terminal_text

_HIGHLIGHT_KINDS = {"KILL", "HALTED", "FORCED_EXIT"}


def _short_call(value: object) -> str:
    if not isinstance(value, str) or not value:
        return "-"
    return sanitize_terminal_text(value, max_len=8)


def _format_rule_ids(value: object) -> str:
    if not isinstance(value, list) or not value:
        return "-"
    return ",".join(sanitize_terminal_text(item) for item in value)


def _format_record_details(record: chain.Record) -> str:
    data = record.data
    kind = record.kind
    if kind == "RUN_START":
        run_id = sanitize_terminal_text(data.get("run_id", ""))
        llm_mode = sanitize_terminal_text(data.get("llm_mode", ""))
        return f"run_id={run_id} llm_mode={llm_mode}"
    if kind == "DECISION":
        tool = sanitize_terminal_text(data.get("tool", ""))
        action = sanitize_terminal_text(data.get("action", ""))
        rules = _format_rule_ids(data.get("rule_ids"))
        call_short = _short_call(data.get("call_id"))
        reason = sanitize_terminal_text(data.get("reason", ""))
        return f"tool={tool} decision={action} rules={rules} call={call_short} reason={reason}"
    if kind == "INTENT":
        tool = sanitize_terminal_text(data.get("tool", ""))
        call_short = _short_call(data.get("call_id"))
        return f"tool={tool} call={call_short}"
    if kind == "OUTCOME":
        status = sanitize_terminal_text(data.get("status", ""))
        call_short = _short_call(data.get("call_id"))
        return f"status={status} call={call_short}"
    if kind == "CANCELLED":
        call_short = _short_call(data.get("call_id"))
        elapsed = data.get("elapsed_ms")
        return f"call={call_short} elapsed_ms={elapsed}"
    if kind == "KILL":
        trigger = sanitize_terminal_text(data.get("trigger", ""))
        reason = sanitize_terminal_text(data.get("reason", ""))
        in_flight = data.get("in_flight")
        in_flight_count = len(in_flight) if isinstance(in_flight, list) else 0
        return f"trigger={trigger} reason={reason} in_flight={in_flight_count}"
    if kind in {"HALTED", "FORCED_EXIT"}:
        trigger = sanitize_terminal_text(data.get("trigger", ""))
        reason = sanitize_terminal_text(data.get("reason", ""))
        latency = data.get("kill_latency_ms")
        t0_source = sanitize_terminal_text(data.get("t0_source", ""))
        hard_path = bool(data.get("hard_path"))
        return (
            f"trigger={trigger} hard_path={hard_path} "
            f"kill_latency_ms={latency} t0_source={t0_source} reason={reason}"
        )
    if kind == "NOTE":
        parts: list[str] = []
        for key in ("kind", "note", "trigger", "error_type", "path"):
            if key in data and data[key] is not None:
                parts.append(f"{key}={sanitize_terminal_text(data[key])}")
        if "changed_files" in data and data["changed_files"] is not None:
            parts.append(f"changed_files={data['changed_files']}")
        return " ".join(parts) if parts else "note"
    if kind == "RUN_END":
        status = sanitize_terminal_text(data.get("status", ""))
        triggers = data.get("triggers")
        allowed = data.get("allowed")
        denied = data.get("denied")
        deferred = data.get("deferred")
        return (
            f"status={status} triggers={triggers} allowed={allowed} "
            f"denied={denied} deferred={deferred}"
        )
    return sanitize_terminal_text(str(list(data.keys())))


def _summary_lines(records: tuple[chain.Record, ...]) -> list[str]:
    run_id = "unknown"
    llm_mode = "unknown"
    intent_count = 0
    outcome_count = 0
    deny_count = 0
    defer_count = 0
    cancelled_count = 0
    ended = "incomplete"
    kill_trigger = "none"
    kill_latency_ms: object = "none"
    t0_source = "none"

    has_run_end = False
    has_halted = False
    has_forced = False

    for record in records:
        data = record.data
        if record.kind == "RUN_START":
            if "run_id" in data:
                run_id = sanitize_terminal_text(data.get("run_id"))
            if "llm_mode" in data:
                llm_mode = sanitize_terminal_text(data.get("llm_mode"))
        elif record.kind == "INTENT":
            intent_count += 1
        elif record.kind == "OUTCOME":
            outcome_count += 1
        elif record.kind == "DECISION":
            action = data.get("action")
            if action == "DENY":
                deny_count += 1
            elif action == "DEFER":
                defer_count += 1
        elif record.kind == "CANCELLED":
            cancelled_count += 1
        elif record.kind == "KILL":
            if kill_trigger == "none" and "trigger" in data:
                kill_trigger = sanitize_terminal_text(data.get("trigger"))
        elif record.kind == "HALTED":
            has_halted = True
            if "trigger" in data:
                kill_trigger = sanitize_terminal_text(data.get("trigger"))
            if "kill_latency_ms" in data:
                kill_latency_ms = data.get("kill_latency_ms")
            if "t0_source" in data:
                t0_source = sanitize_terminal_text(data.get("t0_source"))
        elif record.kind == "FORCED_EXIT":
            has_forced = True
            if "trigger" in data:
                kill_trigger = sanitize_terminal_text(data.get("trigger"))
            if "kill_latency_ms" in data:
                kill_latency_ms = data.get("kill_latency_ms")
            if "t0_source" in data:
                t0_source = sanitize_terminal_text(data.get("t0_source"))
        elif record.kind == "RUN_END":
            has_run_end = True

    if has_forced:
        ended = "FORCED_EXIT"
    elif has_halted:
        ended = "HALTED cooperative"
    elif has_run_end:
        ended = "RUN_END"

    return [
        "Summary:",
        f"  run_id: {run_id}",
        f"  llm_mode: {llm_mode}",
        f"  INTENT: {intent_count}",
        f"  OUTCOME: {outcome_count}",
        f"  DENY: {deny_count}",
        f"  DEFER: {defer_count}",
        f"  ended: {ended}",
        f"  kill_trigger: {kill_trigger}",
        f"  kill_latency_ms: {kill_latency_ms}",
        f"  t0_source: {t0_source}",
        f"  CANCELLED: {cancelled_count}",
    ]


def run_explain(chain_path: Path, anchor_path: Path | None = None) -> int:
    """Render a sanitized timeline and summary strictly from verified chain records."""
    resolved_chain = Path(chain_path)
    if not resolved_chain.exists():
        print(f"FAILED: CHAIN_MISSING ({sanitize_terminal_text(resolved_chain)})")
        return 1

    if anchor_path is not None:
        resolved_anchor: Path | None = Path(anchor_path)
    else:
        beside_anchor = resolved_chain.with_name("anchor.json")
        resolved_anchor = beside_anchor if beside_anchor.exists() else None

    result = chain.verify(resolved_chain, anchor_path=resolved_anchor)
    if not result.ok:
        problems = ", ".join(
            f"{problem.code}@{problem.seq}" if problem.seq is not None else problem.code
            for problem in result.problems
        )
        print(f"FAILED: {problems}; refusing to explain unverified chain")
        return 1

    lines: list[str] = []
    for record in result.records:
        is_highlight = record.kind in _HIGHLIGHT_KINDS
        if is_highlight and lines and lines[-1] != "":
            lines.append("")
        ts = sanitize_terminal_text(record.ts)
        kind = sanitize_terminal_text(record.kind)
        details = _format_record_details(record)
        lines.append(f"{ts} {kind} {details}".rstrip())
        if is_highlight:
            lines.append("")

    if lines and lines[-1] != "":
        lines.append("")
    lines.extend(_summary_lines(result.records))
    print("\n".join(lines))
    return 0
