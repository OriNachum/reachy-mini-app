import logging
import os
import sys
import threading
import time
from typing import Any, Callable

import numpy as np
from pydantic import BaseModel
from reachy.behavior.audio_pump import AudioPump
from reachy_mini import ReachyMini, ReachyMiniApp
from reachy_mini.utils import create_head_pose

from reachy_mini_app.media_override import install_media_override
from reachy_mini_app.phase1.config import (
    DEFAULT_AUDIO_SAMPLE_HZ,
)
from reachy_mini_app.phase1.config import resolve as resolve_phase1_config
from reachy_mini_app.phase1.features import (
    DEMO_ANTENNA_CAP_DEG,
    DEMO_YAW_CAP_DEG,
    clamp_amplitude,
    motion_posture,
    resolve_features,
)
from reachy_mini_app.phase1.hats.config_loader import HatConfigError, HatConfigLoader
from reachy_mini_app.phase1.motion.executor import DaemonMotionTransport, MotionExecutor
from reachy_mini_app.phase1.pipeline import SpoolPipeline
from reachy_mini_app.phase1.session import (
    DEFAULT_SIGNALLING_PORT,
    SessionFlow,
    SessionFlowError,
    _default_producer_ready,
    parse_host_pin,
)
from reachy_mini_app.phase1.speech.duplex_out import DuplexAudioOut
from reachy_mini_app.phase1.speech.echo_guard import EchoGuard
from reachy_mini_app.phase1.speech.mic_capture import (
    REALTIME_INPUT_SAMPLE_RATE,
    AudioPumpMediaAdapter,
    MicCaptureProducer,
    PumpMicSource,
)
from reachy_mini_app.phase1.speech.mic_source import resolve_mic_source
from reachy_mini_app.phase1.speech.realtime_client import (
    RealtimeClient,
    RealtimeConnectionError,
)
from reachy_mini_app.phase1.speech.recovery import IDLE, MicRecoverySupervisor
from reachy_mini_app.phase1.speech.speech_trigger import (
    SpeechTrigger,
)
from reachy_mini_app.phase1.speech.voice_out import VoiceOut
from reachy_mini_app.phase1.spool.proposer import GatewayProposer
from reachy_mini_app.phase1.vision import (
    DEFAULT_SAMPLE_HZ,
    SdkFrameSource,
    VisionClient,
    VisionWorker,
)

LOG = logging.getLogger(__name__)

# Scaffold demo amplitudes as shipped (pre-cap). When demo_motion is on the
# loop clamps them to the standing motion cap (features.DEMO_*_CAP_DEG).
SCAFFOLD_YAW_AMPLITUDE_DEG = 30.0
SCAFFOLD_ANTENNA_AMPLITUDE_DEG = 25.0

#: Bound on the transcript text exposed in the /phase1/status "audio" block.
#: The trigger already holds the full text; the status block surfaces a
#: truncated copy so an unbounded transcript cannot bloat the endpoint.
LAST_TRANSCRIPT_MAX_CHARS = 200


