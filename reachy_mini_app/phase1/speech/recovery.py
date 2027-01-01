"""Bounded off-thread recovery for a silent/dead phase1 mic media session.

Wave 2 lifecycle: detect silence (time-based, on the AudioPump drain thread) ->
drop the media half -> re-warm via the daemon -> refresh the media handle via the
SDK's live-client primitive -> bump a monotonic `generation` so failure latches
re-arm. The ReachyMini *client* is never constructed, closed, or swapped:
media-half only, mirroring HeldMediaClient's single-bit politeness rule
(release only what we took) and SessionFlow's acquired/released discipline.

Observation/proposal-only: this module imports no motion or daemon-control
surface. It only talks to the app's owned MediaManager-like handle and the
daemon's media HTTP endpoints (all URLs derive from the flow base_url).
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Any, Callable

from reachy.behavior.audio_pump import AudioPump

from reachy_mini_app.phase1.session import _http_json
from reachy_mini_app.phase1.speech.mic_capture import (
    MEDIA_DROPPED,
    MEDIA_RECOVERED,
    MEDIA_STALE_DETECTED,
    RECOVERY_FAILED,
    AudioPumpMediaAdapter,
    MicCaptureProducer,
    PumpMicSource,
)

LOG = logging.getLogger(__name__)

#: Seconds of silence before the staleness predicate fires. Covers both
#: "went silent after a burst" and "never came up". Injectable for tests.
DEFAULT_STALE_AFTER_S = 15.0
#: Startup grace (seconds) before staleness is armed, so cold startup is not
#: mistaken for a dead session. Injectable for tests.
DEFAULT_GRACE_S = 30.0
#: Backoff between recovery attempts (HeldMediaClient.DEFAULT_RETRY_BACKOFF).
DEFAULT_BACKOFF_S = 5.0
#: Bound on re-acquire retries within a single recovery attempt.
DEFAULT_MAX_ATTEMPTS = 5
#: Supervisor loop beat (interruptible by close()).
DEFAULT_BEAT_S = 1.0
#: Inter-cycle cooldown: base wait (seconds) after a re-warm cycle that did
#: not restore audio, doubled per consecutive failed cycle, capped.
#: Base ~30 s, cap ~5 min. Injectable for tests.
DEFAULT_COOLDOWN_BASE_S = 30.0
DEFAULT_COOLDOWN_MAX_S = 300.0

#: Recovery states, surfaced on /phase1/status.
IDLE = "idle"
DETECTING = "detecting"
DROPPING = "dropping"
REWARMING = "re-warming"
RECOVERED = "recovered"
FAILED = "failed"

_RECOVERY_STATES = (IDLE, DETECTING, DROPPING, REWARMING, RECOVERED, FAILED)
_RECOVERY_OUTCOME_NAMES = (MEDIA_STALE_DETECTED, MEDIA_DROPPED, MEDIA_RECOVERED, RECOVERY_FAILED)


def _default_media_status(base_url: str) -> dict:
    """GET /api/media/status (READ-ONLY) — mirrors session.py's acquire gate."""
    return _http_json(f"{base_url}/api/media/status")


