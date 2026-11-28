"""Deterministic run and item contracts constrained by a mandate."""

from __future__ import annotations

from collections.abc import Mapping

from pydantic import model_validator

from .mandate import Budget, Mandate
from .types import FrozenModel


class MandateMonotonicityError(ValueError):
    """Raised when a proposed run contract widens its mandate ceiling."""


class ItemContract(FrozenModel):
    item_id: str
    kind: str
    phases: Mapping[str, tuple[str, ...]]


class RunContract(FrozenModel):
    trigger: str
    mandate_tools: Mapping[str, tuple[str, ...]]
    allowed_tools: Mapping[str, tuple[str, ...]]
    mandate_run_budget: Budget
    run_budget: Budget
    mandate_item_budget: Budget
    item_budget: Budget
    items: tuple[ItemContract, ...]

    @model_validator(mode="after")
    def _is_narrower(self) -> RunContract:
        for category, allowed in self.allowed_tools.items():
            ceiling = set(self.mandate_tools.get(category, ()))
            if not set(allowed).issubset(ceiling):
                raise MandateMonotonicityError("run contract widens tool permissions")
        if set(self.allowed_tools) - set(self.mandate_tools):
            raise MandateMonotonicityError("run contract adds a tool category")
        for contract_budget, mandate_budget in (
            (self.run_budget, self.mandate_run_budget),
            (self.item_budget, self.mandate_item_budget),
        ):
            for name in ("llm_calls", "tokens", "bytes_fetched", "seconds", "items"):
                value = getattr(contract_budget, name)
                ceiling = getattr(mandate_budget, name)
                if value > ceiling:
                    raise MandateMonotonicityError("run contract widens a budget")
        for item in self.items:
            for tools in item.phases.values():
                if not set(tools).issubset(
                    set().union(*(set(value) for value in self.allowed_tools.values()))
                ):
                    raise MandateMonotonicityError("item contract widens tool permissions")
        return self


def _budget_within(requested: Mapping[str, int], ceiling: Budget) -> Budget:
    values = ceiling.model_dump()
    field_names = {"calls": "llm_calls", "bytes": "bytes_fetched"}
    for key, value in requested.items():
        field = field_names.get(key, key)
        if field not in {"llm_calls", "tokens", "bytes_fetched", "seconds", "items"}:
            raise MandateMonotonicityError("unknown budget resource")
        if value < 0 or value > getattr(ceiling, field):
            raise MandateMonotonicityError("requested budget exceeds mandate")
        values[field] = value
    return Budget.model_validate(values)


def derive_contract(
    mandate: Mandate,
    trigger: str,
    manifest: Mapping[str, object],
    *,
    allowed_tools: Mapping[str, tuple[str, ...]] | None = None,
    run_reserve: Mapping[str, int] | None = None,
    item_reserve: Mapping[str, int] | None = None,
) -> RunContract:
    """Build a stable contract; manifest entries may narrow tools by phase.

    Each manifest value may provide ``kind`` and ``phases``. A phase maps to
    tool names and is intersected with the effective mandate tool sets.
    """
    mandate_tools = {
        "read": mandate.tools.read,
        "stage_write": mandate.tools.stage_write,
        "reader": mandate.tools.reader,
        "control": mandate.tools.control,
        "destructive": mandate.tools.destructive_denied,
    }
    effective = {
        category: tuple(sorted(set(names) & set((allowed_tools or {}).get(category, names))))
        for category, names in mandate_tools.items()
    }
    for category in allowed_tools or {}:
        if category not in mandate_tools:
            raise MandateMonotonicityError("run contract adds a tool category")
    items: list[ItemContract] = []
    all_effective = set().union(*(set(value) for value in effective.values()))
    for item_id in sorted(manifest):
        raw = manifest[item_id]
        if not isinstance(raw, Mapping):
            raise ValueError("manifest item must be a mapping")
        data = raw
        kind_value = data.get("kind", "file")
        if not isinstance(kind_value, str) or not kind_value:
            raise ValueError("manifest item kind must be a nonempty string")
        kind = kind_value
        phase_value = data.get("phases")
        phases: dict[str, tuple[str, ...]] = {}
        if not isinstance(phase_value, Mapping) or not phase_value:
            raise ValueError("manifest item must declare phase permissions")
        for phase, phase_tools in sorted(phase_value.items()):
            if (
                not isinstance(phase, str)
                or not phase
                or not isinstance(phase_tools, (list, tuple))
                or any(not isinstance(tool_name, str) for tool_name in phase_tools)
            ):
                raise ValueError("manifest phase permissions are malformed")
            phases[phase] = tuple(sorted(set(phase_tools) & all_effective))
        items.append(ItemContract(item_id=item_id, kind=kind, phases=phases))
    return RunContract(
        trigger=trigger,
        mandate_tools=mandate_tools,
        allowed_tools=effective,
        mandate_run_budget=mandate.budgets.run,
        run_budget=_budget_within(run_reserve or {}, mandate.budgets.run),
        mandate_item_budget=mandate.budgets.item,
        item_budget=_budget_within(item_reserve or {}, mandate.budgets.item),
        items=tuple(items),
    )
