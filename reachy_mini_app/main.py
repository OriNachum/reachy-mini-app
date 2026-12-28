import logging
import os
import sys
import threading
import time

import numpy as np
from pydantic import BaseModel
from reachy_mini import ReachyMini, ReachyMiniApp
from reachy_mini.utils import create_head_pose

from reachy_mini_app.phase1.config import resolve as resolve_phase1_config
from reachy_mini_app.phase1.features import (
    DEMO_ANTENNA_CAP_DEG,
    DEMO_YAW_CAP_DEG,
    clamp_amplitude,
    resolve_features,
)
from reachy_mini_app.phase1.pipeline import SpoolPipeline
from reachy_mini_app.phase1.session import (
    SessionFlow,
    SessionFlowError,
    parse_host_pin,
)

LOG = logging.getLogger(__name__)

# Scaffold demo amplitudes as shipped (pre-cap). When demo_motion is on the
# loop clamps them to the standing motion cap (features.DEMO_*_CAP_DEG).
SCAFFOLD_YAW_AMPLITUDE_DEG = 30.0
SCAFFOLD_ANTENNA_AMPLITUDE_DEG = 25.0


def register_phase1_routes(settings_app, cfg, pipeline_factory=None, features=None):
    """Wire the phase1 spool pipeline onto the settings app (B5).

    If cfg.spool_dir is set: build a SpoolPipeline, start its watcher
    thread (the 20 ms control tick stays socket-free), and register
    GET /phase1/status + POST /phase1/mute. If not configured: the same
    routes answer {"phase1": "not configured"} and NO threads start.
    Returns the started pipeline, or None when unconfigured.

    ``pipeline_factory`` defaults to SpoolPipeline and exists so tests can
    inject a thread-free pipeline; production always uses the default.

    ``features`` (W1 feature toggles) defaults to ``resolve_features()``
    from the environment; GET /phase1/status surfaces them as "features"
    on BOTH the configured and the unconfigured shape.
    """
    factory = pipeline_factory if pipeline_factory is not None else SpoolPipeline
    if features is None:
        features = resolve_features()
    if cfg.spool_dir:
        pipeline = factory(cfg)
        pipeline.start()

        class MuteState(BaseModel):
            muted: bool = True

        @settings_app.get("/phase1/status")
        def phase1_status():
            return {**pipeline.state(), "features": features.state()}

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
        return {"phase1": "not configured", "features": features.state()}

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
        # Feature toggles (W1): default-off discipline. A feature turned on
        # without its backing raises a named ValueError here at startup —
        # never silent.
        features = resolve_features()
        pipeline = register_phase1_routes(self.settings_app, phase1_cfg, features=features)

        # Enable motors BEFORE commanding targets: enable_motors() pins all
        # targets to the present pose and flips torque on (reachy_mini.py:631),
        # so set_target afterwards drives the robot. Without this the loop's
        # set_target never moves it (motor_control_mode stays "disabled").
        #
        # W1 supervised posture: demo_motion OFF means this app never becomes
        # the motion authority — no enable_motors(), no set_target(); the
        # deterministic engine remains the motion authority. ONE named
        # warning at start, then the tick loop stays alive but idle.
        demo_motion = features.demo_motion
        if demo_motion:
            reachy_mini.enable_motors()
        else:
            LOG.warning(
                "supervised posture: demo motion off — the deterministic "
                "engine remains the motion authority"
            )

        # Main control loop
        while not stop_event.is_set():
            t = time.time() - t0

            if demo_motion:
                # Scaffold demo motion, clamped to the standing <= 10 deg
                # motion cap (DEMO_YAW_CAP_DEG / DEMO_ANTENNA_CAP_DEG).
                yaw_deg = clamp_amplitude(SCAFFOLD_YAW_AMPLITUDE_DEG, DEMO_YAW_CAP_DEG) * np.sin(
                    2.0 * np.pi * 0.2 * t
                )
                head_pose = create_head_pose(yaw=yaw_deg, degrees=True)

                if antennas_enabled:
                    amp_deg = clamp_amplitude(SCAFFOLD_ANTENNA_AMPLITUDE_DEG, DEMO_ANTENNA_CAP_DEG)
                    a = amp_deg * np.sin(2.0 * np.pi * 0.5 * t)
                    antennas_deg = np.array([a, -a])
                else:
                    antennas_deg = np.array([0.0, 0.0])

                antennas_rad = np.deg2rad(antennas_deg)

            if sound_play_requested:
                print("Playing sound...")
                reachy_mini.media.play_sound("wake_up.wav")
                sound_play_requested = False

            if demo_motion:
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
        # The pin may be a bare host, a host:port pair, or a full URL (the
        # shape the deploy template documents); parse_host_pin normalizes
        # all three into the bare host + port the SDK expects plus the HTTP
        # base the gate/state/acquire path uses.
        pin = os.environ.get("REACHY_APP_HOST")
        if pin:
            # Phase-1 session flow (B6a): run the T3 health gate, read daemon
            # state, acquire media if the unit is at rest (bounded to one
            # call), wait for the daemon's reachymini media producer to
            # register (wave-2 race: a fresh acquire answers :8443 before the
            # producer registers, so the SDK's WebRTC construction lookup would
            # raise KeyError), then construct with the decided explicit media
            # backend + host pin. Release on shutdown happens exactly once, and
            # only if this session acquired. Without the pin the path below is
            # the unchanged SDK default. INT-3 (2026-12-28): the pin must also
            # feed the gate/state/acquire HTTP path — before the fix the gate
            # ran against the mDNS default, which does not resolve from a
            # remote unit, and the Thor supervised session aborted there.
            host, port, base_url = parse_host_pin(pin)
            # The SDK's localhost detection is a raw TCP probe of
            # 127.0.0.1:8000 (apps/app.py _check_daemon_on_localhost). On a
            # machine where something ELSE listens on :8000 — measured on
            # Thor: the gateway — it reports True and wrapped_run forces
            # "localhost_only", dialing the wrong server (ws://127.0.0.1:
            # 8000/ws/sdk → HTTP 404). The pin is authoritative: when a pin
            # is set, the daemon is by definition not on localhost.
            app.daemon_on_localhost = False
            flow = SessionFlow(host=host, base_url=base_url)
            try:
                flow.prepare()
                flow.wait_for_producer()
            except SessionFlowError as exc:
                print(f"phase1 session aborted: {exc}")
                sys.exit(1)
            app.media_backend = flow.media_backend
            try:
                app.wrapped_run(host=host, port=port)
            finally:
                flow.shutdown()
        else:
            app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()
