"""Wave 2 mic-session recovery tests — mocks only, ZERO live calls.

Covers the time-based staleness detector (went-silent + never-up, armed only
after grace), the bounded off-thread supervisor (drop/re-acquire/wait/refresh/
swap/bump/generation latch), the acquired-ledger release gate, backoff
throttling, contention fail-closed, and the /phase1/status recovery surface.

No network, no daemon, no SDK construction: every seam is injected. The real
SDK's media re-warm surface (media_released / acquire_media / release_media)
is exercised through a stand-in, never constructed live.
"""

from __future__ import annotations

import threading
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np

from reachy_mini_app.main import _audio_block, _start_audio_wave
from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.features import Features
from reachy_mini_app.phase1.session import DEFAULT_SIGNALLING_PORT
from reachy_mini_app.phase1.speech import recovery as recovery_module
from reachy_mini_app.phase1.speech.mic_capture import (
    MEDIA_DROPPED,
    MEDIA_RECOVERED,
    MEDIA_STALE_DETECTED,
    RECOVERY_FAILED,
    AudioPumpMediaAdapter,
    MicCaptureProducer,
)
from reachy_mini_app.phase1.speech.recovery import (
    DEFAULT_BACKOFF_S,
    DEFAULT_GRACE_S,
    DEFAULT_STALE_AFTER_S,
    FAILED,
    IDLE,
    RECOVERED,
    MicRecoverySupervisor,
)

#: Defaults documented in the design contract (injectable for tests).
STALE_AFTER = DEFAULT_STALE_AFTER_S   # ~15 s
GRACE = DEFAULT_GRACE_S               # ~30 s
BACKOFF = DEFAULT_BACKOFF_S           # 5.0 s (HeldMediaClient.DEFAULT_RETRY_BACKOFF)


class FakeClock:
    """Controllable monotonic clock for deterministic time-based tests."""

    def __init__(self, t=0.0):
        self.t = float(t)

    def __call__(self):
        return self.t


class FakeMedia:
    """Fake SDK MediaManager-like handle: stop_recording + audio attribute."""

    def __init__(self, audio=True):
        self.stop_recording_called = False
        self.audio = audio

    def stop_recording(self):
        self.stop_recording_called = True


class FakeReachyMini:
    """Stand-in for the live ReachyMini client: media_released + the acquire/
    release primitives. Never constructs the SDK."""

    def __init__(self, media_released=False, acquire_media_sticky=False):
        self.media_released_flag = bool(media_released)
        self.media = FakeMedia()
        self.release_media_called = False
        self.acquire_media_called = False
        self.acquire_media_raise = None
        self.release_media_raise = None
        self.acquire_media_sticky = bool(acquire_media_sticky)
        self.host = "reachy-mini.local"
        self.port = 8000
        self.client = SimpleNamespace(host=self.host, port=self.port)

    @property
    def media_released(self):
        return self.media_released_flag

    def release_media(self):
        self.release_media_called = True
        self.media_released_flag = True
        if self.release_media_raise is not None:
            raise self.release_media_raise
        # The SDK closes the manager on release (audio backend goes away).
        self.media = FakeMedia(audio=False)

    def acquire_media(self):
        self.acquire_media_called = True
        if self.acquire_media_raise is not None:
            raise self.acquire_media_raise
        if not self.acquire_media_sticky:
            self.media_released_flag = False
        # The SDK re-creates the manager on acquire (refreshed media handle).
        self.media = FakeMedia()


class FakeAdapter:
    """Fake AudioPumpMediaAdapter exposing the staleness flag."""

    def __init__(self, last_audio_t=None):
        self.last_audio_t = last_audio_t
        self.reset_called = False

    def reset_staleness(self):
        self.reset_called = True
        self.last_audio_t = None


class FakePump:
    """Fake AudioPump: records start/close, no background thread."""

    def __init__(self):
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True


