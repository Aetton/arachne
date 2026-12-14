"""Bridge between the HTTP layer and the orchestrator core.

Keeps a live in-memory log buffer, persists run output panels, and exposes fire()
as the single entrypoint every trigger uses. The historical Run.artifacts JSON
column now stores serialized RunOutput entries; artifact-backed outputs retain
legacy top-level artifact fields so old routes keep working.
"""
from __future__ import annotations

import asyncio
import json
import logging
import uuid
from collections import defaultdict

from sqlalchemy import text

from database import SessionLocal, Run, utcnow
import config_loader
import scenario_store
import managed_machines

from core.registry import load_plugins
from trigger_manager import TriggerManager
from integrations.brood_credentials import golden_credentials_ref
from core import orchestrator, wire_codec
from core.thread_client import cancel_step
from core.types import Artifact, RunOutput, LogLine, RunStatus, StepSpec

_live: dict[str, list[dict]] = defaultdict(list)
_done: dict[str, bool] = {}
_status: dict[str, RunStatus] = {}
_outputs: dict[str, list[dict]] = defaultdict(list)
_artifact_output_indexes: dict[str, dict[str, int]] = defaultdict(dict)
_tasks: dict[str, asyncio.Task] = {}
_active_steps: dict[str, StepSpec] = {}

_initialized = False


def _reconcile_orphaned_runs() -> int:
    """Close runs left marked as running by a previous Arachne process."""
    db = SessionLocal()
    try:
        runs = db.query(Run).filter(Run.status == "running").all()
        if not runs:
            return 0
        completed_at = utcnow()
        for run in runs:
            try:
                records = json.loads(run.log or "[]")
                if not isinstance(records, list):
                    records = []
            except (TypeError, ValueError):
                records = []
            seq = max(
                (int(item.get("seq", -1)) for item in records if isinstance(item, dict)),
                default=-1,
            ) + 1
            records.append({
                "step_id": "",
                "seq": seq,
                "stream": "stderr",
                "text": (
                    "ARACHNE ERROR: run was interrupted by an Arachne restart; "
                    "runtime state was lost"
                ),
            })
            run.status = RunStatus.FAILED.value
            run.completed_at = completed_at
            run.log = json.dumps(records, ensure_ascii=False)
        db.commit()
        print(f"[run_engine] reconciled {len(runs)} orphaned running run(s)")
        return len(runs)
    finally:
        db.close()


def init():
    """Load plugins, reconcile stale runs before wiring triggers."""
    global _initialized
    if _initialized:
        return
    _reconcile_orphaned_runs()
    # Apply credentials before importing spiders that cache environment values.
    from service_credentials import apply_bound_credentials

    apply_bound_credentials()
    load_plugins("plugins")
    _initialized = True


async def fire_trigger(scenario_key: str, params: dict, source: str, *, exclusive=False) -> str | None:
    # Only the engine supplies identity. Never trust hidden fields from YAML.
    clean = {k: v for k, v in params.items() if not k.startswith("__")}
    rid = await fire_async(scenario_key, {**clean, "__system__": True}, source, exclusive=exclusive)
    if rid:
        logging.getLogger(__name__).info("Started scenario=%s source=%s run=%s", scenario_key, source, rid)
    return rid


triggers = TriggerManager(fire_trigger)


async def _wire_triggers():
    await triggers.refresh(config_loader.all_scenarios)


async def refresh_triggers():
    try:
        await _wire_triggers()
    except Exception:
        logging.getLogger(__name__).exception("Trigger refresh failed after publication")


def new_run_id() -> str:
    return str(uuid.uuid4())


def _create_run(run_id: str, scenario_key: str, scenario: dict, params: dict, source: str = "manual",
                *, exclusive=False) -> bool:
    db = SessionLocal()
    try:
        # Serialize admission only, never the execution of a manual run.
        if db.get_bind().dialect.name == "postgresql":
            db.execute(text("SELECT pg_advisory_xact_lock(17421, hashtext(:key))"), {"key": scenario_key})
        elif exclusive and db.get_bind().dialect.name == "sqlite":
            db.execute(text("BEGIN IMMEDIATE"))
        if exclusive and db.query(Run.id).filter_by(scenario=scenario_key, status="running").first():
            return False
        stored = scenario_store.get_published(db, scenario_key)
        db.add(Run(id=run_id, user_id=params.get("__user_id__"), source=source,
                   scenario=scenario_key,
                   scenario_version_id=stored[1].id if stored else None,
                   scenario_snapshot=scenario,
                   params={k: v for k, v in params.items() if not k.startswith("__")},
                   status="running"))
        db.commit()
        return True
    finally:
        db.close()


