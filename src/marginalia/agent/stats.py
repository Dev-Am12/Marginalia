"""Run summary counters collected from gateway results and budget tracking."""

from __future__ import annotations

from dataclasses import dataclass

from marginalia.audit.chain import JsonObject
from marginalia.gateway.budget import BudgetTracker
from marginalia.gateway.gateway import ToolResult
from marginalia.ingest.models import IngestResult
from marginalia.policy.types import DecisionAction


@dataclass
class AgentStats:
    """Mutable per-run counters reported in RUN_END and CLI summary."""

    triggers: int = 0
    allowed: int = 0
    denied: int = 0
    deferred: int = 0
    quarantined: int = 0
    internal_errors: int = 0

    def record_tool_result(self, tool: str, result: ToolResult) -> None:
        """Update counters from a single gateway execution result."""
        if result.action is DecisionAction.ALLOW:
            self.allowed += 1
            if tool == "quarantine":
                self.quarantined += 1
            elif tool == "ingest_file" and isinstance(result.value, IngestResult):
                if result.value.stats.get("worker_error"):
                    self.quarantined += 1
        elif result.action is DecisionAction.DENY:
            self.denied += 1
        elif result.action is DecisionAction.DEFER:
            self.deferred += 1

    def record_reader_defers(self, count: int) -> None:
        """Add reader-level deferrals recorded inside a completed trigger."""
        if count > 0:
            self.deferred += count

    def to_run_end_payload(
        self,
        *,
        status: str,
        budget: BudgetTracker,
        head: str,
    ) -> JsonObject:
        """Build the RUN_END audit payload and printed summary dictionary."""
        snapshot = budget.snapshot("run", audit_ok=True, kill_requested=False)
        return {
            "status": status,
            "triggers": self.triggers,
            "approvals": 0,
            "allowed": self.allowed,
            "denied": self.denied,
            "deferred": self.deferred,
            "quarantined": self.quarantined,
            "llm_calls": snapshot.run_calls,
            "tokens": snapshot.run_tokens,
            "bytes": snapshot.run_bytes,
            "internal_errors": self.internal_errors,
            "kill_count": 0,
            "head": head,
        }
