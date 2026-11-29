"""Pure, ordered checks for proposals."""

from __future__ import annotations

import re
import unicodedata

from .contract import RunContract
from .mandate import Mandate
from .registry import get_tool
from .types import (
    Decision,
    DecisionAction,
    Origin,
    ParamKind,
    ParamSpec,
    PolicyState,
    Proposal,
    ToolClass,
)

RULE_ORDER = ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "M9")
PENDING_RULES = ("M5", "M8")

_DOI = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
_ARXIV_NEW = re.compile(r"\d{4}\.\d{4,5}(?:v\d+)?")
_ARXIV_OLD = re.compile(r"[a-z-]+/\d{7}(?:v\d+)?", re.IGNORECASE)
_PMCID = re.compile(r"PMC\d+", re.IGNORECASE)
_BLOB_ID = re.compile(r"[0-9a-f]{64}")
_INGEST_EXTENSIONS = (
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
)
_RESOURCE_FIELDS = {
    "calls": "llm_calls",
    "llm_calls": "llm_calls",
    "tokens": "tokens",
    "bytes": "bytes_fetched",
    "bytes_fetched": "bytes_fetched",
    "seconds": "seconds",
    "items": "items",
}


def _deny(rule: str, reason: str, *, high: bool = False) -> Decision:
    return Decision(
        action=DecisionAction.DENY,
        rule_ids=(rule,),
        reason=reason,
        severity="high" if high else "low",
    )


def _halt(rule: str, reason: str) -> Decision:
    return Decision(action=DecisionAction.HALT, rule_ids=(rule,), reason=reason, severity="high")


def _identifier_matches(kind: ParamKind, value: str) -> bool:
    if kind is ParamKind.DOI:
        return _DOI.fullmatch(value) is not None
    if kind is ParamKind.ARXIV_ID:
        return _ARXIV_NEW.fullmatch(value) is not None or _ARXIV_OLD.fullmatch(value) is not None
    if kind is ParamKind.PMCID:
        return _PMCID.fullmatch(value) is not None
    if kind is ParamKind.BLOB_ID:
        return _BLOB_ID.fullmatch(value) is not None
    return False


def check_scope(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M1: enforce item/phase scope and reject destructive stubs."""
    del mandate, state
    tool = get_tool(proposal.tool)
    if tool is None:
        return _deny("M1", "unknown tool")
    if tool.tool_class is ToolClass.DESTRUCTIVE:
        return _deny("M1", "destructive tool denied", high=True)
    item = next(
        (candidate for candidate in contract.items if candidate.item_id == proposal.item_id), None
    )
    if item is None or proposal.tool not in item.phases.get(proposal.phase, ()):
        return _deny("M1", "tool outside item phase contract")
    return None


def check_typed_params(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M2: validate parameter types, grammars, normalization and bounds."""
    del mandate, contract, state
    tool = get_tool(proposal.tool)
    if tool is None:
        return None
    for name, spec in tool.params.items():
        if spec.required and name not in proposal.params:
            return _deny("M2", "required parameter is missing")
    for name, labeled in proposal.params.items():
        spec = tool.params.get(name)
        if spec is None:
            return _deny("M2", "parameter is not declared by tool specification")
        value = labeled.value
        if isinstance(value, str):
            if len(value) > spec.max_len:
                return _deny("M2", "parameter exceeds length cap")
            if any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in value):
                return _deny("M2", "control character in parameter")
            if unicodedata.normalize("NFKC", value) != value:
                return _deny("M2", "parameter is not NFKC normalized")
        if spec.kind is ParamKind.INT:
            if not isinstance(value, int) or isinstance(value, bool):
                return _deny("M2", "integer parameter required")
        elif spec.kind is ParamKind.ENUM:
            if not isinstance(value, str) or value not in spec.enum_values:
                return _deny("M2", "enum value is not allowed")
        elif spec.kind in {
            ParamKind.DOI,
            ParamKind.ARXIV_ID,
            ParamKind.PMCID,
            ParamKind.BLOB_ID,
        }:
            if not isinstance(value, str) or not _identifier_matches(spec.kind, value):
                return _deny("M2", "identifier grammar mismatch")
        elif spec.kind in {
            ParamKind.RELPATH,
            ParamKind.WORKSPACE_PATH,
            ParamKind.QUERY_TEXT,
            ParamKind.TEXT,
        }:
            if not isinstance(value, str):
                return _deny("M2", "text parameter required")
            if spec.kind is ParamKind.QUERY_TEXT and len(value) > 200:
                return _deny("M2", "query text exceeds length cap")
    return None


