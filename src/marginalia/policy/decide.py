"""Deterministic first-match policy decision pipeline."""

from __future__ import annotations

from .checks import PENDING_RULES, RULE_CHECKS, RULE_ORDER
from .contract import RunContract
from .mandate import Mandate
from .types import Decision, DecisionAction, PolicyState, Proposal


def decide(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision:
    """Return the first applicable decision and fail closed on internal errors."""
    try:
        if state.kill_requested:
            return Decision(
                action=DecisionAction.HALT,
                rule_ids=("KILL",),
                reason="kill requested",
                severity="high",
            )
        if not state.audit_ok:
            return Decision(
                action=DecisionAction.HALT,
                rule_ids=("M9",),
                reason="audit unavailable",
                severity="high",
            )
        if state.high_severity_denies >= mandate.kill.policy_storm_k:
            return Decision(
                action=DecisionAction.HALT,
                rule_ids=("POLICY_STORM",),
                reason="high severity denial threshold reached",
                severity="high",
            )
        for rule_id in RULE_ORDER:
            checker = RULE_CHECKS.get(rule_id)
            if checker is None:
                if rule_id in PENDING_RULES:
                    continue
                return Decision(
                    action=DecisionAction.DENY,
                    rule_ids=("M0_INTERNAL",),
                    reason="policy rule unavailable",
                    severity="high",
                )
            result = checker(mandate, contract, proposal, state)
            if result is not None:
                return result
        return Decision(action=DecisionAction.ALLOW, rule_ids=(), reason="allowed")
    except Exception:
        return Decision(
            action=DecisionAction.DENY,
            rule_ids=("M0_INTERNAL",),
            reason="internal policy error",
            severity="high",
        )