def register_phase1_routes(
    settings_app,
    cfg,
    pipeline_factory=None,
    features=None,
    vision_snapshot=None,
    audio_snapshot=None,
    reaction_snapshot=None,
):
    """Wire the phase1 spool pipeline onto the settings app (B5).

    ``audio_snapshot`` is an optional callable ``() -> dict | None`` that
    returns the audio status block (built from the started producer/trigger,
    or a disabled block when audio_in is off). When provided, GET /phase1/status
    also carries an "audio" block
    ``{enabled, mic_source, sample_hz, last_outcome, last_failure?, proposals_written}``
    — values only, no key, no IP-bearing URLs.

    ``reaction_snapshot`` is an optional callable ``() -> dict | None`` that
    returns the reaction status block (built from the started MotionExecutor,
    duplex audio-out, and echo guard, or a disabled block when reaction is
    off). When provided, GET /phase1/status also carries a "reaction" block
    ``{enabled, last_move, last_outcome, idle_running, failure_count}`` —
    values only, no key, no IP-bearing URLs.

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

    ``vision_snapshot`` is an optional callable ``() -> dict | None`` that
    returns the vision status block (built from the started VisionWorker, or
    a disabled block when vision is off). When provided, GET /phase1/status
    also carries a "vision" block
    ``{enabled, backend_set, sample_hz, last_outcome, last_failure?,
    last_text?, observations_count}`` — values only, no key, no URLs with
    IPs. ``last_text`` is the scene description from the most recent
    successful sample (bounded to TEXT_MAX), so an operator can see what the
    robot last described, not just the outcome label.

    GET /phase1/status also carries a "hat" block on BOTH shapes: the active
    NFC hat config loaded from PHASE1_HAT_DIR/PHASE1_HAT_TAG (including its
    explicit decider_domain — the hat→proposer seam of §10 R-LORA), degrading
    by name on a HatConfigError, or {"hat": "not configured"} when unset.
    """
    factory = pipeline_factory if pipeline_factory is not None else SpoolPipeline
    if features is None:
        features = resolve_features()

    def vision_block() -> dict | None:
        block = vision_snapshot() if vision_snapshot is not None else None
        return block if block is not None else _disabled_vision_block()

    def audio_block() -> dict | None:
        block = audio_snapshot() if audio_snapshot is not None else None
        return block if block is not None else _disabled_audio_block()

    def reaction_block() -> dict | None:
        block = reaction_snapshot() if reaction_snapshot is not None else None
        return block if block is not None else _disabled_reaction_block()

    if cfg.spool_dir:
        pipeline = factory(cfg)
        pipeline.start()

        class MuteState(BaseModel):
            muted: bool = True

        @settings_app.get("/phase1/status")
        def phase1_status():
            return {
                **pipeline.state(),
                "features": features.state(),
                "vision": vision_block(),
                "audio": audio_block(),
                "reaction": reaction_block(),
                "hat": _hat_block(cfg),
            }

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
        return {
            "phase1": "not configured",
            "features": features.state(),
            "vision": vision_block(),
            "audio": audio_block(),
            "reaction": reaction_block(),
            "hat": _hat_block(cfg),
        }

    @settings_app.post("/phase1/mute")
    def phase1_mute_unconfigured():
        return {"phase1": "not configured"}

    return None


def _disabled_vision_block() -> dict[str, Any]:
    """Vision status block when the feature is off / not started."""
    return {
        "enabled": False,
        "backend_set": False,
        "sample_hz": DEFAULT_SAMPLE_HZ,
        "last_outcome": None,
        "last_failure": None,
        "last_text": None,
        "observations_count": 0,
    }


def _disabled_audio_block() -> dict[str, Any]:
    """Audio status block when the feature is off / not started."""
    return {
        "enabled": False,
        "mic_source": "none",
        "sample_hz": DEFAULT_AUDIO_SAMPLE_HZ,
        "last_outcome": None,
        "last_failure": None,
        "last_failure_detail": None,
        "last_audio_peak": 0.0,
        "proposals_written": 0,
    }


def _disabled_reaction_block() -> dict[str, Any]:
    """Reaction status block when the feature is off / not started.

    Shape per brief §6: {enabled, last_reply_text, last_reply_latency_s,
    last_move, last_outcome, last_reaction_ts, named_drops}. last_transcript
    deliberately lives in the audio block (wave 2.7) and is NOT duplicated
    here.
    """
    return {
        "enabled": False,
        "last_reply_text": None,
        "last_reply_latency_s": None,
        "last_move": None,
        "last_outcome": None,
        "last_reaction_ts": None,
        "named_drops": 0,
    }