class MicRecoverySupervisor:
    """Bounded recovery loop for the mic media half.

    Threading contract (HeldMediaClient-style):
      * The staleness flag (``adapter.last_audio_t``) is written ONLY by the
        AudioPump drain thread — the sole caller of ``media.get_audio_sample()``
        via the adapter. It never does recovery work inline.
      * Recovery runs on this supervisor's off-thread thread. It stops the drain
        thread (closes the pump) BEFORE touching the media half, so it never
        races the pump's audio() read, and it releases daemon media when the
        acquired-ledger says this session took it OR when our own client holds
        the media (construct_direct single-consumer hold) -- never when the
        client is absent. An escalating inter-cycle cooldown (see
        _cooldown_seconds) gates the wait BETWEEN re-warm cycles that did not
        restore audio, reset when a non-empty read arrives.
    """

    def __init__(
        self,
        *,
        adapter: AudioPumpMediaAdapter,
        pump: AudioPump,
        source: PumpMicSource,
        producer: MicCaptureProducer,
        reachy_mini: Any,
        base_url: str | None,
        media_acquired: bool,
        media_status: Callable[[str], dict] | None = None,
        wait_for_producer: Callable[[], bool] | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] | None = None,
        on_outcome: Callable[[str], None] | None = None,
        stale_after: float = DEFAULT_STALE_AFTER_S,
        grace: float = DEFAULT_GRACE_S,
        backoff: float = DEFAULT_BACKOFF_S,
        max_attempts: int = DEFAULT_MAX_ATTEMPTS,
        beat: float = DEFAULT_BEAT_S,
        cooldown_base: float = DEFAULT_COOLDOWN_BASE_S,
        cooldown_max: float = DEFAULT_COOLDOWN_MAX_S,
        start_t: float | None = None,
    ) -> None:
        self._adapter = adapter
        self._pump = pump
        self._source = source
        self._producer = producer
        self._reachy = reachy_mini
        self._base_url = base_url
        self._media_acquired = bool(media_acquired)
        self._media_status = media_status or _default_media_status
        self._wait_for_producer = wait_for_producer or (lambda: True)
        self._clock = clock
        self._sleep = sleep or (lambda s: None)
        self._on_outcome = on_outcome
        self._stale_after = float(stale_after)
        self._grace = float(grace)
        self._backoff = float(backoff)
        self._max_attempts = max(1, int(max_attempts))
        self._beat = max(0.0, float(beat))
        self._cooldown_base = float(cooldown_base)
        self._cooldown_max = float(cooldown_max)
        #: Consecutive re-warm cycles that did NOT restore audio; drives the
        #: escalating inter-cycle cooldown. Reset when audio arrives.
        self._cooldown_cycles = 0
        #: Monotonic time the last recovery attempt started (for cooldown math).
        self._last_attempt_t: float | None = None
        #: Last adapter.last_audio_t we observed, to detect a fresh non-empty
        #: read (audio arrived) and reset the cooldown escalation.
        self._last_seen_audio_t: float | None = None
        #: The monotonic time the current cooldown window expires (so we only
        #: record the cooldown sleep once per window).
        self._cooldown_until: float | None = None
        self._start_t = self._clock() if start_t is None else float(start_t)

        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()
        self._state = IDLE
        self._generation = 0
        self._last_outcome: str | None = None
        self._counts = {name: 0 for name in _RECOVERY_OUTCOME_NAMES}
        self._attempts = 0
        #: Whether this cycle performed the release (set per attempt in
        #: _attempt). Distinguishes "we just let go" (foreign contention if
        #: the daemon still reports held) from "already released" (our own
        #: half-state hold, safe to retry).
        self._just_released = False

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        """Spawn the bounded supervisor thread (daemon, interruptible beat)."""
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._loop, name="mic-recovery-supervisor", daemon=True
        )
        self._thread.start()

    def close(self, timeout: float = 5.0) -> None:
        """Bounded stop: signal the loop and join with a timeout."""
        self._stop.set()
        thread = self._thread
        if thread is not None:
            thread.join(timeout=timeout)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            self._stop.wait(self._beat)
            if self._stop.is_set():
                break
            try:
                self._tick()
            except Exception:  # the supervisor must outlive any one tick
                LOG.warning("mic recovery supervisor tick raised", exc_info=True)

    # -- detection ----------------------------------------------------------

    def _tick(self) -> None:
        """One supervision check: arm after grace, act on staleness."""
        now = self._clock()
        producer_running = getattr(self._producer, "_thread", None) is not None
        if not producer_running:
            self._state = IDLE
            return
        if (now - self._start_t) < self._grace:
            # Cold startup is not "stale" (wave 1 drain may take a moment).
            self._state = IDLE
            return
        # A non-empty read (audio actually arriving, stamped by the adapter on
        # the drain thread) resets the cooldown escalation so a recovered
        # pipeline is not penalized for staleness that follows a true recovery.
        last = self._adapter.last_audio_t
        if last is not None and last != self._last_seen_audio_t:
            self._cooldown_cycles = 0
            self._last_seen_audio_t = last
        self._state = DETECTING
        if self._is_stale(now):
            self._attempt_if_stale(now)

    def _is_stale(self, now: float) -> bool:
        last = self._adapter.last_audio_t
        if last is None:
            # Never came up: no sample has ever been read.
            return True
        return (now - last) > self._stale_after

    # -- recovery attempt ---------------------------------------------------

    def _attempt(self, now: float) -> None:
        self._attempts += 1
        self._last_attempt_t = now
        self._state = DROPPING
        self._record(MEDIA_STALE_DETECTED)
        # Did WE perform the release in this cycle? Reset each attempt.
        self._just_released = False

        # Stop the drain thread (the reader) before touching the media half.
        self._close_old_pump()

        # Stop recording on the current media handle.
        self._stop_recording()

        # Release daemon media iff this session owns it: either the acquired
        # ledger says we took it (wave 2 acquire path), or our own client holds
        # the media (construct_direct: the daemon's released:false reflects OUR
        # hold in the single-consumer model). The client-hold check is what
        # distinguishes our hold from a FOREIGN consumer's subsystem, which we
        # must never release. Never release when the client is absent/closed
        # (media None) -- degrade to the named FAILED path as today.
        if self._media_acquired or self._our_client_holds_media():
            self._release_daemon_media()
            self._record(MEDIA_DROPPED)
            self._just_released = True

        self._state = REWARMING
        # Re-acquire via the daemon (bounded, fail-open on no-information,
        # fail-closed on contention) and refresh the media handle.
        if not self._reacquire_via_daemon():
            self._cooldown_cycles += 1  # this cycle did not restore audio
            self._state = FAILED
            self._record(RECOVERY_FAILED)
            return

        # Wait for the daemon's reachymini media producer to register (reuse
        # session.py's producer-readiness discipline) before rebuilding.
        if not self._wait_for_producer():
            self._cooldown_cycles += 1  # this cycle did not restore audio
            self._state = FAILED
            self._record(RECOVERY_FAILED)
            return

        # Rebuild pump+source over the freshly re-warmed handle and swap into
        # the producer; the old pump is closed by swap_source, not leaked.
        self._rebuild_and_swap()

        # Bump generation: a new media handle is a new episode, so failure
        # latches keyed on the previous generation re-arm.
        self._generation += 1
        self._adapter.reset_staleness()
        self._cooldown_cycles = 0  # audio is back: reset the cooldown escalation
        self._state = RECOVERED
        self._record(MEDIA_RECOVERED)

    def _our_client_holds_media(self) -> bool:
        """True when our own client holds the media subsystem.

        Single-consumer model: the app is the sole media consumer by
        construction, so ``media is not None`` and ``media_released is False``
        means WE hold the daemon's media (e.g. construct_direct, where the
        daemon auto-brought media up at boot and our client is holding it).
        That is distinct from a FOREIGN consumer holding it, in which case our
        client would be throttled at construction and we must not release it.
        Returns False when the client is absent/closed (``media None``) -- we
        never release a handle we do not hold.
        """
        media = getattr(self._reachy, "media", None)
        if media is None:
            return False
        return not getattr(self._reachy, "media_released", False)

    def _cooldown_seconds(self) -> float:
        """Inter-cycle cooldown: base doubled per consecutive no-audio cycle,
        capped at the max. Zero when no consecutive failed cycle."""
        if self._cooldown_cycles <= 0:
            return 0.0
        return min(self._cooldown_base * (2.0 ** (self._cooldown_cycles - 1)), self._cooldown_max)

    def _attempt_if_stale(self, now: float) -> None:
        """Run one recovery attempt if the inter-cycle cooldown has elapsed.

        The cooldown is the wait BETWEEN cycles: after a re-warm cycle that did
        not restore audio, the next attempt is deferred until the escalated
        cooldown (base * 2^(cycles-1), capped) has passed. In production the
        sleep is a no-op, so the deferral is clock-driven; in tests the sleep
        records the cooldown so it can be asserted.
        """
        cooldown = self._cooldown_seconds()
        if cooldown > 0 and self._last_attempt_t is not None:
            elapsed = now - self._last_attempt_t
            if elapsed < cooldown:
                # Still cooling down: defer this beat, wait the cooldown once.
                if self._cooldown_until is None or now >= self._cooldown_until:
                    self._sleep(cooldown)
                    self._cooldown_until = now + cooldown
                return
        self._cooldown_until = None
        self._attempt(now)

    def _close_old_pump(self) -> None:
        close = getattr(self._source, "close", None)
        if close is not None:
            try:
                close()
            except Exception:  # a source close must never wedge recovery
                LOG.warning("recovery: old mic source close raised; ignoring")

    def _stop_recording(self) -> None:
        media = getattr(self._reachy, "media", None)
        if media is None:
            return
        stop = getattr(media, "stop_recording", None)
        if stop is not None:
            try:
                stop()
            except Exception:  # teardown must never raise
                LOG.warning("recovery: stop_recording raised; ignoring")

    def _release_daemon_media(self) -> None:
        """POST /api/media/release via the SDK, only because we acquired it."""
        release = getattr(self._reachy, "release_media", None)
        if release is None:
            return
        try:
            release()
        except Exception:  # teardown must never raise
            LOG.warning("recovery: media release raised; ignoring", exc_info=True)

    def _is_contended(self) -> bool:
        """Whether another consumer holds the daemon's media subsystem.

        Fail-OPEN on absence of information (unreachable/unparseable status);
        fail-CLOSED on the definitive negative (``released`` is false) --
        UNLESS that negative is our own half-state hold.

        Single-consumer rationale: the app is the only media consumer by
        construction, so the combination "daemon reports ``released:false``
        (it holds/re-acquired the media) AND our client still flags
        ``media_released`` True with a live handle" means WE hold the daemon's
        media -- e.g. a failed re-acquire left the daemon re-acquired while
        our client's release flag stayed stuck. That is not foreign
        contention, and the re-acquire retry must be allowed to run. A
        foreign consumer, by contrast, would leave our client without a live
        hold (media None or media_released False), and we fail-closed there.
        """
        try:
            status = self._media_status(self._base_url)
        except Exception:
            return False  # no information -> behave as if uncontended
        if not isinstance(status, dict):
            return False
        if status.get("released") is not False:
            return False  # daemon released it (or unknown) -> not contended
        # Daemon holds the media (released:false). Is it our own half-state
        # hold, or a foreign consumer's?
        media = getattr(self._reachy, "media", None)
        our_half_state = (
            media is not None
            and getattr(self._reachy, "media_released", False) is True
            and not self._just_released  # we did not just let go; the flag was
            # already stuck from a failed re-acquire => our own hold
        )
        if our_half_state:
            return False  # our own hold -> not contended, let the retry run
        return True  # we just released and it's still held (foreign), or a
        # foreign consumer holds it -> fail-closed

    def _acquire_and_refresh(self) -> bool:
        """client.acquire_media(): re-acquire via the daemon + refresh handle.

        The SDK's acquire_media() is a no-op unless ``media_released`` (set by
        our release_media()), so this only re-creates the media manager after a
        release we performed. Returns False when there is nothing to refresh.

        The SDK's acquire_media() can return normally WITHOUT completing the
        rebuild (``if not self.client.acquire_media(): return`` leaves
        ``_media_released`` True when the daemon reports a failed acquire), so
        a non-raise is not enough: we verify the rebuild actually completed by
        checking ``media_released`` is False afterwards, and return False on a
        false success.

        Producer-not-ready race (wave 2.7): after a release the daemon's
        reachymini producer re-registers asynchronously, so the first acquire()
        can raise KeyError "Producer ... not found." before the app's own
        _wait_for_producer ever runs. On that KeyError we wait for the producer
        and retry acquire() exactly once, then fall through to the normal
        rebuild-completed check. Any other exception, a False wait_for_producer,
        or a raising retry fails the cycle as today (return False) — no crash,
        no nested loop, no infinite retry.
        """
        if not getattr(self._reachy, "media_released", False):
            return False  # we did not release it; handle not ours to refresh
        acquire = getattr(self._reachy, "acquire_media", None)
        if acquire is None:
            return False
        try:
            acquire()
        except KeyError:
            # Producer-not-ready race (wave 2.7): after a release the daemon's
            # reachymini producer re-registers asynchronously, so the first
            # acquire() can raise KeyError "Producer ... not found." before the
            # app's own _wait_for_producer ever runs. Wait for the producer,
            # then retry acquire() ONCE (the SDK rebuild is idempotent: a failed
            # _configure_mediamanager leaves _media_released True, so the retry
            # re-runs the rebuild safely).
            if not self._wait_for_producer():
                LOG.warning(
                    "media re-acquire: producer not ready; wait_for_producer returned False",
                    exc_info=True,
                )
                return False
            try:
                acquire()
            except Exception:
                LOG.warning("media re-acquire retry raised; treating as unavailable", exc_info=True)
                return False
        except Exception:
            LOG.warning("media re-acquire raised; treating as unavailable", exc_info=True)
            return False
        if getattr(self._reachy, "media_released", False):
            # SDK returned without completing the rebuild: false success, dead
            # manager. Do not report success.
            LOG.warning("media re-acquire did not complete rebuild; treating as unavailable")
            return False
        return True

    def _reacquire_via_daemon(self) -> bool:
        """Bounded re-acquire with fail-open/fail-closed and backoff."""
        for _ in range(self._max_attempts):
            if self._stop.is_set():
                return False
            if self._is_contended():
                # Fail-closed: another consumer holds the subsystem; defer.
                self._sleep(self._backoff)
                continue
            if self._acquire_and_refresh():
                return True  # fail-open path succeeded; handle refreshed
            self._sleep(self._backoff)
        return False

    def _rebuild_and_swap(self) -> None:
        media = getattr(self._reachy, "media", None)
        new_adapter = AudioPumpMediaAdapter(media, clock=self._clock)
        new_pump = AudioPump(new_adapter)
        new_pump.start()
        new_source = PumpMicSource(new_pump, new_adapter)
        self._producer.swap_source(new_source)
        self._pump = new_pump
        self._source = new_source
        self._adapter = new_adapter

    # -- outcomes / status --------------------------------------------------

    def _record(self, outcome_name: str) -> None:
        with self._lock:
            self._last_outcome = outcome_name
            self._counts[outcome_name] = self._counts.get(outcome_name, 0) + 1
        if self._on_outcome is not None:
            try:
                self._on_outcome(outcome_name)
            except Exception:  # an outcome callback must never crash recovery
                LOG.warning("recovery: outcome callback raised; ignoring")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return {
                "recovery_state": self._state,
                "media_generation": self._generation,
                "last_recovery_outcome": self._last_outcome,
                "recovery_counts": dict(self._counts),
                "attempts": self._attempts,
                "recovery_cooldown_cycles": self._cooldown_cycles,
                "recovery_cooldown_s": self._cooldown_seconds(),
            }

    @property
    def generation(self) -> int:
        return self._generation


__all__ = [
    "DEFAULT_BACKOFF_S",
    "DEFAULT_BEAT_S",
    "DEFAULT_GRACE_S",
    "DEFAULT_MAX_ATTEMPTS",
    "DEFAULT_STALE_AFTER_S",
    "FAILED",
    "IDLE",
    "RECOVERED",
    "REWARMING",
    "DETECTING",
    "DROPPING",
    "MicRecoverySupervisor",
]
