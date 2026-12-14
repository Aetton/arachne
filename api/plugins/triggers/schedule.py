"""Schedule trigger — cron-fire scenarios and host shared lifecycle jobs.

    triggers:
      - {type: schedule, cron: "0 2 * * *"}

Uses a shared AsyncIOScheduler started by the app lifespan. Managed-machine TTL
cleanup is registered on the same scheduler so there is one timing engine inside
Arachne rather than a second hidden cron mechanism.
"""
from __future__ import annotations

import asyncio
import logging
import os
from weakref import WeakValueDictionary
from zoneinfo import ZoneInfo
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from core.trigger import BaseTrigger
from core.registry import register_trigger

log = logging.getLogger(__name__)
_queues = WeakValueDictionary()


def _timezone():
    return os.getenv("ARACHNE_TIMEZONE") or "UTC"


_scheduler: AsyncIOScheduler | None = None


def get_scheduler() -> AsyncIOScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler(timezone=ZoneInfo(_timezone()))
    return _scheduler


def start_scheduler():
    sch = get_scheduler()
    if not sch.running:
        sch.start()

    # Import lazily to avoid a module cycle: managed_machines uses this scheduler
    # only when the application has already loaded plugins and the bus.
    from managed_machines import start_reaper
    start_reaper()


def stop_scheduler():
    global _scheduler
    if _scheduler and _scheduler.running:
        _scheduler.shutdown(wait=False)
    _scheduler = None


@register_trigger
class ScheduleTrigger(BaseTrigger):
    NAME = "schedule"

    def setup(self, scenario_key: str, cfg: dict) -> None:
        cron = cfg.get("cron")
        if not cron:
            raise ValueError("schedule requires cron")
        params = cfg.get("params", {})
        if not isinstance(params, dict):
            raise ValueError("schedule params must be a mapping")
        trigger = CronTrigger.from_crontab(cron, timezone=ZoneInfo(cfg.get("timezone", _timezone())))
        policy = cfg.get("concurrency", "forbid")
        if policy not in ("forbid", "allow", "queue"):
            raise ValueError("Invalid schedule concurrency")
        grace = cfg.get("misfire_grace_time", 300)
        coalesce = cfg.get("coalesce", True)
        if type(grace) is not int or grace < 1 or type(coalesce) is not bool:
            raise ValueError("Invalid misfire_grace_time or coalesce")
        self.closed = asyncio.Event()
        self.pending = set()
        self.waiting = set()

        async def launch():
            rid = await self.fire(scenario_key, params, source="schedule", exclusive=policy != "allow")
            if rid:
                log.info("Triggered job=%s run=%s", self.job_id, rid)
            return rid

        async def queued():
            if self.closed.is_set():
                return
            # FIFO across schedules of the same scenario. Do not block APScheduler.
            lock = _queues.setdefault(scenario_key, asyncio.Lock())
            try:
                current = asyncio.current_task()
                self.waiting.add(current)
                try:
                    await lock.acquire()
                finally:
                    self.waiting.discard(current)
                try:
                    while not self.closed.is_set():
                        if await launch():
                            return
                        try:
                            await asyncio.wait_for(self.closed.wait(), timeout=1)
                        except asyncio.TimeoutError:
                            pass
                finally:
                    lock.release()
            except Exception:
                log.exception("Queued launch failed job=%s", self.job_id)

        async def _job():
            if self.closed.is_set():
                return
            if policy == "queue":
                task = asyncio.create_task(queued())
                self.pending.add(task)
                task.add_done_callback(self.pending.discard)
                log.info("Queued job=%s pending=%d", self.job_id, len(self.pending))
            elif not await launch():
                log.info("Skipped busy scenario job=%s", self.job_id)

        self.job_id = f"sched:{scenario_key}:{self.index}"
        job = get_scheduler().add_job(
            _job,
            trigger=trigger,
            id=self.job_id,
            replace_existing=True,
            misfire_grace_time=grace,
            coalesce=coalesce,
            max_instances=1,
        )
        log.info(
            "Registered %s cron=%s timezone=%s next=%s", self.job_id, cron,
            trigger.timezone, getattr(job, "next_run_time", None),
        )

    async def teardown(self):
        self.closed.set()
        scheduler = get_scheduler()
        if scheduler.get_job(self.job_id):
            scheduler.remove_job(self.job_id)
        for task in self.waiting:
            task.cancel()
        if self.pending:
            await asyncio.gather(*self.pending, return_exceptions=True)
