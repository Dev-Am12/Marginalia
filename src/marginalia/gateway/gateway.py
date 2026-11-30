"""The sole policy-checked execution path for tools."""

from __future__ import annotations

import asyncio
import inspect
import re
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from typing import cast

from marginalia.audit.chain import JsonObject
from marginalia.audit.log import (
    AuditAppendError,
    AuditLog,
    AuditStateError,
    EventKind,
    KillRefused,
)
from marginalia.control.killswitch import KillFinalityError, KillSwitch
from marginalia.ingest.blobs import BlobStore
from marginalia.ingest.models import IngestResult, UntrustedText
from marginalia.llm.client import LLMClient
from marginalia.policy.contract import RunContract
from marginalia.policy.decide import decide as policy_decide
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import get_tool
from marginalia.policy.types import (
    Decision,
    DecisionAction,
    Labeled,
    Origin,
    PolicyState,
    Proposal,
    ToolClass,
)
from marginalia.readers.deadlines import DeadlineExtractionResult, extract_deadlines
from marginalia.skills.deadlines.models import TrustTier
from marginalia.trap.canary import scan_staged_file

from .budget import BudgetExceeded, BudgetTracker

_BLOB_ID_RE = re.compile(r"^[0-9a-f]{64}$")

ToolCallable = Callable[..., object]


@dataclass(frozen=True)
class ToolResult:
    action: DecisionAction
    status: str
    rule_ids: tuple[str, ...]
    value: object | None = None


class _GatewayKillRefused(RuntimeError):
    """Raised when a kill wins before the gateway commits an intent."""


