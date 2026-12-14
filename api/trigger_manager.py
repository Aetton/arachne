"""Reconcile published triggers on the application event loop."""
import asyncio
import inspect
import logging

from core.registry import all_triggers

log = logging.getLogger(__name__)


async def _finish(result):
    if inspect.isawaitable(result):
        await result


def _drop_cycles(wanted):
    # A completion can recursively start another run. Disable only edges in cycles.
    parents = {}
    for (key, _), cfg in wanted.items():
        if cfg.get("type") == "chain" and isinstance(cfg.get("after"), str):
            parents.setdefault(key, set()).add(cfg["after"])
    for slot, cfg in list(wanted.items()):
        if cfg.get("type") != "chain" or not isinstance(cfg.get("after"), str):
            continue
        pending, seen = [cfg["after"]], set()
        while pending:
            node = pending.pop()
            if node == slot[0]:
                log.error("Disabled cyclic chain %s", slot)
                del wanted[slot]
                break
            if node not in seen:
                seen.add(node)
                pending.extend(parents.get(node, ()))


class TriggerManager:
    def __init__(self, fire):
        self.fire = fire
        self.active = {}
        self.lock = asyncio.Lock()

    async def refresh(self, read):
        async with self.lock:
            # Fetch under the lock so concurrent publications cannot apply stale snapshots.
            scenarios = await asyncio.to_thread(read)
            wanted = {}
            for key, scenario in scenarios.items():
                configs = scenario.get("triggers") or []
                if not isinstance(configs, list):
                    log.error("Expected a list of triggers for %s", key)
                    continue
                for index, cfg in enumerate(configs):
                    if not isinstance(cfg, dict):
                        log.error("Invalid trigger %s:%s", key, index)
                    elif cfg.get("type") != "manual":
                        wanted[key, index] = cfg

            _drop_cycles(wanted)
            for slot, (cfg, instance) in list(self.active.items()):
                if cfg == wanted.get(slot):
                    continue
                try:
                    await _finish(instance.teardown())
                except Exception:
                    log.exception("Cannot detach trigger %s", slot)
                    continue
                del self.active[slot]
                log.info("Removed trigger %s", slot)

            for slot, cfg in wanted.items():
                if slot in self.active:
                    continue
                key, index = slot
                try:
                    instance = all_triggers()[cfg.get("type")](self.fire)
                    instance.index = index
                    await _finish(instance.setup(key, cfg))
                    self.active[slot] = cfg, instance
                    log.info("Registered %s trigger %s", instance.NAME, slot)
                except Exception:
                    log.exception("Cannot register trigger %s", slot)

    async def close(self):
        await self.refresh(dict)
