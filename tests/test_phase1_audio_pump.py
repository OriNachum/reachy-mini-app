"""AudioPump continuous-drain integration for the V3 mic-capture path.

Covers the Adapter / Rewire / Lifecycle slice of wave 1:

- ``AudioPumpMediaAdapter`` wraps the app's existing ``MediaManager``
  (``get_audio_sample``, ``get_input_audio_samplerate``, and the real SDK
  liveness surface ``media.audio is not None``) to satisfy AudioPump's duck
  type — no second :class:`reachy_mini.ReachyMini` client.
- ``PumpMicSource.sample()`` is a latch swap of ``pump.take()`` (the tick
  thread does zero audio I/O); ``input_sample_rate()`` comes from the
  adapter; ``close()`` closes the pump.
- ``_start_audio_wave`` builds ``AudioPump`` over the adapter (the per-tick
  ``SdkMicSource`` pull is out of the production path) and ``producer.stop()``
  closes the pump.
- Default-off ``audio_in`` and single-take are preserved (single-take is
  also exercised by the existing ``TestMicCaptureProducer.test_single_take_enforcement``).

Every seam is injected; the pump thread is always closed in the same test, so
no background thread outlives a test.
"""

from __future__ import annotations

import time
import unittest
from unittest import mock

import numpy as np
from reachy.behavior.audio_pump import AudioPump

from reachy_mini_app.main import _start_audio_wave
from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.features import Features
from reachy_mini_app.phase1.speech.mic_capture import (
    MAX_SAMPLE_HZ,
    MIC_SOURCE_UNAVAILABLE,
    REALTIME_INPUT_SAMPLE_RATE,
    AudioPumpMediaAdapter,
    MicCaptureProducer,
    PumpMicSource,
    SdkMicSource,
    to_pcm16_mono_le,
)


class FakeMedia:
    """Stand-in for the SDK MediaManager: scripted ``get_audio_sample`` / rate.

    ``audio`` is the real SDK liveness surface (``None`` => audio backend not
    initialized). Once ``samples`` is exhausted, ``get_audio_sample`` returns
    ``default`` (``None`` by default).
    """

    def __init__(self, samples=None, rate=REALTIME_INPUT_SAMPLE_RATE, audio=None, default=None):
        self._samples = list(samples or [])
        self.rate = rate
        self.audio = audio
        self.default = default
        self.get_audio_sample_calls = 0
        self.get_input_audio_samplerate_calls = 0

    def get_audio_sample(self):
        self.get_audio_sample_calls += 1
        if self._samples:
            return self._samples.pop(0)
        return self.default

    def get_input_audio_samplerate(self):
        self.get_input_audio_samplerate_calls += 1
        return self.rate


def _poll_take(pump, deadline=1.0):
    """Poll ``pump.take()`` until non-None or the deadline passes."""
    end = time.monotonic() + deadline
    while time.monotonic() < end:
        chunk = pump.take()
        if chunk is not None:
            return chunk
        time.sleep(0.005)
    return None