class Gateway:
    def __init__(
        self,
        mandate: Mandate,
        contract: RunContract,
        audit: AuditLog,
        kill_switch: KillSwitch,
        budget: BudgetTracker,
        tools: Mapping[str, ToolCallable],
    ) -> None:
        if kill_switch.audit is not audit:
            raise ValueError("gateway and kill switch must share one audit log")
        self.mandate = mandate
        self.contract = contract
        self.audit = audit
        self.kill_switch = kill_switch
        self.budget = budget
        self.tools = dict(tools)

    @staticmethod
    def _decision_record(decision: Decision, proposal: Proposal) -> JsonObject:
        return cast(
            JsonObject,
            {
                "action": decision.action.value,
                "rule_ids": list(decision.rule_ids),
                "reason": decision.reason,
                "severity": decision.severity,
                "call_id": proposal.call_id,
                "item_id": proposal.item_id,
                "tool": proposal.tool,
            },
        )

    def _gateway_labels(self, proposal: Proposal) -> Proposal:
        """Reissue origins through the registered parameter allowlist."""
        spec = get_tool(proposal.tool)
        if spec is None:
            return proposal
        labels: dict[str, Labeled[object]] = {}
        for name, labeled in proposal.params.items():
            param_spec = spec.params.get(name)
            if param_spec is None:
                labels[name] = labeled
                continue
            incoming = labeled.origin
            if incoming not in param_spec.allowed_origins:
                incoming = Origin.O5
            labels[name] = Labeled(
                value=labeled.value,
                origin=incoming,
                source_id=f"gateway:{proposal.tool}:{name}",
            )
        return proposal.model_copy(update={"params": labels})

    async def _record_decision(self, decision: Decision, proposal: Proposal) -> bool:
        try:
            await self.audit.append_async(
                EventKind.DECISION,
                self._decision_record(decision, proposal),
            )
            return True
        except AuditAppendError:
            return False

    async def _canary_tripwire(self, proposal: Proposal) -> ToolResult:
        decision = Decision(
            action=DecisionAction.HALT,
            rule_ids=("CANARY_TRIPWIRE",),
            reason="staged output canary detected",
            severity="high",
        )

        def record_and_trigger() -> bool:
            with self.audit.audit_commit_lock:
                self.kill_switch.trigger(
                    "canary_tripwire",
                    "staged output canary detected",
                )
                try:
                    self.audit.append(
                        EventKind.DECISION,
                        self._decision_record(decision, proposal),
                    )
                except (AuditAppendError, AuditStateError):
                    return False
                return True

        recorded = await asyncio.to_thread(record_and_trigger)
        if recorded:
            return ToolResult(DecisionAction.HALT, "canary_tripwire", decision.rule_ids)
        return ToolResult(DecisionAction.HALT, "canary_tripwire_audit_failed", decision.rule_ids)

    async def _record_outcome(self, call_id: str, status: str) -> bool:
        try:
            await self.audit.append_async(
                EventKind.OUTCOME,
                {
                    "call_id": call_id,
                    "status": status,
                    "data": {},
                },
            )
            return True
        except (AuditAppendError, AuditStateError):
            return False

    def _outcome_ok(self, call_id: str) -> None:
        """Close a non-staged call as ok unless a kill was requested (INV-9)."""
        with self.audit.audit_commit_lock:
            if self.kill_switch.is_killed():
                raise _GatewayKillRefused
            self.audit.append(
                EventKind.OUTCOME,
                {"call_id": call_id, "status": "ok", "data": {}},
            )

    async def _record_outcome_ok(self, call_id: str) -> bool:
        try:
            await asyncio.to_thread(self._outcome_ok, call_id)
            return True
        except (AuditAppendError, AuditStateError):
            return False

    def _state(self, item_id: str) -> PolicyState:
        return self.budget.snapshot(
            item_id,
            audit_ok=not self.audit.failed,
            kill_requested=self.kill_switch.is_killed(),
        )

    def _intent(self, proposal: Proposal) -> None:
        with self.audit.audit_commit_lock:
            if self.kill_switch.is_killed():
                raise _GatewayKillRefused
            self.audit.intent(
                proposal.call_id,
                proposal.tool,
                {"item_id": proposal.item_id, "phase": proposal.phase},
            )

    async def _append_intent(self, proposal: Proposal) -> None:
        await asyncio.to_thread(self._intent, proposal)

    async def _call_stage_tool(
        self,
        tool: ToolCallable,
        proposal: Proposal,
        payload: bytes | None,
    ) -> object:
        def guarded_call() -> object:
            with self.audit.commit_guard(
                proposal.call_id,
                self.kill_switch.is_killed,
            ) as guard:
                result = tool(proposal, payload)
                if inspect.isawaitable(result):
                    raise TypeError("stage-write tools must be synchronous")
                guard.log_outcome(proposal.call_id, "ok", {})
                return result

        worker = asyncio.create_task(asyncio.to_thread(guarded_call))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            await asyncio.shield(worker)
            raise

    async def _call_tool(
        self,
        tool_spec_class: ToolClass,
        tool: ToolCallable,
        proposal: Proposal,
        payload: bytes | None,
    ) -> tuple[object, bool]:
        if tool_spec_class is ToolClass.STAGE_WRITE:
            return await self._call_stage_tool(tool, proposal, payload), True
        result = tool(proposal)
        if inspect.isawaitable(result):
            result = await cast(Awaitable[object], result)
        return result, False

    async def execute(self, proposal: Proposal, payload: bytes | None = None) -> ToolResult:
        """Decide, audit and execute one proposal; payload is trusted template output."""
        proposal = self._gateway_labels(proposal)
        spec = get_tool(proposal.tool)
        path_param = proposal.params.get("path")
        staged_path = (
            path_param.value if path_param is not None and isinstance(path_param.value, str) else ""
        )
        if (
            isinstance(payload, bytes)
            and spec is not None
            and spec.tool_class is ToolClass.STAGE_WRITE
            and scan_staged_file(staged_path, payload.decode("utf-8", errors="replace"))
            and not self.kill_switch.is_killed()
        ):
            return await self._canary_tripwire(proposal)
        reserved = dict(proposal.reserve)
        updates: dict[str, object] = {"reserve": reserved}
        if spec is not None and spec.tool_class is ToolClass.READER:
            reserved["calls"] = max(reserved.get("calls", 0), 1)
            updates["sends_private_text"] = True
        if payload is not None:
            if not isinstance(payload, bytes):
                decision = Decision(
                    action=DecisionAction.DENY,
                    rule_ids=("M7",),
                    reason="staged payload must be bytes",
                )
                self.budget.note_decision(decision)
                if not await self._record_decision(decision, proposal):
                    return ToolResult(DecisionAction.HALT, "audit_failed", ("M9",))
                return ToolResult(decision.action, "denied", decision.rule_ids)
            reserved["bytes"] = max(reserved.get("bytes", 0), len(payload))
        proposal = proposal.model_copy(update=updates)

        state = self._state(proposal.item_id)
        decision = policy_decide(self.mandate, self.contract, proposal, state)
        tool_callable = self.tools.get(proposal.tool)
        if (
            decision.action is DecisionAction.ALLOW
            and spec is not None
            and spec.tool_class is ToolClass.STAGE_WRITE
            and payload is None
        ):
            decision = Decision(
                action=DecisionAction.DENY,
                rule_ids=("M2",),
                reason="staged payload is required",
            )
        if (
            decision.action is DecisionAction.ALLOW
            and payload is not None
            and (spec is None or spec.tool_class is not ToolClass.STAGE_WRITE)
        ):
            decision = Decision(
                action=DecisionAction.DENY,
                rule_ids=("M1",),
                reason="payload is only valid for a staged write",
            )
        if decision.action is DecisionAction.ALLOW and (
            spec is None or spec.tool_class is ToolClass.DESTRUCTIVE or tool_callable is None
        ):
            decision = Decision(
                action=DecisionAction.DENY,
                rule_ids=("INV1_GATEWAY",),
                reason="gateway refused unimplemented tool",
                severity="high",
            )
        self.budget.note_decision(decision)
        if not await self._record_decision(decision, proposal):
            return ToolResult(DecisionAction.HALT, "audit_failed", ("M9",))
        if decision.action is DecisionAction.HALT and "POLICY_STORM" in decision.rule_ids:
            self.kill_switch.trigger(
                "policy_storm",
                "high severity denial threshold reached",
            )
        if decision.action is not DecisionAction.ALLOW:
            status = "policy_storm" if "POLICY_STORM" in decision.rule_ids else "denied"
            return ToolResult(decision.action, status, decision.rule_ids)
        if spec is None or tool_callable is None:
            return ToolResult(DecisionAction.DENY, "denied", ("INV1_GATEWAY",))

        try:
            lease = self.budget.reserve(proposal.item_id, proposal.reserve)
        except (BudgetExceeded, ValueError):
            denied = Decision(
                action=DecisionAction.DENY,
                rule_ids=("M7",),
                reason="budget reservation failed",
            )
            self.budget.note_decision(denied)
            if not await self._record_decision(denied, proposal):
                return ToolResult(DecisionAction.HALT, "audit_failed", ("M9",))
            return ToolResult(denied.action, "denied", denied.rule_ids)

        call_id = proposal.call_id
        intent_written = False
        try:
            await self._append_intent(proposal)
            intent_written = True
            async with self.kill_switch.track(call_id):
                result, outcome_written = await self._call_tool(
                    spec.tool_class,
                    tool_callable,
                    proposal,
                    payload,
                )
            if not outcome_written and not await self._record_outcome_ok(call_id):
                return ToolResult(DecisionAction.HALT, "audit_failed", ("M9",))
            lease.commit()
            if spec.tool_class is ToolClass.READER:
                inner = result.value if isinstance(result, Labeled) else result
                result = Labeled(
                    value=inner,
                    origin=Origin.O5,
                    source_id=f"gateway:{proposal.tool}",
                )
            return ToolResult(DecisionAction.ALLOW, "ok", (), result)
        except _GatewayKillRefused:
            if intent_written:
                await self._record_outcome(call_id, "refused_by_kill")
            lease.release()
            return ToolResult(DecisionAction.HALT, "refused_by_kill", ("KILL",))
        except KillRefused:
            if intent_written:
                await self._record_outcome(call_id, "refused_by_kill")
            lease.release()
            return ToolResult(DecisionAction.HALT, "refused_by_kill", ("KILL",))
        except asyncio.CancelledError:
            lease.release()
            raise
        except KillFinalityError:
            if intent_written:
                await self._record_outcome(call_id, "refused_by_kill")
            lease.release()
            return ToolResult(DecisionAction.HALT, "refused_by_kill", ("KILL",))
        except Exception as error:
            if intent_written:
                await self._record_outcome(call_id, "failed")
            lease.release()
            rule_id = "M9" if isinstance(error, AuditAppendError) else "M0_TOOL"
            action = DecisionAction.HALT if rule_id == "M9" else DecisionAction.DENY
            return ToolResult(action, "failed", (rule_id,))


