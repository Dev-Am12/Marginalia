"""Atomic local per-model daily token ledger."""

from __future__ import annotations

import json
import os
import tempfile
import threading
from datetime import UTC, timedelta
from pathlib import Path

from marginalia.clock import Clock, SystemClock

from .types import LedgerHardStop

# UNVERIFIED free-plan daily cap and policy thresholds from the supplied configuration.
# UNVERIFIED: per-model versus organization scope was not established by the probe.
DEFAULT_DAILY_TOKEN_CAP = 200_000
DEFAULT_SOFT_STOP = 0.8
DEFAULT_HARD_STOP = 0.95


class TokenLedger:
    def __init__(
        self,
        path: Path,
        *,
        daily_token_cap: int = DEFAULT_DAILY_TOKEN_CAP,
        soft_stop: float = DEFAULT_SOFT_STOP,
        hard_stop: float = DEFAULT_HARD_STOP,
        # UNVERIFIED: the daily-token reset boundary was not established by the probe.
        reset_hour_utc: int = 0,
        clock: Clock | None = None,
        tool_available: bool = True,
    ) -> None:
        if daily_token_cap < 0 or not 0 <= soft_stop <= hard_stop <= 1:
            raise ValueError("invalid daily ledger limits")
        if not 0 <= reset_hour_utc <= 23:
            raise ValueError("UTC reset hour must be between 0 and 23")
        self.path = Path(path)
        self.daily_token_cap = daily_token_cap
        self.soft_stop = soft_stop
        self.hard_stop = hard_stop
        self.reset_hour_utc = reset_hour_utc
        self.clock = clock or SystemClock()
        self._available = tool_available
        self._lock = threading.RLock()

    @property
    def available(self) -> bool:
        return self._available

    def _day_key(self) -> str:
        now = self.clock.now().astimezone(UTC)
        if now.hour < self.reset_hour_utc:
            now -= timedelta(days=1)
        return now.date().isoformat()

    def _read(self) -> dict[str, dict[str, int]]:
        if not self._available:
            raise LedgerHardStop("daily token ledger is unavailable")
        try:
            value = json.loads(self.path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return {}
        except (OSError, json.JSONDecodeError) as error:
            self._available = False
            raise LedgerHardStop("daily token ledger cannot be read") from error
        if not isinstance(value, dict):
            self._available = False
            raise LedgerHardStop("daily token ledger has invalid structure")
        models = value.get("models", {})
        if not isinstance(models, dict):
            self._available = False
            raise LedgerHardStop("daily token ledger has invalid structure")
        normalized: dict[str, dict[str, int]] = {}
        for model, days in models.items():
            if not isinstance(model, str) or not isinstance(days, dict):
                self._available = False
                raise LedgerHardStop("daily token ledger has invalid structure")
            normalized[model] = {}
            for day, amount in days.items():
                if not isinstance(day, str) or type(amount) is not int or amount < 0:
                    self._available = False
                    raise LedgerHardStop("daily token ledger has invalid structure")
                normalized[model][day] = amount
        return normalized

    def used(self, model: str) -> int:
        with self._lock:
            return self._read().get(model, {}).get(self._day_key(), 0)

    def soft_stop_reached(self, model: str) -> bool:
        if self.daily_token_cap == 0:
            return self.used(model) > 0
        return self.used(model) / self.daily_token_cap >= self.soft_stop

    def ensure_below_hard_stop(self, model: str, reserve_tokens: int = 0) -> None:
        if reserve_tokens < 0:
            raise ValueError("reserved daily tokens cannot be negative")
        used = self.used(model)
        if (
            self.daily_token_cap == 0
            or (used + reserve_tokens) / self.daily_token_cap >= self.hard_stop
        ):
            raise LedgerHardStop("daily token hard stop reached")

    def record(self, model: str, tokens: int) -> int:
        if not model or type(tokens) is not int or tokens < 0:
            raise ValueError("invalid model token usage")
        with self._lock:
            models = self._read()
            day = self._day_key()
            model_days = models.setdefault(model, {})
            model_days[day] = model_days.get(day, 0) + tokens
            payload = json.dumps(
                {"version": 1, "models": models},
                sort_keys=True,
                separators=(",", ":"),
                ensure_ascii=True,
                allow_nan=False,
            ).encode("ascii")
            self._write_atomic(payload)
            return model_days[day]

    def _write_atomic(self, payload: bytes) -> None:
        temporary: Path | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor, name = tempfile.mkstemp(
                prefix=".ledger-", suffix=".tmp", dir=self.path.parent
            )
            temporary = Path(name)
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            temporary.replace(self.path)
        except OSError as error:
            self._available = False
            raise LedgerHardStop("daily token ledger cannot be written") from error
        finally:
            if temporary is not None:
                try:
                    temporary.unlink(missing_ok=True)
                except OSError as error:
                    self._available = False
                    raise LedgerHardStop("daily token ledger cleanup failed") from error