class FakeSource:
    """Fake PumpMicSource: close() closes the pump, recorded."""

    def __init__(self, pump, adapter):
        self.pump = pump
        self.adapter = adapter
        self.closed = False

    def close(self):
        self.closed = True
        self.pump.close()


class FakeProducer:
    """Fake MicCaptureProducer: producer_running (non-None _thread), records
    swap_source and closes the old source."""

    def __init__(self):
        self._thread = object()  # non-None => producer running
        self.swapped = None
        self.closed_old = []

    def swap_source(self, new_source):
        old = self.swapped
        self.swapped = new_source
        if old is not None:
            try:
                old.close()
            except Exception:
                pass
            self.closed_old.append(old)


#: Fakes used to patch the recovery module's rebuild classes so no real
#: AudioPump background thread is spawned during recovery-attempt tests.
class RebuildPump:
    def __init__(self, media):
        self.media = media
        self.started = False
        self.closed = False

    def start(self):
        self.started = True

    def close(self):
        self.closed = True


class RebuildAdapter:
    def __init__(self, media, clock=None):
        self.media = media
        self.clock = clock
        self.reset_called = False

    def reset_staleness(self):
        self.reset_called = True


class RebuildSource:
    def __init__(self, pump, adapter):
        self.pump = pump
        self.adapter = adapter
        self.closed = False

    def close(self):
        self.closed = True
        self.pump.close()


def _reachy(media_released=False, acquire_media_sticky=False):
    return FakeReachyMini(media_released=media_released, acquire_media_sticky=acquire_media_sticky)


def _make_supervisor(
    *,
    media_acquired=True,
    last_audio_t=None,
    clock_t=0.0,
    stale_after=STALE_AFTER,
    grace=GRACE,
    reachy_mini=None,
    backoff=BACKOFF,
    max_attempts=3,
    beat=0.05,
    media_status=None,
    wait_for_producer=True,
    on_outcome=None,
    start_t=0.0,
):
    # Test-land: the supervisor is constructed at t=0 (start_t) and the clock
    # is advanced independently (clock_t), so now - start_t measures real
    # elapsed time for the grace/staleness windows.
    clock = FakeClock(clock_t)
    adapter = FakeAdapter(last_audio_t)
    pump = FakePump()
    source = FakeSource(pump, adapter)
    producer = FakeProducer()
    reachy = reachy_mini if reachy_mini is not None else _reachy()
    sleeps = []
    outcomes = []

    def status(url):
        if media_status is None:
            return {"available": True, "released": True, "no_media": False}
        return media_status(url)

    sup = MicRecoverySupervisor(
        adapter=adapter,
        pump=pump,
        source=source,
        producer=producer,
        reachy_mini=reachy,
        base_url="http://reachy-mini.local:8000",
        media_acquired=media_acquired,
        media_status=status,
        wait_for_producer=(lambda: wait_for_producer)
        if not callable(wait_for_producer)
        else wait_for_producer,
        clock=clock,
        sleep=(lambda s: sleeps.append(s)),
        on_outcome=on_outcome or (lambda name: outcomes.append(name)),
        stale_after=stale_after,
        grace=grace,
        backoff=backoff,
        max_attempts=max_attempts,
        beat=beat,
        start_t=start_t,
    )
    sup._initial_pump = pump
    sup._initial_source = source
    sup._clock = clock  # expose so tests can advance time
    sup._sleeps = sleeps
    sup._outcomes = outcomes
    return sup


# Patch the rebuild classes so _rebuild_and_swap never spawns a real thread.
_REBUILD_PATCHES = mock.patch.multiple(
    recovery_module,
    AudioPumpMediaAdapter=RebuildAdapter,
    AudioPump=RebuildPump,
    PumpMicSource=RebuildSource,
)