def _reaction_block(
    executor_snapshot: Callable[[], dict[str, Any] | None] | None,
    duplex_snapshot: Callable[[], dict[str, Any] | None] | None,
    echo_snapshot: Callable[[], dict[str, Any] | None] | None,
    clock: Callable[[], float] = time.monotonic,
) -> dict[str, Any]:
    """Build the /phase1/status "reaction" block from the component snapshots.

    Combines the MotionExecutor (last_move, last_outcome, named drops) and
    the DuplexAudioOut (last_reply_text, last_reply_latency_s, named drops)
    into the brief §6 shape:
    {enabled, last_reply_text, last_reply_latency_s, last_move, last_outcome,
    last_reaction_ts, named_drops}.
    last_transcript stays in the audio block (wave 2.7) and is not repeated.
    """
    if executor_snapshot is None and duplex_snapshot is None:
        return _disabled_reaction_block()
    es = executor_snapshot() if executor_snapshot is not None else {}
    ds = duplex_snapshot() if duplex_snapshot is not None else {}
    echo = echo_snapshot() if echo_snapshot is not None else {}
    # Coerce None returns: the call site passes lambdas that return None when
    # the feature is OFF (executor/duplex_out/echo_guard are all None). Without
    # this, es.get() / ds.get() would AttributeError on None and 500 every
    # /phase1/status request (Finding 6).
    es = es or {}
    ds = ds or {}
    echo = echo or {}
    # All three returned empty: feature is OFF (call site used inner lambdas
    # returning None). Surface the disabled block cleanly.
    if not es and not ds:
        return _disabled_reaction_block()
    named_drops = es.get("failure_count", 0) + ds.get("failure_count", 0)
    return {
        "enabled": True,
        "last_reply_text": ds.get("last_reply_text"),
        "last_reply_latency_s": ds.get("last_reply_latency_s"),
        "last_move": es.get("last_move"),
        "last_outcome": es.get("last_outcome") or ds.get("last_outcome"),
        "last_reaction_ts": clock(),
        "named_drops": named_drops,
    }


def _tee_event_source(
    primary: Callable[[float | None], Any | None],
    secondary: Any,
) -> Callable[[float | None], Any | None]:
    """Wrap an event source so every non-None event is also fed to secondary.

    Used to fan the shared duplex recv stream to both the trigger and the
    duplex audio-out consumer without creating a second WebSocket session.
    """

    def _tee(timeout: float | None = 0.2) -> Any | None:
        event = primary(timeout)
        if event is not None and secondary is not None:
            try:
                secondary.on_event(event)
            except Exception:  # nosec B110 - never crash the trigger loop
                LOG.warning("duplex tee: on_event raised", exc_info=True)
        return event

    return _tee


def _start_reaction_wave(
    phase1_cfg,
    features,
) -> tuple[Any, Any, Any, Any]:
    """Start the reaction wave: MotionExecutor + duplex audio-out + echo guard.

    When reaction is ON and a daemon URL is available: build the executor
    (DaemonMotionTransport over robot_daemon_url), the voice-out
    (DaemonHttpSoundBackend), the duplex audio-out consumer, and the echo
    guard. The executor's idle loop is started (constant moving).

    Returns (executor, voice_out, duplex_out, echo_guard), each None when
    reaction is off or no daemon URL is configured.
    """
    if not features.reaction:
        return None, None, None, None
    daemon_url = phase1_cfg.robot_daemon_url
    if daemon_url is None:
        return None, None, None, None
    transport = DaemonMotionTransport(daemon_url)
    executor = MotionExecutor(transport)
    voice_out = VoiceOut(phase1_cfg, daemon_url=daemon_url)
    echo_guard = EchoGuard()
    duplex_out = DuplexAudioOut(voice_out, echo_guard=echo_guard)
    executor.start_idle()
    return executor, voice_out, duplex_out, echo_guard


