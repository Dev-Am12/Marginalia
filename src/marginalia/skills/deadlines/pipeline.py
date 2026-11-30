"""End-to-end gateway-mediated deadline pipeline."""

from __future__ import annotations

import json
import re
from collections.abc import Sequence
from datetime import date, datetime
from pathlib import Path

from marginalia.clock import Clock
from marginalia.gateway.gateway import Gateway, ToolResult
from marginalia.ingest.models import IngestResult
from marginalia.policy.mandate import TermWindow
from marginalia.policy.types import DecisionAction, Labeled, Origin, Proposal
from marginalia.readers.deadlines import DeadlineDefer, DeadlineExtractionResult
from marginalia.skills.deadlines.models import DeadlineEvent, DeadlineKind, TrustTier

from .ics_emit import emit_ics
from .pinned import PinnedDraftLink, parse_pinned_deadlines
from .planner import StudyPlan, build_study_plan
from .reconcile import ReconciliationResult, reconcile_deadlines
from .report import render_deadlines_report, render_needs_review_report
from .tiers import tier_from_mandate

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_COURSE_PREFIX_RE = re.compile(r"^([A-Za-z]{2,10}\s*\d{2,4}[A-Za-z]?)\s*[:\-]\s*(.+)$")


class DeadlinePipelineError(RuntimeError):
    """Raised when the gateway halts or rejects a required staged output."""


class DeadlinePipelineResult(StudyPlan):
    """Complete result returned by ``run_deadline_path``."""

    reconciliation: ReconciliationResult
    ics_bytes: bytes
    plan_json_bytes: bytes
    report_markdown: str
    needs_review_markdown: str
    staged_paths: dict[str, str]
    defers: tuple[DeadlineDefer, ...] = ()
    ics_truncated: bool = False


def _is_draft_path(relative_path: str) -> bool:
    parts = [part.casefold() for part in Path(relative_path.replace("\\", "/")).parts[:-1]]
    return "drafts" in parts


def _resolve_item_id(gateway: Gateway, item_id: str | None) -> str:
    if item_id is not None:
        return item_id
    item_ids = [item.item_id for item in gateway.contract.items]
    if "deadlines" in item_ids:
        return "deadlines"
    if len(item_ids) == 1:
        return item_ids[0]
    return "deadlines"