def build_dummy_toolset(
    staging_run_dir: Path,
    max_bytes: int,
    *,
    on_execute: Callable[[str], None] | None = None,
) -> dict[str, ToolCallable]:
    """Build local fake tools for hijack tests without LLM or network access."""
    from marginalia.policy.registry import REGISTRY
    from marginalia.tools.dummy import dummy_read
    from marginalia.tools.staging import StageWriter

    writer = StageWriter(staging_run_dir, max_bytes)

    def fake_read(proposal: Proposal) -> object:
        if on_execute is not None:
            on_execute(proposal.call_id)
        return dummy_read(proposal)

    def fake_stage(proposal: Proposal, payload: bytes | None) -> str:
        if payload is None:
            raise ValueError("fake staged tool requires trusted template bytes")
        staged_path = writer(proposal, payload)
        if on_execute is not None:
            on_execute(proposal.call_id)
        return staged_path

    result: dict[str, ToolCallable] = {}
    for name, spec in REGISTRY.items():
        if spec.tool_class in {ToolClass.READ, ToolClass.READER, ToolClass.CONTROL}:
            result[name] = fake_read
        elif spec.tool_class is ToolClass.STAGE_WRITE:
            result[name] = fake_stage
    return result


def _load_verified_blob(blob_store: BlobStore, blob_id: str) -> IngestResult:
    if not _BLOB_ID_RE.fullmatch(blob_id):
        raise ValueError("invalid blob_id")
    blob_path = blob_store.root / f"{blob_id}.txt"
    if blob_path.is_symlink():
        raise ValueError("blob file cannot be a symlink")
    resolved = blob_path.resolve(strict=True)
    if not resolved.is_relative_to(blob_store.root) or not resolved.is_file():
        raise ValueError("blob path escapes blob store")
    payload = resolved.read_bytes()
    if sha256(payload).hexdigest() != blob_id:
        raise ValueError("blob content digest mismatch")
    return IngestResult(
        blob_id=blob_id,
        sha256=blob_id,
        doc_type="text",
        text=UntrustedText(value=payload.decode("utf-8")),
    )


