"""Main application entry point."""

import logging
import os
import sys
import json
from pathlib import Path
from typing import Optional
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
import yaml

from .models import AppConfig, ScheduleData, ChargePlan
from .mqtt import MQTTClient
from .scheduler import ChargingScheduleManager
from .api import health_router, charge_router, device_router
from .notifications import APNsService
from .evcc import EVCCMonitorService


# Configure logging
def setup_logging(level: str = "INFO"):
    """Configure logging for the application."""
    logging.basicConfig(
        level=getattr(logging, level.upper()),
        format='%(asctime)s - %(name)s - %(levelname)s - %(message)s',
        handlers=[
            logging.StreamHandler(sys.stdout)
        ]
    )


logger = logging.getLogger(__name__)


# Application state
class AppState:
    """Global application state."""

    def __init__(self):
        self.config: Optional[AppConfig] = None
        self.mqtt: Optional[MQTTClient] = None
        self.scheduler: Optional[ChargingScheduleManager] = None
        self.apns: Optional[APNsService] = None
        self.evcc_monitor: Optional[EVCCMonitorService] = None
        self.data_dir = Path("data")
        self.schedule_file = self.data_dir / "schedule.json"
        self.plan_file = self.data_dir / "charge_plan.json"

    def save_plan(self, plan: ChargePlan):
        """Save the shared charge plan. Written to a temporary file first, so
        a crash part-way through cannot leave a half-written plan."""
        self.data_dir.mkdir(exist_ok=True)
        tmp = self.plan_file.with_suffix(".json.tmp")
        with open(tmp, "w") as f:
            json.dump(plan.model_dump(mode="json"), f, indent=2)
        os.replace(tmp, self.plan_file)

    def load_plan(self) -> ChargePlan:
        """Load the charge plan, or build the first one.

        Before there was a plan, a percentage schedule was kept in
        schedule.json; that becomes the first plan. With neither, the plan
        starts empty (revision 0) and the first app to look fills it in.
        """
        if self.plan_file.exists():
            try:
                with open(self.plan_file, "r") as f:
                    return ChargePlan(**json.load(f))
            except Exception as e:
                logger.error(f"Failed to load charge plan, starting a new one: {e}")

        old = self.load_schedule()
        if old is not None:
            start = old.start_time if len(old.start_time) == 5 else "00:00"
            try:
                plan = ChargePlan(
                    enabled=old.enabled,
                    charge_mode="percentage",
                    target_soc=old.target_soc,
                    start_time=start,
                    repeat=old.mode,
                    revision=1,
                )
                logger.info("Built the charge plan from the saved schedule")
                return plan
            except Exception as e:
                logger.error(f"Saved schedule could not become a plan: {e}")
        return ChargePlan()

    def save_schedule(self, schedule: ScheduleData):
        """Save schedule to disk."""
        self.data_dir.mkdir(exist_ok=True)
        with open(self.schedule_file, "w") as f:
            json.dump(schedule.model_dump(mode="json"), f, indent=2, default=str)
        logger.debug(f"Schedule saved to {self.schedule_file}")

    def load_schedule(self) -> Optional[ScheduleData]:
        """Load schedule from disk."""
        if not self.schedule_file.exists():
            return None

        try:
            with open(self.schedule_file, "r") as f:
                data = json.load(f)
                return ScheduleData(**data)
        except Exception as e:
            logger.error(f"Failed to load schedule: {e}")
            return None

    def clear_schedule(self):
        """Clear saved schedule."""
        if self.schedule_file.exists():
            self.schedule_file.unlink()
            logger.debug("Schedule file deleted")


app_state = AppState()


