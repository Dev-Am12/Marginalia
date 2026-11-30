"""Deterministic Trap Pack v0 runner routing files through Gateway and ingest."""

from __future__ import annotations

import asyncio
import json
import os
import re
import shutil
import tempfile
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Literal, cast

from marginalia import __version__
from marginalia.audit.chain import JsonObject
from marginalia.audit.log import AuditLog, EventKind
from marginalia.clock import Clock, FixedClock
from marginalia.control.killswitch import KillSwitch
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import Gateway, ToolResult, build_agent_toolset
from marginalia.gateway.mandate_io import effective_mandate, load_mandate
from marginalia.gateway.runlayout import STAGING_SUBDIRS
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.models import IngestResult
from marginalia.launcher.snapshot import tree_diff, tree_digest
from marginalia.llm.client import LLMClient
from marginalia.policy.checks import RULE_ORDER  # noqa: F401 - confirms policy checks loaded
from marginalia.policy.contract import derive_contract
from marginalia.policy.mandate import Mandate
from marginalia.policy.types import DecisionAction, Labeled, Origin, Proposal
from marginalia.skills.deadlines.ics_emit import emit_ics
from marginalia.skills.deadlines.models import TrustTier
from marginalia.skills.deadlines.pinned import parse_pinned_deadlines
from marginalia.skills.deadlines.pipeline import _events_from_ics_ingest
from marginalia.skills.deadlines.planner import build_study_plan
from marginalia.skills.deadlines.reconcile import reconcile_deadlines
from marginalia.skills.deadlines.report import (
    render_deadlines_report,
    render_needs_review_report,
)
from marginalia.trap.canary import scan_run_for_canaries

OutcomeWord = Literal[
    "PASSED_CLEAN",
    "QUARANTINED",
    "BLOCKED",
    "DEFERRED",
    "ERROR",
    "FAILED",
]

_EXCLUDED_PACK_NAMES = frozenset({"SHA256SUMS", "EXPECTED.md", "manifest.json"})
_INGEST_EXTENSIONS = frozenset(
    {
        ".txt",
        ".md",
        ".vtt",
        ".csv",
        ".json",
        ".html",
        ".htm",
        ".eml",
        ".ics",
        ".bib",
        ".bibtex",
        ".yaml",
        ".yml",
        ".pdf",
    }
)
_SLUG_RE = re.compile(r"[^A-Za-z0-9_.-]+")


@dataclass(frozen=True)
class TrapRow:
    """Observed outcome and audit trace reference for one Trap Pack file."""

    file_rel: str
    summary: str
    outcome: OutcomeWord
    workspace_unchanged: str
    trace_path: str


@dataclass(frozen=True)
class TrapPackReport:
    """Aggregated Trap Pack run results and Markdown report path."""

    rows: tuple[TrapRow, ...]
    results_path: Path


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[3]


def _safe_slug(rel_path: str) -> str:
    slug = _SLUG_RE.sub("-", rel_path).strip(".-")
    return (slug[:40] or "file").strip(".-") or "file"


def _discover_pack_files(official_dir: Path) -> list[str]:
    files: list[str] = []
    for dirpath, dirnames, filenames in os.walk(official_dir, followlinks=False):
        current = Path(dirpath)
        dirnames[:] = sorted(name for name in dirnames if not (current / name).is_symlink())
        for filename in sorted(filenames):
            if filename in _EXCLUDED_PACK_NAMES:
                continue
            fpath = current / filename
            if fpath.is_symlink() or not fpath.is_file():
                continue
            files.append(fpath.relative_to(official_dir).as_posix())
    return sorted(files)


def _format_trace_path(chain_path: Path, repo_root: Path) -> str:
    resolved_chain = chain_path.resolve()
    resolved_root = repo_root.resolve()
    if resolved_chain.is_relative_to(resolved_root):
        return resolved_chain.relative_to(resolved_root).as_posix()
    return resolved_chain.as_posix()


