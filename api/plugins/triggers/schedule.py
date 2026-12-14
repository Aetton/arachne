"""Schedule trigger — cron-fire scenarios and host shared lifecycle jobs.

    triggers:
      - {type: schedule, cron: "0 2 * * *"}

Uses a shared AsyncIOScheduler started by the app lifespan. Managed-machine TTL
cleanup is registered on the same scheduler so there is one timing engine inside
Arachne rather than a second hidden cron mechanism.
"""
from __future__ import annotations

import logging
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.cron import CronTrigger

from core.trigger import BaseTrigger
from core.registry import register_trigger

_scheduler: AsyncIOScheduler | None = None


def get_scheduler() -> AsyncIOScheduler:
    global _scheduler
    if _scheduler is None:
        _scheduler = AsyncIOScheduler()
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
        trigger = CronTrigger.from_crontab(cron)

        async def _job():
            await self.fire(scenario_key, params, source="schedule")

        self.job_id = f"sched:{scenario_key}:{self.index}"
        job = get_scheduler().add_job(
            _job,
            trigger=trigger,
            id=self.job_id,
            replace_existing=True,
        )
        logging.getLogger(__name__).info(
            "Registered %s cron=%s timezone=%s next=%s", self.job_id, cron,
            trigger.timezone, getattr(job, "next_run_time", None),
        )

    def teardown(self):
        scheduler = get_scheduler()
        if scheduler.get_job(self.job_id):
            scheduler.remove_job(self.job_id)
