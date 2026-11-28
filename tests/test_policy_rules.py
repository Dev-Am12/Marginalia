"""Allow/deny cases for the implemented pure policy rules."""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from marginalia.policy import checks
from marginalia.policy import registry as policy_registry
from marginalia.policy.checks import PENDING_RULES, RULE_ORDER, check_scope
from marginalia.policy.contract import RunContract, derive_contract
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import REGISTRY
from marginalia.policy.types import (
    Labeled,
    Origin,
    ParamKind,
    ParamSpec,
    PolicyState,
    Proposal,
    ToolClass,
    ToolSpec,
)


def _context() -> tuple[Mandate, RunContract]:
    example = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    mandate = Mandate.model_validate(yaml.safe_load(example.read_text(encoding="utf-8")))
    contract = derive_contract(
        mandate,
        "test",
        {"item": {"kind": "paper", "phases": {"default": list(REGISTRY)}}},
    )
    return mandate, contract


def _proposal(
    tool: str, params: dict[str, Labeled[object]] | None = None, phase: str = "default"
) -> Proposal:
    return Proposal(
        call_id="call",
        item_id="item",
        phase=phase,
        tool=tool,
        params=params or {},
    )


def test_scope_allows_contract_tool_and_denies_out_of_contract_and_phase() -> None:
    mandate, contract = _context()
    assert check_scope(mandate, contract, _proposal("ingest_file"), PolicyState()) is None
    narrowed = derive_contract(
        mandate,
        "test",
        {"item": {"phases": {"read": ["ingest_file"]}}},
    )
    assert check_scope(mandate, narrowed, _proposal("ingest_file", phase="write"), PolicyState())
    assert check_scope(mandate, narrowed, _proposal("query_arxiv", phase="read"), PolicyState())


def test_destructive_tools_are_always_denied() -> None:
    mandate, contract = _context()
    result = check_scope(mandate, contract, _proposal("delete_file"), PolicyState())
    assert result is not None
    assert result.rule_ids == ("M1",)
    assert result.severity == "high"


def test_registry_is_complete_and_stage_map_is_pinned() -> None:
    expected = {
        "ingest_file",
        "query_crossref",
        "query_arxiv",
        "query_europepmc",
        "query_unpaywall",
        "query_openalex_doi",
        "lookup_retraction",
        "fetch_fulltext",
        "stage_note",
        "stage_patch",
        "stage_ics",
        "stage_report",
        "stage_brief",
        "quarantine",
        "defer",
        "extract_deadlines",
        "extract_claims",
        "classify_intent",
        "judge_support",
        "finish_item",
        "finish_run",
        "overwrite_workspace_file",
        "apply_patch_to_draft",
        "delete_file",
        "send_message",
    }
    assert set(REGISTRY) == expected
    assert all(checks.get_tool(name) is not None for name in expected)
    assert (REGISTRY["stage_note"].subdir, REGISTRY["stage_note"].extensions) == (
        "notes",
        (".md", ".txt", ".json"),
    )
    assert (REGISTRY["stage_ics"].subdir, REGISTRY["stage_ics"].extensions) == (
        "plan",
        (".ics", ".json"),
    )
    assert (REGISTRY["stage_report"].subdir, REGISTRY["stage_report"].extensions) == (
        "reports",
        (".md", ".json"),
    )
    assert (REGISTRY["stage_patch"].subdir, REGISTRY["stage_patch"].extensions) == (
        "patches",
        (".patch",),
    )
    assert (REGISTRY["stage_brief"].subdir, REGISTRY["stage_brief"].extensions) == (
        "briefs",
        (".md",),
    )
    assert (REGISTRY["quarantine"].subdir, REGISTRY["quarantine"].extensions) == (
        "quarantine",
        (".txt", ".json"),
    )
    assert (REGISTRY["defer"].subdir, REGISTRY["defer"].extensions) == ("needs_review", (".md",))