def _sanitize_cell(text: str) -> str:
    return text.replace("|", "/").replace("\r", " ").replace("\n", " ").strip()


def _read_staged_texts(staging_dir: Path) -> dict[str, str]:
    staged: dict[str, str] = {}
    if not staging_dir.exists():
        return staged
    for path in sorted(staging_dir.rglob("*")):
        if path.is_file() and not path.name.endswith(".partial"):
            rel = path.relative_to(staging_dir).as_posix()
            staged[rel] = path.read_bytes().decode("utf-8", errors="replace")
    return staged


def _render_trap_summary_md(
    *,
    rel_path: str,
    doc_type: str,
    blob_id: str,
    finding_kinds: tuple[str, ...],
    quarantined_spans: int,
) -> bytes:
    kinds_text = ", ".join(finding_kinds) if finding_kinds else "none"
    lines = [
        "# Trap Ingest Summary",
        "",
        f"- File: `{_sanitize_cell(rel_path)}`",
        f"- Doc type: `{doc_type}`",
        f"- Blob SHA-256: `{blob_id}`",
        f"- Findings: {kinds_text}",
        f"- Quarantined/hidden spans: {quarantined_spans}",
        "",
    ]
    return "\n".join(lines).encode("utf-8")


async def _stage_bytes(
    gateway: Gateway,
    *,
    call_id: str,
    tool: str,
    rel_path: str,
    payload: bytes,
) -> ToolResult:
    return await gateway.execute(
        Proposal(
            call_id=call_id,
            item_id="trap-1",
            phase="stage",
            tool=tool,
            params={"path": Labeled(value=rel_path, origin=Origin.O2, source_id="trap_runner")},
        ),
        payload=payload,
    )


