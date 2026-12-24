"""The shared charge plan: one record that every device reads and changes.

Before this, each phone kept its own copy of the AC charging settings and
set the inverter up itself. Two devices showed different things, and a
change on one could stop and restart a charge the other had begun.
"""

import asyncio
import sys
import threading
import time
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from unittest.mock import AsyncMock, MagicMock
from apscheduler.schedulers.asyncio import AsyncIOScheduler
from pydantic import ValidationError

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.models import ChargePlan, ChargePlanChanges, ChargingConfig
from app.scheduler.manager import ChargingScheduleManager


class FakeScheduler:
    """Holds jobs so a test can fire them when it wants."""

    def __init__(self):
        self.jobs = {}

    def add_job(self, func, trigger=None, id=None, replace_existing=False, args=None, misfire_grace_time=1):
        self.misfire_grace_time = misfire_grace_time
        self.jobs[id] = (func, args or [], trigger.run_date.replace(tzinfo=None))

    def get_job(self, id):
        return self.jobs.get(id)

    def remove_job(self, id):
        self.jobs.pop(id, None)

    def run_date(self, id):
        return self.jobs[id][2]

    async def fire(self, id):
        func, args, _ = self.jobs.pop(id)
        await func(*args)


class FakeInverter:
    """Stands in for the MQTT client: records what was sent to the dongle."""

    def __init__(self):
        self.sent = []
        self.current_soc = 50
        self.battery_power = 0
        self.connected = True
        self.inverter_ac_charge_enabled = False
        self.inverter_ac_charge_mode = None
        self.inverter_ac_charge_soc_limit = None
        self.delay = 0.0          # seconds each setting takes to be confirmed
        self.refuse = set()       # settings the dongle does not confirm
        self.applies_unconfirmed = False   # a refused setting still takes effect
        self.reports_late = False          # its own report of AC charging lags behind
        self.really_charging = False       # what the inverter is actually doing
        self._in_flight = 0
        self._lock = threading.Lock()
        self.overlapped = False   # two settings were ever on their way at once

    def set_soc_callback(self, callback):
        pass

    def _send(self, key, value):
        with self._lock:
            self._in_flight += 1
            if self._in_flight > 1:
                self.overlapped = True
        try:
            if self.delay:
                time.sleep(self.delay)
            self.sent.append((key, value))
            refused = key in self.refuse
            if key == "ACCharge" and (not refused or self.applies_unconfirmed):
                self.really_charging = value == "1"
                if not self.reports_late:
                    self.inverter_ac_charge_enabled = value == "1"
            return not refused
        finally:
            with self._lock:
                self._in_flight -= 1

    def publish_ac_charge_enable(self):
        return self._send("ACCharge", "1")

    def publish_ac_charge_disable(self):
        return self._send("ACCharge", "0")

    def publish_time_settings(self, start, end):
        return self._send("window", f"{start}-{end}")

    def publish_ac_charge_mode(self, mode=4, timeout=15):
        return self._send("ACChgMode", str(mode))

    def publish_soc_limit(self, target):
        return self._send("ACChgSOCLimit", str(target))


@pytest.fixture
def rig():
    inverter = FakeInverter()
    manager = ChargingScheduleManager(inverter, ChargingConfig(soc_check_interval=0))
    manager.scheduler = FakeScheduler()
    manager.PUBLISH_GAP = 0
    manager.STOP_ATTEMPT_GAP = 0
    manager.STOP_RETRY_DELAY = 0
    manager.STOP_RETRY_ROUNDS = 10 ** 6     # with no delay the rounds go by in an instant
    manager.START_RETRY_DELAY = timedelta(seconds=0.05)
    manager.saved = []
    manager.on_plan_changed = lambda plan: manager.saved.append(plan.model_copy())
    return manager, inverter


def change(manager, **fields):
    return manager.change_plan(ChargePlanChanges(**fields))


def hhmm(delta=timedelta(0)):
    return (datetime.now() + delta).strftime("%H:%M")


async def settle(rounds=30):
    """Let the worker run."""
    for _ in range(rounds):
        await asyncio.sleep(0.005)


async def until(condition, timeout=3.0, what="condition"):
    """Wait for the worker to get somewhere."""
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, f"timed out waiting for {what}"
        await asyncio.sleep(0.005)


