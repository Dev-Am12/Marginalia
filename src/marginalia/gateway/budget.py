"""Thread-safe run and item budget reservations."""

from __future__ import annotations

import threading
from collections.abc import Mapping
from typing import Literal, Self, cast

from marginalia.policy.mandate import Mandate
from marginalia.policy.types import Decision, DecisionAction, PolicyState

Resource = Literal["calls", "tokens", "bytes", "seconds", "items"]
_RESOURCES: tuple[Resource, ...] = ("calls", "tokens", "bytes", "seconds", "items")
_BUDGET_FIELDS: dict[Resource, str] = {
    "calls": "llm_calls",
    "tokens": "tokens",
    "bytes": "bytes_fetched",
    "seconds": "seconds",
    "items": "items",
}


class BudgetExceeded(RuntimeError):
    """Raised before a reservation would exceed its run or item ceiling."""


class BudgetLease:
    def __init__(self, tracker: BudgetTracker, token: int) -> None:
        self._tracker = tracker
        self._token = token
        self._finished = False

    def __enter__(self) -> Self:
        return self

    def commit(self, actual: Mapping[str, int] | None = None) -> None:
        if self._finished:
            raise RuntimeError("budget lease is already finished")
        self._tracker._finish(self._token, actual)
        self._finished = True

    def release(self) -> None:
        if not self._finished:
            self._tracker._release(self._token)
            self._finished = True

    def __exit__(self, exc_type: object, exc_value: object, traceback: object) -> bool:
        self.release()
        return False


class BudgetTracker:
    def __init__(self, mandate: Mandate, daily_tokens_used: int = 0) -> None:
        if daily_tokens_used < 0:
            raise ValueError("daily token use cannot be negative")
        self.mandate = mandate
        self._lock = threading.RLock()
        self._next_token = 0
        self._reservations: dict[int, tuple[str, dict[Resource, int]]] = {}
        self._run_used = dict.fromkeys(_RESOURCES, 0)
        self._item_used: dict[str, dict[str, int]] = {}
        self._run_reserved = dict.fromkeys(_RESOURCES, 0)
        self._item_reserved: dict[str, dict[str, int]] = {}
        self._daily_tokens_used = daily_tokens_used
        self._high_severity_denies = 0

    @staticmethod
    def _normalize(resources: Mapping[str, int]) -> dict[Resource, int]:
        normalized: dict[Resource, int] = {}
        for name, amount in resources.items():
            canonical = {
                "llm_calls": "calls",
                "bytes_fetched": "bytes",
            }.get(name, name)
            if canonical not in _RESOURCES or type(amount) is not int or amount < 0:
                raise ValueError("invalid budget reservation")
            resource = cast(Resource, canonical)
            normalized[resource] = normalized.get(resource, 0) + amount
        return normalized

    def reserve(self, item_id: str, resources: Mapping[str, int]) -> BudgetLease:
        normalized = self._normalize(resources)
        with self._lock:
            item_used = self._item_used.setdefault(item_id, dict.fromkeys(_RESOURCES, 0))
            item_reserved = self._item_reserved.setdefault(item_id, dict.fromkeys(_RESOURCES, 0))
            for resource, amount in normalized.items():
                budget_name = _BUDGET_FIELDS[resource]
                run_limit = getattr(self.mandate.budgets.run, budget_name)
                item_limit = getattr(self.mandate.budgets.item, budget_name)
                if self._run_used[resource] + self._run_reserved[resource] + amount > run_limit:
                    raise BudgetExceeded("run budget exhausted")
                if item_used[resource] + item_reserved[resource] + amount > item_limit:
                    raise BudgetExceeded("item budget exhausted")
            self._next_token += 1
            token = self._next_token
            self._reservations[token] = (item_id, normalized)
            for resource, amount in normalized.items():
                self._run_reserved[resource] += amount
                item_reserved[resource] += amount
            return BudgetLease(self, token)

    def _finish(self, token: int, actual: Mapping[str, int] | None) -> None:
        actual_values = self._normalize(actual or {})
        with self._lock:
            try:
                item_id, reserved = self._reservations.pop(token)
            except KeyError as error:
                raise RuntimeError("unknown budget reservation") from error
            if any(
                amount > reserved.get(resource, 0) for resource, amount in actual_values.items()
            ):
                self._reservations[token] = (item_id, reserved)
                raise BudgetExceeded("actual use exceeded its reservation")
            item_reserved = self._item_reserved[item_id]
            item_used = self._item_used[item_id]
            for resource, amount in reserved.items():
                self._run_reserved[resource] -= amount
                item_reserved[resource] -= amount
                committed = actual_values.get(resource, amount)
                self._run_used[resource] += committed
                item_used[resource] += committed
            self._daily_tokens_used += actual_values.get("tokens", reserved.get("tokens", 0))

    def _release(self, token: int) -> None:
        with self._lock:
            reservation = self._reservations.pop(token, None)
            if reservation is None:
                return
            item_id, resources = reservation
            for resource, amount in resources.items():
                self._run_reserved[resource] -= amount
                self._item_reserved[item_id][resource] -= amount

    def note_decision(self, decision: Decision) -> None:
        if decision.action is DecisionAction.DENY and decision.severity == "high":
            with self._lock:
                self._high_severity_denies += 1

    def snapshot(
        self,
        item_id: str,
        *,
        audit_ok: bool,
        kill_requested: bool,
    ) -> PolicyState:
        with self._lock:
            item = self._item_used.get(item_id, dict.fromkeys(_RESOURCES, 0))
            run = self._run_used
            return PolicyState(
                item_calls=item["calls"],
                item_tokens=item["tokens"],
                item_bytes=item["bytes"],
                item_seconds=item["seconds"],
                item_items=item["items"],
                run_calls=run["calls"],
                run_tokens=run["tokens"],
                run_bytes=run["bytes"],
                run_seconds=run["seconds"],
                run_items=run["items"],
                daily_tokens_used=self._daily_tokens_used,
                daily_tokens_cap=self.mandate.llm.daily_token_cap,
                audit_ok=audit_ok,
                kill_requested=kill_requested,
                high_severity_denies=self._high_severity_denies,
            )
