"""The dongle's message formats, old and new.

Newer dongle firmware changed two things the backend relied on:
- /response says {"status": "success"} where it used to say {"success": true}
- inputbank1 carries "serialnumber" in lower case

Either one stops a Charge Once from ending at its target, so both shapes
are pinned here.
"""

import asyncio
import json
import sys
import time
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

sys.path.insert(0, str(Path(__file__).parent.parent))

from app.models import ChargePlanChanges, ChargingConfig, MQTTConfig
from app.mqtt.client import MQTTClient
from app.scheduler.manager import ChargingScheduleManager

PREFIX = "dongle-XX:XX:XX:XX:XX:XX"


@pytest.fixture
def client():
    mqtt_client = MQTTClient(MQTTConfig(host="broker", port=1883, username="u", password="p", dongle_prefix=PREFIX))
    mqtt_client.connected = True
    mqtt_client.client = MagicMock()
    return mqtt_client


def deliver(client, topic, payload):
    message = MagicMock()
    message.topic = f"{PREFIX}/{topic}"
    message.payload = json.dumps(payload).encode()
    client._on_message(None, None, message)


def reply_with(client, response):
    """Make every publish answered by the dongle with this response."""
    def publish(topic, body):
        deliver(client, "response", dict(response, setting=json.loads(body)["setting"]))
        return MagicMock(rc=0)
    client.client.publish = publish


class TestResponses:
    def test_new_firmware_success_is_accepted(self, client):
        # Exactly what the dongle sent on 2026-12-23.
        reply_with(client, {"status": "success", "from": ""})
        assert client.publish_ac_charge_enable() is True
        assert client.publish_ac_charge_disable() is True

    def test_old_firmware_success_is_accepted(self, client):
        reply_with(client, {"success": True})
        assert client.publish_ac_charge_enable() is True

    @pytest.mark.parametrize("response", [{"status": "error"}, {"status": "failed"}, {"success": False}, {}])
    def test_failures_are_still_failures(self, client, response):
        reply_with(client, response)
        assert client.publish_ac_charge_enable() is False


class TestBatteryLevel:
    def test_new_firmware_inputbank_updates_soc(self, client):
        deliver(client, "inputbank1", {"events": {}, "powerFlowDirection": {}, "serialnumber": "X", "payload": {"SOC": 82, "Pcharge": 131, "Pdischarge": 0}})
        assert client.current_soc == 82
        assert client.battery_power == 131

    def test_old_firmware_inputbank_updates_soc(self, client):
        deliver(client, "inputbank1", {"Serialnumber": "X", "payload": {"SOC": 47, "Pcharge": 0, "Pdischarge": 900}})
        assert client.current_soc == 47
        assert client.battery_power == -900

    def test_holdbanks_still_read(self, client):
        deliver(client, "holdbank1", {"Serialnumber": "X", "payload": {"ACCharge": 1}})
        deliver(client, "holdbank2", {"serialnumber": "X", "payload": {"ACChgSOCLimit": 50, "ACChgMode": 4}})
        assert client.inverter_ac_charge_enabled is True
        assert client.inverter_ac_charge_soc_limit == 50
        assert client.inverter_ac_charge_mode == 4

    def test_messages_without_readings_are_ignored(self, client):
        deliver(client, "inputbank1", {"serialnumber": "X"})
        deliver(client, "inputbank1", ["not", "an", "object"])
        assert client.current_soc is None


def make_manager(client):
    manager = ChargingScheduleManager(client, ChargingConfig(soc_check_interval=0, safety_cutoff_hours=8))
    manager.scheduler = MagicMock()
    manager.scheduler.get_job.return_value = None
    manager.PUBLISH_GAP = 0
    manager.STOP_ATTEMPT_GAP = 0
    return manager


async def until(condition, timeout=5.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        await asyncio.sleep(0.005)


def switch_on(manager, target):
    return manager.change_plan(ChargePlanChanges(charge_mode="percentage", enabled=True, target_soc=target, repeat="once"))


class TestChargeOnceEndsAtTarget:
    def test_charge_starts_and_stops_at_target_on_new_firmware(self, client):
        """The night of 2026-12-23, replayed: start at 13%, stop at 50%."""
        sent = []

        def publish(topic, body):
            setting = json.loads(body)
            sent.append((setting["setting"], setting["value"]))
            deliver(client, "response", {"status": "success", "setting": setting["setting"], "from": ""})
            return MagicMock(rc=0)

        client.client.publish = publish
        deliver(client, "inputbank1", {"serialnumber": "X", "payload": {"SOC": 13, "Pcharge": 0, "Pdischarge": 0}})
        manager = make_manager(client)
        apns = MagicMock()
        apns.send_charging_started = AsyncMock(return_value=1)
        apns.send_charge_complete = AsyncMock(return_value=1)
        manager._apns_service = apns

        async def run():
            switch_on(manager, 50)
            await until(lambda: manager.is_charging)
            assert ("ACCharge", "1") in sent and ("ACChgSOCLimit", "50") in sent and ("ACChgMode", "4") in sent
            await asyncio.sleep(0.05)
            assert ("ACCharge", "0") not in sent, "must not stop below the target"
            deliver(client, "inputbank1", {"serialnumber": "X", "payload": {"SOC": 50, "Pcharge": 9800, "Pdischarge": 0}})
            await until(lambda: not manager.is_charging)
            await asyncio.sleep(0.02)

        asyncio.run(run())
        assert sent[-1] == ("ACCharge", "0")
        assert manager.current_schedule is None and manager.plan.enabled is False, "a one-off charge clears itself"
        apns.send_charging_started.assert_awaited_once_with(50, 13)
        apns.send_charge_complete.assert_awaited_once_with(50, 50)

    def test_stop_is_retried_until_the_dongle_confirms(self, client):
        answers = iter([False, False, True])
        client.publish_ac_charge_disable = MagicMock(side_effect=lambda: next(answers))
        manager = make_manager(client)
        manager.plan.charge_mode = "percentage"
        manager.is_charging = True

        async def run():
            manager._kick()
            await until(lambda: not manager.is_charging)

        asyncio.run(run())
        assert client.publish_ac_charge_disable.call_count == 3

    def test_unconfirmed_stop_keeps_the_charge_marked_as_running(self, client):
        client.publish_ac_charge_disable = MagicMock(return_value=False)
        manager = make_manager(client)
        manager.plan.charge_mode = "percentage"
        manager.is_charging = True

        async def run():
            manager._kick()
            await until(lambda: manager._retry_stop_at is not None)

        asyncio.run(run())
        assert client.publish_ac_charge_disable.call_count == 3
        assert manager.is_charging is True, "so it is tried again"
        assert "not confirmed" in manager.problem