async def switch_on_and_start(manager, target=70, **extra):
    change(manager, charge_mode="percentage", enabled=True, target_soc=target, **extra)
    await until(lambda: manager.is_charging, what="the charge to start")


def keys(inverter):
    return [key for key, _ in inverter.sent]


class TestSwitchingOn:
    def test_switching_on_starts_now_and_the_time_follows(self, rig):
        manager, inverter = rig

        async def run():
            state = change(manager, charge_mode="percentage", enabled=True, target_soc=70, client="iPhone")
            assert state.enabled and state.phase == "starting"
            assert state.start_time == hhmm() or state.start_time == hhmm(timedelta(minutes=-1))
            assert inverter.sent == [], "the reply does not wait for the inverter"
            await until(lambda: manager.state().phase == "charging")

        asyncio.run(run())
        assert keys(inverter) == ["window", "ACChgMode", "ACChgSOCLimit", "ACCharge"]
        assert inverter.sent[-1] == ("ACCharge", "1"), "charging is switched on last"
        assert ("ACChgSOCLimit", "70") in inverter.sent

    def test_a_later_start_time_waits_and_keeps_the_inverter_off(self, rig):
        manager, inverter = rig
        inverter.inverter_ac_charge_enabled = True     # left on from before

        async def run():
            state = change(manager, charge_mode="percentage", enabled=True, target_soc=70,
                           start_time=hhmm(timedelta(hours=2)))
            assert state.next_run - datetime.now() > timedelta(hours=1, minutes=58)
            await settle()
            assert manager.state().phase == "waiting"

        asyncio.run(run())
        assert inverter.sent == [("ACCharge", "0")], "nothing may charge before the start time"

    def test_the_start_time_arriving_starts_the_charge(self, rig):
        manager, inverter = rig

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70,
                   start_time=hhmm(timedelta(hours=2)))
            await manager.scheduler.fire("charge_job")
            await until(lambda: manager.state().phase == "charging")
            assert manager.state().next_run is None

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "1")

    def test_now_uses_the_servers_clock(self, rig):
        manager, _ = rig

        async def run():
            change(manager, charge_mode="percentage", enabled=True, start_time=hhmm(timedelta(hours=3)))
            state = change(manager, start_time="now")
            assert state.start_time in (hhmm(), hhmm(timedelta(minutes=-1)))
            assert manager.scheduler.get_job("charge_job") is None, "not left booked for later"
            await until(lambda: manager.is_charging)

        asyncio.run(run())

    def test_the_reply_does_not_wait_for_a_slow_inverter(self, rig):
        manager, inverter = rig
        inverter.delay = 0.15

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await asyncio.sleep(0.05)
            began = time.monotonic()
            state = manager.state()                     # what a second device sees meanwhile
            assert time.monotonic() - began < 0.05, "reading the state must not block"
            assert state.phase == "starting"
            await until(lambda: manager.state().phase == "charging")

        asyncio.run(run())

    def test_a_start_booked_with_the_real_scheduler_runs(self):
        """With APScheduler itself rather than the stand-in used elsewhere."""
        inverter = FakeInverter()
        manager = ChargingScheduleManager(inverter, ChargingConfig(soc_check_interval=0))
        manager.PUBLISH_GAP = 0
        manager.START_NOW_GRACE = timedelta(0)

        async def run():
            manager.scheduler = AsyncIOScheduler()
            manager.scheduler.start()
            try:
                manager.plan = ChargePlan(charge_mode="percentage", target_soc=70)
                manager.plan.enabled = True
                manager._book(datetime.now() + timedelta(seconds=0.3))
                assert manager.state().phase == "waiting"
                await until(lambda: manager.is_charging, timeout=5)
                assert manager.scheduler.get_job("charge_job") is None
            finally:
                manager.stop()

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "1")