def _shared_realtime(phase1_cfg, ws_factory=None, duplex=False):
    """Build ``(send, recv)`` sharing ONE lazily-connected RealtimeClient.

    The gateway transcribes audio sent on a SINGLE WS session, so the
    producer's sink and the trigger's event source MUST share one client:
    separate clients are separate sessions, and the trigger would never see
    the producer's transcription events. Returns ``(None, _none)`` when no
    realtime URL is configured — capture-only / mute: nothing to send to,
    nothing to receive (the named-unavailable path).

    When ``duplex`` is True, the client arms ``response.create`` at connect
    so the server emits ``response.audio.delta`` / ``response.text.done`` /
    ``response.done`` events (D3 duplex contract). The recv stream carries
    those events to whichever consumer reads them (trigger and/or duplex
    audio-out via a tee wrapper).

    Lifecycle + error semantics (deliberately asymmetric, storm-safe):

    - ``recv(timeout)`` DRIVES the connect: it lazily creates + connects the
      shared client (lock-guarded, once), then reads one event. An idle
      transport ``TimeoutError`` ("no event yet") returns None WITHOUT
      resetting the session, so the trigger keeps the SAME client across
      silent ticks and the connect is retried at the trigger's own bounded
      rate only on genuine errors (no busy retry storm). Genuine connection
      errors still reset the client (close + clear) and return None.
    - ``send(pcm)`` is PASSIVE: it uses the already-connected client and raises
      a NAMED RealtimeConnectionError when none is connected yet — the producer
      records that as ``SINK_FAILURE`` (no crash, no retry storm). send never
      triggers a connect, so a dead gateway cannot cause send-side connect
      storms; only recv reconnects, at the trigger rate.

    ``ws_factory`` is a test seam (an injected fake transport); production
    uses the default websocket factory.
    """
    if phase1_cfg.realtime_url is None:
        return None, lambda: None
    state: dict = {"ws": None}
    lock = threading.Lock()

    def _connect():
        with lock:
            if state["ws"] is None:
                client = RealtimeClient(phase1_cfg, duplex=duplex, ws_factory=ws_factory)
                client.connect()
                state["ws"] = client
            return state["ws"]

    def _reset():
        with lock:
            client = state["ws"]
            state["ws"] = None
            if client is not None:
                try:
                    client.close()
                except Exception:  # nosec B110
                    pass

    def send(pcm: bytes) -> None:
        with lock:
            client = state["ws"]
        if client is None:
            # recv drives the connect; until then a send is a NAMED failure
            # (the producer records SINK_FAILURE — never a crash, never a storm).
            raise RealtimeConnectionError("realtime client not connected yet")
        client.send_utterance(pcm)  # raises -> producer records SINK_FAILURE

    def recv(timeout: float | None = 0.2):
        try:
            return _connect().recv_event(timeout=timeout)
        except TimeoutError:
            # idle poll: "no event yet" — return None WITHOUT resetting the
            # session so the trigger's next tick reuses the SAME client.
            return None
        except Exception:
            _reset()
            return None

    return send, recv


def _start_audio_wave(
    phase1_cfg,
    features,
    reachy_mini,
    ws_factory=None,
    *,
    media_acquired: bool = False,
    base_url: str | None = None,
    send: Callable[[bytes], None] | None = None,
    recv: Callable[[float | None], Any | None] | None = None,
    echo_guard: Any = None,
    duplex_out: Any = None,
):
    """Start the mic-capture producer + speech trigger when audio_in is ON.

    Observation/proposal-only: no motion surface. Returns (producer, trigger,
    mic_source, failure). When audio_in is ON but no usable mic source exists
    (mic source "none" or "local", unknown mode, or sdk mode without an owned
    media backend), surfaces the named failure audio_unsupported and starts
    nothing.

    The producer's sink and the trigger's event source share ONE gateway
    client (``_shared_realtime``): mic -> send_utterance -> gateway ->
    transcription event -> trigger -> request_decision -> write_proposal (a
    dry-run proposal; pipeline.execute() always raises). ``ws_factory`` is a
    test seam (injected fake transport); production uses the default factory.

    ``send``/``recv`` are optional: when both are provided (e.g. shared with
    the reaction wave's duplex client) they are used as-is; otherwise a new
    shared pair is built via ``_shared_realtime``.

    ``echo_guard`` is optional: when provided (from the reaction wave), the
    trigger checks ``is_suppressed()`` before initiating any reaction, so the
    robot never reacts to its own echoed voice (aec_mode: none).

    ``duplex_out`` is optional: when provided (from the reaction wave), the
    trigger calls ``mark_next_reply_suppressed()`` on it when a transcription
    lands inside the echo-guard window, so DuplexAudioOut skips playback of
    the reply generated from the robot's own echoed voice — breaking the
    self-conversation loop (aec_mode: none).

    ``media_acquired``/``base_url`` are the SessionFlow's acquired-ledger and
    flow base_url (wave 2): the recovery supervisor releases/re-acquires daemon
    media only when this session owns it, media-half only, never the client or
    the motion path.
    """
    if not features.audio_in:
        return None, None, "none", None
    try:
        mode = resolve_mic_source(phase1_cfg)
    except ValueError:
        return None, None, "none", "audio_unsupported"
    media = getattr(reachy_mini, "media", None)
    if mode == "sdk":
        # AudioPump continuous drain over the app's existing media manager
        # (the single owned MediaManager — no second ReachyMini client; the
        # SDK is single-consumer). The pump owns all audio acquisition on a
        # background daemon thread; the producer's sample() is a latch swap
        # of pump.take(), so the tick thread does zero audio I/O.
        adapter = AudioPumpMediaAdapter(media)
        pump = AudioPump(adapter)
        pump.start()
        source = PumpMicSource(pump, adapter)
    else:
        # "none" (mute) or "local" (not wired in this wave): not usable here.
        return None, None, mode, "audio_unsupported"
    if send is None or recv is None:
        send, recv = _shared_realtime(phase1_cfg, ws_factory=ws_factory)
    producer = MicCaptureProducer(
        mic_source=source,
        sink=send,
        sample_hz=phase1_cfg.audio_sample_hz,
        input_sample_rate=REALTIME_INPUT_SAMPLE_RATE,
    )
    producer.start()
    # Wave 2: bounded off-thread recovery supervisor watching the drain thread's
    # staleness flag. It drops the media half (stop_recording + release daemon
    # media only if this session acquired it), re-warms via the daemon
    # (fail-open on no-information, fail-closed on contention), waits for the
    # producer (session.py's producer-readiness discipline), refreshes the media
    # handle via client.acquire_media(), swaps the pump/source into the producer
    # (old pump closed, not leaked), and bumps generation so failure latches
    # re-arm. Media-half only: never constructs, closes, or swaps the client.
    recovery = MicRecoverySupervisor(
        adapter=adapter,
        pump=pump,
        source=source,
        producer=producer,
        reachy_mini=reachy_mini,
        base_url=base_url,
        media_acquired=media_acquired,
        wait_for_producer=lambda: _default_producer_ready(
            reachy_mini.host, DEFAULT_SIGNALLING_PORT
        ),
    )
    recovery.start()
    producer._recovery_supervisor = recovery
    proposer = GatewayProposer(phase1_cfg)
    trigger = SpeechTrigger(
        event_source=recv,
        proposer=proposer,
        echo_guard=echo_guard,
        duplex_out=duplex_out,
    )
    trigger.start()
    return producer, trigger, mode, None


