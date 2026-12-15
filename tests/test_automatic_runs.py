import asyncio
import sys
from pathlib import Path
from unittest.mock import AsyncMock, patch

import unittest
from tempfile import TemporaryDirectory
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

import run_engine
from core.types import StepSpec
from database import Base, Run
from plugins.spiders.scenario import ScenarioSpider
from plugins.triggers.chain import ChainTrigger


class AutomaticRunsTests(unittest.TestCase):
    def test_system_owner_and_source(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        engine = create_engine(f"sqlite:///{tmp_path}/test.db")
        event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        self.enterContext(patch.object(run_engine, "SessionLocal", session))
        self.enterContext(patch.object(run_engine, "_get_scenario", lambda key: {"label": key}))
        with patch.object(run_engine, "_start_task") as start, patch.object(run_engine, "_init_runtime"):
            rid = asyncio.run(run_engine.fire_trigger("a", {"__user_id__": 42}, "schedule"))
            assert start.call_args.args[-1] == {"__system__": True}
        with session() as db:
            run = db.get(Run, rid)
            assert (run.user_id, run.source, run.params) == (None, "schedule", {})


    def test_parent_identity(self):
        spider = ScenarioSpider()
        step = StepSpec("id", "scenario", "run", with_={"scenario": "a", "params": {"__user_id__": 9}})
        with self.assertRaises(ValueError):
            spider.dispatch(step, {})
        handle = spider.dispatch(step, {"system_run": True})
        assert spider._runs[handle.external_id]["params"] == {"__system__": True}


    def test_chain_awaits_fire(self):
        fire = AsyncMock()
        async def exercise():
            from core import events
            chain = ChainTrigger(fire)
            await chain.setup("b", {"after": "a"})
            payload = {"scenario": "a", "status": "success"}
            await events.emit(events.RUN_COMPLETED, payload)
            await chain.teardown()
            await events.emit(events.RUN_COMPLETED, payload)

        asyncio.run(exercise())
        fire.assert_awaited_once_with("b", {}, source="chain:a")


    def test_reconcile_schedules(self):
        from plugins.triggers import schedule
        from trigger_manager import TriggerManager

        async def exercise():
            manager = TriggerManager(AsyncMock())
            scheduler = schedule.get_scheduler()
            scheduler.start(paused=True)
            try:
                scheduler.add_job(print, "interval", hours=1, id="ttl")
                configs = [{"type": "schedule", "cron": cron}
                           for cron in ("0 2 * * *", "bad", "0 5 * * *")]
                def read():
                    return {"a": {"triggers": list(configs)}}
                await manager.refresh(read)
                first = scheduler.get_job("sched:a:0")
                assert first and scheduler.get_job("sched:a:2")
                await manager.refresh(read)
                assert scheduler.get_job("sched:a:0") is first
                configs[:] = [{"type": "schedule", "cron": "0 3 * * *"}]
                await manager.refresh(read)
                assert scheduler.get_job("sched:a:0") is not first
                assert not scheduler.get_job("sched:a:2")
                await manager.close()
                assert [j.id for j in scheduler.get_jobs()] == ["ttl"]
            finally:
                schedule.stop_scheduler()

        asyncio.run(exercise())


    def test_chain_cycle_isolated(self):
        from trigger_manager import _drop_cycles
        edges = {(a, 0): {"type": "chain", "after": b} for a, b in ("ab", "ba", "ca")}
        _drop_cycles(edges)
        assert list(edges) == [("c", 0)]


    def test_concurrent_admission(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        engine = create_engine(f"sqlite:///{tmp_path}/admission.db")
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        self.enterContext(patch.object(run_engine, "SessionLocal", session))
        self.enterContext(patch.object(run_engine, "_get_scenario", lambda key: {"label": key}))

        async def exercise():
            with patch.object(run_engine, "_start_task"), patch.object(run_engine, "_init_runtime"):
                async def submit():
                    return await run_engine.fire_trigger("a", {}, "schedule", exclusive=True)
                results = await asyncio.gather(*(submit() for _ in range(12)))
                assert sum(map(bool, results)) == 1
                assert await run_engine.fire_trigger("a", {}, "schedule")
                with session() as db:
                    assert db.query(Run).count() == 2
                    db.query(Run).update({"status": "success"})
                    db.commit()
                assert await submit()

        asyncio.run(exercise())


    def test_schedule_queue_and_options(self):
        from plugins.triggers import schedule

        async def exercise():
            scheduler = schedule.get_scheduler()
            scheduler.start(paused=True)
            fire = AsyncMock(side_effect=[None, "run1", "run2"])
            trigger = schedule.ScheduleTrigger(fire)
            try:
                trigger.setup("q", {"cron": "0 5 * * *", "timezone": "Europe/Moscow",
                                    "concurrency": "queue", "misfire_grace_time": 50, "coalesce": False})
                job = scheduler.get_job(trigger.job_id)
                assert str(job.trigger.timezone) == "Europe/Moscow"
                assert (job.misfire_grace_time, job.coalesce, job.max_instances) == (50, False, 1)
                await job.func()
                await job.func()
                await asyncio.wait_for(asyncio.gather(*trigger.pending), 4)
                assert fire.await_count == 3
                assert fire.await_args.kwargs["exclusive"]
                await trigger.teardown()
                await job.func()
                assert not trigger.pending
            finally:
                schedule.stop_scheduler()

        asyncio.run(exercise())


    def test_chain_nats_adapter(self):
        from types import SimpleNamespace
        from core.bus.nats_bus import NatsBus

        async def exercise():
            bus = NatsBus()
            bus._nc = AsyncMock()
            fire = AsyncMock()
            with patch("plugins.triggers.chain.get_bus", return_value=bus):
                chain = ChainTrigger(fire)
                await chain.setup("b", {"after": "a", "on": "failed"})
                callback = bus._nc.subscribe.await_args.kwargs["cb"]
                await callback(SimpleNamespace(data=b'{"scenario":"a","status":"failed"}'))
                fire.assert_awaited_once_with("b", {}, source="chain:a")
                await chain.teardown()
                bus._nc.subscribe.return_value.unsubscribe.assert_awaited_once()

        asyncio.run(exercise())


    def test_schedule_to_child_and_chain(self):
        tmp_path = Path(self.enterContext(TemporaryDirectory()))
        from core import bus, thread_adapter
        from core.registry import get_spider
        from plugins.triggers import schedule
        from trigger_manager import TriggerManager

        engine = create_engine(f"sqlite:///{tmp_path}/workflow.db")
        Base.metadata.create_all(engine)
        session = sessionmaker(bind=engine)
        self.enterContext(patch.object(run_engine, "SessionLocal", session))
        self.enterContext(patch.object(bus, "_instance", bus.InMemoryBus()))
        scenarios = {
            "parent": {"triggers": [{"type": "schedule", "cron": "0 1 * * *"}],
                       "steps": [{"id": "child", "spider": "scenario", "with": {"scenario": "child"}}]},
            "child": {"steps": []},
            "after": {"triggers": [{"type": "chain", "after": "parent"}], "steps": []},
        }
        self.enterContext(patch.object(run_engine, "_get_scenario", scenarios.__getitem__))

        async def exercise():
            await thread_adapter.expose(get_spider("scenario"))
            manager = TriggerManager(run_engine.fire_trigger)
            scheduler = schedule.get_scheduler()
            scheduler.start(paused=True)
            try:
                await manager.refresh(lambda: scenarios)
                job = scheduler.get_job("sched:parent:0")
                await job.func()
                await job.func()
                while run_engine._tasks:
                    await asyncio.gather(*list(run_engine._tasks.values()))
                    await asyncio.sleep(0)
                with session() as db:
                    rows = db.query(Run).all()
                    assert len(rows) == 3, [(r.scenario, r.log) for r in rows]
                    assert all(r.status == "success" and r.user_id is None for r in rows)
                    sources = {r.scenario: r.source for r in rows}
                    assert sources["parent"] == "schedule"
                    assert sources["child"].startswith("scenario-spider:")
                    assert sources["after"] == "chain:parent"
            finally:
                await manager.close()
                schedule.stop_scheduler()

        asyncio.run(asyncio.wait_for(exercise(), 8))