class TestAudioPumpMediaAdapter(unittest.TestCase):
    def test_audio_delegates_to_get_audio_sample(self):
        chunk = np.array([0.25, -0.25], dtype=np.float32)
        media = FakeMedia(samples=[chunk])
        adapter = AudioPumpMediaAdapter(media)
        self.assertIs(adapter.audio(), chunk)
        self.assertEqual(media.get_audio_sample_calls, 1)

    def test_none_media_degrades(self):
        adapter = AudioPumpMediaAdapter(None)
        self.assertIsNone(adapter.audio())
        self.assertFalse(adapter.connected)
        self.assertEqual(adapter.input_sample_rate(), REALTIME_INPUT_SAMPLE_RATE)

    def test_connected_derived_from_media_audio_is_not_none(self):
        # Real SDK liveness surface: MediaManager.audio is None iff the audio
        # backend is not initialized.
        self.assertTrue(AudioPumpMediaAdapter(FakeMedia(audio=object())).connected)
        self.assertFalse(AudioPumpMediaAdapter(FakeMedia(audio=None)).connected)
        self.assertFalse(AudioPumpMediaAdapter(None).connected)

    def test_input_sample_rate_delegates(self):
        media = FakeMedia(rate=16000)
        adapter = AudioPumpMediaAdapter(media)
        self.assertEqual(adapter.input_sample_rate(), 16000)
        self.assertEqual(media.get_input_audio_samplerate_calls, 1)

    def test_raising_backend_audio_is_none(self):
        def boom():
            raise OSError("audio device blew up")

        media = mock.Mock()
        media.get_audio_sample = boom
        media.audio = object()
        adapter = AudioPumpMediaAdapter(media)
        self.assertIsNone(adapter.audio())
        self.assertTrue(adapter.connected)


class TestPumpMicSource(unittest.TestCase):
    def test_sample_is_pump_take_latch_no_io_on_tick(self):
        media = FakeMedia(samples=[np.array([0.1, -0.1], dtype=np.float32)])
        adapter = AudioPumpMediaAdapter(media)
        pump = AudioPump(adapter)  # not started: take() is a pure latch swap
        source = PumpMicSource(pump, adapter)
        self.assertIsNone(source.sample())  # nothing drained yet
        self.assertIsNone(source.sample())  # pending empty again after the swap
        # sample() performs zero audio I/O: the pump thread owns acquisition.
        self.assertEqual(media.get_audio_sample_calls, 0)

    def test_input_sample_rate_from_adapter(self):
        media = FakeMedia(rate=16000)
        adapter = AudioPumpMediaAdapter(media)
        pump = AudioPump(adapter)
        source = PumpMicSource(pump, adapter)
        self.assertEqual(source.input_sample_rate(), 16000)

    def test_close_closes_pump(self):
        media = FakeMedia()
        adapter = AudioPumpMediaAdapter(media)
        pump = AudioPump(adapter)
        source = PumpMicSource(pump, adapter)
        self.assertFalse(pump.closed)
        source.close()
        self.assertTrue(pump.closed)

    def test_close_is_idempotent(self):
        media = FakeMedia()
        adapter = AudioPumpMediaAdapter(media)
        pump = AudioPump(adapter)
        source = PumpMicSource(pump, adapter)
        source.close()
        source.close()  # must not raise
        self.assertTrue(pump.closed)

    def test_pump_latches_after_discarded_backlog(self):
        # Chunks read before the first empty read are stale backlog (discarded);
        # once the pump is live, chunks are latched for take().
        chunk1 = np.array([0.1, -0.1], dtype=np.float32)
        chunk2 = np.array([0.3, -0.3], dtype=np.float32)
        media = FakeMedia(samples=[chunk1, None, chunk2], default=chunk2, audio=object())
        adapter = AudioPumpMediaAdapter(media)
        pump = AudioPump(adapter)
        pump.start()
        try:
            taken = _poll_take(pump)
            self.assertIsNotNone(taken)
            # chunk1 (0.1) was discarded as backlog; only the post-live chunk2
            # (0.3) is latched (the pump returns ALL pending as one array).
            self.assertTrue(taken.size >= chunk2.size)
            self.assertTrue(np.all(np.abs(taken) == 0.3))
        finally:
            pump.close()
        self.assertTrue(pump.closed)