def _hat_block(cfg) -> dict[str, Any]:
    """Build the /phase1/status "hat" block: the active NFC hat config.

    Loads the hat named by PHASE1_HAT_TAG from PHASE1_HAT_DIR (when both are
    set) and surfaces its explicit decider_domain — the hat→proposer seam
    (§10 R-LORA): the hat's decider domain, which the proposer layer threads
    into GatewayProposer's X-Lobes-Model header (seam function
    ``spool.proposer.proposer_for_hat``; covered by tests, not invoked here —
    the status route surfaces state, it does not build proposers). Degrades
    BY NAME: a HatConfigError never crashes the runtime; it surfaces as a
    named error block (mirroring the vision frame_source_unavailable pattern).
    Unconfigured (dir or tag unset) -> a named "not configured" block.
    """
    if not (cfg.hat_dir and cfg.hat_tag):
        return {"hat": "not configured"}
    try:
        hat_config = HatConfigLoader(cfg).load(cfg.hat_tag)
    except HatConfigError as exc:
        return {"hat": "error", "error": str(exc)}
    return {
        "hat": "active",
        "tag": hat_config["tag"],
        "decider_domain": hat_config["decider_domain"],
        "notes": hat_config["notes"],
    }


def _start_vision_worker(phase1_cfg, features, reachy_mini) -> VisionWorker | None:
    """Start a VisionWorker when vision is ON with a backend set.

    Observation-only: frames come from the app's media manager
    (SdkFrameSource over reachy_mini.media.get_frame_jpeg) when available,
    else a source that surfaces the named failure frame_source_unavailable.
    Returns the started worker, or None when vision is off/unconfigured.
    """
    if not (features.vision and phase1_cfg.vision_url):
        return None
    media = getattr(reachy_mini, "media", None)
    get_jpeg = getattr(media, "get_frame_jpeg", None) if media is not None else None
    frame_source = SdkFrameSource(get_jpeg)
    client = VisionClient(
        backend_url=phase1_cfg.vision_url,
        api_key_getter=lambda: phase1_cfg.realtime_api_key,
        timeout=phase1_cfg.vision_timeout,
    )
    worker = VisionWorker(frame_source=frame_source, client=client)
    worker.start()
    return worker