class TestAdapterStalenessFlag(unittest.TestCase):
    """The drain thread stamps the last non-empty read; detection is time-based."""

    def test_adapter_stamps_last_non_empty_read(self):
        clock = FakeClock(123.0)
        media = mock.Mock()
        media.get_audio_sample.return_value = np.array([0.1, -0.2], dtype=np.float32)
        adapter = AudioPumpMediaAdapter(media, clock=clock)
        out = adapter.audio()
        self.assertIsNotNone(out)
        self.assertEqual(adapter.last_audio_t, 123.0)
        # The drain thread (the only caller of get_audio_sample) stamped it.

    def test_adapter_empty_sample_leaves_last_audio_t_none(self):
        clock = FakeClock(1.0)
        media = mock.Mock()
        media.get_audio_sample.return_value = None
        adapter = AudioPumpMediaAdapter(media, clock=clock)
        self.assertIsNone(adapter.audio())
        self.assertIsNone(adapter.last_audio_t)

    def test_adapter_reset_staleness(self):
        adapter = FakeAdapter(last_audio_t=99.0)
        adapter.reset_staleness()
        self.assertIsNone(adapter.last_audio_t)
        self.assertTrue(adapter.reset_called)


@_REBUILD_PATCHES
class TestDetectionArmedAfterGrace(unittest.TestCase):
    """Staleness is armed only after the startup grace."""

    def test_not_armed_before_grace_no_attempt(self):
        sup = _make_supervisor(clock_t=5.0, grace=GRACE, last_audio_t=None)
        sup._tick()
        self.assertEqual(sup._state, IDLE)
        self.assertFalse(sup._reachy.release_media_called)
        self.assertFalse(sup._reachy.acquire_media_called)

    def test_armed_after_grace(self):
        sup = _make_supervisor(clock_t=40.0, grace=GRACE, last_audio_t=None)
        sup._tick()
        # Armed after grace => the recovery attempt ran (release happened).
        self.assertTrue(sup._reachy.release_media_called)
        self.assertEqual(sup._state, RECOVERED)

    def test_went_silent_fires_after_stale_after(self):
        # Audio flowed (last read at t=10), then silence; arm after grace, fire
        # once stale_after has elapsed with no new sample.
        sup = _make_supervisor(
            clock_t=50.0,
            grace=GRACE,
            last_audio_t=10.0,  # burst ended at t=10; 40s of silence > 15s stale_after
        )
        sup._tick()
        self.assertEqual(sup._state, RECOVERED)
        self.assertTrue(sup._reachy.release_media_called)
        self.assertTrue(sup._reachy.acquire_media_called)
        self.assertEqual(sup.generation, 1)

    def test_never_up_fires_after_grace(self):
        # No sample ever arrived (last_audio_t None): stale as soon as armed.
        sup = _make_supervisor(
            clock_t=40.0, grace=GRACE, last_audio_t=None
        )
        sup._tick()
        self.assertEqual(sup._state, RECOVERED)
        self.assertEqual(sup.generation, 1)