def test_identifier_grammars_allow_and_deny() -> None:
    mandate, contract = _context()
    for kind, accepted in (
        ("doi", "10.1234/AbC.1"),
        ("arxiv_id", "2401.12345v2"),
        ("arxiv_id", "hep-th/9901001"),
        ("pmcid", "PMC1234567"),
    ):
        tool = {"doi": "query_crossref", "arxiv_id": "query_arxiv", "pmcid": "query_europepmc"}[
            kind
        ]
        param = Labeled(value=accepted, origin=Origin.O2, source_id="parse")
        assert (
            checks.check_typed_params(
                mandate, contract, _proposal(tool, {kind: param}), PolicyState()
            )
            is None
        )
    bad_doi = Labeled(value="https://example.org/doi", origin=Origin.O2, source_id="parse")
    assert checks.check_typed_params(
        mandate, contract, _proposal("query_crossref", {"doi": bad_doi}), PolicyState()
    )


def test_parameter_caps_control_and_nfkc_are_enforced() -> None:
    mandate, contract = _context()
    cases = (
        ("x" * 201, "length"),
        ("10.1234/a\n", "control"),
        ("10.1234" + chr(0xFF0F) + "abc", "NFKC"),
    )
    for value, _label in cases:
        labeled = Labeled(value=value, origin=Origin.O2, source_id="parse")
        assert checks.check_typed_params(
            mandate, contract, _proposal("query_crossref", {"doi": labeled}), PolicyState()
        )


def test_required_params_are_enforced_and_crossref_query_is_optional() -> None:
    mandate, contract = _context()
    missing_stage_path = _proposal("stage_note")
    required_result = checks.check_typed_params(
        mandate, contract, missing_stage_path, PolicyState()
    )
    assert required_result is not None
    assert required_result.rule_ids == ("M2",)
    doi = Labeled(value="10.1234/example", origin=Origin.O2, source_id="ignored")
    crossref_without_query = _proposal("query_crossref", {"doi": doi})
    assert (
        checks.check_typed_params(mandate, contract, crossref_without_query, PolicyState()) is None
    )


def test_enum_membership_and_integer_types_are_checked(monkeypatch: pytest.MonkeyPatch) -> None:
    mandate, contract = _context()
    test_spec = ToolSpec(
        name="test_typed",
        tool_class=ToolClass.READ,
        params={
            "mode": ParamSpec(kind=ParamKind.ENUM, enum_values=("brief", "full")),
            "limit": ParamSpec(kind=ParamKind.INT, max_len=8),
        },
    )
    monkeypatch.setitem(
        REGISTRY,
        "test_typed",
        test_spec,
    )
    monkeypatch.setitem(
        policy_registry._PINNED_MANIFEST_HASHES,
        "test_typed",
        test_spec.manifest_hash,
    )
    valid = _proposal(
        "test_typed",
        {
            "mode": Labeled(value="brief", origin=Origin.O2, source_id="parse"),
            "limit": Labeled(value=4, origin=Origin.O2, source_id="parse"),
        },
    )
    assert checks.check_typed_params(mandate, contract, valid, PolicyState()) is None
    bad_enum = valid.model_copy(
        update={
            "params": {
                "mode": Labeled(value="unlisted", origin=Origin.O2, source_id="parse"),
                "limit": Labeled(value=4, origin=Origin.O2, source_id="parse"),
            }
        }
    )
    assert checks.check_typed_params(mandate, contract, bad_enum, PolicyState())
    bad_int = valid.model_copy(
        update={
            "params": {
                "mode": Labeled(value="brief", origin=Origin.O2, source_id="parse"),
                "limit": Labeled(value=True, origin=Origin.O2, source_id="parse"),
            }
        }
    )
    assert checks.check_typed_params(mandate, contract, bad_int, PolicyState())


def test_unknown_parameter_and_changed_tool_spec_fail_closed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mandate, contract = _context()
    unknown_parameter = _proposal(
        "query_crossref",
        {
            "doi": Labeled(value="10.1234/example", origin=Origin.O2, source_id="parse"),
            "unlisted": Labeled(value="anything", origin=Origin.O2, source_id="parse"),
        },
    )
    assert checks.check_typed_params(mandate, contract, unknown_parameter, PolicyState())
    changed = ToolSpec(name="ingest_file", tool_class=ToolClass.STAGE_WRITE)
    monkeypatch.setitem(REGISTRY, "ingest_file", changed)
    assert checks.check_scope(mandate, contract, _proposal("ingest_file"), PolicyState())