def _persist_run(run_id: str, status, live: list[dict], outputs: list[dict]) -> None:
    db = SessionLocal()
    try:
        run = db.get(Run, run_id)
        if run:
            run.status = status.value if isinstance(status, RunStatus) else str(status)
            run.completed_at = utcnow()
            run.log = json.dumps(live, ensure_ascii=False)
            run.artifacts = outputs
            db.commit()
    finally:
        db.close()


def _log_sink(run_id: str, line: LogLine):
    _live[run_id].append({
        "step_id": line.step_id or "",
        "seq": line.seq,
        "stream": line.stream,
        "text": line.text,
    })


def _append_runtime_error(run_id: str, text: str) -> None:
    seq = max(
        (int(item.get("seq", -1)) for item in _live.get(run_id, []) if isinstance(item, dict)),
        default=-1,
    ) + 1
    _live[run_id].append({
        "step_id": "",
        "seq": seq,
        "stream": "stderr",
        "text": text,
    })


def _artifact_sink(run_id: str, user_id: int | None, step_id: str, artifact: Artifact) -> None:
    managed_machines.register_artifact(run_id, user_id, artifact)


def _artifact_key(artifact: Artifact) -> str:
    return f"{artifact.type}:{artifact.location}:{artifact.name}"


def _output_sink(run_id: str, step_id: str, output: RunOutput) -> None:
    index = len(_outputs[run_id])
    if output.artifact is not None:
        _artifact_output_indexes[run_id][_artifact_key(output.artifact)] = index
    item = wire_codec.output_to_dict(output)
    item["step_id"] = step_id
    artifact_key = str((output.metadata or {}).get("artifact_key") or "")
    for link in item.get("links", []):
        if link.get("href") == "__arachne_vm_console__":
            artifact_index = _artifact_output_indexes[run_id].get(artifact_key)
            if artifact_index is not None:
                link["href"] = f"/runs/{run_id}/artifacts/{artifact_index}/console"
            else:
                link["href"] = "#"
                link["disabled"] = True
    _outputs[run_id].append(item)


def _prepare_params(params: dict, user_id: int | None = None) -> dict:
    p = dict(params)
    if user_id is not None:
        p["__user_id__"] = user_id
    return p


def _get_scenario(scenario_key: str) -> dict:
    scenario = config_loader.get_scenario(scenario_key)
    if not scenario:
        raise KeyError(f"unknown scenario {scenario_key}")
    return scenario


def _task_done(run_id: str, task: asyncio.Task) -> None:
    current = _tasks.get(run_id)
    if current is task:
        _tasks.pop(run_id, None)
    _active_steps.pop(run_id, None)
    if task.cancelled():
        return
    try:
        task.exception()
    except asyncio.CancelledError:
        pass


def _start_task(run_id: str, scenario_key: str, scenario: dict, params: dict) -> None:
    loop = asyncio.get_running_loop()
    task = loop.create_task(
        _execute(run_id, scenario_key, scenario, params),
        name=f"arachne-run:{run_id}",
    )
    _tasks[run_id] = task
    task.add_done_callback(lambda done, rid=run_id: _task_done(rid, done))


def _init_runtime(run_id: str) -> None:
    _live[run_id] = []
    _done[run_id] = False
    _status[run_id] = RunStatus.RUNNING
    _outputs[run_id] = []
    _artifact_output_indexes[run_id] = {}
    _active_steps.pop(run_id, None)


def _step_state_sink(run_id: str, step: StepSpec | None) -> None:
    if step is None:
        _active_steps.pop(run_id, None)
    else:
        _active_steps[run_id] = step


async def fire_async(scenario_key: str, params: dict, source: str = "manual",
                     *, exclusive=False) -> str | None:
    scenario = await asyncio.to_thread(_get_scenario, scenario_key)
    run_id = new_run_id()
    if not await asyncio.to_thread(_create_run, run_id, scenario_key, scenario, params, source,
                                   exclusive=exclusive):
        return None
    _init_runtime(run_id)
    _start_task(run_id, scenario_key, scenario, params)
    return run_id


def fire(scenario_key: str, params: dict, source: str = "manual") -> str:
    scenario = _get_scenario(scenario_key)
    run_id = new_run_id()
    _create_run(run_id, scenario_key, scenario, params, source)
    _init_runtime(run_id)
    _start_task(run_id, scenario_key, scenario, params)
    return run_id