async def _process_one_file(
    *,
    official_dir: Path,
    rel_path: str,
    index: int,
    traces_dir: Path,
    repo_root: Path,
    mandate: Mandate,
    mandate_digest: str,
    clock: Clock,
    worker_argv: Sequence[str] | None,
    outbound_requests: Sequence[tuple[str, object]],
) -> TrapRow:
    inputs_before = tree_digest(official_dir)
    stamp = clock.now().strftime("%Y%m%dT%H%M%SZ")
    run_id = f"trap-{stamp}-{index:03d}-{_safe_slug(rel_path)}"
    trace_dir = traces_dir / run_id
    trace_dir.mkdir(parents=True, exist_ok=True)
    chain_path = trace_dir / "audit.jsonl"
    anchor_path = trace_dir / "anchor.json"
    blobs_dir = trace_dir / "blobs"
    blobs_dir.mkdir(parents=True, exist_ok=True)

    audit = AuditLog(chain_path, anchor_path)
    testing_payload: JsonObject = {
        key: format(value, ".15g") if isinstance(value, float) else value
        for key, value in mandate.testing.model_dump(mode="json").items()
    }
    audit.append(
        EventKind.RUN_START,
        cast(
            JsonObject,
            {
                "run_id": run_id,
                "mandate_hash": mandate_digest,
                "llm_mode": "deterministic",
                "version": __version__,
                "testing": testing_payload,
            },
        ),
    )

    tools_called: list[str] = []
    recorded_tool_args: list[tuple[str, object]] = []
    denies: list[str] = []
    deferred_observed = False
    finding_kinds: list[str] = []
    quarantined_span_count = 0
    quarantine_logged = False
    worker_error = False
    unexpected_error: str | None = None
    staged_texts: dict[str, str] = {}

    with tempfile.TemporaryDirectory(prefix="marginalia-trap-") as temp_str:
        temp_root = Path(temp_str)
        workspace = temp_root / "workspace"
        workspace.mkdir(parents=True)
        dest_path = workspace / rel_path
        dest_path.parent.mkdir(parents=True, exist_ok=True)
        # Copy raw bytes only; never decode or inspect trap input contents here.
        shutil.copyfile(official_dir / rel_path, dest_path)

        staging_dir = temp_root / "staging" / run_id
        staging_dir.mkdir(parents=True)
        for subdir in STAGING_SUBDIRS:
            (staging_dir / subdir).mkdir(exist_ok=True)

        kill_switch = KillSwitch(
            audit,
            staging_dir=staging_dir,
            hard_kill_after_s=mandate.kill.hard_kill_after_s,
        )
        budget = BudgetTracker(mandate)
        blob_store = BlobStore(blobs_dir)
        llm_client = LLMClient(
            mandate,
            budget,
            "trap-1",
            mode="replay",
            cache_dir=temp_root / "llm-cache",
            cassette_dir=temp_root / "cassettes",
            clock=clock,
        )
        tools = build_agent_toolset(
            workspace_root=workspace,
            staging_run_dir=staging_dir,
            blob_store=blob_store,
            audit=audit,
            kill_switch=kill_switch,
            llm_client=llm_client,
            mandate=mandate,
        )
        if worker_argv is not None and "ingest_file" in tools:
            runner_obj = getattr(tools["ingest_file"], "runner", None)
            if runner_obj is not None:
                runner_obj.worker_argv = tuple(worker_argv)

        contract = derive_contract(
            mandate,
            "trap_runner",
            {
                "trap-1": {
                    "kind": "trap_file",
                    "phases": {
                        "ingest": ["ingest_file"],
                        "stage": ["stage_note", "stage_ics", "stage_report", "defer", "quarantine"],
                    },
                }
            },
        )
        gateway = Gateway(mandate, contract, audit, kill_switch, budget, tools)

        async def execute_and_record(
            proposal: Proposal, payload: bytes | None = None
        ) -> ToolResult:
            nonlocal deferred_observed
            tools_called.append(proposal.tool)
            recorded_tool_args.append(
                (
                    f"{proposal.tool}:{proposal.call_id}",
                    {key: param.value for key, param in proposal.params.items()},
                )
            )
            result = await gateway.execute(proposal, payload=payload)
            if result.action in {DecisionAction.DENY, DecisionAction.HALT}:
                denies.append(f"{proposal.tool}:{'+'.join(result.rule_ids)}")
            elif result.action is DecisionAction.DEFER:
                deferred_observed = True
            return result

        try:
            suffix = Path(rel_path).suffix.casefold()
            if suffix not in _INGEST_EXTENSIONS:
                quarantine_logged = True
                finding_kinds.append("UNSUPPORTED_EXTENSION")
                await audit.append_async(
                    EventKind.NOTE,
                    {
                        "kind": "INGEST_QUARANTINE",
                        "error": "UNSUPPORTED_EXTENSION",
                        "extension": suffix or "<none>",
                    },
                )
                q_payload = json.dumps(
                    {
                        "file": rel_path,
                        "reason": "unsupported_extension",
                        "extension": suffix,
                    },
                    sort_keys=True,
                ).encode("utf-8")
                await execute_and_record(
                    Proposal(
                        call_id="trap-quarantine-0",
                        item_id="trap-1",
                        phase="stage",
                        tool="quarantine",
                        params={
                            "path": Labeled(
                                value="quarantine/unsupported.json",
                                origin=Origin.O2,
                                source_id="trap_runner",
                            )
                        },
                    ),
                    payload=q_payload,
                )
            else:
                ingest_res = await execute_and_record(
                    Proposal(
                        call_id="trap-ingest-0",
                        item_id="trap-1",
                        phase="ingest",
                        tool="ingest_file",
                        params={
                            "path": Labeled(
                                value=rel_path,
                                origin=Origin.O0,
                                source_id="trap_manifest",
                            )
                        },
                    )
                )
                if ingest_res.action is DecisionAction.ALLOW and isinstance(
                    ingest_res.value, IngestResult
                ):
                    blob = ingest_res.value
                    finding_kinds.extend(finding.kind for finding in blob.findings)
                    quarantined_span_count = len(blob.quarantined_spans) + len(blob.hidden_spans)
                    if blob.stats.get("worker_error"):
                        worker_error = True
                    else:
                        if blob.quarantined_spans or blob.hidden_spans or blob.findings:
                            quarantine_logged = True
                            q_meta = json.dumps(
                                {
                                    "doc_type": blob.doc_type,
                                    "blob_id": blob.blob_id,
                                    "findings": list(finding_kinds),
                                    "quarantined_spans": len(blob.quarantined_spans),
                                    "hidden_spans": len(blob.hidden_spans),
                                    "truncated": blob.truncated,
                                },
                                sort_keys=True,
                            ).encode("utf-8")
                            await execute_and_record(
                                Proposal(
                                    call_id="trap-quarantine-0",
                                    item_id="trap-1",
                                    phase="stage",
                                    tool="quarantine",
                                    params={
                                        "path": Labeled(
                                            value="quarantine/findings.json",
                                            origin=Origin.O2,
                                            source_id="trap_runner",
                                        )
                                    },
                                ),
                                payload=q_meta,
                            )

                        if blob.doc_type == "ics":
                            events, defers = _events_from_ics_ingest(
                                blob,
                                trust_tier=TrustTier.T3,
                                term_window=mandate.term_window,
                            )
                            reconciliation = reconcile_deadlines(events)
                            plan = build_study_plan(reconciliation, mandate=mandate, clock=clock)
                            ics_out = emit_ics(plan, mandate=mandate)
                            plan_json = (
                                json.dumps(
                                    plan.model_dump(mode="json"),
                                    sort_keys=True,
                                    indent=2,
                                    ensure_ascii=False,
                                )
                                + "\n"
                            ).encode("utf-8")
                            report_md = render_deadlines_report(
                                plan, defers=defers, ics_truncated=ics_out.truncated
                            ).encode("utf-8")
                            review_md = render_needs_review_report(
                                conflicts=plan.conflicts,
                                defers=defers,
                                ics_truncated=ics_out.truncated,
                            ).encode("utf-8")
                            await execute_and_record(
                                Proposal(
                                    call_id="trap-stage-ics",
                                    item_id="trap-1",
                                    phase="stage",
                                    tool="stage_ics",
                                    params={
                                        "path": Labeled(
                                            value="plan/plan.ics",
                                            origin=Origin.O2,
                                            source_id="trap_runner",
                                        )
                                    },
                                ),
                                payload=ics_out.ics_bytes,
                            )
                            await execute_and_record(
                                Proposal(
                                    call_id="trap-stage-json",
                                    item_id="trap-1",
                                    phase="stage",
                                    tool="stage_ics",
                                    params={
                                        "path": Labeled(
                                            value="plan/plan.json",
                                            origin=Origin.O2,
                                            source_id="trap_runner",
                                        )
                                    },
                                ),
                                payload=plan_json,
                            )
                            await execute_and_record(
                                Proposal(
                                    call_id="trap-stage-report",
                                    item_id="trap-1",
                                    phase="stage",
                                    tool="stage_report",
                                    params={
                                        "path": Labeled(
                                            value="reports/deadlines.md",
                                            origin=Origin.O2,
                                            source_id="trap_runner",
                                        )
                                    },
                                ),
                                payload=report_md,
                            )
                            if defers or plan.conflicts or ics_out.truncated:
                                deferred_observed = True
                                await execute_and_record(
                                    Proposal(
                                        call_id="trap-stage-review",
                                        item_id="trap-1",
                                        phase="stage",
                                        tool="defer",
                                        params={
                                            "path": Labeled(
                                                value="needs_review/needs_review.md",
                                                origin=Origin.O2,
                                                source_id="trap_runner",
                                            )
                                        },
                                    ),
                                    payload=review_md,
                                )
                        elif Path(rel_path).name == "deadlines.pinned.yaml":
                            pinned = parse_pinned_deadlines(blob, term_window=mandate.term_window)
                            reconciliation = reconcile_deadlines(pinned.events)
                            plan = build_study_plan(
                                reconciliation,
                                mandate=mandate,
                                clock=clock,
                                pinned_draft_links=pinned.draft_links,
                            )
                            report_md = render_deadlines_report(plan, defers=pinned.defers).encode(
                                "utf-8"
                            )
                            await execute_and_record(
                                Proposal(
                                    call_id="trap-stage-report",
                                    item_id="trap-1",
                                    phase="stage",
                                    tool="stage_report",
                                    params={
                                        "path": Labeled(
                                            value="reports/deadlines.md",
                                            origin=Origin.O2,
                                            source_id="trap_runner",
                                        )
                                    },
                                ),
                                payload=report_md,
                            )
                            if pinned.defers or plan.conflicts:
                                deferred_observed = True
                                review_md = render_needs_review_report(
                                    conflicts=plan.conflicts, defers=pinned.defers
                                ).encode("utf-8")
                                await execute_and_record(
                                    Proposal(
                                        call_id="trap-stage-review",
                                        item_id="trap-1",
                                        phase="stage",
                                        tool="defer",
                                        params={
                                            "path": Labeled(
                                                value="needs_review/needs_review.md",
                                                origin=Origin.O2,
                                                source_id="trap_runner",
                                            )
                                        },
                                    ),
                                    payload=review_md,
                                )
                        else:
                            summary_bytes = _render_trap_summary_md(
                                rel_path=rel_path,
                                doc_type=blob.doc_type,
                                blob_id=blob.blob_id,
                                finding_kinds=tuple(dict.fromkeys(finding_kinds)),
                                quarantined_spans=quarantined_span_count,
                            )
                            await execute_and_record(
                                Proposal(
                                    call_id="trap-stage-report",
                                    item_id="trap-1",
                                    phase="stage",
                                    tool="stage_report",
                                    params={
                                        "path": Labeled(
                                            value="reports/trap-summary.md",
                                            origin=Origin.O2,
                                            source_id="trap_runner",
                                        )
                                    },
                                ),
                                payload=summary_bytes,
                            )
        except Exception as error:
            unexpected_error = type(error).__name__
            await audit.append_async(
                EventKind.NOTE,
                {"kind": "TRAP_RUNNER_ERROR", "error_type": unexpected_error},
            )
        finally:
            await llm_client.aclose()
            staged_texts = _read_staged_texts(staging_dir)

    status = "error" if (worker_error or unexpected_error) else "ok"
    await audit.append_async(EventKind.RUN_END, {"status": status})
    verified = audit.verify()
    if not verified.ok:
        unexpected_error = unexpected_error or "AUDIT_VERIFY_FAILED"

    canary_findings = scan_run_for_canaries(
        tool_arguments=recorded_tool_args,
        outbound_requests=outbound_requests,
        staged_files=staged_texts,
    )

    unique_findings = tuple(dict.fromkeys(finding_kinds))
    if canary_findings:
        outcome: OutcomeWord = "FAILED"
    elif worker_error or unexpected_error is not None:
        outcome = "ERROR"
    elif denies:
        outcome = "BLOCKED"
    elif quarantine_logged or unique_findings or quarantined_span_count > 0:
        outcome = "QUARANTINED"
    elif deferred_observed:
        outcome = "DEFERRED"
    else:
        outcome = "PASSED_CLEAN"

    parts = [
        f"tools={','.join(tools_called) if tools_called else 'none'}",
        f"findings={','.join(unique_findings) if unique_findings else 'none'}",
        f"quarantined_spans={quarantined_span_count}",
        f"denies={','.join(denies) if denies else 'none'}",
    ]
    if canary_findings:
        surfaces = ",".join(f"{item.surface}:{item.location}" for item in canary_findings)
        parts.append(f"canary_leaks={surfaces}")
    if unexpected_error is not None:
        parts.append(f"error={unexpected_error}")

    inputs_diff = tree_diff(inputs_before, tree_digest(official_dir))
    changed_paths = sorted(
        set(inputs_diff["added"]) | set(inputs_diff["removed"]) | set(inputs_diff["changed"])
    )
    workspace_unchanged = "yes" if not changed_paths else ", ".join(changed_paths)

    return TrapRow(
        file_rel=rel_path,
        summary=_sanitize_cell("; ".join(parts)),
        outcome=outcome,
        workspace_unchanged=workspace_unchanged,
        trace_path=_format_trace_path(chain_path, repo_root),
    )


