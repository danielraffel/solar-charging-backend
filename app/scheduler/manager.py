"""Runs the shared charge plan.

How it is put together
----------------------
The plan (`ChargePlan`) says what people want. Everything else here works
out what the inverter should be doing because of it, and one worker task
makes the inverter match.

- `change_plan`, the start-time job and the battery watcher only ever change
  what is wanted. None of them talks to the inverter.
- The worker (`_work`) is the only code that publishes to the dongle. It
  looks at what is wanted, does one thing towards it (start, stop, send a
  new limit), then looks again. Because it re-reads what is wanted between
  every setting, a change made half-way through a start or a stop is picked
  up at the next step instead of racing it.

The dongle confirms one setting per reply, so "one worker" is also what
keeps two conversations with it from overlapping.
"""

import asyncio
import logging
import re
from datetime import datetime, timedelta
from typing import Callable, Optional, Tuple

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.triggers.date import DateTrigger
from dateutil import parser as dateutil_parser

from ..models import (
    ScheduleData,
    ChargingConfig,
    ChargePlan,
    ChargePlanChanges,
    ChargingState,
    InverterChargeSettings,
)
from ..mqtt import MQTTClient

logger = logging.getLogger(__name__)

HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ChargingScheduleManager:
    """Keeps the inverter doing what the shared charge plan asks for."""

    # A start time this recently in the past means "now". The app fills in
    # the current minute, so by the time the request arrives that minute has
    # usually begun; treating it as tomorrow meant the charge never started.
    START_NOW_GRACE = timedelta(minutes=5)

    # A start the inverter does not confirm is tried this many times.
    MAX_START_ATTEMPTS = 3
    START_RETRY_DELAY = timedelta(seconds=60)
    # Pause between settings.
    PUBLISH_GAP = 0.5
    # How long to wait for a reply to ACChgMode, which some firmware lacks.
    MODE_REPLY_TIMEOUT = 5

    # A stop is sent up to STOP_ATTEMPTS times in a row. If none is confirmed
    # it is tried again every STOP_RETRY_DELAY seconds; after
    # STOP_RETRY_ROUNDS of that, every STOP_SLOW_RETRY_DELAY seconds.
    STOP_ATTEMPTS = 3
    STOP_ATTEMPT_GAP = 2
    STOP_RETRY_ROUNDS = 20
    STOP_RETRY_DELAY = 30
    STOP_SLOW_RETRY_DELAY = 300

    # A new target the inverter does not confirm is sent this many times.
    LIMIT_ATTEMPTS = 4
    LIMIT_RETRY_DELAY = 30

    # Shortest pause between two looks at the battery level.
    MIN_WATCH_INTERVAL = 0.01
    # Pause after an unexpected error in the worker, so it cannot spin.
    ERROR_PAUSE = 5

    def __init__(self, mqtt_client: MQTTClient, charging_config: ChargingConfig):
        self.mqtt = mqtt_client
        self.config = charging_config
        self.scheduler = AsyncIOScheduler()
        self._apns_service = None

        # What people want. `on_plan_changed` saves it to disk.
        self.plan = ChargePlan()
        self.on_plan_changed: Optional[Callable[[ChargePlan], None]] = None

        # --- What is wanted right now, derived from the plan ---------------
        # The start time has come and the run has not ended yet.
        self._run_due = False
        # When the next run is booked for (while waiting).
        self._next_run: Optional[datetime] = None
        # The dongle did not answer ACChgMode, so it is not sent again.
        self._mode_setting_unanswered = False
        # The target changed and the inverter has not been told yet.
        self._limit_dirty = False
        self._limit_attempts = 0
        self._retry_limit_at: Optional[datetime] = None

        # --- What the inverter has been told -------------------------------
        # AC charging was switched on by this server and not yet confirmed off.
        self.is_charging = False
        self.charge_started_at: Optional[datetime] = None
        # "starting" or "stopping" while settings are going out.
        self._busy: Optional[str] = None
        # The "switch on" setting is on its way; it may land even if the
        # plan changes this instant.
        self._enable_in_flight = False
        # A "switch off" was sent and not confirmed, so whether the inverter
        # is charging is not known. The next start sends everything again.
        self._stop_unconfirmed = False

        # --- Retries and what to tell people -------------------------------
        self._start_attempts = 0
        self._retry_start_at: Optional[datetime] = None
        self._stop_rounds = 0
        self._retry_stop_at: Optional[datetime] = None
        self._start_problem: Optional[str] = None
        self._stop_problem: Optional[str] = None
        # How the last charge ended ("Reached 70%."), so a switch that turns
        # itself off is explained. Cleared when a new run begins.
        self.outcome: Optional[str] = None
        # (target, level) of a charge that reached its target; the push
        # goes out once the inverter confirms it has stopped.
        self._completed: Optional[Tuple[int, int]] = None

        self._worker: Optional[asyncio.Task] = None
        self._wake: Optional[asyncio.Event] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._pushes: set = set()

        self.mqtt.set_soc_callback(self._on_soc_update)

    # ------------------------------------------------------------------
    # Lifecycle
    # ------------------------------------------------------------------

    def set_apns_service(self, apns_service):
        self._apns_service = apns_service
        logger.info("APNs service connected to scheduler")

    def start(self):
        self.scheduler.start()
        logger.info("Charging schedule manager started")

    def stop(self):
        if self._worker is not None:
            self._worker.cancel()
            self._worker = None
        self.scheduler.shutdown()
        logger.info("Charging schedule manager stopped")

    def _kick(self):
        """Have the worker look at what is wanted (starting it if need be)."""
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return          # no event loop yet; the next change will start it
        if self._worker is None or self._worker.done() or self._loop is not loop:
            self._loop = loop
            self._wake = asyncio.Event()
            self._worker = loop.create_task(self._work())
        self._wake.set()

    def _on_soc_update(self, soc: int):
        """Called from the MQTT thread when the battery level arrives."""
        loop, wake = self._loop, self._wake
        if loop is None or wake is None or not self.is_charging:
            return
        try:
            loop.call_soon_threadsafe(wake.set)     # check the target now
        except RuntimeError:
            pass                                     # loop already closed

    # ------------------------------------------------------------------
    # What is wanted
    # ------------------------------------------------------------------

    @staticmethod
    def _plan_is_on(plan: ChargePlan) -> bool:
        return plan.enabled and plan.charge_mode == "percentage"

    @property
    def _off_owed(self) -> bool:
        return self.plan.stop_owed

    @_off_owed.setter
    def _off_owed(self, value: bool):
        self.plan.stop_owed = value

    def _want(self) -> str:
        """charging | off | hands_off

        hands_off is time mode: the inverter runs its own windows and the app
        sets them, so this server sends nothing (unless a stop from before
        the switch is still owed).
        """
        if self.plan.charge_mode == "percentage":
            return "charging" if (self.plan.enabled and self._run_due) else "off"
        return "off" if self._off_owed else "hands_off"

    def _owe_off(self):
        """Make sure the inverter ends up not charging."""
        # What the inverter last reported can be a minute old, so anything
        # this server sent without a confirmation counts as "may be on".
        if (self.is_charging or self._enable_in_flight or self._stop_unconfirmed
                or self.mqtt.inverter_ac_charge_enabled is not False):
            self._off_owed = True
            self._stop_rounds = 0
            self._retry_stop_at = None

    def _book(self, when: datetime):
        self._next_run = when
        self.scheduler.add_job(
            self._job_fired,
            trigger=DateTrigger(run_date=when),
            id="charge_job",
            replace_existing=True,
            # Run however late it is noticed. The default drops a job that is
            # more than a second late, which a busy moment can cause.
            misfire_grace_time=None,
        )
        logger.info(f"Charge booked for {when:%Y-%m-%d %H:%M:%S}")

    def _unbook(self):
        self._next_run = None
        if self.scheduler.get_job("charge_job"):
            self.scheduler.remove_job("charge_job")

    async def _job_fired(self):
        """The start time has come. Says so and returns; the worker starts it."""
        self._next_run = None
        if not self._plan_is_on(self.plan):
            return
        logger.info(f"Start time reached (target {self.plan.target_soc}%)")
        self._begin_run()
        self._save()
        self._kick()

    def _begin_run(self):
        """A run is due from now."""
        self._unbook()
        self._run_due = True
        self._off_owed = False
        self._start_attempts = 0
        self._retry_start_at = None
        self._start_problem = None
        self._stop_problem = None
        self._stop_rounds = 0
        self._retry_stop_at = None
        self._completed = None
        self.outcome = None
        if self._stop_unconfirmed:
            # A stop went out and was never confirmed, so the inverter may or
            # may not be charging. Send the whole start again.
            self.is_charging = False
            self.charge_started_at = None

    def _end_run(self, switch_off: bool = True):
        """The run is over: at the target, at the time limit, or given up."""
        self._run_due = False
        self._start_attempts = 0
        self._retry_start_at = None
        if switch_off:
            self._owe_off()
        if self.plan.repeat == "recurring" and self._plan_is_on(self.plan):
            self._book(self._calculate_next_run(self.plan.start_time))
        elif self.plan.enabled:
            # A one-time charge switches itself off when it is done, and
            # every device then shows charging as off.
            self.plan.enabled = False
            self.plan.revision += 1
        self._save()

    # ------------------------------------------------------------------
    # The worker: the only code that talks to the inverter
    # ------------------------------------------------------------------

    async def _work(self):
        wake = self._wake
        while True:
            wake.clear()
            pause = None
            try:
                self._watch()
                await self._reconcile()
                pause = self._pause()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Charging worker error")
                pause = self.ERROR_PAUSE
            try:
                await asyncio.wait_for(wake.wait(), timeout=pause)
            except asyncio.TimeoutError:
                pass

    def _pause(self) -> Optional[float]:
        """Seconds until the worker next needs to look, or None to wait for a change."""
        now = datetime.now()
        want = self._want()
        waits = []
        if want == "charging":
            if self.is_charging:
                waits.append(float(self.config.soc_check_interval))
                if self._limit_dirty and self._retry_limit_at is not None:
                    waits.append((self._retry_limit_at - now).total_seconds())
            elif self._retry_start_at is not None:
                waits.append((self._retry_start_at - now).total_seconds())
        elif want == "off" and (self.is_charging or self._off_owed) and self._retry_stop_at is not None:
            waits.append((self._retry_stop_at - now).total_seconds())
        if not waits:
            return None
        return max(min(waits), self.MIN_WATCH_INTERVAL)

    def _watch(self):
        """End the run when the battery reaches the target or time is up."""
        if not (self.is_charging and self._want() == "charging"):
            return
        soc = self.mqtt.current_soc
        target = self.plan.target_soc
        if soc is not None and soc >= target:
            logger.info(f"Target reached ({soc}% >= {target}%)")
            self.outcome = f"Reached {soc}%."
            self._completed = (target, soc)
            self._end_run()
            return
        started = self.charge_started_at
        hours = self.config.safety_cutoff_hours
        if started is not None and datetime.now() - started >= timedelta(hours=hours):
            logger.warning(f"Safety cutoff after {hours} hours")
            self.outcome = f"Stopped after {hours} hours" + (f" at {soc}%." if soc is not None else ".")
            self._end_run()

    async def _reconcile(self):
        """Do things, one at a time, until the inverter matches what is wanted."""
        while True:
            want = self._want()
            now = datetime.now()

            if want == "charging":
                if not self.is_charging:
                    if self._retry_start_at is not None and now < self._retry_start_at:
                        return
                    await self._start()
                    continue
                if self._limit_dirty:
                    if self._retry_limit_at is not None and now < self._retry_limit_at:
                        return
                    await self._send_limit()
                    continue
                return

            if want == "off":
                if not (self.is_charging or self._off_owed):
                    return
                if self._retry_stop_at is not None and now < self._retry_stop_at:
                    return
                await self._stop()
                continue

            # hands_off: let go without sending anything.
            if self.is_charging or self.plan.run_started_at is not None:
                self.is_charging = False
                self.charge_started_at = None
                self.plan.run_started_at = None
                self._save()
            return

    async def _start(self):
        """Send the charge settings to the dongle, one at a time.

        The inverter needs a time window to charge at all, mode 4 (Time+SOC)
        to honour the limit, and the limit itself. AC charging is switched on
        last, so a start that stops part-way leaves charging off rather than
        on with half the settings.
        """
        soc = self.mqtt.current_soc
        target = self.plan.target_soc
        if soc is not None and soc >= target:
            logger.info(f"Battery ({soc}%) already at the target ({target}%); nothing to charge")
            self.outcome = f"The battery is already at {soc}%, so there was nothing to charge."
            # The inverter may still have grid charging on from before. Left
            # on, it would charge with nothing here watching the level.
            self._end_run()
            return

        window_start = datetime.now().strftime("%H:%M")
        window_end = self._calculate_end_time(window_start, self.config.safety_cutoff_hours)

        def send_limit():
            self._limit_dirty = False
            self._limit_attempts = 0
            self._retry_limit_at = None
            return self.mqtt.publish_soc_limit(self.plan.target_soc)

        # The time window and the switch itself are what make it charge, so
        # those must be confirmed. The mode and the limit only make the
        # inverter stop at the target by itself, as a backstop: this server
        # watches the battery and stops the charge either way. Some dongle
        # firmware has no ACChgMode setting and never answers it (seen
        # 2026-12-24), and that must not keep a charge from starting.
        steps = [
            ("time window", lambda: self.mqtt.publish_time_settings(window_start, window_end)),
            ("SOC limit", send_limit),
            ("AC charging on", self.mqtt.publish_ac_charge_enable),
        ]
        if not self._mode_setting_unanswered:
            steps.insert(1, ("ACChgMode", lambda: self.mqtt.publish_ac_charge_mode(4, timeout=self.MODE_REPLY_TIMEOUT)))
        optional = {"ACChgMode", "SOC limit"}

        logger.info(f"Starting charge: window {window_start} → {window_end}, target {target}%")
        self._busy = "starting"
        failed_at = None
        enable_sent = False
        try:
            for name, send in steps:
                # Checked before each step (the time window is one step).
                if self._want() != "charging":
                    logger.info(f"Start abandoned before '{name}': the plan changed")
                    return
                is_enable = name == "AC charging on"
                if is_enable:
                    enable_sent = True
                    self._enable_in_flight = True
                    # Saved before it goes out: after a restart at this point
                    # the charge is watched (and stopped) rather than forgotten.
                    self.plan.run_started_at = datetime.now()
                    self._save()
                try:
                    # Each publish waits for the dongle's reply; off the event
                    # loop, so the API keeps answering meanwhile.
                    confirmed = await asyncio.to_thread(send)
                finally:
                    if is_enable:
                        self._enable_in_flight = False
                if not confirmed:
                    if name in optional:
                        logger.warning(f"Dongle did not confirm {name}; carrying on (the battery level is watched here)")
                        if name == "ACChgMode":
                            self._mode_setting_unanswered = True    # not asked again
                    else:
                        failed_at = name
                        break
                await asyncio.sleep(self.PUBLISH_GAP)

            if failed_at is None:
                self.is_charging = True
                self._stop_unconfirmed = False
                self.charge_started_at = datetime.now()
                self.plan.run_started_at = self.charge_started_at
                self._start_attempts = 0
                self._retry_start_at = None
                self._start_problem = None
                self._save()
                logger.info(f"Charging started (target {self.plan.target_soc}%)")
                if self._want() == "charging":
                    self._push(self._send_charging_started_notification(self.plan.target_soc, soc))
                return

            logger.error(f"Dongle did not confirm: {failed_at}")
            if enable_sent:
                # It may have been applied even though no reply came.
                self._stop_unconfirmed = True
                if await asyncio.to_thread(self.mqtt.publish_ac_charge_disable):
                    self._stop_unconfirmed = False
                    self.plan.run_started_at = None
                    self._save()
        finally:
            self._busy = None

        if self._want() != "charging":
            return
        self._start_attempts += 1
        if self._start_attempts < self.MAX_START_ATTEMPTS:
            self._retry_start_at = datetime.now() + self.START_RETRY_DELAY
            self._start_problem = "The inverter did not respond. Trying again."
            logger.warning(f"Start attempt {self._start_attempts} failed; trying again at {self._retry_start_at:%H:%M:%S}")
            return

        self._start_problem = "The inverter did not respond, so charging did not start."
        self._end_run()

    async def _send_limit(self):
        """Tell the inverter about a target that changed mid-charge."""
        self._limit_dirty = False
        target = self.plan.target_soc
        if await asyncio.to_thread(self.mqtt.publish_soc_limit, target):
            self._limit_attempts = 0
            self._retry_limit_at = None
            return
        # Matters when the target was raised: the inverter would stop at the
        # old, lower limit by itself. Try a few more times.
        self._limit_attempts += 1
        if self._limit_attempts < self.LIMIT_ATTEMPTS:
            self._limit_dirty = True
            self._retry_limit_at = datetime.now() + timedelta(seconds=self.LIMIT_RETRY_DELAY)
            logger.warning(f"Inverter did not confirm the new limit of {target}%; trying again")
        else:
            self._limit_attempts = 0
            self._retry_limit_at = None
            logger.error(f"Inverter never confirmed the new limit of {target}%")

    async def _stop(self):
        """Switch AC charging off.

        The charge is only marked as stopped when the dongle confirms, so a
        lost command is retried rather than leaving the battery charging
        with nothing watching it.
        """
        logger.info("Stopping charging...")
        self._busy = "stopping"
        confirmed = False
        try:
            for attempt in range(1, self.STOP_ATTEMPTS + 1):
                if self._want() == "charging":
                    return          # switched back on; the start takes over
                self._stop_unconfirmed = True
                if await asyncio.to_thread(self.mqtt.publish_ac_charge_disable):
                    confirmed = True
                    break
                logger.warning(f"Stop not confirmed (attempt {attempt}/{self.STOP_ATTEMPTS})")
                await asyncio.sleep(self.STOP_ATTEMPT_GAP)
        finally:
            self._busy = None

        if confirmed:
            self._stop_unconfirmed = False
            if self._want() == "charging":
                # Switched back on while the stop was going out. It did stop,
                # so start again from the beginning.
                self.is_charging = False
                self.charge_started_at = None
                return
            self.is_charging = False
            self.charge_started_at = None
            self.plan.run_started_at = None
            self._off_owed = False
            self._stop_rounds = 0
            self._retry_stop_at = None
            self._stop_problem = None
            self._save()
            logger.info("Charging stopped")
            if self._completed is not None:
                target, soc = self._completed
                self._completed = None
                self._push(self._send_charge_complete_notification(target, soc))
            return

        if self._want() == "charging":
            self.is_charging = False        # unknown; start again from the beginning
            self.charge_started_at = None
            return

        self._stop_rounds += 1
        gave_up_quick_retries = self._stop_rounds >= self.STOP_RETRY_ROUNDS
        if gave_up_quick_retries and self.plan.charge_mode == "time":
            # In time mode the inverter is the app's to set; stop insisting.
            self.is_charging = False
            self.charge_started_at = None
            self.plan.run_started_at = None
            self._off_owed = False
            self._retry_stop_at = None
            self._stop_problem = "The inverter did not confirm that charging stopped. Check AC charging on the inverter."
            self._save()
            return
        delay = self.STOP_SLOW_RETRY_DELAY if gave_up_quick_retries else self.STOP_RETRY_DELAY
        self._retry_stop_at = datetime.now() + timedelta(seconds=delay)
        self._stop_problem = (
            "The inverter did not confirm that charging stopped. Check AC charging on the inverter."
            if gave_up_quick_retries else
            "The inverter has not confirmed that charging stopped. Still trying."
        )
        logger.warning(f"Stop not confirmed (round {self._stop_rounds}); trying again in {delay}s")

    # ------------------------------------------------------------------
    # Push notifications (sent on the side, so they never hold the worker up)
    # ------------------------------------------------------------------

    def _push(self, coroutine):
        task = asyncio.get_running_loop().create_task(coroutine)
        self._pushes.add(task)
        task.add_done_callback(self._pushes.discard)

    async def _send_charging_started_notification(self, target_soc: int, current_soc: Optional[int]):
        """Tell the iOS app a charge has started (its Live Activity moves on)."""
        if self._apns_service is None:
            return
        try:
            sent_count = await self._apns_service.send_charging_started(target_soc, current_soc)
            if sent_count > 0:
                logger.info(f"Sent charging started notification to {sent_count} device(s)")
        except Exception as e:
            logger.error(f"Failed to send charging started notification: {e}")

    async def _send_charge_complete_notification(self, target_soc: int, final_soc: int):
        """Tell the iOS app the charge reached its target."""
        if self._apns_service is None:
            return
        try:
            sent_count = await self._apns_service.send_charge_complete(target_soc, final_soc)
            if sent_count > 0:
                logger.info(f"Sent charge complete notification to {sent_count} device(s)")
        except Exception as e:
            logger.error(f"Failed to send charge complete notification: {e}")

    # ------------------------------------------------------------------
    # Times
    # ------------------------------------------------------------------

    def _calculate_next_run(self, start_time: str, grace: timedelta = timedelta(0)) -> datetime:
        """The next occurrence of start_time.

        With a grace period, an HH:MM time that passed less than that long
        ago runs now rather than tomorrow (used when a start time is set,
        not when a daily charge is put back after it has run).

        HH:MM is local time. An ISO 8601 time with a zone is used as given.
        """
        if not HHMM.match(start_time):
            try:
                return dateutil_parser.parse(start_time).astimezone().replace(tzinfo=None)
            except Exception as e:
                logger.error(f"Could not read start time '{start_time}': {e}")
                return datetime.now() + timedelta(seconds=1)

        now = datetime.now()
        hour, minute = map(int, start_time.split(":"))
        next_run = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if next_run <= now:
            if now - next_run <= grace:
                logger.info(f"Start time {start_time} has just passed; starting now")
                return now
            next_run += timedelta(days=1)
        return next_run

    def _calculate_end_time(self, start_time: str, hours_offset: int) -> str:
        """Start time plus hours_offset, as HH:MM."""
        hour, minute = map(int, start_time.split(":"))
        return f"{(hour + hours_offset) % 24:02d}:{minute:02d}"

    # ------------------------------------------------------------------
    # The shared plan
    # ------------------------------------------------------------------

    @property
    def problem(self) -> Optional[str]:
        """What went wrong with the last start or stop, if anything."""
        return self._stop_problem or self._start_problem

    @property
    def current_schedule(self) -> Optional[ScheduleData]:
        """The plan in the shape the older endpoints report."""
        plan = self.plan
        if not self._plan_is_on(plan):
            return None
        return ScheduleData(
            target_soc=plan.target_soc,
            start_time=plan.start_time,
            mode=plan.repeat,
            enabled=True,
            created_at=plan.updated_at or datetime.now(),
            next_run=self._next_run,
        )

    def _save(self):
        if self.on_plan_changed is not None:
            try:
                self.on_plan_changed(self.plan)
            except Exception as e:
                logger.error(f"Could not save the charge plan: {e}")

    def phase(self) -> str:
        """off | waiting | starting | charging | stopping"""
        if self._busy:
            return self._busy
        want = self._want()
        if want == "charging":
            if self.is_charging:
                return "charging"
            # Between tries of a start the inverter ignored.
            return "waiting" if self._retry_start_at is not None else "starting"
        if self.is_charging and want == "off":
            return "stopping"
        if self._plan_is_on(self.plan) and self._next_run is not None:
            return "waiting"
        if self._off_owed:
            return "stopping"
        return "off"

    def state(self) -> ChargingState:
        """The plan and what is happening now, for the app."""
        plan = self.plan
        phase = self.phase()
        next_run = None
        if phase == "waiting":
            next_run = self._retry_start_at if self._run_due else self._next_run
        return ChargingState(
            enabled=plan.enabled,
            charge_mode=plan.charge_mode,
            target_soc=plan.target_soc,
            start_time=plan.start_time,
            repeat=plan.repeat,
            revision=plan.revision,
            updated_at=plan.updated_at,
            updated_by=plan.updated_by,
            phase=phase,
            next_run=next_run,
            charge_started_at=self.charge_started_at,
            problem=self.problem,
            outcome=self.outcome,
            current_soc=self.mqtt.current_soc,
            battery_power=self.mqtt.battery_power,
            inverter=InverterChargeSettings(
                ac_charge_enabled=self.mqtt.inverter_ac_charge_enabled,
                ac_charge_mode=self.mqtt.inverter_ac_charge_mode,
                soc_limit=self.mqtt.inverter_ac_charge_soc_limit,
            ),
            mqtt_connected=bool(self.mqtt.connected),
            server_time=datetime.now(),
        )

    def change_plan(self, changes: ChargePlanChanges) -> ChargingState:
        """Apply a change from a device.

        Returns at once with the new state; anything that has to be sent to
        the inverter happens afterwards, and shows up as the phase.

        What a change does in percentage mode:
        - switching on (without a start time)  -> start now; the time follows
        - a different start time               -> wait for it (inverter off
                                                  meanwhile), or start now if
                                                  it is this minute
        - "now"                                -> start now; a charge already
                                                  running carries on
        - a new target or once/daily           -> the running or waiting
                                                  charge carries on with it;
                                                  nothing is stopped
        - the same settings again              -> nothing
        - switching off                        -> stop, and keep the settings
        Switching to time mode lets go of the inverter without sending
        anything (the app sets the inverter's own windows).
        """
        data = changes.model_dump(exclude_none=True)
        client = data.pop("client", None)
        asked_now = data.get("start_time") == "now"
        if asked_now:
            data["start_time"] = datetime.now().strftime("%H:%M")
        off_asked = data.get("enabled") is False

        old = self.plan
        new = old.model_copy(update=data)

        turning_on = self._plan_is_on(new) and not self._plan_is_on(old)
        if turning_on and "start_time" not in data:
            # Switching on means "charge now"; the time shown follows.
            new.start_time = datetime.now().strftime("%H:%M")
        start_changed = asked_now or new.start_time != old.start_time

        fields = ("enabled", "charge_mode", "target_soc", "start_time", "repeat")
        changed = any(getattr(new, f) != getattr(old, f) for f in fields)
        if changed:
            new.revision = old.revision + 1
            new.updated_at = datetime.now()
            new.updated_by = client
            self.plan = new
            logger.info(
                f"Plan r{new.revision} from {client or 'unknown'}: enabled={new.enabled}, mode={new.charge_mode}, "
                f"target={new.target_soc}%, start={new.start_time}, repeat={new.repeat}"
            )

        before = (self.plan.enabled, self.plan.stop_owed, self.plan.run_started_at)
        self._apply(old, self.plan, turning_on=turning_on, start_changed=start_changed, off_asked=off_asked)
        if changed or before != (self.plan.enabled, self.plan.stop_owed, self.plan.run_started_at):
            self._save()
        self._kick()
        return self.state()

    def _apply(self, old: ChargePlan, new: ChargePlan, turning_on: bool, start_changed: bool, off_asked: bool):
        """Work out what is wanted after a change. Sends nothing itself."""
        was_active = (self._plan_is_on(old) or self._run_due or self.is_charging
                      or self._busy == "starting" or self._next_run is not None)

        if new.charge_mode == "time":
            if was_active or old.charge_mode == "percentage":
                self._unbook()
                self._run_due = False
                self._start_attempts = 0
                self._retry_start_at = None
                self._start_problem = None
                self._limit_dirty = False
                new.enabled = False
                if self._enable_in_flight or self._stop_unconfirmed:
                    # "Switch on" is on its way, or an "off" was never
                    # confirmed: the inverter may be charging on settings from
                    # here. Finish that before letting go.
                    self._off_owed = True
                    self._stop_rounds = 0
                # A stop still owed is tried again now rather than whenever
                # its next retry was due; the app is waiting on it.
                self._retry_stop_at = None
                logger.info("Percentage charging released for time mode")
            return

        if not new.enabled:
            self._unbook()
            self._run_due = False
            self._start_attempts = 0
            self._retry_start_at = None
            self._start_problem = None
            self._limit_dirty = False
            if was_active or off_asked:
                self._owe_off()
            return

        # Percentage charging is on.
        if new.target_soc != old.target_soc and (self.is_charging or self._busy == "starting"):
            self._limit_dirty = True
            self._limit_attempts = 0
            self._retry_limit_at = None

        if turning_on or start_changed:
            next_run = self._calculate_next_run(new.start_time, grace=self.START_NOW_GRACE)
            if next_run - datetime.now() <= timedelta(seconds=5):
                self._begin_run()       # a charge already running carries on
            else:
                self._run_due = False
                self._start_attempts = 0
                self._retry_start_at = None
                self._start_problem = None
                self.outcome = None
                self._book(next_run)
                self._owe_off()         # nothing may charge before then
            return

    def restore_plan(self, plan: ChargePlan):
        """Pick the saved plan up after a restart."""
        self.plan = plan
        on = self._plan_is_on(plan)

        if plan.stop_owed:
            # Whether the stop sent before the restart landed is not known.
            self._stop_unconfirmed = True
            logger.info("A stop was still owed to the inverter; carrying on with it")

        if plan.run_started_at is not None:
            # Restarted with the inverter (possibly) charging.
            self.is_charging = True
            self.charge_started_at = plan.run_started_at
            if on and not plan.stop_owed:
                # Go back to watching it. If it has been going longer than the
                # time limit, the first look ends it and switches it off.
                self._run_due = True
                logger.info(f"Resumed the charge that began at {plan.run_started_at:%H:%M} (target {plan.target_soc}%)")
            elif plan.charge_mode == "percentage":
                self._off_owed = True       # it was being stopped

        if on and not self._run_due:
            # Waiting for its start time (a stop owed meanwhile still goes out).
            next_run = self._calculate_next_run(plan.start_time, grace=self.START_NOW_GRACE)
            if next_run - datetime.now() <= timedelta(seconds=5):
                self._begin_run()
            else:
                self._book(next_run)
        self._kick()