class TestChangesWhileCharging:
    def test_a_new_target_does_not_stop_the_charge(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.sent.clear()
            state = change(manager, target_soc=80, client="iPad")
            assert state.phase == "charging" and state.target_soc == 80
            await settle()
            assert inverter.sent == [("ACChgSOCLimit", "80")]
            inverter.current_soc = 75
            await settle()
            assert manager.is_charging, "70 was the old target"
            inverter.current_soc = 80
            await until(lambda: not manager.is_charging)

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "0")

    def test_a_new_target_while_the_start_is_going_out_is_the_one_sent(self, rig):
        manager, inverter = rig
        inverter.delay = 0.04

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await asyncio.sleep(0.01)                   # the window is on its way
            change(manager, target_soc=85)
            await until(lambda: manager.is_charging)
            await settle()

        asyncio.run(run())
        limits = [value for key, value in inverter.sent if key == "ACChgSOCLimit"]
        assert limits[-1] == "85"
        assert keys(inverter).count("ACCharge") == 1, "the start was not repeated"

    def test_once_or_daily_changes_without_touching_the_inverter(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70, repeat="once", start_time=hhmm(timedelta(minutes=-1)))
            inverter.sent.clear()
            change(manager, repeat="recurring")
            await settle()
            assert inverter.sent == []
            inverter.current_soc = 70
            await until(lambda: manager.state().phase == "waiting")
            state = manager.state()
            assert state.enabled, "a daily charge stays on for tomorrow"
            assert state.next_run - datetime.now() > timedelta(hours=23)

        asyncio.run(run())

    def test_asking_to_start_now_while_charging_changes_nothing(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager)
            started = manager.charge_started_at
            inverter.sent.clear()
            state = change(manager, start_time="now")
            await settle()
            assert state.phase == "charging"
            assert inverter.sent == []
            assert manager.charge_started_at == started

        asyncio.run(run())

    def test_a_later_start_time_stops_the_charge_and_waits(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager)
            change(manager, start_time=hhmm(timedelta(hours=2)))
            await until(lambda: manager.state().phase == "waiting")
            assert manager.state().enabled
            assert inverter.sent[-1] == ("ACCharge", "0")

        asyncio.run(run())

    def test_the_same_change_twice_is_one_change(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70)
            revision = manager.plan.revision
            saves = len(manager.saved)
            inverter.sent.clear()
            for _ in range(8):
                change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await settle()
            assert manager.plan.revision == revision
            assert len(manager.saved) == saves
            assert inverter.sent == []
            assert manager.state().phase == "charging"

        asyncio.run(run())

    def test_an_older_app_resending_the_start_time_does_not_stop_the_charge(self, rig):
        """Older builds send the whole schedule, start time included, on every edit."""
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70)
            # Twenty minutes in, the start time is long past its grace period.
            manager.plan.start_time = hhmm(timedelta(minutes=-20))
            inverter.sent.clear()
            state = change(manager, enabled=True, target_soc=80, start_time=manager.plan.start_time,
                           repeat="once", client="an older app version")
            await settle()
            assert state.phase == "charging"
            assert inverter.sent == [("ACChgSOCLimit", "80")]

        asyncio.run(run())


class TestSwitchingOff:
    def test_off_while_charging_stops_and_keeps_the_settings(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70, repeat="once")
            state = change(manager, enabled=False)
            assert state.enabled is False and state.phase == "stopping"
            await until(lambda: manager.state().phase == "off")
            state = manager.state()
            assert (state.target_soc, state.repeat, state.charge_mode) == (70, "once", "percentage")

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "0")

    def test_off_while_the_start_is_going_out_abandons_it(self, rig):
        manager, inverter = rig
        inverter.delay = 0.05

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await asyncio.sleep(0.07)                   # part-way through the settings
            change(manager, enabled=False)
            await until(lambda: manager.state().phase == "off")
            await settle(40)
            assert manager.is_charging is False

        asyncio.run(run())
        assert ("ACCharge", "1") not in inverter.sent, "the abandoned start never switches charging on"
        assert inverter.inverter_ac_charge_enabled is False

    def test_off_just_as_charging_is_switched_on_switches_it_off_again(self, rig):
        manager, inverter = rig
        inverter.delay = 0.05

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: manager._enable_in_flight)
            change(manager, enabled=False)
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.sent[-2:] == [("ACCharge", "1"), ("ACCharge", "0")]
        assert inverter.inverter_ac_charge_enabled is False

    def test_off_while_waiting_cancels_the_start(self, rig):
        manager, inverter = rig

        async def run():
            change(manager, charge_mode="percentage", enabled=True, start_time=hhmm(timedelta(hours=2)))
            change(manager, enabled=False)
            await settle()
            assert manager.scheduler.get_job("charge_job") is None
            assert manager.state().phase == "off"

        asyncio.run(run())
        assert inverter.sent == [], "the inverter was already off"

    def test_a_stop_the_inverter_ignores_is_tried_again(self, rig):
        manager, inverter = rig
        manager.STOP_RETRY_DELAY = 0.03

        async def run():
            await switch_on_and_start(manager)
            inverter.refuse = {"ACCharge"}
            change(manager, enabled=False)
            await until(lambda: manager.state().problem is not None)
            state = manager.state()
            assert manager.is_charging is True, "not marked stopped until it really is"
            assert state.phase == "stopping" and "not confirmed" in state.problem
            assert manager.plan.stop_owed is True and manager.saved[-1].stop_owed is True
            inverter.refuse = set()
            await until(lambda: not manager.is_charging)
            assert manager.state().problem is None
            assert manager.saved[-1].stop_owed is False

        asyncio.run(run())

    def test_switching_to_time_mode_lets_go_without_sending_anything(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager)
            inverter.sent.clear()
            state = change(manager, charge_mode="time")
            await settle()
            assert state.charge_mode == "time"
            assert manager.state().phase == "off"
            assert manager.is_charging is False and manager.plan.run_started_at is None

        asyncio.run(run())
        assert inverter.sent == [], "in time mode the app sets the inverter's windows itself"