@_REBUILD_PATCHES
class TestRecoveryAttempt(unittest.TestCase):
    """The supervisor drops, re-acquires, waits, refreshes, swaps, bumps."""

    def setUp(self):
        self.sup = _make_supervisor(media_acquired=True, clock_t=40.0, grace=1.0)

    def test_drop_release_only_when_acquired(self):
        self.sup._attempt(self.sup._clock())
        self.assertTrue(self.sup._reachy.release_media_called)
        self.assertIn(MEDIA_DROPPED, self.sup._outcomes)
        self.assertIn(MEDIA_STALE_DETECTED, self.sup._outcomes)
        self.assertIn(MEDIA_RECOVERED, self.sup._outcomes)
        self.assertNotIn(RECOVERY_FAILED, self.sup._outcomes)

    def test_no_release_when_not_acquired(self):
        # Not acquired AND our client does not hold the media (media None) ->
        # never release; cannot refresh a handle we never released -> FAILED.
        sup = _make_supervisor(media_acquired=False, clock_t=40.0, grace=1.0)
        sup._reachy.media = None
        sup._attempt(sup._clock())
        self.assertFalse(sup._reachy.release_media_called)
        self.assertIn(RECOVERY_FAILED, sup._outcomes)
        self.assertEqual(sup.generation, 0)
        self.assertEqual(sup._state, FAILED)

    def test_old_pump_closed_not_leaked(self):
        self.sup._attempt(self.sup._clock())
        # The initial (old) pump and source were closed by the drop step, not leaked.
        self.assertTrue(self.sup._initial_source.closed)
        self.assertTrue(self.sup._initial_pump.closed)
        # A fresh source was swapped into the producer.
        self.assertIsInstance(self.sup._producer.swapped, RebuildSource)

    def test_stop_recording_called_before_release(self):
        call_order = []

        def stop_recording():
            call_order.append("stop_recording")

        def release():
            call_order.append("release")

        self.sup._source = FakeSource(FakePump(), self.sup._adapter)
        self.sup._reachy.media.stop_recording = stop_recording
        self.sup._reachy.release_media = release
        self.sup._attempt(self.sup._clock())
        self.assertEqual(call_order, ["stop_recording", "release"])

    def test_generation_bumps_and_latch_rearms(self):
        sup = self.sup
        # First recovery.
        sup._attempt(sup._clock())
        gen_after_first = sup.generation
        self.assertEqual(gen_after_first, 1)
        # A consumer keyed its failure latch on generation 1.
        latched = gen_after_first
        # Second recovery (re-arm condition: generation changed).
        sup._attempt(sup._clock())
        self.assertEqual(sup.generation, 2)
        self.assertNotEqual(sup.generation, latched)  # latch re-arms on change

    def test_backoff_throttles_retries(self):
        # acquire_media raises => bounded retries with backoff between them.
        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            backoff=BACKOFF,
            max_attempts=3,
        )
        sup._reachy.acquire_media_raise = OSError("daemon down")
        sup._attempt(sup._clock())
        # 3 attempts, each followed by a backoff sleep.
        self.assertEqual(len(sup._sleeps), 3)
        self.assertTrue(all(s == BACKOFF for s in sup._sleeps))
        self.assertEqual(sup._state, FAILED)
        self.assertIn(RECOVERY_FAILED, sup._outcomes)
        self.assertEqual(sup.generation, 0)

    def test_contention_fail_closed_no_acquire(self):
        # Another consumer holds the daemon media (released=False): fail-closed,
        # do not acquire, do not refresh.
        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            media_status=lambda url: {"available": True, "released": False, "no_media": False},
        )
        sup._attempt(sup._clock())
        self.assertTrue(sup._reachy.release_media_called)  # we released ours
        self.assertFalse(sup._reachy.acquire_media_called)  # contended: no re-acquire
        self.assertEqual(sup._state, FAILED)
        self.assertIn(RECOVERY_FAILED, sup._outcomes)
        self.assertEqual(sup.generation, 0)

    def test_client_hold_release_then_reacquire_production_combination(self):
        # GIVEN: ledger False + our client holds media (media not None,
        # media_released False) + daemon reports released False. This is the
        # construct_direct live state: the daemon's released:false reflects
        # OUR OWN client's hold (single-consumer model), so the client-hold
        # gate must release, then the existing re-acquire loop completes
        # naturally (post-release the daemon flips to released:true).
        released = [False]

        def media_status(url):
            return {"available": True, "released": released[0], "no_media": False}

        sup = _make_supervisor(
            media_acquired=False,
            clock_t=40.0,
            grace=1.0,
            media_status=media_status,
            max_attempts=3,
        )
        reachy = sup._reachy
        self.assertIsNotNone(reachy.media)
        self.assertFalse(reachy.media_released)

        # Post-release the daemon flips to released:true (last consumer let go).
        orig_release = reachy.release_media

        def release_and_flip():
            orig_release()
            released[0] = True

        reachy.release_media = release_and_flip
        sup._attempt(sup._clock())

        self.assertTrue(reachy.release_media_called)
        self.assertTrue(reachy.acquire_media_called)
        self.assertEqual(sup.generation, 1)
        self.assertEqual(sup._state, RECOVERED)
        self.assertIn(MEDIA_RECOVERED, sup._outcomes)
        self.assertNotIn(RECOVERY_FAILED, sup._outcomes)

    def test_foreign_contention_never_releases(self):
        # client NOT holding (media None) + daemon released False (a foreign
        # consumer holds the subsystem) -> never release, fail-closed/defer,
        # named FAILED.
        sup = _make_supervisor(
            media_acquired=False,
            clock_t=40.0,
            grace=1.0,
            media_status=lambda url: {"available": True, "released": False, "no_media": False},
            max_attempts=2,
        )
        sup._reachy.media = None
        sup._attempt(sup._clock())
        self.assertFalse(sup._reachy.release_media_called)
        self.assertFalse(sup._reachy.acquire_media_called)
        self.assertEqual(sup.generation, 0)
        self.assertEqual(sup._state, FAILED)
        self.assertIn(RECOVERY_FAILED, sup._outcomes)

    def test_client_absent_never_releases_no_crash(self):
        # Client absent (no media handle, no release_media): never release,
        # no crash, degrade to named FAILED.
        absent = SimpleNamespace(host="x", port=1)
        sup = _make_supervisor(
            media_acquired=False,
            clock_t=40.0,
            grace=1.0,
            reachy_mini=absent,
            max_attempts=1,
            media_status=lambda url: {"available": True, "released": False, "no_media": False},
        )
        try:
            sup._attempt(sup._clock())
        except Exception:  # no crash allowed with an absent client
            self.fail("_attempt raised with an absent client")
        self.assertEqual(sup.generation, 0)
        self.assertEqual(sup._state, FAILED)
        self.assertIn(RECOVERY_FAILED, sup._outcomes)

    def test_half_state_deadlock_is_broken(self):
        # daemon reports released:false (holds media) while our client still has
        # media_released True with a live handle: the half-state. On old code
        # _is_contended() fail-closes and the cycle never retries (deadlock,
        # FAILED forever). On the fix it is our own single-consumer hold, the
        # re-acquire retry runs, and recovery completes (generation 0->1,
        # RECOVERED).
        sup = _make_supervisor(
            media_acquired=False,
            clock_t=40.0,
            grace=1.0,
            media_status=lambda url: {"available": True, "released": False, "no_media": False},
            reachy_mini=_reachy(media_released=True),
            max_attempts=3,
        )
        reachy = sup._reachy
        self.assertIsNotNone(reachy.media)
        self.assertTrue(reachy.media_released)
        sup._attempt(sup._clock())
        self.assertTrue(reachy.acquire_media_called)
        self.assertEqual(sup.generation, 1)
        self.assertEqual(sup._state, RECOVERED)
        self.assertIn(MEDIA_RECOVERED, sup._outcomes)
        self.assertNotIn(RECOVERY_FAILED, sup._outcomes)

    def test_acquire_and_refresh_false_success_returns_false(self):
        # acquire_media() returns without raising but leaves media_released True
        # (daemon acquire returned False / early-out): _acquire_and_refresh must
        # return False, not True (old code returns True on any non-raise).
        reachy = _reachy(media_released=True, acquire_media_sticky=True)
        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            reachy_mini=reachy,
            max_attempts=1,
        )
        self.assertFalse(sup._acquire_and_refresh())
        self.assertTrue(reachy.acquire_media_called)
        self.assertTrue(reachy.media_released)  # rebuild did not complete

    def test_reacquire_failure_logs_exc_info(self):
        # The re-acquire failure path must log with exc_info so the live journal
        # shows the actual exception instead of us inferring from log timing.
        reachy = _reachy(media_released=True)
        reachy.acquire_media_raise = OSError("daemon down")
        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            reachy_mini=reachy,
            max_attempts=1,
        )
        with mock.patch.object(recovery_module.LOG, "warning") as mock_warning:
            result = sup._acquire_and_refresh()
        self.assertFalse(result)
        self.assertTrue(reachy.acquire_media_called)
        self.assertTrue(mock_warning.called)
        exc_infos = [call.kwargs.get("exc_info") for call in mock_warning.call_args_list]
        self.assertIn(True, exc_infos)

    def test_cooldown_escalates_and_resets_on_audio(self):
        # The re-warm runs (release + acquire) but the pipeline never restores
        # audio (producer not ready): consecutive no-audio cycles. The wait
        # BETWEEN cycles escalates (base, then base*2, ... capped), and resets
        # when a non-empty read arrives. Time is driven by the injected clock.
        produce = [False]

        def wait_for_producer():
            return produce[0]

        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            backoff=0.0,
            max_attempts=1,
            wait_for_producer=wait_for_producer,
        )
        sup._cooldown_base = 1.0
        sup._cooldown_max = 60.0

        # Cycle 1: release + acquire happen, producer never ready -> FAILED,
        # cooldown_cycles=1, cooldown = base = 1.0s, last_attempt_t=40.0.
        sup._attempt(40.0)
        self.assertEqual(sup._state, FAILED)
        self.assertEqual(sup._cooldown_cycles, 1)
        self.assertEqual(sup._cooldown_seconds(), 1.0)
        self.assertEqual(sup._last_attempt_t, 40.0)
        self.assertEqual(sup._sleeps, [])

        # Within the cooldown window (clock still 40.0, elapsed 0), a stale
        # tick defers (records the base cooldown once) and does NOT re-attempt.
        sup._tick()
        self.assertEqual(sup._attempts, 1)
        self.assertEqual(sup._sleeps, [1.0])

        # Cooldown elapsed: advance clock to 41.0 (elapsed 1.0 = base). Cycle 2
        # runs, fails again, cooldown_cycles=2, cooldown = base*2 = 2.0s.
        sup._clock.t = 41.0
        sup._tick()
        self.assertEqual(sup._attempts, 2)
        self.assertEqual(sup._cooldown_cycles, 2)
        self.assertEqual(sup._cooldown_seconds(), 2.0)
        self.assertEqual(sup._last_attempt_t, 41.0)

        # Still inside the 2.0s escalated window (clock 41.0, elapsed 0): the
        # next stale tick defers and records the escalated cooldown, no new attempt.
        sup._tick()
        self.assertEqual(sup._attempts, 2)
        self.assertEqual(sup._sleeps, [1.0, 2.0])

        # Audio arrives (non-empty read stamped at t=50) -> cooldown resets to 0.
        sup._adapter.last_audio_t = 50.0
        sup._clock.t = 50.0
        sup._tick()
        self.assertEqual(sup._cooldown_cycles, 0)
        self.assertEqual(sup._cooldown_seconds(), 0.0)

    def test_acquire_keyerror_then_wait_for_producer_retry_succeeds(self):
        # Wave 2.7 (a): acquire raises KeyError once (producer not ready),
        # wait_for_producer -> True, retry succeeds -> recovery proceeds
        # (RECOVERED, generation 0->1), acquire called exactly twice, no extra cycles.
        calls = {"n": 0}
        reachy = _reachy(media_released=True)

        def acquire_media():
            calls["n"] += 1
            if calls["n"] == 1:
                raise KeyError("Producer reachymini not found.")
            # retry succeeds: SDK rebuild completed (media_released cleared)
            reachy.media_released_flag = False
            reachy.media = FakeMedia()

        reachy.acquire_media = acquire_media
        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            reachy_mini=reachy,
            max_attempts=1,
            wait_for_producer=True,
        )
        with _REBUILD_PATCHES:
            sup._attempt(sup._clock())
        self.assertEqual(sup._state, RECOVERED)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(sup.generation, 1)
        self.assertIn(MEDIA_RECOVERED, sup._outcomes)
        self.assertNotIn(RECOVERY_FAILED, sup._outcomes)

    def test_acquire_keyerror_wait_for_producer_false_cycle_fails_once(self):
        # Wave 2.7 (b): acquire raises KeyError, wait_for_producer -> False ->
        # cycle fails (FAILED), no crash, no retry storm (acquire called exactly once).
        reachy = _reachy(media_released=True)
        reachy.acquire_media_raise = KeyError("Producer reachymini not found.")
        sup = _make_supervisor(
            media_acquired=True,
            clock_t=40.0,
            grace=1.0,
            reachy_mini=reachy,
            max_attempts=1,
            wait_for_producer=False,
        )
        with _REBUILD_PATCHES:
            sup._attempt(sup._clock())
        self.assertEqual(sup._state, FAILED)
        self.assertIn(RECOVERY_FAILED, sup._outcomes)
        self.assertEqual(reachy.acquire_media_called, 1)  # exactly once, no retry
        self.assertEqual(sup.generation, 0)