def _parse_ics_due(raw: str) -> datetime | date | None:
    stripped = raw.strip()
    if _ISO_DATE_RE.fullmatch(stripped):
        try:
            return date.fromisoformat(stripped)
        except ValueError:
            return None
    try:
        parsed = datetime.fromisoformat(stripped)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _events_from_ics_ingest(
    blob: IngestResult,
    *,
    trust_tier: TrustTier,
    term_window: TermWindow,
) -> tuple[list[DeadlineEvent], list[DeadlineDefer]]:
    events: list[DeadlineEvent] = []
    defers: list[DeadlineDefer] = []
    for index, cal_event in enumerate(blob.events):
        summary = cal_event.summary.value.strip() if cal_event.summary is not None else ""
        due_text = (
            cal_event.due.value.strip()
            if cal_event.due is not None
            else cal_event.dtstart.value.strip()
            if cal_event.dtstart is not None
            else ""
        )
        if not summary or not due_text:
            continue
        parsed_due = _parse_ics_due(due_text)
        if parsed_due is None:
            defers.append(
                DeadlineDefer(
                    code="bad_date",
                    reason=f"ICS event {index} has invalid or naive due date",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue
        due_day = parsed_due.date() if isinstance(parsed_due, datetime) else parsed_due
        if not (term_window.start <= due_day <= term_window.end):
            defers.append(
                DeadlineDefer(
                    code="outside_term",
                    reason=f"ICS event {due_day.isoformat()} outside mandate term window",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue
        match = _COURSE_PREFIX_RE.match(summary)
        if match:
            course = match.group(1).strip()
            title = match.group(2).strip()
        else:
            course = "GENERAL"
            title = summary
        events.append(
            DeadlineEvent(
                course=course,
                title=title,
                kind=DeadlineKind.OTHER,
                due_iso=parsed_due,
                weight_pct=None,
                source_doc=blob.blob_id,
                source_quote=summary[:300],
                trust_tier=trust_tier,
                tentative=False,
                alternatives=[],
            )
        )
    return events, defers


async def _stage_output(
    gateway: Gateway,
    *,
    call_id: str,
    item_id: str,
    phase: str,
    tool: str,
    rel_path: str,
    payload: bytes,
) -> str:
    result = await gateway.execute(
        Proposal(
            call_id=call_id,
            item_id=item_id,
            phase=phase,
            tool=tool,
            params={
                "path": Labeled(value=rel_path, origin=Origin.O2, source_id="deadline_planner")
            },
        ),
        payload=payload,
    )
    if result.action is not DecisionAction.ALLOW or not isinstance(result.value, str):
        raise DeadlinePipelineError(f"gateway rejected staged write {rel_path}: {result.action}")
    return result.value


def _unwrap_reader_result(result: ToolResult) -> DeadlineExtractionResult | None:
    raw = result.value
    if isinstance(raw, Labeled):
        raw = raw.value
    return raw if isinstance(raw, DeadlineExtractionResult) else None


def _numbered_relpath(subdir: str, stem: str, ext: str, trigger_index: int | None) -> str:
    if trigger_index is None:
        return f"{subdir}/{stem}{ext}"
    return f"{subdir}/{stem}-{trigger_index:03d}{ext}"


async def run_deadline_path(
    gateway: Gateway,
    files: Sequence[str],
    clock: Clock,
    *,
    item_id: str | None = None,
    phase: str = "default",
    ingest_phase: str | None = None,
    extract_phase: str | None = None,
    stage_phase: str | None = None,
    trigger_index: int | None = None,
) -> DeadlinePipelineResult:
    """Ingest workspace files, extract/reconcile deadlines, and stage all outputs via Gateway."""
    if trigger_index is not None and trigger_index < 1:
        raise ValueError("trigger_index must be >= 1")
    resolved_item = _resolve_item_id(gateway, item_id)
    resolved_ingest_phase = ingest_phase or phase
    resolved_extract_phase = extract_phase or phase
    resolved_stage_phase = stage_phase or phase
    draft_paths: list[str] = []
    source_paths: list[str] = []
    for raw_path in sorted(dict.fromkeys(files)):
        cleaned = raw_path.replace("\\", "/")
        if _is_draft_path(cleaned):
            draft_paths.append(cleaned)
        else:
            source_paths.append(cleaned)

    all_events: list[DeadlineEvent] = []
    all_defers: list[DeadlineDefer] = []
    pinned_draft_links: list[PinnedDraftLink] = []

    for index, rel_path in enumerate(source_paths):
        ingest_res = await gateway.execute(
            Proposal(
                call_id=f"{resolved_item}-ingest-{index}",
                item_id=resolved_item,
                phase=resolved_ingest_phase,
                tool="ingest_file",
                params={
                    "path": Labeled(
                        value=rel_path, origin=Origin.O0, source_id="workspace_manifest"
                    )
                },
            )
        )
        if ingest_res.action is DecisionAction.HALT:
            raise DeadlinePipelineError(f"gateway halted during ingest of {rel_path}")
        if ingest_res.action is not DecisionAction.ALLOW or not isinstance(
            ingest_res.value, IngestResult
        ):
            all_defers.append(
                DeadlineDefer(
                    code="extraction_failed",
                    reason=f"ingest denied for {rel_path}: {','.join(ingest_res.rule_ids)}",
                    source_doc="0" * 64,
                    chunk_index=index,
                )
            )
            continue

        blob = ingest_res.value
        trust_tier = tier_from_mandate(gateway.mandate, rel_path)
        if trust_tier is TrustTier.T0:
            pinned_res = parse_pinned_deadlines(blob, term_window=gateway.mandate.term_window)
            all_events.extend(pinned_res.events)
            pinned_draft_links.extend(pinned_res.draft_links)
            all_defers.extend(pinned_res.defers)
            continue

        if blob.doc_type == "ics":
            ics_events, ics_defers = _events_from_ics_ingest(
                blob,
                trust_tier=trust_tier,
                term_window=gateway.mandate.term_window,
            )
            all_events.extend(ics_events)
            all_defers.extend(ics_defers)
            continue

        if not blob.text.value.strip():
            finding_kinds = (
                ",".join(dict.fromkeys(finding.kind for finding in blob.findings))
                if blob.findings
                else "none"
            )
            all_defers.append(
                DeadlineDefer(
                    code="empty_text",
                    reason=f"no text extracted from {rel_path}: findings {finding_kinds}",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue

        reader_res = await gateway.execute(
            Proposal(
                call_id=f"{resolved_item}-read-{index}",
                item_id=resolved_item,
                phase=resolved_extract_phase,
                tool="extract_deadlines",
                params={
                    "blob_id": Labeled(
                        value=blob.blob_id, origin=Origin.O2, source_id=f"ingest:{rel_path}"
                    )
                },
            )
        )
        if reader_res.action is DecisionAction.HALT:
            raise DeadlinePipelineError(f"gateway halted during reader on {rel_path}")
        if reader_res.action is not DecisionAction.ALLOW:
            all_defers.append(
                DeadlineDefer(
                    code="extraction_failed",
                    reason=f"reader denied for {rel_path}: {','.join(reader_res.rule_ids)}",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue

        extraction = _unwrap_reader_result(reader_res)
        if extraction is None:
            all_defers.append(
                DeadlineDefer(
                    code="extraction_failed",
                    reason=f"reader returned unexpected payload for {rel_path}",
                    source_doc=blob.blob_id,
                    chunk_index=index,
                )
            )
            continue

        all_events.extend(
            event.model_copy(update={"trust_tier": trust_tier}) for event in extraction.events
        )
        all_defers.extend(extraction.defers)

    reconciliation = reconcile_deadlines(all_events)
    plan = build_study_plan(
        reconciliation,
        mandate=gateway.mandate,
        clock=clock,
        draft_paths=draft_paths,
        pinned_draft_links=pinned_draft_links,
    )
    ics_result = emit_ics(plan, mandate=gateway.mandate)
    plan_json_bytes = (
        json.dumps(
            plan.model_dump(mode="json"),
            sort_keys=True,
            indent=2,
            ensure_ascii=False,
        )
        + "\n"
    ).encode("utf-8")
    report_md = render_deadlines_report(
        plan,
        defers=all_defers,
        ics_truncated=ics_result.truncated,
    )
    needs_review_md = render_needs_review_report(
        conflicts=plan.conflicts,
        defers=all_defers,
        ics_truncated=ics_result.truncated,
    )

    ics_rel = _numbered_relpath("plan", "plan", ".ics", trigger_index)
    json_rel = _numbered_relpath("plan", "plan", ".json", trigger_index)
    report_rel = _numbered_relpath("reports", "deadlines", ".md", trigger_index)
    review_rel = _numbered_relpath("needs_review", "needs_review", ".md", trigger_index)

    staged_paths = {
        ics_rel: await _stage_output(
            gateway,
            call_id=f"{resolved_item}-stage-ics",
            item_id=resolved_item,
            phase=resolved_stage_phase,
            tool="stage_ics",
            rel_path=ics_rel,
            payload=ics_result.ics_bytes,
        ),
        json_rel: await _stage_output(
            gateway,
            call_id=f"{resolved_item}-stage-json",
            item_id=resolved_item,
            phase=resolved_stage_phase,
            tool="stage_ics",
            rel_path=json_rel,
            payload=plan_json_bytes,
        ),
        report_rel: await _stage_output(
            gateway,
            call_id=f"{resolved_item}-stage-report",
            item_id=resolved_item,
            phase=resolved_stage_phase,
            tool="stage_report",
            rel_path=report_rel,
            payload=report_md.encode("utf-8"),
        ),
        review_rel: await _stage_output(
            gateway,
            call_id=f"{resolved_item}-stage-review",
            item_id=resolved_item,
            phase=resolved_stage_phase,
            tool="defer",
            rel_path=review_rel,
            payload=needs_review_md.encode("utf-8"),
        ),
    }

    return DeadlinePipelineResult(
        generated_on=plan.generated_on,
        items=plan.items,
        conflicts=plan.conflicts,
        reconciliation=reconciliation,
        ics_bytes=ics_result.ics_bytes,
        plan_json_bytes=plan_json_bytes,
        report_markdown=report_md,
        needs_review_markdown=needs_review_md,
        staged_paths=staged_paths,
        defers=tuple(all_defers),
        ics_truncated=ics_result.truncated,
    )
