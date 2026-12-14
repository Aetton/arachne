"""Command spider: run another Arachne scenario as a child step.

Canonical DSL:

    - id: smoke
      spider: scenario
      action: command
      with:
        scenario: smoke-test
        params:
          target: "${stand.artifact}"

Legacy ``action: run`` remains accepted because the spider does not couple its
backend execution to the public action spelling.
"""
from __future__ import annotations

import asyncio
from typing import AsyncIterator

from core.spider import CommandSpider
from core.registry import register_spider
from core.types import Artifact, LogLine, RunHandle, RunStatus, StepSpec


class ScenarioSpider(CommandSpider):
    NAME = "scenario"

    def __init__(self):
        self._runs: dict[str, dict] = {}

    def dispatch(self, step: StepSpec, ctx) -> RunHandle:
        scenario_key = step.with_.get("scenario")
        if not isinstance(scenario_key, str) or not scenario_key.strip():
            raise ValueError("scenario spider requires non-empty with.scenario")

        params = step.with_.get("params", {}) or {}
        if not isinstance(params, dict):
            raise ValueError("scenario spider with.params must be a mapping")

        user_id = (ctx or {}).get("user_id")
        system = user_id is None and (ctx or {}).get("system_run") is True
        if not system and (type(user_id) is not int or user_id <= 0):
            raise ValueError("scenario spider requires a valid parent run owner")

        child_params = {k: v for k, v in params.items() if not k.startswith("__")}
        if system:
            child_params["__system__"] = True
        else:
            child_params["__user_id__"] = user_id

        ext = f"scenario:{step.id}:{id(step):x}"
        self._runs[ext] = {
            "scenario": scenario_key,
            "params": child_params,
            "child_run_id": None,
            "status": RunStatus.PENDING,
            "artifacts": [],
            "error": None,
        }
        return RunHandle(
            spider=self.NAME,
            external_id=ext,
            metadata={"scenario": scenario_key, "user_id": user_id},
        )

    async def stream_logs(self, handle: RunHandle) -> AsyncIterator[LogLine]:
        import run_engine

        state = self._runs[handle.external_id]
        scenario_key = state["scenario"]
        params = state["params"]
        state["status"] = RunStatus.RUNNING

        yield LogLine(f"starting scenario '{scenario_key}'", "system")
        try:
            child_run_id = await run_engine.fire_async(
                scenario_key,
                params,
                source=f"scenario-spider:{handle.external_id}",
            )
        except Exception as exc:  # noqa: BLE001
            state["status"] = RunStatus.FAILED
            state["error"] = str(exc)
            handle.metadata["error"] = str(exc)
            yield LogLine(f"cannot start scenario '{scenario_key}': {exc}", "stderr")
            return

        state["child_run_id"] = child_run_id
        handle.metadata["child_run_id"] = child_run_id

        offset = 0
        while True:
            records = run_engine.live_records(child_run_id)
            for record in records[offset:]:
                child_step = record.get("step_id") or "scenario"
                text = record.get("text", "")
                yield LogLine(
                    f"[{scenario_key}/{child_step}] {text}",
                    record.get("stream", "stdout"),
                )
            offset = len(records)

            if run_engine.is_done(child_run_id):
                break
            await asyncio.sleep(0.2)

        records = run_engine.live_records(child_run_id)
        for record in records[offset:]:
            child_step = record.get("step_id") or "scenario"
            text = record.get("text", "")
            yield LogLine(
                f"[{scenario_key}/{child_step}] {text}",
                record.get("stream", "stdout"),
            )

        state["status"] = run_engine.get_status(child_run_id)
        state["artifacts"] = [
            Artifact(
                name=a.get("name") or scenario_key,
                type=a.get("type") or "scenario-artifact",
                download_url=a.get("download_url"),
                metadata={"scenario": scenario_key, "child_run_id": child_run_id},
            )
            for a in run_engine.live_artifacts(child_run_id)
        ]

        yield LogLine(
            f"scenario '{scenario_key}' ended: {state['status'].value}",
            "system",
        )

    def get_status(self, handle: RunHandle) -> RunStatus:
        return self._runs[handle.external_id]["status"]

    def get_artifacts(self, handle: RunHandle) -> list[Artifact]:
        return self._runs[handle.external_id]["artifacts"]


register_spider(ScenarioSpider())