class TestSupervisorLifecycle(unittest.TestCase):
    """Bounded start/close with join (AudioPump-style lifecycle)."""

    def test_start_spawns_and_close_joins_bounded(self):
        sup = _make_supervisor(media_acquired=False, clock_t=0.0, grace=GRACE, beat=0.05)
        sup.start()
        self.assertIsNotNone(sup._thread)
        self.assertTrue(sup._thread.is_alive())
        sup.close(timeout=5.0)
        self.assertIsNone(sup._thread)

    def test_close_idempotent(self):
        sup = _make_supervisor(media_acquired=False, clock_t=0.0, grace=GRACE)
        sup.start()
        sup.close()
        sup.close()  # must not raise


@_REBUILD_PATCHES
class TestStatusSurface(unittest.TestCase):
    """The /phase1/status audio block exposes generation, state, named outcome."""

    def test_audio_block_recovery_surface(self):
        producer = FakeProducer()
        producer.snapshot = lambda: {"last_outcome": "ok", "last_failure": None, "sample_hz": 10.0}
        sup = _make_supervisor(media_acquired=True, clock_t=40.0, grace=1.0)
        sup._attempt(sup._clock())
        producer._recovery_supervisor = sup
        block = _audio_block(producer, None, "sdk", None)
        self.assertEqual(block["media_generation"], 1)
        self.assertEqual(block["recovery_state"], RECOVERED)
        self.assertEqual(block["last_recovery_outcome"], MEDIA_RECOVERED)
        self.assertEqual(block["enabled"], True)
        self.assertEqual(block["mic_source"], "sdk")

    def test_audio_block_no_supervisor_neutral_defaults(self):
        producer = FakeProducer()
        producer.snapshot = lambda: {"last_outcome": "ok", "last_failure": None, "sample_hz": 10.0}
        block = _audio_block(producer, None, "sdk", None)
        self.assertEqual(block["media_generation"], 0)
        self.assertEqual(block["recovery_state"], IDLE)
        self.assertIsNone(block["last_recovery_outcome"])


