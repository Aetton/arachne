"""Arachne — FastAPI entrypoint.

Run: uvicorn main:app --reload  (from api/ dir)
"""

import os
import json
import re
from datetime import datetime, timezone

from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Depends, Form, HTTPException
from fastapi.responses import (
    HTMLResponse,
    RedirectResponse,
    StreamingResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles
from sqlalchemy.orm import Session, load_only

import database
from database import (
    SessionLocal,
    User,
    Team,
    Role,
    Permission,
    RolePermission,
    Run,
    Component,
    Scenario,
    ScenarioACL,
    ScenarioVersion,
    utcnow,
)
from auth.security import hash_password, verify_password, create_token, ADMIN_PASSWORD
from auth.deps import (
    get_db,
    get_current_user,
    get_optional_user,
    require_role,
    COOKIE_NAME,
)
import config_loader
import scenario_store
from run_journal import create_router as create_journal_router
from group_tree import build_tree, validate_parents
import access
import run_engine
import runview
from core import switchboard
from pydantic import BaseModel, Field
from typing import Literal
from scenario_layout import apply_layout
from editor_metadata import scenario_dsl_metadata
from golden_images import list_profiles
from web import render
from routes import parameter_defaults
from routes import (
    ansible_settings_admin,
    editor_metadata,
    golden_images_admin,
    infrastructure_admin,
    secrets_admin,
    settings_admin,
    vm_console,
)

BASE_DIR = os.path.dirname(__file__)
STATIC_DIR = os.path.join(BASE_DIR, "..", "frontend", "static")
WIKI_DIR = os.path.join(BASE_DIR, "..", "wiki")


@asynccontextmanager
async def lifespan(app: FastAPI):
    database.init_db()
    db = SessionLocal()
    access.seed_rbac(db)
    scenario_store.bootstrap_from_yaml(db)
    db.close()
    from core.bus import start_bus
    from core import events as _events

    await start_bus()
    run_engine.init()
    await _events.wire()
    from core.thread_adapter import expose_all

    await expose_all()
    try:
        from plugins.triggers.schedule import start_scheduler

        start_scheduler()
    except Exception as exc:  # noqa: BLE001
        print(f"[lifespan] scheduler not started: {exc}")
    db = SessionLocal()
    if not db.query(User).filter(User.username == "admin").first():
        db.add(
            User(
                username="admin",
                password_hash=hash_password(ADMIN_PASSWORD),
                full_name="Administrator",
                roles=["admin"],
                teams=[],
                is_active=True,
            )
        )
        db.commit()
    db.close()
    from core.bus import stop_bus
    from plugins.triggers.schedule import stop_scheduler

    try:
        await run_engine._wire_triggers()
        yield
    finally:
        await run_engine.triggers.close()
        stop_scheduler()
        await stop_bus()


app = FastAPI(title="Arachne", lifespan=lifespan)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
if os.path.isdir(WIKI_DIR):
    app.mount("/wiki", StaticFiles(directory=WIKI_DIR, html=True), name="wiki")


@app.get("/healthz")
def healthz():
    return {"status": "ok"}


class BlockSignal(BaseModel):
    step: str
    status: str = "ok"
    output: str = ""


class FinalSignal(BaseModel):
    status: str
    artifacts: list[dict] = []


def _thread_token(request: Request) -> str:
    return request.headers.get("X-Arachne-Token") or request.query_params.get(
        "token", ""
    )


@app.post("/api/threads/{build_id}/signal")
async def thread_signal(build_id: str, block: BlockSignal, request: Request):
    token = _thread_token(request)
    ok = switchboard.signal_block(build_id, token, block.model_dump())
    if not ok:
        raise HTTPException(status_code=403, detail="thread token mismatch")
    return {"accepted": True}


@app.post("/api/threads/{build_id}/status")
async def thread_status(build_id: str, final: FinalSignal, request: Request):
    token = _thread_token(request)
    ok = switchboard.signal_final(build_id, token, final.status, final.artifacts)
    if not ok:
        raise HTTPException(status_code=403, detail="thread token mismatch")
    return {"accepted": True}


def _fmt_when(dt) -> str:
    if not dt:
        return ""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    delta = datetime.now(timezone.utc) - dt
    s = int(delta.total_seconds())
    if s < 60:
        return f"{s}s ago"
    if s < 3600:
        return f"{s // 60}m ago"
    if s < 86400:
        return f"{s // 3600}h ago"
    return dt.strftime("%Y-%m-%d %H:%M")


def _require_run_access(db: Session, user, run_id: str) -> Run:
    run = db.get(Run, run_id)
    if not run:
        raise HTTPException(404, "Run not found")
    if "admin" not in (user.roles or []) and run.user_id != user.id:
        raise HTTPException(403, "Run is not available to this user")
    return run


def _load_persisted_records(run: Run) -> list[dict]:
    try:
        records = json.loads(run.log or "[]")
    except (ValueError, TypeError):
        return []
    return records if isinstance(records, list) else []


@app.get("/login", response_class=HTMLResponse)
def login_page(request: Request, user=Depends(get_optional_user)):
    if user:
        return RedirectResponse("/", status_code=302)
    return render(request, "login.html", user=None)


@app.post("/login")
def login(
    request: Request,
    username: str = Form(...),
    password: str = Form(...),
    db: Session = Depends(get_db),
):
    u = db.query(User).filter(User.username == username).first()
    if not u or not u.is_active or not verify_password(password, u.password_hash):
        return render(request, "login.html", user=None, error="Invalid credentials")
    u.last_login = utcnow()
    db.commit()
    resp = RedirectResponse("/", status_code=302)
    resp.set_cookie(
        COOKIE_NAME,
        create_token(u.username),
        httponly=True,
        samesite="lax",
        max_age=7 * 86400,
    )
    return resp


@app.get("/logout")
def logout():
    resp = RedirectResponse("/login", status_code=302)
    resp.delete_cookie(COOKIE_NAME)
    return resp


@app.get("/", response_class=HTMLResponse)
def dashboard(
    request: Request, user=Depends(get_optional_user), db: Session = Depends(get_db)
):
    if not user:
        return RedirectResponse("/login", status_code=302)
    group_items = {}
    components = (
        db.query(Component)
        .order_by(
            Component.sort_order,
            Component.label,
        )
        .all()
    )
    for scenario, version in (
        db.query(Scenario, ScenarioVersion)
        .join(ScenarioVersion, Scenario.current_version_id == ScenarioVersion.id)
        .filter(Scenario.enabled.is_(True))
        .order_by(Scenario.sort_order, Scenario.label, Scenario.slug)
    ):
        if access.can_access_scenario(db, user, scenario, "view"):
            group_items.setdefault(scenario.component, []).append(
                {
                    "slug": scenario.slug,
                    "definition": {
                        **version.definition,
                        "sort_order": scenario.sort_order,
                    },
                }
            )
    groups = build_tree(components, group_items, prune=True)
    return render(request, "dashboard.html", user=user, scenario_groups=groups)


@app.get("/scenarios/{key}/form", response_class=HTMLResponse)
def scenario_form(
    key: str,
    request: Request,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stored = db.query(Scenario).filter(Scenario.slug == key).first()
    if not stored or not access.can_access_scenario(db, user, stored, "view"):
        raise HTTPException(404, "Unknown scenario")
    s = config_loader.get_scenario(key)
    if not s:
        raise HTTPException(404, "Unknown scenario")
    s = parameter_defaults.resolve(db, user.id, s)
    return render(request, "scenario_form.html", user=user, key=key, s=s)


@app.post("/scenarios/{key}/run", response_class=HTMLResponse)
async def scenario_run(
    key: str,
    request: Request,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    stored = db.query(Scenario).filter(Scenario.slug == key).first()
    if not stored or not access.can_access_scenario(db, user, stored, "run"):
        raise HTTPException(403, "Scenario run is not allowed")
    s = config_loader.get_scenario(key)
    if not s:
        raise HTTPException(404, "Unknown scenario")

    s = parameter_defaults.resolve(db, user.id, s)
    form = await request.form()
    params = {}
    for p in s.get("params", []):
        name = p["name"]
        if p["type"] == "boolean":
            params[name] = name in form
        else:
            params[name] = form.get(name, p.get("default", ""))

    run_id = await run_engine.start_run_async(user.id, key, params)
    resp = _render_run(request, user, run_id)
    resp.headers["HX-Trigger"] = "runStarted"
    return resp


def _render_run(request, user, run_id, metadata_only=False) -> HTMLResponse:
    db = SessionLocal()
    try:
        run = _require_run_access(db, user, run_id)
        s = run.scenario_snapshot or {"label": run.scenario}
        records = (
            run_engine.live_records(run_id)
            if run.status == "running" and run_engine.has_runtime(run_id)
            else _load_persisted_records(run)
        )
        steps = runview.build(records, run.status, include_lines=not metadata_only)
        arts = [
            {
                "name": a.get("name", "artifact"),
                "url": a.get("download_url") or "#",
                "repo": a.get("type", ""),
            }
            for a in (run.artifacts or [])
            if a.get("download_url")
        ]
        return render(
            request,
            "run_view.html",
            user=user,
            run=run,
            s=s,
            steps=steps,
            artifacts=arts,
            metadata_only=metadata_only,
        )
    finally:
        db.close()


@app.get("/runs/{run_id}/view", response_class=HTMLResponse)
def run_view(run_id: str, request: Request, user=Depends(get_current_user), metadata_only: bool = False):
    return _render_run(request, user, run_id, metadata_only=metadata_only)


@app.post("/runs/{run_id}/cancel")
async def run_cancel(
    run_id: str,
    request: Request,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    run = _require_run_access(db, user, run_id)
    if run.status != "running":
        raise HTTPException(409, "Run is not running")
    accepted = await run_engine.cancel_run(run_id)
    if not accepted:
        raise HTTPException(409, "Run has no cancellable active step")
    return Response("", headers={"HX-Trigger": "runStarted"})


@app.post("/runs/{run_id}/restart", response_class=HTMLResponse)
async def run_restart(
    run_id: str,
    request: Request,
    user=Depends(get_current_user),
    db: Session = Depends(get_db),
):
    previous = _require_run_access(db, user, run_id)
    stored = db.query(Scenario).filter(Scenario.slug == previous.scenario).first()
    if not stored or not access.can_access_scenario(db, user, stored, "run"):
        raise HTTPException(403, "Scenario run is not allowed")
    if not config_loader.get_scenario(previous.scenario):
        raise HTTPException(404, "Unknown scenario")
    new_id = await run_engine.start_run_async(
        user.id, previous.scenario, dict(previous.params or {})
    )
    response = _render_run(request, user, new_id)
    response.headers["HX-Trigger"] = "runStarted"
    return response


@app.get("/runs/history", response_class=HTMLResponse)
def runs_history(
    request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)
):
    q = db.query(Run).options(load_only(Run.id, Run.user_id, Run.source, Run.scenario, Run.status, Run.params, Run.created_at))
    if "admin" not in (user.roles or []):
        q = q.filter(Run.user_id == user.id)
    runs = q.order_by(Run.created_at.desc()).limit(15).all()
    labels = dict(db.query(Scenario.slug, Scenario.label).filter(Scenario.slug.in_({r.scenario for r in runs})).all())
    rows = []
    for r in runs:
        rows.append(
            {
                "id": r.id,
                "status": r.status,
                "params": r.params or {},
                "source": r.source,
                "scenario_label": labels.get(r.scenario, r.scenario),
                "when": _fmt_when(r.created_at),
            }
        )
    return render(request, "runs_history.html", user=user, runs=rows)


@app.get("/runs/{run_id}/stream")
async def run_stream(
    run_id: str, user=Depends(get_current_user), db: Session = Depends(get_db)
):
    run = _require_run_access(db, user, run_id)
    persisted_status = run.status

    if not run_engine.has_runtime(run_id):
        persisted_records = _load_persisted_records(run)
        if persisted_status == "running":
            raise HTTPException(409, "Run runtime is unavailable")

        async def persisted_gen():
            for record in persisted_records:
                yield f"data: {record.get('text', '')}\n\n"
            yield "event: done\ndata: end\n\n"

        return StreamingResponse(persisted_gen(), media_type="text/event-stream")

    # Keep a reference for slow subscribers even after the completed cache expires.
    records = run_engine.live_records(run_id)

    async def gen():
        import asyncio

        sent = 0
        while True:
            while sent < len(records):
                yield f"data: {records[sent].get('text', '')}\n\n"
                sent += 1
            if run_engine.is_done(run_id) or not run_engine.has_runtime(run_id):
                yield "event: done\ndata: end\n\n"
                return
            await asyncio.sleep(0.4)

    return StreamingResponse(gen(), media_type="text/event-stream")


@app.get("/admin/users", response_class=HTMLResponse)
def admin_users(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    users = db.query(User).order_by(User.username).all()
    return render(
        request, "admin/users.html", user=user, users=users, current_user=user
    )


@app.get("/admin/users/new", response_class=HTMLResponse)
def admin_user_new(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    teams = db.query(Team).all()
    roles = db.query(Role).order_by(Role.slug).all()
    return render(
        request,
        "admin/user_form.html",
        user=user,
        edit=False,
        u=None,
        all_roles=roles,
        all_teams=teams,
        action="/admin/users",
    )


@app.get("/admin/users/{uid}/edit", response_class=HTMLResponse)
def admin_user_edit(
    uid: int,
    request: Request,
    user=Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404)
    teams = db.query(Team).all()
    roles = db.query(Role).order_by(Role.slug).all()
    return render(
        request,
        "admin/user_form.html",
        user=user,
        edit=True,
        u=u,
        all_roles=roles,
        all_teams=teams,
        action=f"/admin/users/{uid}",
    )


@app.post("/admin/users")
async def admin_user_create(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    form = await request.form()
    if db.query(User).filter(User.username == form["username"]).first():
        raise HTTPException(400, "User exists")
    password = str(form.get("password") or "")
    if not password:
        raise HTTPException(400, "Password is required")
    db.add(
        User(
            username=form["username"],
            password_hash=hash_password(password),
            full_name=form.get("full_name", ""),
            roles=form.getlist("roles"),
            teams=[int(x) for x in form.getlist("teams")],
            is_active="is_active" in form,
        )
    )
    db.commit()
    return RedirectResponse("/admin/users", status_code=303)


@app.post("/admin/users/{uid}")
async def admin_user_update(
    uid: int,
    request: Request,
    user=Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    u = db.get(User, uid)
    if not u:
        raise HTTPException(404)
    form = await request.form()
    u.full_name = form.get("full_name", "")
    u.roles = form.getlist("roles")
    u.teams = [int(x) for x in form.getlist("teams")]
    u.is_active = "is_active" in form
    if form.get("password"):
        u.password_hash = hash_password(form["password"])
    db.commit()
    return RedirectResponse("/admin/users", status_code=303)


@app.delete("/admin/users/{uid}")
def admin_user_delete(
    uid: int, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    u = db.get(User, uid)
    if u and u.username != user.username:
        db.delete(u)
        db.commit()
    return Response("")


@app.get("/admin/scenarios", response_class=HTMLResponse)
def admin_scenarios(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    scenarios = (
        db.query(Scenario)
        .order_by(Scenario.sort_order, Scenario.label, Scenario.slug)
        .all()
    )
    components = (
        db.query(Component)
        .order_by(
            Component.sort_order,
            Component.label,
        )
        .all()
    )
    return render(
        request,
        "admin/scenarios.html",
        user=user,
        scenarios=scenarios,
        components=components,
        group_tree=build_tree(components, {}),
    )


class LayoutChange(BaseModel):
    kind: Literal["group", "scenario", "move_scenario"]
    slug: str = Field(min_length=1, max_length=96)
    before: str | None = None
    parent_group: str | None = None
    group: str | None = None


@app.post("/admin/scenarios/layout")
def admin_scenario_layout(
    payload: LayoutChange,
    user=Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    try:
        apply_layout(db, payload.model_dump(), user.id)
    except (ValueError, TypeError) as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return {"ok": True}


@app.post("/admin/scenarios/import")
async def admin_scenarios_import(
    request: Request,
    mode: Literal["add", "update"] = "add",
    user=Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    import yaml
    from sqlalchemy.exc import IntegrityError
    from scenario_import import import_bundle, MAX_BYTES

    body = bytearray()
    async for chunk in request.stream():
        body.extend(chunk)
        if len(body) > MAX_BYTES:
            raise HTTPException(413, "YAML file is larger than 5 MiB")
    try:
        result = import_bundle(db, body.decode("utf-8-sig"), mode, user)
        await run_engine.refresh_triggers()
        return result
    except (ValueError, TypeError, yaml.YAMLError, RecursionError) as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            409, "Import conflicts with current data; refresh and retry"
        ) from exc


@app.get("/admin/scenarios/new", response_class=HTMLResponse)
def admin_scenario_new(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    roles = db.query(Role).order_by(Role.slug).all()
    teams = db.query(Team).order_by(Team.name).all()
    components = (
        db.query(Component)
        .order_by(
            Component.sort_order,
            Component.label,
        )
        .all()
    )
    default_component = components[0].slug if components else ""
    return render(
        request,
        "admin/scenario_form.html",
        dsl_metadata=scenario_dsl_metadata(list_profiles()),
        user=user,
        scenario=None,
        yaml_text=f"label: New scenario\ncomponent: {default_component}\ntriggers:\n  - type: manual\nsteps:\n  - id: build\n    spider: forgejo\n    action: build\n    with: {{}}\n",
        roles=roles,
        teams=teams,
        components=components,
        acl=[],
        default_acl_roles=set(user.roles or []),
        default_acl_teams={int(team_id) for team_id in (user.teams or [])},
    )


@app.get("/admin/scenarios/{slug}/edit", response_class=HTMLResponse)
def admin_scenario_edit(
    slug: str,
    request: Request,
    user=Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    import yaml

    scenario = db.query(Scenario).filter(Scenario.slug == slug).first()
    if not scenario:
        raise HTTPException(404)
    definition = scenario_store.editable_definition(db, scenario) or {}
    return render(
        request,
        "admin/scenario_form.html",
        dsl_metadata=scenario_dsl_metadata(list_profiles()),
        user=user,
        scenario=scenario,
        yaml_text=yaml.safe_dump(definition, allow_unicode=True, sort_keys=False),
        roles=db.query(Role).order_by(Role.slug).all(),
        teams=db.query(Team).order_by(Team.name).all(),
        components=db.query(Component)
        .order_by(
            Component.sort_order,
            Component.label,
        )
        .all(),
        acl=db.query(ScenarioACL).filter(ScenarioACL.scenario_id == scenario.id).all(),
        versions=db.query(ScenarioVersion)
        .filter(
            ScenarioVersion.scenario_id == scenario.id,
        )
        .order_by(ScenarioVersion.version.desc())
        .all(),
    )


@app.post("/admin/scenarios/save")
async def admin_scenario_save(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    import yaml

    form = await request.form()
    slug = str(form.get("slug", "")).strip()
    original_slug = str(form.get("original_slug", "")).strip()
    if not slug:
        raise HTTPException(400, "Scenario slug is required")
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,63}", slug):
        raise HTTPException(
            400,
            "Scenario slug must start with a lowercase letter or digit and contain "
            "only lowercase letters, digits, dots, underscores, and hyphens "
            "(64 characters maximum)",
        )
    try:
        scenario = None
        is_new = not original_slug
        if original_slug:
            scenario = db.query(Scenario).filter(Scenario.slug == original_slug).first()
            if not scenario:
                raise HTTPException(404, "Scenario not found")
            conflict = (
                db.query(Scenario)
                .filter(
                    Scenario.slug == slug,
                    Scenario.id != scenario.id,
                )
                .first()
            )
            if conflict:
                raise HTTPException(409, f"Scenario slug '{slug}' already exists")
        elif db.query(Scenario).filter(Scenario.slug == slug).first():
            raise HTTPException(409, f"Scenario slug '{slug}' already exists")

        definition = yaml.safe_load(form.get("definition", "")) or {}
        if scenario and slug != original_slug:
            scenario.slug = slug
            db.query(Run).filter(Run.scenario == original_slug).update(
                {Run.scenario: slug},
                synchronize_session=False,
            )
            db.flush()
        version = scenario_store.save_draft(
            db,
            slug,
            definition,
            user.id,
            str(form.get("comment", "")),
            commit=False,
        )
        scenario = db.query(Scenario).filter(Scenario.slug == slug).one()
        scenario_store.publish(db, scenario, version, commit=False)
        entries = []
        mode = str(form.get("match_mode", "all"))
        submitted_subjects = any(
            form.getlist(f"{action}_{subject_type}")
            for action in ("view", "run", "edit", "manage")
            for subject_type in ("roles", "teams")
        )
        for action in ("view", "run", "edit", "manage"):
            role_slugs = form.getlist(f"{action}_roles")
            team_ids = form.getlist(f"{action}_teams")
            if is_new and not submitted_subjects:
                role_slugs = [str(role) for role in (user.roles or [])]
                team_ids = [str(team_id) for team_id in (user.teams or [])]
            for role_slug in role_slugs:
                entries.append(
                    {
                        "subject_type": "role",
                        "subject_key": role_slug,
                        "permission": action,
                        "effect": "allow",
                        "match_mode": mode,
                    }
                )
            for team_id in team_ids:
                entries.append(
                    {
                        "subject_type": "team",
                        "subject_key": team_id,
                        "permission": action,
                        "effect": "allow",
                        "match_mode": mode,
                    }
                )
        scenario_store.replace_acl(db, scenario.id, entries, commit=False)
        db.commit()
        await run_engine.refresh_triggers()
    except (ValueError, TypeError, yaml.YAMLError) as exc:
        db.rollback()
        raise HTTPException(400, str(exc)) from exc
    return RedirectResponse("/admin/scenarios", status_code=303)


@app.post("/admin/components")
async def admin_component_save(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    form = await request.form()
    slug = str(form.get("slug", "")).strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9._-]{0,95}", slug):
        raise HTTPException(400, "Invalid group slug")
    parents = {
        c.slug: c.parent_group for c in db.query(Component).with_for_update().all()
    }
    parents[slug] = str(form.get("parent_group") or "").strip() or None
    try:
        validate_parents(parents)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
    component = db.get(Component, slug)
    if not component:
        component = Component(slug=slug, label=slug)
        db.add(component)
    component.parent_group = parents[slug]
    component.label = str(form.get("label") or slug).strip()
    component.icon = str(form.get("icon") or "ti-box").strip()
    try:
        component.sort_order = int(form.get("sort_order") or 0)
    except (TypeError, ValueError) as exc:
        raise HTTPException(400, "Component order must be an integer") from exc
    db.commit()
    return RedirectResponse("/admin/scenarios", status_code=303)


@app.post("/admin/components/{slug}/delete")
def admin_component_delete(
    slug: str, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    component = db.get(Component, slug)
    if not component:
        raise HTTPException(404, "Component not found")
    scenario_count = db.query(Scenario).filter(Scenario.component == slug).count()
    if db.query(Component).filter(Component.parent_group == slug).count():
        raise HTTPException(409, "Move child groups before deleting this group")
    if scenario_count:
        raise HTTPException(
            409,
            f"Component '{slug}' is used by {scenario_count} scenario(s)",
        )
    db.delete(component)
    db.commit()
    return RedirectResponse("/admin/scenarios", status_code=303)


@app.post("/admin/scenarios/{slug}/versions/{version_id}/restore")
async def admin_scenario_restore(
    slug: str,
    version_id: int,
    user=Depends(require_role("admin")),
    db: Session = Depends(get_db),
):
    scenario = db.query(Scenario).filter(Scenario.slug == slug).first()
    version = db.get(ScenarioVersion, version_id)
    if not scenario or not version or version.scenario_id != scenario.id:
        raise HTTPException(404)
    restored = scenario_store.save_draft(
        db,
        slug,
        dict(version.definition),
        user.id,
        f"Restored from version {version.version}",
    )
    scenario_store.publish(db, scenario, restored)
    await run_engine.refresh_triggers()
    return RedirectResponse(f"/admin/scenarios/{slug}/edit", status_code=303)


@app.get("/admin/scenarios-export.yaml")
def admin_scenarios_export(
    user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    return Response(
        scenario_store.export_yaml(db),
        media_type="application/yaml",
        headers={"Content-Disposition": "attachment; filename=scenarios.yaml"},
    )


@app.get("/admin/rbac", response_class=HTMLResponse)
def admin_rbac(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    roles = db.query(Role).order_by(Role.slug).all()
    teams = db.query(Team).order_by(Team.name).all()
    permissions = db.query(Permission).order_by(Permission.slug).all()
    role_permissions = {
        role.id: {
            row.permission.slug
            for row in db.query(RolePermission).filter(
                RolePermission.role_id == role.id
            )
        }
        for role in roles
    }
    return render(
        request,
        "admin/rbac.html",
        user=user,
        roles=roles,
        teams=teams,
        permissions=permissions,
        role_permissions=role_permissions,
    )


@app.post("/admin/roles")
async def admin_role_save(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    form = await request.form()
    slug = str(form.get("slug", "")).strip()
    if not slug:
        raise HTTPException(400, "Role slug is required")
    role = db.query(Role).filter(Role.slug == slug).first()
    if not role:
        role = Role(slug=slug, name=form.get("name") or slug)
        db.add(role)
        db.flush()
    role.name = form.get("name") or slug
    role.description = form.get("description", "")
    role.inherits = form.getlist("inherits")
    db.query(RolePermission).filter(RolePermission.role_id == role.id).delete()
    for permission_id in form.getlist("permissions"):
        db.add(RolePermission(role_id=role.id, permission_id=int(permission_id)))
    db.commit()
    return RedirectResponse("/admin/rbac", status_code=303)


@app.post("/admin/teams")
async def admin_team_save(
    request: Request, user=Depends(require_role("admin")), db: Session = Depends(get_db)
):
    form = await request.form()
    slug = str(form.get("slug", "")).strip()
    if not slug:
        raise HTTPException(400, "Team slug is required")
    team = db.query(Team).filter(Team.slug == slug).first()
    if not team:
        team = Team(slug=slug, name=form.get("name") or slug)
        db.add(team)
    team.name = form.get("name") or slug
    team.components = [
        value.strip()
        for value in str(form.get("components", "")).split(",")
        if value.strip()
    ]
    db.commit()
    return RedirectResponse("/admin/rbac", status_code=303)

# Full journal is separate from the compact dashboard history fragment.
app.include_router(parameter_defaults.router)
app.include_router(create_journal_router(render, _require_run_access))


# Register HTTP independently of runtime plugin discovery and startup.
for router in (
    ansible_settings_admin.router,
    editor_metadata.router,
    golden_images_admin.router,
    infrastructure_admin.router,
    secrets_admin.router,
    settings_admin.router,
    vm_console.router,
):
    app.include_router(router)
