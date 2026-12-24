"""The /api/charging/state endpoints, and the older endpoints that now go
through the same plan (an older app version and a newer one must agree)."""

import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).parent.parent))

import app.main as main
from app.api import charge_router
from app.models import ChargePlan, ChargingConfig, ScheduleData
from app.scheduler.manager import ChargingScheduleManager
from tests.test_charge_plan import FakeInverter, FakeScheduler


@pytest.fixture
def api(monkeypatch):
    inverter = FakeInverter()
    manager = ChargingScheduleManager(inverter, ChargingConfig(soc_check_interval=0))
    manager.scheduler = FakeScheduler()
    manager.PUBLISH_GAP = 0
    monkeypatch.setattr(main.app_state, "scheduler", manager)
    monkeypatch.setattr(main.app_state, "mqtt", inverter)
    app = FastAPI()
    app.include_router(charge_router, prefix="/api")
    with TestClient(app) as client:
        yield client, manager, inverter


def later(hours=2):
    return (datetime.now() + timedelta(hours=hours)).strftime("%H:%M")


class TestState:
    def test_a_new_server_reports_an_empty_plan(self, api):
        client, _, _ = api
        state = client.get("/api/charging/state").json()
        assert state["revision"] == 0, "revision 0 tells the first app to fill the plan in"
        assert state["enabled"] is False and state["phase"] == "off" and state["repeat"] == "once"
        assert state["inverter"]["ac_charge_enabled"] is False
        assert state["mqtt_connected"] is True

    def test_a_change_sends_only_what_changed(self, api):
        client, _, _ = api
        client.patch("/api/charging/state", json={"charge_mode": "percentage", "target_soc": 70, "client": "iPhone"})
        state = client.patch("/api/charging/state", json={"repeat": "recurring", "client": "iPad"}).json()
        assert (state["target_soc"], state["repeat"], state["updated_by"]) == (70, "recurring", "iPad")
        assert client.get("/api/charging/state").json()["revision"] == state["revision"]

    def test_switching_on_replies_at_once_as_starting(self, api):
        client, _, inverter = api
        inverter.delay = 0.2
        state = client.patch("/api/charging/state", json={"charge_mode": "percentage", "enabled": True, "target_soc": 70}).json()
        assert state["enabled"] is True and state["phase"] == "starting"
        assert state["problem"] is None

    def test_a_bad_change_is_refused(self, api):
        client, manager, _ = api
        assert client.patch("/api/charging/state", json={"start_time": "soon"}).status_code == 422
        assert client.patch("/api/charging/state", json={"target_soc": 3}).status_code == 422
        assert manager.plan.revision == 0


class TestOlderAppVersions:
    def test_a_schedule_from_an_older_app_becomes_the_plan(self, api):
        client, manager, _ = api
        start = later()
        reply = client.post("/api/charge/schedule", json={"target_soc": 70, "start_time": start, "mode": "once", "enabled": True})
        assert reply.status_code == 200 and reply.json()["enabled"] is True
        state = client.get("/api/charging/state").json()
        assert (state["charge_mode"], state["target_soc"], state["start_time"], state["repeat"]) == ("percentage", 70, start, "once")
        assert state["phase"] == "waiting"
        assert client.get("/api/charge/schedule").json()["target_soc"] == 70

    def test_eight_copies_of_one_schedule_book_one_charge(self, api):
        client, manager, _ = api
        body = {"target_soc": 70, "start_time": later(), "mode": "once", "enabled": True}
        for _ in range(8):
            client.post("/api/charge/schedule", json=body)
        assert manager.plan.revision == 1

    def test_enable_and_disable_from_an_older_app(self, api):
        client, manager, _ = api
        reply = client.post("/api/charging/enable", json={"target_soc": 80}).json()
        assert reply["success"] is True
        assert client.get("/api/charging/state").json()["enabled"] is True
        assert client.get("/api/charging/status").json()["is_enabled"] is True

        assert client.delete("/api/charge/schedule").json()["success"] is True
        assert client.post("/api/charging/disable", json={}).json()["success"] is True
        state = client.get("/api/charging/state").json()
        assert state["enabled"] is False and state["target_soc"] == 80, "off keeps the settings"
        assert client.get("/api/charge/schedule").json() is None


class TestSavingThePlan:
    def test_the_plan_survives_a_restart(self, tmp_path):
        state = main.AppState()
        state.data_dir = tmp_path
        state.plan_file = tmp_path / "charge_plan.json"
        state.schedule_file = tmp_path / "schedule.json"
        plan = ChargePlan(enabled=True, charge_mode="percentage", target_soc=70, start_time="20:26",
                          revision=7, updated_by="iPhone", run_started_at=datetime(2026, 12, 23, 20, 30))
        state.save_plan(plan)
        assert state.load_plan() == plan

    def test_the_old_saved_schedule_becomes_the_first_plan(self, tmp_path):
        state = main.AppState()
        state.data_dir = tmp_path
        state.plan_file = tmp_path / "charge_plan.json"
        state.schedule_file = tmp_path / "schedule.json"
        state.save_schedule(ScheduleData(target_soc=85, start_time="02:30", mode="recurring", enabled=True, created_at=datetime.now()))
        plan = state.load_plan()
        assert (plan.enabled, plan.charge_mode, plan.target_soc, plan.start_time, plan.repeat) == (True, "percentage", 85, "02:30", "recurring")
        assert plan.revision == 1

    def test_with_nothing_saved_the_plan_starts_empty(self, tmp_path):
        state = main.AppState()
        state.data_dir = tmp_path
        state.plan_file = tmp_path / "charge_plan.json"
        state.schedule_file = tmp_path / "schedule.json"
        assert state.load_plan().revision == 0