def _vision_block(worker: VisionWorker | None) -> dict[str, Any]:
    """Build the /phase1/status "vision" block from a worker (or None)."""
    if worker is None:
        return _disabled_vision_block()
    snap = worker.snapshot()
    return {
        "enabled": True,
        "backend_set": True,
        "sample_hz": snap["sample_hz"],
        "last_outcome": snap["last_outcome"],
        "last_failure": snap["last_failure"],
        "last_text": snap["last_text"],
        "observations_count": snap["observations_count"],
    }


def _audio_block(
    producer: MicCaptureProducer | None,
    trigger: SpeechTrigger | None,
    mic_source: str,
    failure: str | None,
) -> dict[str, Any]:
    """Build the /phase1/status "audio" block from the producer/trigger.

    Values only: no key, no IP-bearing URLs. When audio_in is off or not
    usable, returns the disabled block (with the named failure, if any).
    """
    if producer is None:
        return {
            "enabled": False,
            "mic_source": mic_source,
            "sample_hz": DEFAULT_AUDIO_SAMPLE_HZ,
            "last_outcome": None,
            "last_failure": failure,
            "last_failure_detail": None,
            "last_audio_peak": 0.0,
            "proposals_written": 0,
        }
    snap = producer.snapshot()
    trig = trigger.snapshot() if trigger is not None else {}
    block = {
        "enabled": True,
        "mic_source": mic_source,
        "sample_hz": snap.get("sample_hz", DEFAULT_AUDIO_SAMPLE_HZ),
        "last_outcome": snap.get("last_outcome"),
        "last_failure": snap.get("last_failure") or trig.get("last_failure") or failure,
        "last_failure_detail": snap.get("last_failure_detail"),
        "last_audio_peak": snap.get("last_audio_peak"),
        "proposals_written": trig.get("proposals_written", 0),
        "last_transcript": (
            (trig.get("last_transcript") or "")[:LAST_TRANSCRIPT_MAX_CHARS] or None
        ),
    }
    # Wave 2 recovery surface (media-half only). With audio_in off the producer
    # is None and the disabled block above is returned (no recovery keys);
    # when the wave is on, the supervisor's snapshot exposes the generation,
    # recovery state, and the last named recovery outcome.
    _recovery = getattr(producer, "_recovery_supervisor", None)
    if _recovery is not None:
        ss = _recovery.snapshot()
        block["media_generation"] = ss["media_generation"]
        block["recovery_state"] = ss["recovery_state"]
        block["last_recovery_outcome"] = ss["last_recovery_outcome"]
        block["recovery_cooldown_s"] = ss["recovery_cooldown_s"]
    else:
        # No recovery supervisor (audio on but not recovered): neutral defaults
        # keep the status block's shape stable.
        block["media_generation"] = 0
        block["recovery_state"] = IDLE
        block["last_recovery_outcome"] = None
        block["recovery_cooldown_s"] = 0.0
    return block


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
        # Reaction wave (default-OFF): MotionExecutor + duplex audio-out +
        # echo guard. Duplex arms response.create so response.audio.delta
        # events flow to the duplex consumer.
        duplex = features.reaction and phase1_cfg.robot_daemon_url is not None
        send, recv = _shared_realtime(phase1_cfg, duplex=duplex)
        executor, voice_out, duplex_out, echo_guard = _start_reaction_wave(phase1_cfg, features)
        # Tee the shared duplex recv to the duplex audio-out consumer so
        # response.audio.delta events are wrapped to WAV and played.
        if duplex_out is not None:
            recv = _tee_event_source(recv, duplex_out)
        # Vision consumer (observation-only, default-OFF): start the bounded
        # observation worker when vision is ON with a backend set, and surface
        # its status block on GET /phase1/status. No motion surface is touched.
        vision_worker = _start_vision_worker(phase1_cfg, features, reachy_mini)
        # Audio wave (V3, default-OFF): start the mic-capture producer and
        # speech→proposal trigger when audio_in is ON. Observation/proposal
        # only — no motion surface is touched. Shares the (possibly duplex)
        # send/recv pair with the reaction wave.
        audio_producer, audio_trigger, audio_mic_source, audio_failure = _start_audio_wave(
            phase1_cfg,
            features,
            reachy_mini,
            media_acquired=getattr(self, "_phase1_media_acquired", False),
            base_url=getattr(self, "_phase1_base_url", None),
            send=send,
            recv=recv,
            echo_guard=echo_guard,
            duplex_out=duplex_out,
        )
        pipeline = register_phase1_routes(
            self.settings_app,
            phase1_cfg,
            features=features,
            vision_snapshot=lambda: _vision_block(vision_worker),
            audio_snapshot=lambda: _audio_block(
                audio_producer, audio_trigger, audio_mic_source, audio_failure
            ),
            reaction_snapshot=lambda: _reaction_block(
                lambda: executor.snapshot() if executor is not None else None,
                lambda: duplex_out.snapshot() if duplex_out is not None else None,
                lambda: echo_guard.snapshot() if echo_guard is not None else None,
            ),
        )

        # Enable motors BEFORE commanding targets: enable_motors() pins all
        # targets to the present pose and flips torque on (reachy_mini.py:631),
        # so set_target afterwards drives the robot. Without this the loop's
        # set_target never moves it (motor_control_mode stays "disabled").
        #
        # Motion posture (features.motion_posture) decides motor authority:
        #   "demo" (demo_motion on) -> enable motors AND drive the trajectory
        #       loop below.
        #   "hold" (torque_hold on) -> enable motors to pin the present pose and
        #       hold torque, but command NO trajectory (the V2 handoff posture).
        #       The tick loop stays alive but idle.
        #   "idle" (neither on)     -> this app is not the motion authority; the
        #       deterministic engine remains so (the W1 supervised posture). ONE
        #       named warning at start, then idle.
        # demo_motion and torque_hold are mutually exclusive (resolve time), and
        # the trajectory loop below stays gated on demo_motion, so "hold" never
        # commands motion.
        demo_motion = features.demo_motion
        posture = motion_posture(features)
        if posture == "demo":
            reachy_mini.enable_motors()
        elif posture == "hold":
            # V2 handoff posture: energize motors to pin the present pose and
            # hold torque, but command NO trajectory. The handoff orchestrator
            # owns the torque hand-back (deterministic-engine restore) at
            # session end; this mode only holds. Motors stay enabled on
            # graceful exit (consistent with the demo posture — no
            # disable_motors() here; releasing torque is the orchestrator's
            # restore step, never this app's exit path).
            reachy_mini.enable_motors()
            LOG.info(
                "torque-hold posture: motors enabled at present pose, "
                "no trajectory commanded (handoff hold)"
            )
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
        # Stop the reaction executor's idle loop (bounded join; daemon thread).
        if executor is not None:
            executor.stop_idle(timeout=5.0)
        # Close the mic recovery supervisor (bounded join; daemon thread).
        _recovery = (
            getattr(audio_producer, "_recovery_supervisor", None)
            if audio_producer is not None
            else None
        )
        if _recovery is not None:
            _recovery.close()


