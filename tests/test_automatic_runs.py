import asyncio
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import create_engine, event
from sqlalchemy.orm import sessionmaker

import run_engine
from core.types import StepSpec
from database import Base, Run
from plugins.spiders.scenario import ScenarioSpider
from plugins.triggers.chain import ChainTrigger


def test_system_owner_and_source(tmp_path, monkeypatch):
    engine = create_engine(f"sqlite:///{tmp_path}/test.db")
    event.listen(engine, "connect", lambda conn, _: conn.execute("PRAGMA foreign_keys=ON"))
    Base.metadata.create_all(engine)
    session = sessionmaker(bind=engine)
    monkeypatch.setattr(run_engine, "SessionLocal", session)
    monkeypatch.setattr(run_engine, "_get_scenario", lambda key: {"label": key})
    with patch.object(run_engine, "_start_task") as start, patch.object(run_engine, "_init_runtime"):
        rid = asyncio.run(run_engine.fire_trigger("a", {"__user_id__": 42}, "schedule"))
        assert start.call_args.args[-1] == {"__system__": True}
    with session() as db:
        run = db.get(Run, rid)
        assert (run.user_id, run.source, run.params) == (None, "schedule", {})


def test_parent_identity():
    spider = ScenarioSpider()
    step = StepSpec("id", "scenario", "run", with_={"scenario": "a", "params": {"__user_id__": 9}})
    with pytest.raises(ValueError):
        spider.dispatch(step, {})
    handle = spider.dispatch(step, {"system_run": True})
    assert spider._runs[handle.external_id]["params"] == {"__system__": True}


def test_chain_awaits_fire():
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


def test_reconcile_schedules():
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


def test_chain_cycle_isolated():
    from trigger_manager import _drop_cycles
    edges = {(a, 0): {"type": "chain", "after": b} for a, b in ("ab", "ba", "ca")}
    _drop_cycles(edges)
    assert list(edges) == [("c", 0)]
