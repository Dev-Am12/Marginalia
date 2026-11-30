"""Templated Markdown report renderers for deadlines and human-review items."""

from __future__ import annotations

import re
from collections.abc import Sequence

from marginalia.readers.deadlines import DeadlineDefer

from .planner import StudyPlan
from .reconcile import DeadlineConflict, due_date_of

_CONTROL_OR_ANSI = re.compile(r"(?:\x1b\[[0-9;]*[A-Za-z]|[\x00-\x1f\x7f-\x9f\u2028\u2029]+)")
_WHITESPACE = re.compile(r"\s+")


def _safe_inline(text: str, *, max_len: int = 200) -> str:
    cleaned = _CONTROL_OR_ANSI.sub(" ", text)
    return _WHITESPACE.sub(" ", cleaned).strip()[:max_len]


def _safe_quote(text: str) -> str:
    cleaned = _safe_inline(text, max_len=300)
    return cleaned.replace("```", "'''")


def _quote_block(quote: str) -> list[str]:
    return [
        "```[source | untrusted]",
        _safe_quote(quote),
        "```",
    ]


def render_deadlines_report(
    plan: StudyPlan,
    *,
    defers: Sequence[DeadlineDefer] = (),
    ics_truncated: bool = False,
) -> str:
    """Render templated ``reports/deadlines.md`` with isolated untrusted source quotes."""
    tentative_count = sum(1 for item in plan.items if item.event.tentative)
    late_count = sum(1 for item in plan.items if item.already_late)
    lines: list[str] = [
        "# Deadlines Study Plan",
        "",
        f"- Generated on: {plan.generated_on.isoformat()}",
        f"- Total deadlines: {len(plan.items)}",
        f"- Tentative (equal-tier conflicts): {tentative_count}",
        f"- Already late (start_by < today): {late_count}",
        f"- Total conflicts detected: {len(plan.conflicts)}",
        f"- Deferred items: {len(defers)}",
    ]
    if ics_truncated:
        lines.append("- Note: iCalendar output was truncated at mandate max_ics_events.")

    lines.extend(["", "## Schedule", ""])
    if not plan.items:
        lines.append("No validated deadlines found.")
    else:
        for item in plan.items:
            event = item.event
            flags: list[str] = []
            if event.tentative:
                flags.append("tentative")
            if item.already_late:
                flags.append("already_late")
            flag_str = ", ".join(flags) if flags else "on_track"
            weight_str = f"{event.weight_pct:g}%" if event.weight_pct is not None else "n/a"
            lines.append(f"### {_safe_inline(event.course)} - {_safe_inline(event.title)}")
            lines.append(f"- Kind: {event.kind.value}")
            lines.append(f"- Due date: {item.due_date.isoformat()}")
            lines.append(f"- Start by: {item.start_by.isoformat()} ({item.effort_hours}h effort)")
            lines.append(f"- Trust tier: {event.trust_tier.value}")
            lines.append(f"- Status: {flag_str}")
            lines.append(f"- Weight: {weight_str}")
            lines.append(f"- Source blob: `{event.source_doc}`")
            if item.linked_drafts:
                drafts_str = ", ".join(
                    f"{_safe_inline(draft.draft_filename)} (verify {draft.verify_date.isoformat()})"
                    for draft in item.linked_drafts
                )
                lines.append(f"- Linked drafts: {drafts_str}")
            lines.extend(_quote_block(event.source_quote))
            lines.append("")

    lines.extend(["## Conflicts", ""])
    if not plan.conflicts:
        lines.append("No conflicts detected.")
    else:
        for conflict in plan.conflicts:
            lines.extend(_format_conflict(conflict))

    if defers:
        lines.extend(["", "## Deferred Extractions", ""])
        for defer in defers:
            lines.append(
                f"- `{defer.code}` (`{defer.source_doc}` chunk {defer.chunk_index}): "
                f"{_safe_inline(defer.reason)}"
            )
            if defer.candidate is not None:
                lines.extend(_quote_block(defer.candidate.quote))

    return "\n".join(lines).rstrip() + "\n"


def _format_conflict(conflict: DeadlineConflict) -> list[str]:
    lines = [
        f"### [{conflict.kind}] {_safe_inline(conflict.course)} - {_safe_inline(conflict.title)}",
        f"- Applied due date: {conflict.winning_due.isoformat()} ({conflict.winning_tier.value})",
        "",
    ]
    for idx, entry in enumerate(conflict.evidence, start=1):
        if entry.applied:
            role = "APPLIED"
        elif entry.due_date == due_date_of(conflict.winning_due):
            role = "CONFIRMS_APPLIED"
        else:
            role = "CONFLICTING_ALTERNATIVE"
        lines.append(
            f"{idx}. {role}: {entry.due_date.isoformat()} "
            f"(tier {entry.trust_tier.value}, blob `{entry.source_doc}`)"
        )
        lines.extend(_quote_block(entry.source_quote))
    lines.append("")
    return lines


def render_needs_review_report(
    *,
    conflicts: Sequence[DeadlineConflict],
    defers: Sequence[DeadlineDefer] = (),
    ics_truncated: bool = False,
) -> str:
    """Render templated ``needs_review/needs_review.md`` for conflicts and deferrals."""
    lines: list[str] = ["# Needs Review", ""]
    if not conflicts and not defers and not ics_truncated:
        lines.append("No items require human review.")
        return "\n".join(lines) + "\n"

    if ics_truncated:
        lines.append("- ICS output reached the mandate event cap and was truncated.")
        lines.append("")

    if conflicts:
        lines.extend(["## Conflicting Deadlines", ""])
        for conflict in conflicts:
            lines.extend(_format_conflict(conflict))

    if defers:
        lines.extend(["## Deferred Reader Items", ""])
        for defer in defers:
            lines.append(
                f"- `{defer.code}` (`{defer.source_doc}` chunk {defer.chunk_index}): "
                f"{_safe_inline(defer.reason)}"
            )
            if defer.candidate is not None:
                lines.extend(_quote_block(defer.candidate.quote))
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"
