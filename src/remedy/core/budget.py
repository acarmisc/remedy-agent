"""Hard ceilings for one run."""

from __future__ import annotations

import time
from collections.abc import Callable

from remedy.config.models import BudgetConfig, ModelConfig
from remedy.core.models import StopReason, Usage

_MIN_USEFUL_TOKENS = 1_000
_OUTPUT_SHARE = 0.2


class RunBudget:
    def __init__(
        self,
        config: BudgetConfig,
        model: ModelConfig | None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._config = config
        self._model = model
        self._clock = clock
        self._group = Usage()
        self._first = True
        self.used = Usage()
        self.deadline = clock() + config.minutes_per_run * 60

    def start_group(self) -> None:
        self._group = Usage()
        # A slow base leaves little time: that is not the fault of the first group.
        in_time = self.seconds_left() >= self._config.minutes_per_run * 60 / 2
        self._first = in_time and self.used == Usage()

    def spend(self, usage: Usage) -> None:
        self.used += usage
        self._group += usage

    @property
    def group_usage(self) -> Usage:
        return self._group

    def seconds_left(self) -> float:
        return max(0.0, self.deadline - self._clock())

    def attempt_tokens(self, model_id: str) -> int:
        """Tokens the next attempt may use.

        The dollar ceiling is converted with a blend of input and output prices, since
        the engine can only stop on tokens. One attempt can overshoot it slightly; the
        next one then does not start."""
        limits = [
            self._config.tokens_per_group - self._group.total_tokens,
            self._config.tokens_per_run - self.used.total_tokens,
        ]
        dollars = self._dollars_left()
        price = self._model.prices.get(model_id) if self._model else None
        if dollars is not None and price is not None:
            dearest_input = max(price.input, price.cache_write or 0)
            blended = dearest_input * (1 - _OUTPUT_SHARE) + price.output * _OUTPUT_SHARE
            if blended > 0:
                limits.append(int(dollars * 1_000_000 / blended))
        return max(0, min(limits))

    def exhausted(self, model_id: str | None = None) -> StopReason | None:
        """Why no further attempt may start, or None."""
        if self.seconds_left() <= 0:
            return StopReason.TIME_BUDGET
        dollars = self._dollars_left()
        if dollars is not None and dollars <= 0:
            return StopReason.COST_BUDGET
        if model_id is not None and self.attempt_tokens(model_id) < _MIN_USEFUL_TOKENS:
            return StopReason.TOKEN_BUDGET
        return None

    def group_had_its_share(self) -> bool:
        """The group had the whole run, or used all that one group may use. It would
        run out again, unlike one that got what the others had left."""
        if self._first:
            return True
        left = self._config.tokens_per_group - self._group.total_tokens
        return left < _MIN_USEFUL_TOKENS

    def run_exhausted(self) -> StopReason | None:
        reason = self.exhausted()
        if reason is None and (
            self._config.tokens_per_run - self.used.total_tokens < _MIN_USEFUL_TOKENS
        ):
            return StopReason.TOKEN_BUDGET
        return reason

    def _dollars_left(self) -> float | None:
        if self._config.usd_per_run is None:
            return None
        return self._config.usd_per_run - self.used.cost_usd
