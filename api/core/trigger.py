"""Trigger contract. A trigger starts a run of a scenario when its condition is
met. It calls orchestrator.fire(...) — injected at setup to avoid import cycles."""
from __future__ import annotations

from abc import ABC, abstractmethod
from typing import Awaitable, Callable

# fire(scenario_key: str, params: dict, source: str) -> str(run_id) or awaitable str
FireFn = Callable[[str, dict, str], str | Awaitable[str]]


class BaseTrigger(ABC):
    NAME: str = "base"
    index: int = 0

    def __init__(self, fire: FireFn):
        self.fire = fire

    @abstractmethod
    def setup(self, scenario_key: str, cfg: dict) -> None | Awaitable[None]:
        """Wire up the trigger for one scenario (subscribe, schedule, etc.)."""
        ...

    def teardown(self) -> None | Awaitable[None]:
        """Optional: undo setup (unschedule, unsubscribe)."""
        return None