async def start_run_async(user_id: int, scenario_key: str, params: dict) -> str:
    return await fire_async(scenario_key, _prepare_params(params, user_id), source="manual")


def start_run(user_id: int, scenario_key: str, params: dict) -> str:
    return fire(scenario_key, _prepare_params(params, user_id), source="manual")


async def cancel_run(run_id: str) -> bool:
    """Cancel the current step, retrying briefly while the responder registers."""
    step = _active_steps.get(run_id)
    task = _tasks.get(run_id)
    if step is None or task is None or task.done():
        return False

    for attempt in range(5):
        if await cancel_step(run_id, step.kind, step.spider, step.id):
            return True
        await asyncio.sleep(0.05)
        current_step = _active_steps.get(run_id)
        current_task = _tasks.get(run_id)
        if current_task is None or current_task.done() or current_step != step:
            return False
    return False


def active_step(run_id: str) -> StepSpec | None:
    return _active_steps.get(run_id)


def active_task(run_id: str) -> asyncio.Task | None:
    return _tasks.get(run_id)


def has_runtime(run_id: str) -> bool:
    return run_id in _done


async def _execute(run_id: str, scenario_key: str, scenario: dict, params: dict):
    clean = {k: v for k, v in params.items() if not k.startswith("__")}
    user_id = params.get("__user_id__")
    status = RunStatus.FAILED
    try:
        status = await orchestrator.run_scenario(
            run_id,
            scenario_key,
            scenario,
            clean,
            _log_sink,
            user_id=user_id,
            system_run=user_id is None and params.get("__system__") is True,
            artifact_sink=lambda rid, sid, artifact: _artifact_sink(
                rid, user_id, sid, artifact
            ),
            output_sink=_output_sink,
            step_state_sink=_step_state_sink,
            brood_credentials_resolver=golden_credentials_ref,
        )
    except asyncio.CancelledError:
        _append_runtime_error(run_id, "ARACHNE ERROR: engine task was cancelled")
        status = RunStatus.CANCELLED
    except Exception as exc:  # noqa: BLE001
        _append_runtime_error(run_id, f"ARACHNE ERROR: {exc}")
        status = RunStatus.FAILED

    persisted = False
    try:
        await asyncio.to_thread(
            _persist_run,
            run_id,
            status,
            list(_live[run_id]),
            list(_outputs[run_id]),
        )
        persisted = True
    except Exception as exc:  # noqa: BLE001
        status = RunStatus.FAILED
        _append_runtime_error(run_id, f"ARACHNE ERROR persisting run result: {exc}")
        print(f"[run_engine] failed to persist run {run_id}: {exc}")
    finally:
        _status[run_id] = status
        _done[run_id] = True
        _active_steps.pop(run_id, None)
        if persisted:
            asyncio.get_running_loop().call_later(60, _release_runtime, run_id)


def _release_runtime(run_id: str) -> None:
    """Evict only completed, successfully persisted runtimes (scheduled above).

    Existing SSE subscribers retain their list reference until they disconnect.
    Failed writes are deliberately retained for recovery/inspection.
    """
    if not _done.get(run_id):
        return
    for cache in (_live, _outputs, _artifact_output_indexes, _status, _done):
        cache.pop(run_id, None)


def live_records(run_id: str) -> list[dict]:
    if run_id in _live:
        return _live[run_id]
    with SessionLocal() as db:
        raw = db.query(Run.log).filter(Run.id == run_id).scalar()
    try:
        records = json.loads(raw or "[]")
        return records if isinstance(records, list) else []
    except (ValueError, TypeError):
        return []


def live_lines(run_id: str) -> list[str]:
    return [rec.get("text", "") for rec in _live.get(run_id, [])]


def live_outputs(run_id: str) -> list[dict]:
    if run_id in _outputs:
        return list(_outputs[run_id])
    with SessionLocal() as db:
        return db.query(Run.artifacts).filter(Run.id == run_id).scalar() or []


def live_artifacts(run_id: str) -> list[dict]:
    return live_outputs(run_id)


def get_status(run_id: str) -> RunStatus:
    if run_id in _status:
        return _status[run_id]
    with SessionLocal() as db:
        status = db.query(Run.status).filter(Run.id == run_id).scalar()
    return RunStatus(status) if status else RunStatus.PENDING


def is_done(run_id: str) -> bool:
    if run_id in _done:
        return _done[run_id]
    return get_status(run_id) in (RunStatus.SUCCESS, RunStatus.FAILED, RunStatus.CANCELLED)