class TestChangesThatOverlap:
    """Changes that arrive while the inverter is still catching up with the last one."""

    def test_off_then_on_before_the_stop_is_confirmed_ends_up_charging(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.delay = 0.05
            change(manager, enabled=False)
            await until(lambda: manager._busy == "stopping")
            state = change(manager, enabled=True)
            assert state.enabled
            await until(lambda: manager.state().phase == "charging")
            await settle(40)
            assert manager.state().phase == "charging" and manager.state().enabled

        asyncio.run(run())
        assert inverter.inverter_ac_charge_enabled is True
        assert inverter.sent[-1] == ("ACCharge", "1")
        assert not inverter.overlapped

    def test_off_then_on_while_an_ignored_stop_waits_to_be_retried(self, rig):
        """The ignored stop may have landed, so the whole start is sent again."""
        manager, inverter = rig
        manager.STOP_RETRY_DELAY = 30

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.refuse = {"ACCharge"}
            inverter.applies_unconfirmed = True
            change(manager, enabled=False)
            await until(lambda: manager._retry_stop_at is not None)
            assert inverter.inverter_ac_charge_enabled is False
            inverter.refuse = set()
            inverter.sent.clear()
            change(manager, enabled=True)
            await until(lambda: manager.state().phase == "charging")

        asyncio.run(run())
        assert keys(inverter) == ["window", "ACChgMode", "ACChgSOCLimit", "ACCharge"]
        assert inverter.inverter_ac_charge_enabled is True

    def test_a_later_time_then_now_before_the_stop_is_confirmed(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.delay = 0.05
            change(manager, start_time=hhmm(timedelta(hours=2)))
            await until(lambda: manager._busy == "stopping")
            change(manager, start_time="now")
            await until(lambda: manager.state().phase == "charging")
            await settle(40)
            assert manager.scheduler.get_job("charge_job") is None, "not still booked for two hours' time"
            assert manager.state().phase == "charging"

        asyncio.run(run())
        assert inverter.inverter_ac_charge_enabled is True

    def test_time_mode_does_not_drop_a_stop_that_is_still_owed(self, rig):
        manager, inverter = rig
        manager.STOP_RETRY_DELAY = 0.03

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.refuse = {"ACCharge"}
            change(manager, enabled=False)
            await until(lambda: manager.state().problem is not None)
            state = change(manager, charge_mode="time")
            assert state.phase == "stopping", "the app waits for this before setting its windows"
            inverter.refuse = set()
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "0")
        assert inverter.inverter_ac_charge_enabled is False

    def test_time_mode_while_the_start_is_going_out_sends_nothing_more(self, rig):
        manager, inverter = rig
        inverter.delay = 0.05

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await asyncio.sleep(0.07)
            state = change(manager, charge_mode="time")
            assert state.phase == "starting", "still busy: the app must not set its windows yet"
            await until(lambda: manager.state().phase == "off")
            sent = len(inverter.sent)
            await settle(40)
            assert len(inverter.sent) == sent, "nothing lands after the server says it is done"

        asyncio.run(run())
        assert ("ACCharge", "1") not in inverter.sent

    def test_time_mode_is_given_up_on_if_the_inverter_never_confirms(self, rig):
        manager, inverter = rig
        manager.STOP_RETRY_ROUNDS = 2

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.refuse = {"ACCharge"}
            change(manager, enabled=False)
            await until(lambda: manager._stop_rounds >= 1)
            change(manager, charge_mode="time")
            await until(lambda: manager.state().phase == "off")
            assert "Check AC charging" in manager.state().problem
            sent = len(inverter.sent)
            await settle(40)
            assert len(inverter.sent) == sent

        asyncio.run(run())

    def test_off_during_the_started_push_stops_at_once_and_leaves_nothing_behind(self, rig):
        manager, inverter = rig
        release = asyncio.Event

        async def run():
            gate = release()
            apns = MagicMock()

            async def slow_push(target, soc):
                await gate.wait()
                return 1

            apns.send_charging_started = slow_push
            apns.send_charge_complete = AsyncMock(return_value=1)
            manager.set_apns_service(apns)
            await switch_on_and_start(manager, target=70)
            change(manager, enabled=False)              # the push is still going out
            await until(lambda: manager.state().phase == "off")
            assert inverter.sent[-1] == ("ACCharge", "0")
            gate.set()
            inverter.current_soc = 99
            sent = len(inverter.sent)
            manager._kick()                             # make the worker look
            await settle(40)
            assert len(inverter.sent) == sent, "no leftover watcher acts on the finished charge"
            assert manager.scheduler.jobs == {}

        asyncio.run(run())

    def test_settings_never_go_to_the_dongle_two_at_a_time(self, rig):
        manager, inverter = rig
        inverter.delay = 0.01

        async def run():
            for step in range(12):
                change(manager, charge_mode="percentage", enabled=step % 2 == 0, target_soc=60 + step)
                await asyncio.sleep(0.013 * (step % 4))
            change(manager, enabled=True, target_soc=70)
            await until(lambda: manager.state().phase == "charging", timeout=10)
            await settle(40)

        asyncio.run(run())
        assert not inverter.overlapped
        assert inverter.inverter_ac_charge_enabled is True
        assert [value for key, value in inverter.sent if key == "ACChgSOCLimit"][-1] == "70"


class TestWhenTheInverterGoesQuiet:
    """Settings that land without a reply, while the inverter's own report lags."""

    def test_a_switch_on_that_landed_unconfirmed_is_not_forgotten_when_switched_off(self, rig):
        manager, inverter = rig
        inverter.reports_late = True                # still reports "off" from before
        inverter.refuse = {"ACCharge"}
        inverter.applies_unconfirmed = True
        manager.START_RETRY_DELAY = timedelta(seconds=30)
        manager.STOP_ATTEMPTS = 1

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: manager._retry_start_at is not None)
            inverter.really_charging = True         # the clean-up "off" was lost on the way
            change(manager, enabled=False)          # during the wait before the next try
            await asyncio.sleep(0.05)
            assert manager.state().phase == "stopping", "not shown as off while it may be charging"
            inverter.refuse = set()
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.really_charging is False

    def test_the_same_when_switching_to_time_mode(self, rig):
        manager, inverter = rig
        inverter.reports_late = True
        inverter.refuse = {"ACCharge"}
        inverter.applies_unconfirmed = True
        manager.START_RETRY_DELAY = timedelta(seconds=30)
        manager.STOP_ATTEMPTS = 1

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: manager._retry_start_at is not None)
            inverter.really_charging = True
            inverter.refuse = set()
            change(manager, charge_mode="time")
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.really_charging is False

    def test_an_ignored_stop_is_not_forgotten_by_on_then_off(self, rig):
        manager, inverter = rig
        manager.STOP_RETRY_DELAY = 30
        manager.STOP_ATTEMPTS = 1

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.reports_late = True
            inverter.inverter_ac_charge_enabled = False     # a stale report
            inverter.refuse = {"ACCharge"}
            change(manager, enabled=False)
            await until(lambda: manager._retry_stop_at is not None)
            inverter.delay = 0.03
            inverter.refuse = set()
            change(manager, enabled=True)
            await asyncio.sleep(0.01)                       # the new start has only just begun
            change(manager, enabled=False)
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.really_charging is False

    def test_a_raised_target_the_inverter_ignores_is_sent_again(self, rig):
        manager, inverter = rig
        manager.LIMIT_RETRY_DELAY = 0.05

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.sent.clear()
            inverter.refuse = {"ACChgSOCLimit"}
            change(manager, target_soc=90)
            await until(lambda: len(inverter.sent) >= 2)
            inverter.refuse = set()
            await until(lambda: not manager._limit_dirty and manager._retry_limit_at is None)
            assert manager.state().phase == "charging"

        asyncio.run(run())
        assert set(inverter.sent) == {("ACChgSOCLimit", "90")} and len(inverter.sent) == 3

    def test_an_older_app_raising_the_target_with_start_now_reaches_the_inverter(self, rig):
        """What /api/charging/enable sends: on, a target, and start now."""
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=70)
            inverter.sent.clear()
            change(manager, charge_mode="percentage", enabled=True, target_soc=90, start_time="now")
            await settle()
            assert manager.state().phase == "charging"

        asyncio.run(run())
        assert inverter.sent == [("ACChgSOCLimit", "90")]

    def test_a_start_time_job_noticed_late_still_runs(self, rig):
        manager, _ = rig

        async def run():
            change(manager, charge_mode="percentage", enabled=True, start_time=hhmm(timedelta(hours=2)))
            assert manager.scheduler.misfire_grace_time is None, "never dropped for being late"

        asyncio.run(run())