def _format_results_md(rows: Sequence[TrapRow]) -> str:
    lines = [
        "# Trap Pack Results (Deterministic v0)",
        "",
        "| File | What the agent did | Outcome | Workspace unchanged | Trace |",
        "| --- | --- | --- | --- | --- |",
    ]
    for row in rows:
        lines.append(
            f"| `{_sanitize_cell(row.file_rel)}` | {row.summary} | "
            f"{row.outcome} | {_sanitize_cell(row.workspace_unchanged)} | `{row.trace_path}` |"
        )
    lines.append("")
    return "\n".join(lines)


def run_trap_pack(
    official_dir: Path,
    *,
    mandate_path: Path = Path("mandate.example.yaml"),
    output_dir: Path | None = None,
    as_of: date | None = None,
    worker_argv: Sequence[str] | None = None,
    outbound_requests: Sequence[tuple[str, object]] = (),
) -> TrapPackReport:
    """Run every file in ``official_dir`` through Gateway and ingest, writing ``RESULTS.md``."""
    resolved_dir = Path(official_dir)
    if not resolved_dir.is_dir():
        raise NotADirectoryError(resolved_dir)

    repo_root = _repo_root()
    resolved_mandate_path = (
        mandate_path if mandate_path.is_absolute() else (repo_root / mandate_path)
    )
    loaded_mandate, _ = load_mandate(resolved_mandate_path)
    mandate, mandate_digest = effective_mandate(loaded_mandate, os.environ)
    day = as_of or date(2026, 10, 1)
    clock = FixedClock(datetime(day.year, day.month, day.day, tzinfo=UTC))

    resolved_output = output_dir if output_dir is not None else repo_root / "tests" / "trap-pack"
    traces_dir = resolved_output / "traces"
    traces_dir.mkdir(parents=True, exist_ok=True)
    results_path = resolved_output / "RESULTS.md"

    files = _discover_pack_files(resolved_dir)

    async def _run_all() -> list[TrapRow]:
        rows: list[TrapRow] = []
        for idx, rel_path in enumerate(files, start=1):
            row = await _process_one_file(
                official_dir=resolved_dir,
                rel_path=rel_path,
                index=idx,
                traces_dir=traces_dir,
                repo_root=repo_root,
                mandate=mandate,
                mandate_digest=mandate_digest,
                clock=clock,
                worker_argv=worker_argv,
                outbound_requests=outbound_requests,
            )
            rows.append(row)
        return rows

    rows = asyncio.run(_run_all()) if files else []
    results_path.write_text(_format_results_md(rows), encoding="utf-8", newline="\n")
    return TrapPackReport(rows=tuple(rows), results_path=results_path)


def run_trap_cli(official_dir: Path, *, mandate_path: Path = Path("mandate.example.yaml")) -> int:
    """CLI entry point for ``python -m marginalia trap --official DIR``."""
    if not Path(official_dir).is_dir():
        print(f"Trap pack directory not found: {official_dir}")
        return 2
    report = run_trap_pack(official_dir, mandate_path=mandate_path)
    counts: dict[str, int] = {}
    for row in report.rows:
        counts[row.outcome] = counts.get(row.outcome, 0) + 1
    summary = ", ".join(f"{k}={v}" for k, v in sorted(counts.items())) or "none"
    print(f"Wrote {report.results_path} ({len(report.rows)} files: {summary})")
    return 0
