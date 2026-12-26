import os
import sys
import threading
import time

import numpy as np
from pydantic import BaseModel
from reachy_mini import ReachyMini, ReachyMiniApp
from reachy_mini.utils import create_head_pose

from reachy_mini_app.phase1.config import resolve as resolve_phase1_config
from reachy_mini_app.phase1.pipeline import SpoolPipeline
from reachy_mini_app.phase1.session import SessionFlow, SessionFlowError


def register_phase1_routes(settings_app, cfg, pipeline_factory=None):
    """Wire the phase1 spool pipeline onto the settings app (B5).

    If cfg.spool_dir is set: build a SpoolPipeline, start its watcher
    thread (the 20 ms control tick stays socket-free), and register
    GET /phase1/status + POST /phase1/mute. If not configured: the same
    routes answer {"phase1": "not configured"} and NO threads start.
    Returns the started pipeline, or None when unconfigured.

    ``pipeline_factory`` defaults to SpoolPipeline and exists so tests can
    inject a thread-free pipeline; production always uses the default.
    """
    factory = pipeline_factory if pipeline_factory is not None else SpoolPipeline
    if cfg.spool_dir:
        pipeline = factory(cfg)
        pipeline.start()

        class MuteState(BaseModel):
            muted: bool = True

        @settings_app.get("/phase1/status")
        def phase1_status():
            return pipeline.state()

        @settings_app.post("/phase1/mute")
        def phase1_mute(state: MuteState):
            if state.muted:
                pipeline.mute()
            else:
                pipeline.unmute()
            return {"phase1_muted": pipeline.muted}

        return pipeline

    @settings_app.get("/phase1/status")
    def phase1_status_unconfigured():
        return {"phase1": "not configured"}

    @settings_app.post("/phase1/mute")
    def phase1_mute_unconfigured():
        return {"phase1": "not configured"}

    return None


class ReachyMiniApp(ReachyMiniApp):
    # Optional: URL to a custom configuration page for the app.
    # Keep the host 0.0.0.0: with localhost the page only opens on the robot itself.
    custom_app_url: str | None = "http://0.0.0.0:8042"
    # Optional: specify a media backend ("gstreamer", "gstreamer_no_video", "default", etc.)
    # On Wireless, use gstreamer_no_video when the app does not need video streaming.
    request_media_backend: str | None = None

    def run(self, reachy_mini: ReachyMini, stop_event: threading.Event) -> None:
        t0 = time.time()

        antennas_enabled = True
        sound_play_requested = False

        # The web server starts before run(), so the page in static/ can load
        # before these routes exist. If it calls them on load, it should retry.
        class AntennaState(BaseModel):
            enabled: bool

        @self.settings_app.post("/antennas")
        def update_antennas_state(state: AntennaState):
            nonlocal antennas_enabled
            antennas_enabled = state.enabled
            return {"antennas_enabled": antennas_enabled}

        @self.settings_app.post("/play_sound")
        def request_sound_play():
            nonlocal sound_play_requested
            sound_play_requested = True

        # Phase-1 spool pipeline (B5): wired after the existing routes; the
        # web server already started before run(), so pages retry these
        # routes on load. When PHASE1_SPOOL_DIR is unset the routes answer
        # {"phase1": "not configured"} and no threads start.
        phase1_cfg = resolve_phase1_config()
        pipeline = register_phase1_routes(self.settings_app, phase1_cfg)

        # Enable motors BEFORE commanding targets: enable_motors() pins all
        # targets to the present pose and flips torque on (reachy_mini.py:631),
        # so set_target afterwards drives the robot. Without this the loop's
        # set_target never moves it (motor_control_mode stays "disabled").
        reachy_mini.enable_motors()

        # Main control loop
        while not stop_event.is_set():
            t = time.time() - t0

            yaw_deg = 30.0 * np.sin(2.0 * np.pi * 0.2 * t)
            head_pose = create_head_pose(yaw=yaw_deg, degrees=True)

            if antennas_enabled:
                amp_deg = 25.0
                a = amp_deg * np.sin(2.0 * np.pi * 0.5 * t)
                antennas_deg = np.array([a, -a])
            else:
                antennas_deg = np.array([0.0, 0.0])

            if sound_play_requested:
                print("Playing sound...")
                reachy_mini.media.play_sound("wake_up.wav")
                sound_play_requested = False

            antennas_rad = np.deg2rad(antennas_deg)

            reachy_mini.set_target(
                head=head_pose,
                antennas=antennas_rad,
            )

            time.sleep(0.02)

        # Stop the phase1 watcher on shutdown; the tick itself is unchanged.
        if pipeline is not None:
            pipeline.stop()


if __name__ == "__main__":
    app = ReachyMiniApp()
    try:
        # If REACHY_APP_HOST is set, pin the app to a remote daemon host;
        # otherwise leave the SDK default behavior untouched (on-robot use).
        host = os.environ.get("REACHY_APP_HOST")
        if host:
            # Phase-1 session flow (B6a): run the T3 health gate, read daemon
            # state, acquire media if the unit is at rest (bounded to one
            # call), wait for the daemon's reachymini media producer to
            # register (wave-2 race: a fresh acquire answers :8443 before the
            # producer registers, so the SDK's WebRTC construction lookup would
            # raise KeyError), then construct with the decided explicit media
            # backend + host pin. Release on shutdown happens exactly once, and
            # only if this session acquired. Without the pin the path below is
            # the unchanged SDK default.
            flow = SessionFlow(host=host)
            try:
                flow.prepare()
                flow.wait_for_producer()
            except SessionFlowError as exc:
                print(f"phase1 session aborted: {exc}")
                sys.exit(1)
            app.media_backend = flow.media_backend
            try:
                app.wrapped_run(host=host)
            finally:
                flow.shutdown()
        else:
            app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()