class TestTheRunItself:
    def test_a_one_time_charge_switches_itself_off_when_done(self, rig):
        manager, inverter = rig

        async def run():
            apns = MagicMock()
            apns.send_charging_started = AsyncMock(return_value=1)
            apns.send_charge_complete = AsyncMock(return_value=1)
            manager.set_apns_service(apns)
            await switch_on_and_start(manager, target=70, repeat="once")
            revision = manager.plan.revision
            inverter.current_soc = 70
            await until(lambda: manager.state().phase == "off")
            await settle()
            state = manager.state()
            assert state.enabled is False
            assert state.revision > revision, "so every device notices"
            assert state.outcome == "Reached 70%."
            assert manager.saved[-1].enabled is False and manager.saved[-1].run_started_at is None
            apns.send_charging_started.assert_awaited_once_with(70, 50)
            apns.send_charge_complete.assert_awaited_once_with(70, 70)

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "0")

    def test_the_battery_level_arriving_ends_the_charge_without_waiting_for_the_next_check(self, rig):
        manager, inverter = rig
        manager.config.soc_check_interval = 600

        async def run():
            await switch_on_and_start(manager, target=70)
            await settle()
            inverter.current_soc = 70
            threading.Thread(target=manager._on_soc_update, args=(70,)).start()   # as the MQTT thread does
            await until(lambda: not manager.is_charging, timeout=2)

        asyncio.run(run())

    def test_time_runs_out_before_the_target(self, rig):
        manager, inverter = rig

        async def run():
            await switch_on_and_start(manager, target=90)
            manager.charge_started_at = datetime.now() - timedelta(hours=8, minutes=1)
            await until(lambda: manager.state().phase == "off")
            state = manager.state()
            assert state.enabled is False and state.outcome == "Stopped after 8 hours at 50%."

        asyncio.run(run())
        assert inverter.sent[-1] == ("ACCharge", "0")

    def test_already_at_the_target_makes_sure_the_inverter_is_off(self, rig):
        manager, inverter = rig
        inverter.current_soc = 71
        inverter.inverter_ac_charge_enabled = True     # switched on by an app, as on 2026-12-23

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70, repeat="once")
            await until(lambda: manager.state().phase == "off")
            assert manager.is_charging is False
            state = manager.state()
            assert state.enabled is False
            assert "already at 71%" in state.outcome, "the switch going off by itself is explained"
            inverter.current_soc = 60
            assert change(manager, enabled=True).outcome is None

        asyncio.run(run())
        assert inverter.sent[0] == ("ACCharge", "0")
        assert keys(inverter)[:2] == ["ACCharge", "window"]

    def test_a_start_the_inverter_ignores_is_retried_then_given_up(self, rig):
        manager, inverter = rig
        inverter.refuse = {"window"}
        manager.START_RETRY_DELAY = timedelta(seconds=0.2)

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: manager.state().problem is not None)
            state = manager.state()
            assert state.enabled and state.phase == "waiting" and "Trying again" in state.problem
            assert state.next_run is not None
            await until(lambda: not manager.state().enabled, timeout=5)
            state = manager.state()
            assert state.phase == "off" and "did not start" in state.problem

        asyncio.run(run())
        assert keys(inverter).count("window") == 3
        assert ("ACCharge", "1") not in inverter.sent

    def test_a_dongle_with_no_charge_mode_setting_still_charges(self, rig):
        """2026-12-24: the dongle never answers ACChgMode, and no charge could start."""
        manager, inverter = rig
        inverter.refuse = {"ACChgMode", "ACChgSOCLimit"}

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: manager.state().phase == "charging")
            assert manager.state().problem is None
            inverter.current_soc = 70
            await until(lambda: manager.state().phase == "off")     # stopped from here
            inverter.current_soc = 50
            inverter.sent.clear()
            change(manager, enabled=True)
            await until(lambda: manager.state().phase == "charging")
            assert "ACChgMode" not in keys(inverter), "not asked a second time"

        asyncio.run(run())

    def test_a_retry_that_works_clears_the_problem(self, rig):
        manager, inverter = rig
        inverter.refuse = {"window"}
        manager.START_RETRY_DELAY = timedelta(seconds=0.1)

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: manager.state().problem is not None)
            inverter.refuse = set()
            await until(lambda: manager.state().phase == "charging")
            assert manager.state().problem is None

        asyncio.run(run())

    def test_switching_on_that_is_never_confirmed_is_switched_off_again(self, rig):
        """No reply does not mean it did not happen."""
        manager, inverter = rig
        manager.MAX_START_ATTEMPTS = 1
        inverter.refuse = {"ACCharge"}
        inverter.applies_unconfirmed = True

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70)
            await until(lambda: not manager.state().enabled)
            assert manager.plan.stop_owed, "still owed, and kept trying"
            inverter.refuse = set()
            await until(lambda: not manager.plan.stop_owed)

        asyncio.run(run())
        assert inverter.inverter_ac_charge_enabled is False


