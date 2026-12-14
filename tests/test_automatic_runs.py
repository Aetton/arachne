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
    with patch("core.events.subscribe") as subscribe:
        ChainTrigger(fire).setup("b", {"after": "a"})
        asyncio.run(subscribe.call_args.args[1]({"scenario": "a", "status": "success"}))
    fire.assert_awaited_once_with("b", {}, source="chain:a")