class TestWiring(unittest.TestCase):
    """_start_audio_wave creates and starts the supervisor when audio_in is on."""

    def tearDown(self):
        MicCaptureProducer._active = None

    @mock.patch("reachy_mini_app.main.MicRecoverySupervisor")
    def test_start_audio_wave_starts_supervisor_when_acquired(self, mock_sup):
        instance = mock_sup.return_value
        instance.start = mock.Mock()
        reachy = _reachy()
        cfg = Phase1Config(
            realtime_url="wss://realtime.invalid/ws",
            realtime_api_key="sk-test",
            realtime_api_key_is_set=True,
            app_host=None,
            mic_source="sdk",
            spool_dir=None,
            hat_dir=None,
        )
        features = Features(
            vision=False,
            lora_adapters=False,
            demo_motion=False,
            torque_hold=False,
            audio_in=True,
        )
        producer, trigger, mode, failure = _start_audio_wave(
            cfg, features, reachy, media_acquired=True, base_url="http://reachy-mini.local:8000"
        )
        try:
            mock_sup.assert_called_once()
            self.assertTrue(instance.start.called)
            self.assertIs(producer._recovery_supervisor, instance)
            self.assertEqual(mode, "sdk")
            self.assertIsNone(failure)
            # Acquired-ledger and base_url plumbed to the supervisor.
            self.assertEqual(mock_sup.call_args.kwargs["media_acquired"], True)
            self.assertEqual(mock_sup.call_args.kwargs["base_url"], "http://reachy-mini.local:8000")
        finally:
            producer.stop()
            trigger.stop()

    def test_start_audio_wave_audio_in_off_no_supervisor(self):
        reachy = _reachy()
        cfg = Phase1Config(
            realtime_url=None,
            realtime_api_key=None,
            realtime_api_key_is_set=False,
            app_host=None,
            mic_source="none",
            spool_dir=None,
            hat_dir=None,
        )
        features = Features(
            vision=False,
            lora_adapters=False,
            demo_motion=False,
            torque_hold=False,
            audio_in=False,
        )
        producer, trigger, mode, failure = _start_audio_wave(cfg, features, reachy)
        self.assertIsNone(producer)
        self.assertIsNone(trigger)
        self.assertIsNone(failure)

    @mock.patch("reachy_mini_app.main._default_producer_ready", return_value=True)
    @mock.patch("reachy_mini_app.main.AudioPump")
    @mock.patch("reachy_mini_app.main.MicCaptureProducer.start", return_value=None)
    @mock.patch("reachy_mini_app.main.SpeechTrigger.start", return_value=None)
    @mock.patch("reachy_mini_app.main.MicRecoverySupervisor")
    def test_wait_for_producer_uses_signalling_port_not_http_port(
        self,
        mock_sup,               # MicRecoverySupervisor (bottom decorator -> first arg)
        mock_trigger_start,
        mock_producer_start,
        mock_audio_pump,        # AudioPump
        mock_ready,             # _default_producer_ready (top decorator -> last arg)
    ):
        # Regression: the supervisor's wait_for_producer lambda (built in
        # _start_audio_wave) must probe the SIGNALLING port (8443), not the
        # client's daemon HTTP port (8000). The old wiring passed reachy_mini.port
        # (the daemon port), so every recovery timed out on the real robot.
        instance = mock_sup.return_value
        instance.start = mock.Mock()
        reachy = _reachy()  # .port == 8000 (daemon HTTP default)
        cfg = Phase1Config(
            realtime_url="wss://realtime.invalid/ws",
            realtime_api_key="sk-test",
            realtime_api_key_is_set=True,
            app_host=None,
            mic_source="sdk",
            spool_dir=None,
            hat_dir=None,
        )
        features = Features(
            vision=False,
            lora_adapters=False,
            demo_motion=False,
            torque_hold=False,
            audio_in=True,
        )
        producer, trigger, mode, failure = _start_audio_wave(
            cfg, features, reachy, media_acquired=True, base_url="http://reachy-mini.local:8000"
        )
        try:
            mock_sup.assert_called_once()
            # The real wiring lambda, captured from the supervisor kwargs.
            wait_for_producer = mock_sup.call_args.kwargs["wait_for_producer"]
            # Invoke it: it should call _default_producer_ready with the
            # signalling port, NOT reachy.port (8000).
            wait_for_producer()
            mock_ready.assert_called_once()
            args, _ = mock_ready.call_args
            self.assertEqual(args[1], DEFAULT_SIGNALLING_PORT)  # 8443, signalling
            self.assertNotEqual(args[1], reachy.port)  # NOT 8000, the HTTP port
        finally:
            producer.stop()
            trigger.stop()


if __name__ == "__main__":
    unittest.main()
