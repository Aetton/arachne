"""Run in a separate process as in backend-tests.yml."""
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, AsyncMock

from bs4 import BeautifulSoup
from fastapi.responses import HTMLResponse
from fastapi.testclient import TestClient

_tmp = tempfile.TemporaryDirectory()
os.environ["DATABASE_URL"] = "sqlite:///" + _tmp.name + "/parameters.db"
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "api"))

import main
import scenario_store
from auth.security import create_token
from database import Base, engine, SessionLocal, User, Scenario, Component
from routes.parameter_defaults import resolve


class ParameterTests(unittest.TestCase):
    def setUp(self):
        Base.metadata.create_all(engine)
        self.addCleanup(Base.metadata.drop_all, engine)
        self.client = TestClient(main.app)
        self.addCleanup(self.client.close)
        self.definition = dict(label="Package", component="pkg", steps=[
            dict(id="build", spider="demo", action="run")], params=[
                dict(name="version", label="Version", type="string", default="local",
                     group="advanced", tab="Версия", default_key="pkg.version"),
                dict(name="flags", label="Flags", type="string", group="advanced", tab="Флаги"),
            ])
        with SessionLocal() as db:
            admin = User(username="root", roles=["admin"], password_hash="unused")
            db.add_all([admin, User(username="alice", roles=[], password_hash="unused"),
                        Component(slug="pkg", label="Package")])
            db.commit()
            version = scenario_store.save_draft(db, "build", self.definition, admin.id)
            scenario_store.publish(db, db.query(Scenario).one(), version)
        self.login("root")
        self.save("global", "create", "1.0")

    def login(self, name):
        self.client.cookies.set("arachne_session", create_token(name))

    def save(self, scope, action, value="", status=303):
        response = self.client.post("/parameters/" + scope, data={
            "key": "pkg.version", "action": action, "value": value,
        }, follow_redirects=False)
        self.assertEqual(response.status_code, status, response.text)

    def form(self):
        with patch.object(main.access, "can_access_scenario", return_value=True):
            result = self.client.get("/scenarios/build/form")
        self.assertEqual(result.status_code, 200)
        return BeautifulSoup(result.text, "html.parser")

    def test_isolation_reset_and_delete(self):
        self.login("alice")
        self.save("global", "update", "oops", 403)
        self.save("personal", "save", "mine")
        self.assertEqual(self.form().select_one("[name=version]")["value"], "mine")
        self.login("root")
        self.assertNotIn('value="mine"', self.client.get("/parameters").text)
        self.assertEqual(self.form().select_one("[name=version]")["value"], "1.0")
        self.save("global", "update", "2.0")
        self.login("alice")
        self.assertEqual(self.form().select_one("[name=version]")["value"], "mine")
        self.save("personal", "reset")
        self.assertEqual(self.form().select_one("[name=version]")["value"], "2.0")
        self.login("root")
        self.save("global", "delete")
        self.assertEqual(self.form().select_one("[name=version]")["value"], "local")

    def test_tabs_and_explicit_submission(self):
        page = self.form()
        self.assertEqual([x.get_text() for x in page.select('[role=tab]')], ["Версия · 1", "Флаги · 1"])
        self.assertEqual(page.select_one('[role=tabpanel][hidden] input')["name"], "flags")
        with patch.object(main.access, "can_access_scenario", return_value=True), \
                patch.object(main.run_engine, "start_run_async", new_callable=AsyncMock) as start, \
                patch.object(main, "_render_run", return_value=HTMLResponse("ok")):
            for data, expected in [({"flags": "test"}, "1.0"), ({"version": "3"}, "3")]:
                self.assertEqual(self.client.post("/scenarios/build/run", data=data).status_code, 200)
                self.assertEqual(start.await_args.args[-1]["version"], expected)

    def test_typed_defaults(self):
        self.save("global", "update", "false")
        self.save("personal", "save", "invalid")
        with SessionLocal() as db:
            uid = db.query(User).filter_by(username="root").one().id
            data = {"params": [dict(type="boolean", default=True, default_key="pkg.version"),
                               dict(type="choice", options=["x"], default="x", default_key="pkg.version")]}
            flag, choice = resolve(db, uid, data)["params"]
            self.assertIs(flag["default"], False)
            self.assertEqual(choice["default"], "x")
            self.assertIs(data["params"][0]["default"], True)

    def test_validation(self):
        for change in ({"tab": " "}, {"tab": "x", "group": "basic"}, {"default_key": "__id"}):
            with self.assertRaises(ValueError):
                scenario_store.validate_definition({**self.definition, "params": [change]})