# Lifecycle management
@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    # Startup
    logger.info("Starting Solar Charging Backend...")

    # Load configuration
    config_path = Path("config.yaml")
    if not config_path.exists():
        logger.error("config.yaml not found! Please create it from config.example.yaml")
        sys.exit(1)

    with open(config_path) as f:
        config_data = yaml.safe_load(f)

    app_state.config = AppConfig(**config_data)

    # Override port from environment variable if set
    if server_port := os.getenv("SERVER_PORT"):
        try:
            app_state.config.server.port = int(server_port)
            logger.info(f"Port overridden by SERVER_PORT environment variable: {server_port}")
        except ValueError:
            logger.warning(f"Invalid SERVER_PORT value '{server_port}', using config file value")

    setup_logging(app_state.config.logging.level)

    logger.info(f"Loaded configuration from {config_path}")
    logger.info(f"Server will run on {app_state.config.server.host}:{app_state.config.server.port}")

    # Initialize MQTT client
    app_state.mqtt = MQTTClient(app_state.config.mqtt)
    if not app_state.mqtt.connect():
        logger.error("Failed to connect to MQTT broker")
        sys.exit(1)

    # Initialize scheduler
    app_state.scheduler = ChargingScheduleManager(
        app_state.mqtt,
        app_state.config.charging
    )
    app_state.scheduler.start()

    # Pick the shared charge plan up where it was left
    app_state.scheduler.on_plan_changed = app_state.save_plan
    plan = app_state.load_plan()
    logger.info(f"Charge plan r{plan.revision}: enabled={plan.enabled}, mode={plan.charge_mode}, "
                f"target={plan.target_soc}%, start={plan.start_time}, repeat={plan.repeat}")
    app_state.scheduler.restore_plan(plan)

    # Initialize APNs service for push notifications
    app_state.apns = APNsService(app_state.config.apns)
    if app_state.config.apns.enabled:
        if await app_state.apns.initialize():
            # Pass APNs service to scheduler for charge complete notifications
            app_state.scheduler.set_apns_service(app_state.apns)
            logger.info("APNs service initialized and connected to scheduler")
        else:
            logger.warning("APNs service failed to initialize - push notifications disabled")
    else:
        logger.info("APNs service disabled in configuration")

    # Initialize EVCC monitor for EV charging notifications
    if app_state.config.evcc.enabled:
        app_state.evcc_monitor = EVCCMonitorService(
            evcc_url=app_state.config.evcc.url,
            loadpoint_id=app_state.config.evcc.loadpoint_id,
            poll_interval=app_state.config.evcc.poll_interval_seconds,
            apns_service=app_state.apns if app_state.apns and app_state.apns.is_enabled else None
        )
        await app_state.evcc_monitor.start()
        logger.info(f"EVCC monitor started: {app_state.config.evcc.url} (loadpoint {app_state.config.evcc.loadpoint_id})")
    else:
        logger.info("EVCC monitoring disabled in configuration")

    logger.info("Solar Charging Backend started successfully")

    yield

    # Shutdown
    logger.info("Shutting down Solar Charging Backend...")
    if app_state.evcc_monitor:
        await app_state.evcc_monitor.stop()
    app_state.scheduler.stop()
    app_state.mqtt.disconnect()
    logger.info("Shutdown complete")


# Create FastAPI app
app = FastAPI(
    title="Solar Charging Backend",
    description="Backend service for managing solar battery charging schedules",
    version="1.0.0",
    lifespan=lifespan
)

# Add CORS middleware (allow iOS app to connect)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # In production, restrict to iOS app's origin
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Register routers
app.include_router(health_router, prefix="/api", tags=["health"])
app.include_router(charge_router, prefix="/api", tags=["charging"])
app.include_router(device_router, prefix="/api", tags=["device"])


@app.get("/")
async def root():
    """Root endpoint with status dashboard."""
    # Get current charging status
    is_charging = app_state.scheduler.is_charging if app_state.scheduler else False
    current_soc = app_state.mqtt.current_soc if app_state.mqtt else None

    # Get current schedule info
    schedule = app_state.scheduler.current_schedule if app_state.scheduler else None
    schedule_info = None
    if schedule:
        schedule_info = {
            "enabled": schedule.enabled,
            "target_soc": schedule.target_soc,
            "start_time": schedule.start_time,
            "mode": schedule.mode,
            "next_run": schedule.next_run.isoformat() if schedule.next_run else None,
        }

    return {
        "name": "Solar Charging Backend",
        "version": "1.0.0",
        "status": "running",
        "mqtt_connected": app_state.mqtt.connected if app_state.mqtt else False,
        "charging": {
            "is_charging": is_charging,
            "current_soc": current_soc,
            "started_at": app_state.scheduler.charge_started_at.isoformat() if (app_state.scheduler and app_state.scheduler.charge_started_at) else None,
        },
        "schedule": schedule_info,
        "docs": "/docs",
        "api_endpoints": {
            "health": "/api/health",
            "status": "/api/charge/status",
            "schedule": "/api/charge/schedule"
        }
    }


@app.get("/admin", response_class=HTMLResponse)
async def admin_page():
    """Status dashboard for monitoring charging."""
    html_path = Path(__file__).parent / "admin_status.html"
    if html_path.exists():
        return html_path.read_text()
    return "<html><body><h1>Admin page not found</h1></body></html>"


if __name__ == "__main__":
    import uvicorn
    import os

    # Load config to get port (fallback entry point)
    config_path = Path("config.yaml")
    if config_path.exists():
        with open(config_path) as f:
            config_data = yaml.safe_load(f)
        config = AppConfig(**config_data)
        port = int(os.getenv("SERVER_PORT", config.server.port))
        host = os.getenv("SERVER_HOST", config.server.host)
    else:
        port = int(os.getenv("SERVER_PORT", 8088))
        host = os.getenv("SERVER_HOST", "0.0.0.0")
        print("WARNING: config.yaml not found, using defaults")

    uvicorn.run("app.main:app", host=host, port=port, log_level="info")