class TestStartAudioWaveRewire(unittest.TestCase):
    def setUp(self):
        MicCaptureProducer._active = None

    def tearDown(self):
        MicCaptureProducer._active = None

    def _reachy(self, media):
        reachy = mock.Mock()
        reachy.media = media
        return reachy

    def _cfg(self, mic_source="sdk", realtime_url=None):
        return Phase1Config(
            realtime_url=realtime_url,
            realtime_api_key="sk-audio-test-secret-do-not-log",
            realtime_api_key_is_set=True,
            app_host=None,
            mic_source=mic_source,
            spool_dir=None,
            hat_dir=None,
        )

    def _features(self, audio_in=True):
        return Features(
            vision=False,
            lora_adapters=False,
            demo_motion=False,
            torque_hold=False,
            audio_in=audio_in,
        )

    def test_sdk_mode_wires_audio_pump_not_sdk_mic_source(self):
        media = FakeMedia(audio=object())  # get_audio_sample() -> None (no data yet)
        producer, trigger, mic_source, failure = _start_audio_wave(
            self._cfg(), self._features(), self._reachy(media)
        )
        try:
            self.assertIsNotNone(producer)
            self.assertIsNotNone(trigger)
            self.assertEqual(mic_source, "sdk")
            self.assertIsNone(failure)
            # Per-tick SdkMicSource pull is OUT of the production path.
            self.assertIsInstance(producer._mic_source, PumpMicSource)
            self.assertNotIsInstance(producer._mic_source, SdkMicSource)
            # The pump was started over the adapter (single media manager).
            pump = producer._mic_source._pump
            self.assertIsInstance(pump, AudioPump)
            self.assertFalse(pump.closed)
            self.assertIsNotNone(pump._thread)
            self.assertTrue(pump._thread.is_alive())
        finally:
            producer.stop()
            trigger.stop()
        # Pump close follows producer stop.
        self.assertTrue(pump.closed)

    def test_producer_tick_flows_pcm16_through_pump_path(self):
        chunk = np.array([0.5, -0.5], dtype=np.float32)
        # chunk, then None (goes live), then chunk again (latched).
        media = FakeMedia(samples=[chunk, None, chunk], default=chunk, audio=object())
        producer, _, _, failure = _start_audio_wave(
            self._cfg(realtime_url=None), self._features(), self._reachy(media)
        )
        try:
            self.assertIsNone(failure)
            pump = producer._mic_source._pump
            # The pump's continuous drain latches audio after discarding backlog.
            taken = _poll_take(pump)
            self.assertIsNotNone(taken)
            # The pump returns ALL pending as one array; the latched data is
            # the post-live chunk (0.5), never the discarded backlog.
            self.assertTrue(taken.size >= chunk.size)
            self.assertTrue(np.all(np.abs(taken) == 0.5))
            # A tick converts float32 -> PCM16 mono LE via to_pcm16_mono_le;
            # with no gateway URL the sink is None (capture-only) and the tick
            # degrades gracefully (ok or mic_source_unavailable, never a crash).
            producer._tick()
            snap = producer.snapshot()
            self.assertIn(snap["last_outcome"], ("ok", MIC_SOURCE_UNAVAILABLE))
        finally:
            producer.stop()

    def test_default_off_still_starts_nothing(self):
        media = FakeMedia(audio=object())
        producer, trigger, mic_source, failure = _start_audio_wave(
            self._cfg(), self._features(audio_in=False), self._reachy(media)
        )
        self.assertIsNone(producer)
        self.assertIsNone(trigger)
        # audio_in off returns early, before mic-source resolution.
        self.assertEqual(mic_source, "none")
        self.assertIsNone(failure)

    def test_conversion_and_single_take_surfaces_preserved(self):
        # to_pcm16_mono_le still the float32->PCM16 route; MAX_SAMPLE_HZ clamp
        # and the named mic_source_unavailable outcome survive the rewire.
        self.assertEqual(MAX_SAMPLE_HZ, 50.0)
        self.assertEqual(MIC_SOURCE_UNAVAILABLE, "mic_source_unavailable")
        audio = np.array([0.5, -0.5], dtype=np.float32)
        pcm = to_pcm16_mono_le(audio, 24000, 24000)
        self.assertEqual(len(pcm), 4)


if __name__ == "__main__":
    unittest.main()
