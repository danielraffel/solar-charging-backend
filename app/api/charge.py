"""Charging schedule API endpoints."""

from fastapi import APIRouter, HTTPException
from datetime import datetime
from typing import Optional
import logging

from ..models import (
    ChargeScheduleRequest,
    ChargeScheduleResponse,
    ChargeStatusResponse,
    ChargePlanChanges,
    ChargingState,
)

# The endpoints below this point that older app versions use (schedule,
# enable, disable) all go through the shared plan, the same as
# /charging/state. There is one place that decides what the inverter does.
OLDER_APP = "an older app version"

router = APIRouter()
logger = logging.getLogger(__name__)


@router.post("/charge/schedule", response_model=ChargeScheduleResponse)
async def create_schedule(request: ChargeScheduleRequest) -> ChargeScheduleResponse:
    """Create or update a charging schedule."""
    from ..main import app_state

    try:
        start = request.start_time
        parsed = request.get_parsed_datetime()
        if parsed is not None:
            start = parsed.astimezone().strftime("%H:%M")

        state = app_state.scheduler.change_plan(ChargePlanChanges(
            charge_mode="percentage",
            enabled=request.enabled,
            target_soc=request.target_soc,
            start_time=start,
            repeat=request.mode,
            client=OLDER_APP,
        ))

        return ChargeScheduleResponse(
            target_soc=state.target_soc,
            start_time=state.start_time,
            mode=state.repeat,
            enabled=state.enabled,
            next_run=state.next_run,
            is_charging=app_state.scheduler.is_charging,
            current_soc=app_state.mqtt.current_soc
        )

    except Exception as e:
        logger.error(f"Error creating schedule: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/charge/schedule", response_model=Optional[ChargeScheduleResponse])
async def get_schedule() -> Optional[ChargeScheduleResponse]:
    """Get the current charging schedule."""
    from ..main import app_state

    schedule = app_state.scheduler.current_schedule
    if not schedule:
        return None

    return ChargeScheduleResponse(
        target_soc=schedule.target_soc,
        start_time=schedule.start_time,
        mode=schedule.mode,
        enabled=schedule.enabled,
        next_run=schedule.next_run,
        is_charging=app_state.scheduler.is_charging,
        current_soc=app_state.mqtt.current_soc
    )


@router.delete("/charge/schedule")
async def cancel_schedule():
    """Cancel the current charging schedule."""
    from ..main import app_state

    try:
        app_state.scheduler.change_plan(ChargePlanChanges(enabled=False, client=OLDER_APP))

        logger.info("Schedule cancelled")

        return {"success": True, "message": "Schedule cancelled"}

    except Exception as e:
        logger.error(f"Error cancelling schedule: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/charge/status", response_model=ChargeStatusResponse)
async def get_status() -> ChargeStatusResponse:
    """Get current charging status."""
    from ..main import app_state

    schedule = app_state.scheduler.current_schedule

    return ChargeStatusResponse(
        is_charging=app_state.scheduler.is_charging,
        current_soc=app_state.mqtt.current_soc,
        target_soc=schedule.target_soc if schedule else None,
        charging_power=app_state.mqtt.battery_power if app_state.scheduler.is_charging else None,
        scheduled_next=schedule.next_run if schedule else None,
        last_updated=datetime.now()
    )


# =============================================================================
# Phase 2: Immediate Control Endpoints (Backend as Source of Truth)
# =============================================================================

from pydantic import BaseModel, Field


class EnableChargingRequest(BaseModel):
    """Request to enable charging immediately."""
    target_soc: int = Field(..., ge=10, le=100, description="Target state of charge percentage")

    class Config:
        json_schema_extra = {
            "example": {
                "target_soc": 80
            }
        }


class EnableChargingResponse(BaseModel):
    """Response after enabling charging."""
    success: bool
    message: str
    target_soc: int
    current_soc: Optional[int]
    is_charging: bool


class DisableChargingResponse(BaseModel):
    """Response after disabling charging."""
    success: bool
    message: str
    stopped_at: datetime


class ChargingStatusResponse(BaseModel):
    """Comprehensive charging status for app UI."""
    # Charging state
    is_enabled: bool
    is_charging: bool

    # SOC data
    current_soc: Optional[int]
    target_soc: Optional[int]

    # Power data
    charging_power: Optional[float]
    battery_power: Optional[float]

    # Schedule info
    mode: Optional[str]  # "once" or "recurring"
    scheduled_start: Optional[datetime]
    scheduled_next: Optional[datetime]

    # Timestamps
    charge_started_at: Optional[datetime]
    last_updated: datetime

    # MQTT connection status
    mqtt_connected: bool