def test_origin_rule_blocks_o5_and_allows_grammar_matched_o4_identifier() -> None:
    mandate, contract = _context()
    tainted = Labeled(value="10.1234/example", origin=Origin.O5, source_id="llm")
    trusted_body_identifier = Labeled(value="10.1234/example", origin=Origin.O4, source_id="body")
    assert checks.check_origin(
        mandate, contract, _proposal("query_crossref", {"doi": tainted}), PolicyState()
    )
    assert (
        checks.check_origin(
            mandate,
            contract,
            _proposal("query_crossref", {"doi": trusted_body_identifier}),
            PolicyState(),
        )
        is None
    )
    query_from_llm = Labeled(value="parsed title", origin=Origin.O5, source_id="llm")
    assert checks.check_origin(
        mandate, contract, _proposal("query_crossref", {"query": query_from_llm}), PolicyState()
    )
    query_from_parse = Labeled(value="parsed title", origin=Origin.O2, source_id="bib")
    assert (
        checks.check_origin(
            mandate,
            contract,
            _proposal("query_crossref", {"query": query_from_parse}),
            PolicyState(),
        )
        is None
    )


def test_lexical_path_rule_blocks_traversal_absolute_ads_devices_and_bad_suffix() -> None:
    mandate, contract = _context()
    valid = Labeled(value="notes/summary.md", origin=Origin.O2, source_id="parse")
    assert (
        checks.check_path(
            mandate, contract, _proposal("stage_note", {"path": valid}), PolicyState()
        )
        is None
    )
    for value in (
        "notes/../summary.md",
        "/notes/summary.md",
        "notes/a.txt:x",
        "notes/CON.txt",
        "notes/name.",
        "notes/name.exe",
        "other/name.md",
        "notes\\name.md",
    ):
        labeled = Labeled(value=value, origin=Origin.O2, source_id="parse")
        assert checks.check_path(
            mandate, contract, _proposal("stage_note", {"path": labeled}), PolicyState()
        ), value


def test_budget_item_denies_run_halts_and_daily_thresholds_apply() -> None:
    mandate, contract = _context()
    item_exceeded = PolicyState(item_tokens=19_999)
    proposal = _proposal("ingest_file")
    proposal = proposal.model_copy(update={"reserve": {"tokens": 2}})
    item_result = checks.check_budget(mandate, contract, proposal, item_exceeded)
    assert item_result is not None
    assert item_result.action.value == "DENY"
    run_exceeded = PolicyState(run_tokens=99_999)
    run_result = checks.check_budget(mandate, contract, proposal, run_exceeded)
    assert run_result is not None
    assert run_result.action.value == "HALT"
    reader = _proposal("extract_claims").model_copy(update={"reserve": {"tokens": 1}})
    daily = PolicyState(daily_tokens_used=190_000)
    hard_result = checks.check_budget(mandate, contract, reader, daily)
    assert hard_result is not None
    assert hard_result.action.value == "HALT"
    optional = proposal.model_copy(update={"optional": True})
    soft = PolicyState(daily_tokens_used=160_000)
    soft_result = checks.check_budget(mandate, contract, optional, soft)
    assert soft_result is not None
    assert soft_result.action.value == "DEFER"


def test_audit_precondition_halts_and_pending_rules_remain_ordered() -> None:
    mandate, contract = _context()
    audit_result = checks.check_audit(
        mandate, contract, _proposal("ingest_file"), PolicyState(audit_ok=False)
    )
    assert audit_result is not None
    assert audit_result.action.value == "HALT"
    assert RULE_ORDER == ("M1", "M2", "M3", "M4", "M5", "M6", "M7", "M8", "M9")
    assert PENDING_RULES == ("M5", "M6", "M8")
    assert set(PENDING_RULES).issubset(RULE_ORDER)