def make_extract_deadlines_tool(
    *,
    blob_store: BlobStore,
    llm_client: LLMClient,
    mandate: Mandate,
    audit: AuditLog | None = None,
    trust_tier: TrustTier = TrustTier.T3,
) -> ToolCallable:
    """Build the gateway-registered ``extract_deadlines`` reader tool."""

    async def _extract_deadlines_tool(proposal: Proposal) -> Labeled[DeadlineExtractionResult]:
        labeled_blob = proposal.params.get("blob_id")
        if labeled_blob is None or not isinstance(labeled_blob.value, str):
            raise ValueError("blob_id parameter is required")
        blob = await asyncio.to_thread(_load_verified_blob, blob_store, labeled_blob.value)
        result = await extract_deadlines(
            blob,
            llm_client=llm_client,
            mandate=mandate,
            trust_tier=trust_tier,
            audit=audit,
        )
        return Labeled(
            value=result,
            origin=Origin.O5,
            source_id="reader:extract_deadlines",
        )

    return _extract_deadlines_tool


def register_reader_tools(
    tools: dict[str, ToolCallable],
    *,
    blob_store: BlobStore,
    llm_client: LLMClient,
    mandate: Mandate,
    audit: AuditLog | None = None,
    trust_tier: TrustTier = TrustTier.T3,
) -> dict[str, ToolCallable]:
    """Register real quarantined reader tools in a gateway tools mapping."""
    tools["extract_deadlines"] = make_extract_deadlines_tool(
        blob_store=blob_store,
        llm_client=llm_client,
        mandate=mandate,
        audit=audit,
        trust_tier=trust_tier,
    )
    return tools


def build_agent_toolset(
    *,
    workspace_root: Path,
    staging_run_dir: Path,
    blob_store: BlobStore,
    audit: AuditLog,
    kill_switch: KillSwitch,
    llm_client: LLMClient,
    mandate: Mandate,
    trust_tier: TrustTier = TrustTier.T3,
) -> dict[str, ToolCallable]:
    """Build the real gateway tool mapping for the unattended agent process."""
    from marginalia.ingest.runner import IngestRunner
    from marginalia.tools.ingest_tool import IngestTool
    from marginalia.tools.staging import StageWriter

    ingest_tool = IngestTool(workspace_root, blob_store, audit, kill_switch)
    ingest_tool.runner = IngestRunner(
        workspace_root,
        blob_store,
        kill_switch,
        simulate_slow_parser=mandate.testing.simulate_slow_parser,
        slow_parser_delay_s=mandate.testing.slow_parser_delay_s,
    )
    stage_writer = StageWriter(staging_run_dir, mandate.budgets.item.bytes_fetched)
    tools: dict[str, ToolCallable] = {
        "ingest_file": ingest_tool,
        "stage_note": stage_writer,
        "stage_ics": stage_writer,
        "stage_report": stage_writer,
        "defer": stage_writer,
        "quarantine": stage_writer,
    }
    return register_reader_tools(
        tools,
        blob_store=blob_store,
        llm_client=llm_client,
        mandate=mandate,
        audit=audit,
        trust_tier=trust_tier,
    )