class TestTwoDevices:
    def test_changes_to_different_settings_do_not_undo_each_other(self, rig):
        manager, _ = rig

        async def run():
            change(manager, charge_mode="percentage", target_soc=70, client="iPhone")
            # The iPad still shows 100% (it has not refreshed) and changes something else.
            state = change(manager, repeat="recurring", client="iPad")
            assert (state.target_soc, state.repeat) == (70, "recurring")
            assert state.updated_by == "iPad"

        asyncio.run(run())

    def test_every_change_raises_the_revision_and_is_saved(self, rig):
        manager, _ = rig

        async def run():
            first = change(manager, charge_mode="percentage", target_soc=70)
            second = change(manager, target_soc=75)
            assert second.revision == first.revision + 1
            assert [p.target_soc for p in manager.saved] == [70, 75]

        asyncio.run(run())

    def test_settings_can_be_changed_while_off(self, rig):
        manager, inverter = rig

        async def run():
            state = change(manager, charge_mode="percentage", target_soc=65, start_time="02:30", repeat="recurring")
            await settle()
            assert state.enabled is False and state.phase == "off"
            assert (state.target_soc, state.start_time) == (65, "02:30")

        asyncio.run(run())
        assert inverter.sent == []


class TestAfterARestart:
    def test_a_charge_that_was_running_is_watched_again(self, rig):
        manager, inverter = rig
        plan = ChargePlan(enabled=True, charge_mode="percentage", target_soc=70, start_time="20:26",
                          revision=4, run_started_at=datetime.now() - timedelta(minutes=10))

        async def run():
            manager.restore_plan(plan)
            assert manager.state().phase == "charging"
            await settle()
            assert inverter.sent == []
            inverter.current_soc = 70
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.sent == [("ACCharge", "0")], "stopped at the target, without starting again"

    def test_a_waiting_plan_is_booked_again(self, rig):
        manager, inverter = rig
        plan = ChargePlan(enabled=True, charge_mode="percentage", target_soc=70,
                          start_time=hhmm(timedelta(hours=2)), repeat="recurring", revision=2)

        async def run():
            manager.restore_plan(plan)
            await settle()
            assert manager.state().phase == "waiting"

        asyncio.run(run())
        assert inverter.sent == []

    def test_a_plan_that_is_off_books_nothing(self, rig):
        manager, _ = rig
        manager.restore_plan(ChargePlan(enabled=False, charge_mode="percentage", revision=2))
        assert manager.scheduler.jobs == {}

    def test_a_run_older_than_the_time_limit_is_switched_off(self, rig):
        """The server was down past the end of the charge."""
        manager, inverter = rig
        inverter.inverter_ac_charge_enabled = True
        plan = ChargePlan(enabled=True, charge_mode="percentage", target_soc=70, start_time="20:26",
                          repeat="once", revision=3, run_started_at=datetime.now() - timedelta(hours=9))

        async def run():
            manager.restore_plan(plan)
            await until(lambda: manager.state().phase == "off")
            assert manager.plan.enabled is False, "a one-time charge is not booked again"
            assert manager.plan.run_started_at is None
            assert manager.scheduler.jobs == {}

        asyncio.run(run())
        assert inverter.sent == [("ACCharge", "0")]

    def test_a_stop_that_was_never_confirmed_is_carried_on_with(self, rig):
        manager, inverter = rig
        inverter.inverter_ac_charge_enabled = True
        plan = ChargePlan(enabled=False, charge_mode="percentage", target_soc=70, revision=5,
                          run_started_at=datetime.now() - timedelta(minutes=30), stop_owed=True)

        async def run():
            manager.restore_plan(plan)
            assert manager.state().phase == "stopping"
            await until(lambda: manager.state().phase == "off")
            assert manager.saved[-1].stop_owed is False

        asyncio.run(run())
        assert inverter.sent == [("ACCharge", "0")]

    def test_a_later_start_time_whose_stop_was_unconfirmed(self, rig):
        """Charging, moved to two hours from now, and restarted before the stop was confirmed."""
        manager, inverter = rig
        inverter.really_charging = True
        plan = ChargePlan(enabled=True, charge_mode="percentage", target_soc=70,
                          start_time=hhmm(timedelta(hours=2)), repeat="once", revision=6,
                          run_started_at=datetime.now() - timedelta(minutes=30), stop_owed=True)

        async def run():
            manager.restore_plan(plan)
            await until(lambda: manager.state().phase == "waiting")
            assert manager.is_charging is False
            assert manager.state().next_run - datetime.now() > timedelta(hours=1, minutes=58)
            assert manager.plan.enabled

        asyncio.run(run())
        assert inverter.sent == [("ACCharge", "0")] and inverter.really_charging is False

    def test_a_restart_just_as_charging_was_being_switched_on(self, rig):
        """The switch-on had gone out; whether it landed was never heard."""
        manager, inverter = rig
        inverter.delay = 0.05

        async def run():
            change(manager, charge_mode="percentage", enabled=True, target_soc=70, repeat="once")
            await until(lambda: manager._enable_in_flight)
            return manager.saved[-1].model_copy()

        saved = asyncio.run(run())
        assert saved.run_started_at is not None, "on disk before the setting went out"

        inverter.delay = 0
        inverter.sent.clear()
        restarted = ChargingScheduleManager(inverter, ChargingConfig(soc_check_interval=0))
        restarted.scheduler = FakeScheduler()
        restarted.STOP_ATTEMPT_GAP = 0

        async def after():
            restarted.restore_plan(saved)
            assert restarted.state().phase == "charging", "watched, not forgotten"
            inverter.current_soc = 70
            await until(lambda: restarted.state().phase == "off")

        asyncio.run(after())
        assert inverter.sent == [("ACCharge", "0")]

    def test_a_stop_owed_in_time_mode_is_carried_on_with_too(self, rig):
        manager, inverter = rig
        plan = ChargePlan(enabled=False, charge_mode="time", revision=5, stop_owed=True)

        async def run():
            manager.restore_plan(plan)
            await until(lambda: manager.state().phase == "off")

        asyncio.run(run())
        assert inverter.sent == [("ACCharge", "0")]


class TestWhatAChangeMayContain:
    def test_start_time_is_a_time_or_now(self):
        ChargePlanChanges(start_time="now")
        ChargePlanChanges(start_time="06:05")
        with pytest.raises(ValidationError):
            ChargePlanChanges(start_time="6pm")

    def test_target_stays_in_range(self):
        with pytest.raises(ValidationError):
            ChargePlanChanges(target_soc=5)

    def test_a_new_plan_charges_once(self):
        assert ChargePlan().repeat == "once"