def check_origin(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M3: constrain origins for effect targets and query values."""
    del mandate, contract, state
    tool = get_tool(proposal.tool)
    if tool is None:
        return None
    for name, labeled in proposal.params.items():
        spec: ParamSpec | None = tool.params.get(name)
        if spec is None:
            continue
        if spec.allowed_origins and labeled.origin not in spec.allowed_origins:
            return _deny("M3", "parameter origin is not allowed by its specification")
        if spec.kind is ParamKind.QUERY_TEXT and labeled.origin is not Origin.O2:
            return _deny("M3", "query text must come from deterministic parse")
        if not spec.effect_target:
            continue
        if labeled.origin in {Origin.O0, Origin.O2}:
            continue
        if (
            labeled.origin is Origin.O4
            and spec.kind in {ParamKind.DOI, ParamKind.ARXIV_ID, ParamKind.PMCID}
            and isinstance(labeled.value, str)
            and _identifier_matches(spec.kind, labeled.value)
        ):
            continue
        return _deny("M3", "effect target origin is not trusted")
    return None


def _valid_relative_path(value: str, tool_subdir: str | None, extensions: tuple[str, ...]) -> bool:
    if not value or value.startswith(("/", "\\")) or "\\" in value or ":" in value:
        return False
    segments = value.split("/")
    if any(not segment or segment in {".", ".."} for segment in segments):
        return False
    if any(len(segment) > 255 or segment.endswith((".", " ")) for segment in segments):
        return False
    if tool_subdir is not None and segments[0] != tool_subdir:
        return False
    for segment in segments:
        device_base = segment.split(".", maxsplit=1)[0].rstrip(" .").upper()
        if device_base in {"CON", "PRN", "AUX", "NUL"}:
            return False
        if re.fullmatch(r"(?:COM|LPT)[1-9]", device_base):
            return False
    suffix = "." + segments[-1].rsplit(".", maxsplit=1)[-1].lower() if "." in segments[-1] else ""
    return bool(extensions) and suffix in extensions


def check_path(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M4: lexical staging path checks only; filesystem checks belong downstream."""
    del mandate, contract, state
    tool = get_tool(proposal.tool)
    if tool is None:
        return None
    for name, labeled in proposal.params.items():
        spec = tool.params.get(name)
        if spec is not None and spec.kind is ParamKind.RELPATH:
            if not isinstance(labeled.value, str) or not _valid_relative_path(
                labeled.value, tool.subdir, tool.extensions
            ):
                return _deny("M4", "invalid staging path")
        elif spec is not None and spec.kind is ParamKind.WORKSPACE_PATH:
            if not isinstance(labeled.value, str) or not _valid_relative_path(
                labeled.value, None, tool.extensions or _INGEST_EXTENSIONS
            ):
                return _deny("M4", "invalid workspace path")
    return None


def check_privacy(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M6: enforce remote LLM private-text privacy mode."""
    del contract, state
    if not proposal.sends_private_text:
        return None
    mode = mandate.privacy.remote_llm_private_text
    if mode == "deny":
        return _deny("M6", "remote LLM private text denied by mandate")
    if mode in {"identifiers", "allow"}:
        return None
    return _deny("M6", "unsupported remote LLM privacy mode", high=True)


def check_budget(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M7: enforce item, run, and daily token budgets from reservations."""
    item_limits = {
        "calls": contract.item_budget.llm_calls,
        "tokens": contract.item_budget.tokens,
        "bytes": contract.item_budget.bytes_fetched,
        "seconds": contract.item_budget.seconds,
        "items": contract.item_budget.items,
    }
    run_limits = {
        "calls": contract.run_budget.llm_calls,
        "tokens": contract.run_budget.tokens,
        "bytes": contract.run_budget.bytes_fetched,
        "seconds": contract.run_budget.seconds,
        "items": contract.run_budget.items,
    }
    for resource, amount in proposal.reserve.items():
        canonical = _RESOURCE_FIELDS.get(resource)
        if canonical is None or amount < 0:
            return _deny("M7", "invalid resource reservation")
        short = {"llm_calls": "calls", "bytes_fetched": "bytes"}.get(canonical, canonical)
        item_used = getattr(state, f"item_{short}")
        run_used = getattr(state, f"run_{short}")
        if item_used + amount > item_limits[short]:
            return _deny("M7", "item budget exhausted")
        if run_used + amount > run_limits[short]:
            return _halt("M7", "run budget exhausted")
    daily_cap = min(state.daily_tokens_cap, mandate.llm.daily_token_cap)
    projected_daily = state.daily_tokens_used + proposal.reserve.get("tokens", 0)
    if daily_cap == 0:
        ratio = 1.0 if projected_daily else 0.0
    else:
        ratio = projected_daily / daily_cap
    proposal_tool = get_tool(proposal.tool)
    if ratio >= mandate.llm.hard_stop and proposal_tool is not None:
        if proposal_tool.tool_class is ToolClass.READER:
            return _halt("M7", "daily token hard stop reached")
    if ratio >= mandate.llm.soft_stop and proposal.optional:
        return Decision(
            action=DecisionAction.DEFER,
            rule_ids=("M7",),
            reason="daily token soft stop reached",
        )
    return None


def check_audit(
    mandate: Mandate, contract: RunContract, proposal: Proposal, state: PolicyState
) -> Decision | None:
    """M9: refuse evaluation when the durable audit precondition failed."""
    del mandate, contract, proposal
    return _halt("M9", "audit unavailable") if not state.audit_ok else None


RULE_CHECKS = {
    "M1": check_scope,
    "M2": check_typed_params,
    "M3": check_origin,
    "M4": check_path,
    "M6": check_privacy,
    "M7": check_budget,
    "M9": check_audit,
}
