"""Public build defaults and private overrides for the signed-in user."""
from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import RedirectResponse
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from auth.deps import get_current_user, get_db, require_administrator
from database import ParameterDefault, UserParameterDefault
from scenario_store import DEFAULT_KEY
from web import render

router = APIRouter()


def resolve(db, user_id, scenario):
    """Apply bindings to a copy. Invalid choices fall back to the next layer."""
    params = scenario.get("params") or []
    keys = {p["default_key"] for p in params if p.get("default_key")}
    if not keys:
        return scenario
    shared = dict(db.query(ParameterDefault.key, ParameterDefault.value)
                  .filter(ParameterDefault.key.in_(keys)).all())
    personal = dict(db.query(UserParameterDefault.key, UserParameterDefault.value)
                    .filter(UserParameterDefault.user_id == user_id,
                            UserParameterDefault.key.in_(keys)).all())
    result = []
    for original in params:
        p = original.copy()
        result.append(p)
        key = p.get("default_key")
        if key not in shared:
            continue
        for layer in (personal, shared):
            if key not in layer:
                continue
            value = layer[key]
            if p.get("type") == "boolean":
                if value.lower() not in ("true", "false"):
                    continue
                value = value.lower() == "true"
            elif p.get("type") in ("choice", "select") and value not in (p.get("options") or []):
                continue
            p["default"] = value
            break
    return {**scenario, "params": result}


@router.get("/parameters")
def page(request: Request, user=Depends(get_current_user), db: Session = Depends(get_db)):
    rows = db.query(ParameterDefault).order_by(ParameterDefault.key).all()
    mine = dict(db.query(UserParameterDefault.key, UserParameterDefault.value)
                .filter_by(user_id=user.id).all())
    return render(request, "parameters.html", user=user, rows=rows, mine=mine)


def save(db):
    try:
        db.commit()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(409, "Параметр изменился. Обновите страницу.") from exc
    return RedirectResponse("/parameters?saved=1", status_code=303)


def checked(value):
    if not value.strip() or len(value) > 1024 or any(c in value for c in "\r\n\0"):
        raise HTTPException(400, "Введите однострочное значение до 1024 символов.")
    return value


@router.post("/parameters/global")
def global_value(key: str = Form(), value: str = Form(""), action: str = Form("update"),
                 user=Depends(require_administrator), db: Session = Depends(get_db)):
    if not DEFAULT_KEY.fullmatch(key) or action not in ("create", "update", "delete"):
        raise HTTPException(400, "Некорректный ключ или действие")
    item = db.get(ParameterDefault, key)
    if action == "create":
        if item:
            raise HTTPException(409, "Ключ уже существует")
        db.add(ParameterDefault(key=key, value=checked(value)))
    elif not item:
        raise HTTPException(404, "Параметр удалён")
    elif action == "delete":
        db.query(UserParameterDefault).filter_by(key=key).delete()
        db.delete(item)
    else:
        item.value = checked(value)
    return save(db)


@router.post("/parameters/personal")
def personal_value(key: str = Form(), value: str = Form(""), action: str = Form("save"),
                   user=Depends(get_current_user), db: Session = Depends(get_db)):
    if not db.get(ParameterDefault, key):
        raise HTTPException(404, "Параметр удалён")
    item = db.get(UserParameterDefault, (user.id, key))
    if action == "reset":
        if item:
            db.delete(item)
    elif action == "save":
        db.merge(UserParameterDefault(user_id=user.id, key=key, value=checked(value)))
    else:
        raise HTTPException(400, "Некорректное действие")
    return save(db)