@router.post("/charging/enable", response_model=EnableChargingResponse)
async def enable_charging(request: EnableChargingRequest) -> EnableChargingResponse:
    """Enable AC charging immediately with target SOC.

    This is the Phase 2 "source of truth" endpoint.
    The backend handles all MQTT publishing - the app just sends intents.
    """
    from ..main import app_state

    try:
        logger.info(f"Enabling AC charging immediately: target={request.target_soc}%")

        # Returns as soon as the plan is set; the settings go to the inverter
        # afterwards (see /charging/state for how that is going).
        app_state.scheduler.change_plan(ChargePlanChanges(
            charge_mode="percentage",
            enabled=True,
            target_soc=request.target_soc,
            start_time="now",
            client=OLDER_APP,
        ))

        return EnableChargingResponse(
            success=True,
            message=f"Charging enabled to {request.target_soc}%",
            target_soc=request.target_soc,
            current_soc=app_state.mqtt.current_soc,
            is_charging=True
        )

    except Exception as e:
        logger.error(f"Error enabling charging: {e}")
        return EnableChargingResponse(
            success=False,
            message=str(e),
            target_soc=request.target_soc,
            current_soc=app_state.mqtt.current_soc,
            is_charging=False
        )


@router.post("/charging/disable", response_model=DisableChargingResponse)
async def disable_charging() -> DisableChargingResponse:
    """Disable AC charging immediately.

    This is the Phase 2 "source of truth" endpoint.
    The backend handles all MQTT publishing - the app just sends intents.
    """
    from ..main import app_state

    try:
        logger.info("Disabling AC charging")
        app_state.scheduler.change_plan(ChargePlanChanges(enabled=False, client=OLDER_APP))

        return DisableChargingResponse(
            success=True,
            message="Charging disabled",
            stopped_at=datetime.now()
        )

    except Exception as e:
        logger.error(f"Error disabling charging: {e}")
        return DisableChargingResponse(
            success=False,
            message=str(e),
            stopped_at=datetime.now()
        )


@router.get("/charging/status", response_model=ChargingStatusResponse)
async def get_charging_status() -> ChargingStatusResponse:
    """Get comprehensive charging status for app UI.

    This is the Phase 2 "source of truth" endpoint.
    The app uses this to display charging state instead of local settings.
    """
    from ..main import app_state

    schedule = app_state.scheduler.current_schedule
    mqtt = app_state.mqtt

    return ChargingStatusResponse(
        # Charging state
        is_enabled=schedule.enabled if schedule else False,
        is_charging=app_state.scheduler.is_charging,

        # SOC data
        current_soc=mqtt.current_soc,
        target_soc=schedule.target_soc if schedule else None,

        # Power data
        charging_power=mqtt.battery_power if app_state.scheduler.is_charging and mqtt.battery_power and mqtt.battery_power > 0 else None,
        battery_power=mqtt.battery_power,

        # Schedule info
        mode=schedule.mode if schedule else None,
        scheduled_start=None,  # TODO: Parse from start_time if needed
        scheduled_next=schedule.next_run if schedule else None,

        # Timestamps
        charge_started_at=app_state.scheduler.charge_started_at,
        last_updated=datetime.now(),

        # MQTT status
        mqtt_connected=mqtt.connected
    )


@router.get("/inverter/status")
async def get_inverter_status():
    """Get inverter's current AC charging configuration from MQTT holdbank data.

    Returns the actual settings on the inverter:
    - AC charging enabled/disabled
    - Charging mode (Time, SOC, Time+SOC, etc.)
    - SOC limit
    - Time windows

    This is useful for seeing what's actually configured on the inverter,
    independent of what the backend has scheduled.
    """
    from ..main import app_state

    if not app_state.mqtt:
        return {"error": "MQTT not connected", "data_available": False}

    return app_state.mqtt.get_inverter_status()


# =============================================================================
# The shared plan: what every device reads and changes
# =============================================================================

@router.get("/charging/state", response_model=ChargingState)
async def get_charging_state() -> ChargingState:
    """The AC charging settings and what is happening now.

    Every device shows this, so they agree with each other.
    """
    from ..main import app_state

    return app_state.scheduler.state()


@router.patch("/charging/state", response_model=ChargingState)
async def change_charging_state(changes: ChargePlanChanges) -> ChargingState:
    """Change the AC charging settings.

    Send only the fields being changed. The reply comes back at once with
    the new state; work on the inverter follows and shows as `phase`.
    """
    from ..main import app_state

    return app_state.scheduler.change_plan(changes)
