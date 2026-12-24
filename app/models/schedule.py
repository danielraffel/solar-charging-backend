"""Schedule and charging state models."""

from pydantic import BaseModel, Field, field_validator
from typing import Optional, Literal
from datetime import datetime
import re
from dateutil import parser as dateutil_parser
from zoneinfo import ZoneInfo


class ChargeScheduleRequest(BaseModel):
    """Request to create/update a charging schedule."""
    target_soc: int = Field(..., ge=10, le=100, description="Target state of charge percentage")
    start_time: str = Field(..., description="Start time in HH:MM format or ISO 8601 datetime with timezone")
    mode: Literal["once", "recurring"] = Field("recurring", description="Schedule mode")
    enabled: bool = Field(True, description="Whether schedule is enabled")

    @field_validator("start_time")
    @classmethod
    def validate_time_format(cls, v: str) -> str:
        """Validate time is in HH:MM format or ISO 8601 datetime with timezone."""
        # Check if it's HH:MM format (legacy)
        if re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", v):
            return v

        # Check if it's ISO 8601 datetime with timezone (new format)
        try:
            dt = dateutil_parser.parse(v)
            if dt.tzinfo is None:
                raise ValueError("ISO 8601 datetime must include timezone information")
            return v
        except Exception:
            raise ValueError("start_time must be in HH:MM format or ISO 8601 datetime with timezone")

    def get_parsed_datetime(self) -> Optional[datetime]:
        """Parse start_time to datetime if it's ISO 8601 format."""
        # If it's HH:MM format, return None (legacy behavior)
        if re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", self.start_time):
            return None

        # Parse ISO 8601 format
        try:
            return dateutil_parser.parse(self.start_time)
        except Exception:
            return None

    class Config:
        json_schema_extra = {
            "example": {
                "target_soc": 85,
                "start_time": "02:30",
                "mode": "recurring",
                "enabled": True
            }
        }


class ChargeScheduleResponse(BaseModel):
    """Response with schedule details."""
    target_soc: int
    start_time: str
    mode: str
    enabled: bool
    next_run: Optional[datetime] = None
    is_charging: bool = False
    current_soc: Optional[int] = None


class ChargeStatusResponse(BaseModel):
    """Current charging status."""
    is_charging: bool
    current_soc: Optional[int]
    target_soc: Optional[int]
    charging_power: Optional[float]
    scheduled_next: Optional[datetime]
    last_updated: datetime


class HealthResponse(BaseModel):
    """Health check response."""
    status: str
    mqtt_connected: bool
    version: str
    uptime_seconds: Optional[float]


class ScheduleData(BaseModel):
    """Internal schedule data model (for persistence)."""
    target_soc: int
    start_time: str
    mode: Literal["once", "recurring"]
    enabled: bool
    created_at: datetime
    last_run: Optional[datetime] = None
    next_run: Optional[datetime] = None


# =============================================================================
# The charge plan: one record every device reads and changes
# =============================================================================

HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")


class ChargePlan(BaseModel):
    """The AC charging settings, kept on the server and saved to disk.

    Every phone and tablet shows this record instead of its own copy, so
    they agree. It is kept while charging is off too, which is how the
    target and start time are still there the next time someone looks.
    """
    # On/off for percentage charging. In time mode the inverter's own
    # AC Charge setting is the on/off switch and this is not used.
    enabled: bool = False
    charge_mode: Literal["percentage", "time"] = "time"
    target_soc: int = Field(100, ge=10, le=100)
    start_time: str = "00:00"
    # A new plan charges once; repeating daily is the thing to opt into.
    repeat: Literal["once", "recurring"] = "once"

    # Goes up by one on every change, so a device can tell old from new.
    revision: int = 0
    updated_at: Optional[datetime] = None
    updated_by: Optional[str] = None

    # When the charge now running began. Saved so a restart mid-charge
    # goes back to watching the battery instead of forgetting the charge.
    run_started_at: Optional[datetime] = None
    # The inverter still has to be told to stop charging. Saved so a restart
    # in the middle of an unconfirmed stop keeps trying.
    stop_owed: bool = False

    @field_validator("start_time")
    @classmethod
    def _hhmm(cls, v: str) -> str:
        if not HHMM.match(v):
            raise ValueError("start_time must be HH:MM")
        return v


class ChargePlanChanges(BaseModel):
    """A change to the plan. Only the fields being changed are sent, so two
    devices changing different things do not undo each other."""
    enabled: Optional[bool] = None
    charge_mode: Optional[Literal["percentage", "time"]] = None
    target_soc: Optional[int] = Field(None, ge=10, le=100)
    # HH:MM, or "now" for the server's current minute.
    start_time: Optional[str] = None
    repeat: Optional[Literal["once", "recurring"]] = None
    # Name of the device making the change, shown on the others.
    client: Optional[str] = Field(None, max_length=80)

    @field_validator("start_time")
    @classmethod
    def _hhmm_or_now(cls, v: Optional[str]) -> Optional[str]:
        if v is None or v == "now" or HHMM.match(v):
            return v
        raise ValueError('start_time must be HH:MM or "now"')


class InverterChargeSettings(BaseModel):
    """What the inverter itself reports (None until it has been heard from)."""
    ac_charge_enabled: Optional[bool] = None
    ac_charge_mode: Optional[int] = None
    soc_limit: Optional[int] = None


class ChargingState(BaseModel):
    """The plan plus what is happening now. One read fills the whole sheet."""
    enabled: bool
    charge_mode: str
    target_soc: int
    start_time: str
    repeat: str
    revision: int
    updated_at: Optional[datetime] = None
    updated_by: Optional[str] = None

    # off | waiting | starting | charging | stopping
    phase: str
    next_run: Optional[datetime] = None
    charge_started_at: Optional[datetime] = None
    # Set when the inverter did not confirm the last start or stop.
    problem: Optional[str] = None
    # How the last charge ended, e.g. "Reached 70%.".
    outcome: Optional[str] = None

    current_soc: Optional[int] = None
    battery_power: Optional[float] = None
    inverter: InverterChargeSettings = InverterChargeSettings()
    mqtt_connected: bool = False
    server_time: datetime
