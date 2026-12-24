"""A start time of "this minute" starts the charge now.

The app fills in the current minute. On 2026-12-23 a Charge Once set for
20:26 reached the backend at 20:26:37; 20:26:00 had passed, so it was
booked for the next day and nothing started that night.
"""

import asyncio
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.models import ChargePlanChanges, ChargingConfig
from app.scheduler.manager import ChargingScheduleManager
from tests.test_charge_plan import FakeInverter, FakeScheduler, until


@pytest.fixture
def rig():
    inverter = FakeInverter()
    manager = ChargingScheduleManager(inverter, ChargingConfig(soc_check_interval=0))
    manager.scheduler = FakeScheduler()
    manager.PUBLISH_GAP = 0
    return manager, inverter


def hhmm(delta):
    return (datetime.now() + delta).strftime("%H:%M")


def schedule(manager, start, repeat="once", target=70):
    """What an app sends when a charge is set up."""
    return manager.change_plan(ChargePlanChanges(
        charge_mode="percentage", enabled=True, target_soc=target, start_time=start, repeat=repeat))


class TestStartTimeJustPassed:
    def test_this_minute_starts_now(self, rig):
        manager, inverter = rig

        async def run():
            state = schedule(manager, hhmm(timedelta(0)))
            assert state.phase == "starting" and manager.scheduler.jobs == {}
            await until(lambda: manager.is_charging)

        asyncio.run(run())

    def test_three_minutes_ago_starts_now(self, rig):
        manager, _ = rig

        async def run():
            assert schedule(manager, hhmm(timedelta(minutes=-3))).phase == "starting"
            await until(lambda: manager.is_charging)

        asyncio.run(run())

    def test_half_an_hour_ago_waits_for_tomorrow(self, rig):
        manager, inverter = rig

        async def run():
            state = schedule(manager, hhmm(timedelta(minutes=-30)))
            assert state.phase == "waiting"
            assert state.next_run - datetime.now() > timedelta(hours=23)

        asyncio.run(run())
        assert inverter.sent == []

    def test_later_today_is_left_alone(self, rig):
        manager, _ = rig

        async def run():
            wait = schedule(manager, hhmm(timedelta(minutes=30))).next_run - datetime.now()
            assert timedelta(minutes=28) < wait < timedelta(minutes=31)

        asyncio.run(run())

    def test_recurring_charge_that_just_ran_goes_to_tomorrow(self, rig):
        # Put back after it has run, even if that took under five minutes.
        manager, inverter = rig

        async def run():
            schedule(manager, hhmm(timedelta(minutes=-2)), repeat="recurring")
            await until(lambda: manager.is_charging)
            inverter.current_soc = 70
            await until(lambda: manager.state().phase == "waiting")
            assert manager.state().next_run - datetime.now() > timedelta(hours=23)

        asyncio.run(run())


class TestSameScheduleSentAgain:
    """Older app builds send the same schedule several times in a row."""

    def test_repeat_while_waiting_changes_nothing(self, rig):
        manager, inverter = rig

        async def run():
            start = hhmm(timedelta(hours=2))
            first = schedule(manager, start)
            booked = manager.scheduler.run_date("charge_job")
            for _ in range(8):
                again = schedule(manager, start)
            assert again.revision == first.revision
            assert manager.scheduler.run_date("charge_job") == booked

        asyncio.run(run())
        assert inverter.sent == []

    def test_repeat_while_starting_does_not_start_twice(self, rig):
        manager, inverter = rig
        inverter.delay = 0.03

        async def run():
            start = hhmm(timedelta(0))
            schedule(manager, start)
            for _ in range(8):
                await asyncio.sleep(0.01)               # settings are going out
                schedule(manager, start)
            await until(lambda: manager.is_charging)
            await asyncio.sleep(0.1)

        asyncio.run(run())
        assert [key for key, _ in inverter.sent] == ["window", "ACChgMode", "ACChgSOCLimit", "ACCharge"]

    def test_a_different_target_replaces_it(self, rig):
        manager, _ = rig

        async def run():
            start = hhmm(timedelta(hours=2))
            first = schedule(manager, start)
            second = schedule(manager, start, target=80)
            assert second.revision == first.revision + 1 and second.target_soc == 80
            assert second.phase == "waiting"

        asyncio.run(run())
