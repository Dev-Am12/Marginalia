"""Tests for client privacy masking, M6 policy enforcement, and reader BLOB_ID specs."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import pytest
import yaml

from marginalia.policy.checks import check_privacy
from marginalia.policy.contract import derive_contract
from marginalia.policy.decide import decide
from marginalia.policy.mandate import Mandate
from marginalia.policy.registry import REGISTRY, get_tool
from marginalia.policy.types import (
    DecisionAction,
    Labeled,
    Origin,
    ParamKind,
    PolicyState,
    Proposal,
)
from marginalia.readers import privacy
from marginalia.readers.privacy import (
    mask_personal,
    prepare_remote_text,
    redact_identifiers,
    restore_identifiers,
)

BLOB_ID = "c" * 64


def _mandate(privacy_mode: Literal["identifiers", "allow", "deny"] = "identifiers") -> Mandate:
    path = Path(__file__).resolve().parents[1] / "mandate.example.yaml"
    base = Mandate.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    return base.model_copy(
        update={
            "privacy": base.privacy.model_copy(update={"remote_llm_private_text": privacy_mode})
        }
    )


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "Contact alice.synth@example.edu for office hours.",
            "Contact [REDACTED_EMAIL] for office hours.",
        ),
        (
            "Call +1 555-234-5678 or (555) 890-1234 today.",
            "Call [REDACTED_PHONE] or [REDACTED_PHONE] today.",
        ),
        ("Student ID 202612345 submitted Draft 2.", "Student ID [REDACTED_ID] submitted Draft 2."),
        (
            "Due 2026-10-15 (25%), see 10.5555/marginalia.001 and arXiv:2101.00001.",
            "Due 2026-10-15 (25%), see 10.5555/marginalia.001 and arXiv:2101.00001.",
        ),
    ],
)
def test_mask_personal_masks_pii_and_preserves_dates_and_scholarly_ids(
    raw: str, expected: str
) -> None:
    assert mask_personal(raw) == expected


def test_identifiers_mode_round_trips_scholarly_ids_and_notes_prose_safety() -> None:
    assert (
        privacy.__doc__ is not None
        and "draft prose still goes to the provider" in privacy.__doc__.lower()
    )
    raw = (
        "Email student@uni.edu with ID 98765432 about https://example.invalid/paper, "
        "DOI 10.5555/abc.123, and arXiv:2101.00001."
    )
    redacted = redact_identifiers(raw)
    assert "https://example.invalid/paper" not in redacted.text
    assert "10.5555/abc.123" not in redacted.text
    assert "arXiv:2101.00001" not in redacted.text
    assert restore_identifiers(redacted.text, redacted.token_map) == raw

    prepared = prepare_remote_text(raw, "identifiers")
    assert "student@uni.edu" not in prepared.text
    assert "98765432" not in prepared.text
    assert "10.5555/abc.123" not in prepared.text
    assert "__MARG_DOI_1__" in prepared.text
    assert "10.5555/abc.123" in restore_identifiers(prepared.text, prepared.token_map)

    with pytest.raises(PermissionError):
        prepare_remote_text(raw, "deny")


def test_m6_privacy_rule_allows_and_denies_by_mandate_mode() -> None:
    private_proposal = Proposal(
        call_id="reader-1",
        item_id="item",
        phase="default",
        tool="extract_deadlines",
        params={"blob_id": Labeled(value=BLOB_ID, origin=Origin.O2, source_id="ingest")},
        sends_private_text=True,
    )
    non_private_proposal = private_proposal.model_copy(update={"sends_private_text": False})

    for mode in ("deny", "identifiers", "allow"):
        mandate = _mandate(mode)
        contract = derive_contract(
            mandate, "m6-test", {"item": {"kind": "draft", "phases": {"default": list(REGISTRY)}}}
        )
        decision = decide(mandate, contract, private_proposal, PolicyState())
        direct = check_privacy(mandate, contract, private_proposal, PolicyState())
        if mode == "deny":
            assert decision.action is DecisionAction.DENY
            assert decision.rule_ids == ("M6",)
            assert direct is not None and direct.rule_ids == ("M6",)
        else:
            assert decision.action is DecisionAction.ALLOW
            assert direct is None

    deny_mandate = _mandate("deny")
    deny_contract = derive_contract(
        deny_mandate, "m6-test", {"item": {"kind": "draft", "phases": {"default": list(REGISTRY)}}}
    )
    assert (
        decide(deny_mandate, deny_contract, non_private_proposal, PolicyState()).action
        is DecisionAction.ALLOW
    )


def test_four_reader_tools_require_pinned_o0_or_o2_blob_id() -> None:
    mandate = _mandate("identifiers")
    contract = derive_contract(
        mandate, "blob-test", {"item": {"kind": "doc", "phases": {"default": list(REGISTRY)}}}
    )
    for reader_name in ("extract_deadlines", "extract_claims", "classify_intent", "judge_support"):
        spec = get_tool(reader_name)
        assert spec is not None
        assert "blob_id" in spec.params
        blob_spec = spec.params["blob_id"]
        assert blob_spec.kind is ParamKind.BLOB_ID
        assert blob_spec.required is True
        assert blob_spec.allowed_origins == (Origin.O0, Origin.O2)

        missing = Proposal(call_id="c1", item_id="item", phase="default", tool=reader_name)
        res_missing = decide(mandate, contract, missing, PolicyState())
        assert res_missing.action is DecisionAction.DENY
        assert res_missing.rule_ids == ("M2",)

        for bad in ("a" * 63, "A" * 64, "../" + "a" * 61, "g" * 64):
            bad_prop = Proposal(
                call_id="c2",
                item_id="item",
                phase="default",
                tool=reader_name,
                params={"blob_id": Labeled(value=bad, origin=Origin.O2, source_id="ingest")},
            )
            res_bad = decide(mandate, contract, bad_prop, PolicyState())
            assert res_bad.action is DecisionAction.DENY
            assert res_bad.rule_ids == ("M2",)

        for bad_origin in (Origin.O4, Origin.O5):
            tainted = Proposal(
                call_id="c3",
                item_id="item",
                phase="default",
                tool=reader_name,
                params={"blob_id": Labeled(value=BLOB_ID, origin=bad_origin, source_id="llm")},
            )
            res_origin = decide(mandate, contract, tainted, PolicyState())
            assert res_origin.action is DecisionAction.DENY
            assert res_origin.rule_ids == ("M3",)

        ok = Proposal(
            call_id="c4",
            item_id="item",
            phase="default",
            tool=reader_name,
            params={"blob_id": Labeled(value=BLOB_ID, origin=Origin.O2, source_id="ingest")},
        )
        assert decide(mandate, contract, ok, PolicyState()).action is DecisionAction.ALLOW