def _configure_app_logging() -> None:
    """Make the app's own INFO records visible (§10 entry 64 follow-up).

    Called at startup only — not at import time (configuring logging on import
    is an anti-pattern for reusable code). The app logger had no explicit level,
    so its effective level was WARNING (inherited): every LOG.info(...) — the
    motion-posture / torque-hold lines included — was filtered at the logger and
    never reached the root handler, so only WARNING+ surfaced. The SDK sets its
    own logger to INFO for the same visibility (reachy_mini.py:148); match it.
    """
    LOG.setLevel(logging.INFO)


if __name__ == "__main__":
    _configure_app_logging()
    app = ReachyMiniApp()
    # Operator-approved (2026-12-29): app-level fix for the SDK's WebRTC
    # video pad routing — probe-confirmed root cause (§10 entry 58 gate).
    # Retains the vendor SDK; audio pads delegate to the untouched original
    # handler. See reachy_mini_app/media_override.py.
    install_media_override()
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
            # Wave 2: record the acquired-ledger and flow base_url so the audio
            # wave's recovery supervisor releases/re-acquires daemon media only
            # when this session owns it (media-half only).
            app._phase1_media_acquired = flow.acquired
            app._phase1_base_url = base_url
            try:
                app.wrapped_run(host=host, port=port)
            finally:
                flow.shutdown()
        else:
            app.wrapped_run()
    except KeyboardInterrupt:
        app.stop()
