"""Phase-1 reaction wave: duplex audio-out + echo guard unit tests.

MOCKS ONLY: the voice-out backend is injected, so no socket, HTTP, or robot
is involved. ``VoiceOut``'s own PCM -> WAV (24 kHz mono PCM16) wrapping is
covered by test_phase1_voice_out; here we assert duplex_out buffers deltas,
captures ``response.text.done`` text + latency, and hands the concatenated PCM
to the injected voice-out.
"""

from __future__ import annotations

import base64
import io
import unittest
import wave
from unittest import mock

from reachy_mini_app.phase1.speech.duplex_out import (
    CAP_BYTES,
    DUPLEX_BUFFER_CAP,
    DUPLEX_PLAYBACK_FAILED,
    PCM16_MONO_24K_BYTES_PER_SEC,
    RESPONSE_AUDIO_DELTA,
    RESPONSE_CREATED,
    RESPONSE_DONE,
    RESPONSE_TEXT_DONE,
    DuplexAudioOut,
)
from reachy_mini_app.phase1.speech.echo_guard import (
    DEFAULT_ECHO_COOLDOWN_S,
    SELF_ECHO_GUARD,
    EchoGuard,
)
from reachy_mini_app.phase1.speech.voice_out import (
    TONE_SAMPLE_RATE,
    VoiceOut,
    VoiceOutBackendError,
)
from reachy_mini_app.phase1.config import Phase1Config


def make_cfg() -> Phase1Config:
    return Phase1Config(
        realtime_url=None,
        realtime_api_key=None,
        realtime_api_key_is_set=False,
        app_host=None,
        mic_source="none",
        spool_dir=None,
        hat_dir=None,
    )


def ev(etype: str, payload: dict | None = None):
    return type("EV", (), {"type": etype, "payload": payload or {}})()


class RecordingVoiceOut:
    """Voice-out stand-in implementing the VoiceOutLike play_reply protocol."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[tuple[bytes, str]] = []
        self.fail = fail

    def play_reply(self, audio_bytes: bytes, fmt: str = "pcm16") -> None:
        self.calls.append((bytes(audio_bytes), fmt))
        if self.fail:
            raise VoiceOutBackendError("speaker exploded")


# --------------------------------------------------------------------------
# DuplexAudioOut
# --------------------------------------------------------------------------


class TestDuplexHappyPath(unittest.TestCase):
    def test_accumulates_deltas_and_plays(self):
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out)
        pcm1 = b"\x00\x10" * 2400  # 100 ms
        pcm2 = b"\xff\x00" * 2400  # 100 ms
        du.on_event(ev(RESPONSE_CREATED, {"response_id": "r-1"}))
        du.on_event(ev(RESPONSE_TEXT_DONE, {"response_id": "r-1", "text": "shalom"}))
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"response_id": "r-1", "delta": base64.b64encode(pcm1).decode()}))
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"response_id": "r-1", "delta": base64.b64encode(pcm2).decode()}))
        du.on_event(ev(RESPONSE_DONE, {"response_id": "r-1"}))
        self.assertEqual(len(voice_out.calls), 1)
        audio, fmt = voice_out.calls[0]
        self.assertEqual(fmt, "pcm16")
        self.assertEqual(audio, pcm1 + pcm2)  # concatenated deltas
        self.assertEqual(du.last_reply_text, "shalom")
        self.assertIsNotNone(du.last_reply_latency_s)
        self.assertGreaterEqual(du.last_reply_latency_s, 0.0)
        self.assertEqual(du.last_outcome, "ok")
        self.assertEqual(du.failures, [])

    def test_hands_real_voice_out_the_pcm_for_wrap(self):
        # duplex_out feeds concatenated PCM to VoiceOut, which wraps it to a
        # 24 kHz mono PCM16 WAV (VoiceOut's wrapping is tested elsewhere).
        class WavReadingBackend:
            def __init__(self) -> None:
                self.payloads: list[bytes] = []
            def play(self, file_path: str) -> None:
                with open(file_path, "rb") as fh:
                    self.payloads.append(fh.read())

        backend = WavReadingBackend()
        voice_out = VoiceOut(make_cfg(), backend=backend)
        du = DuplexAudioOut(voice_out)
        pcm = b"\x00\x10" * 2400  # 100 ms
        du.on_event(ev(RESPONSE_CREATED))
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(pcm).decode()}))
        du.on_event(ev(RESPONSE_DONE))
        self.assertEqual(len(backend.payloads), 1)
        payload = backend.payloads[0]
        self.assertEqual(payload[:4], b"RIFF")
        self.assertEqual(payload[8:12], b"WAVE")
        with wave.open(io.BytesIO(payload), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), TONE_SAMPLE_RATE)
            self.assertEqual(wav.readframes(wav.getnframes()), pcm)
        self.assertEqual(du.last_outcome, "ok")

    def test_reply_text_captured(self):
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out)
        du.on_event(ev(RESPONSE_CREATED))
        du.on_event(ev(RESPONSE_TEXT_DONE, {"text": "mavor khir"}))
        du.on_event(ev(RESPONSE_DONE))
        self.assertEqual(du.last_reply_text, "mavor khir")
        self.assertEqual(du.last_outcome, "ok")

    def test_events_outside_turn_are_ignored(self):
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out)
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(b"AA==").decode()}))
        du.on_event(ev(RESPONSE_DONE))
        self.assertEqual(voice_out.calls, [])
        self.assertIsNone(du.last_outcome)

    def test_flush_plays_partial_buffer(self):
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out)
        du.on_event(ev(RESPONSE_CREATED))
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(b"\x01\x02").decode()}))
        du.flush()
        self.assertEqual(len(voice_out.calls), 1)
        self.assertEqual(voice_out.calls[0][0], b"\x01\x02")
        self.assertFalse(du._receiving)


class TestDuplexBufferCap(unittest.TestCase):
    def test_cap_exceeded_is_named_drop_no_play(self):
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out)
        du.on_event(ev(RESPONSE_CREATED))
        big = b"\x00\x00" * (CAP_BYTES + 1)
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(big).decode()}))
        self.assertEqual(voice_out.calls, [])  # nothing played
        self.assertEqual(du.last_outcome, DUPLEX_BUFFER_CAP)
        self.assertEqual(du.failures[-1]["name"], DUPLEX_BUFFER_CAP)


class TestDuplexPlaybackFailure(unittest.TestCase):
    def test_backend_failure_is_named_single_no_retry(self):
        voice_out = RecordingVoiceOut(fail=True)
        du = DuplexAudioOut(voice_out)
        du.on_event(ev(RESPONSE_CREATED))
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(b"\x01\x02").decode()}))
        du.on_event(ev(RESPONSE_DONE))
        self.assertEqual(len(voice_out.calls), 1)  # played once, no retry storm
        self.assertEqual(du.last_outcome, DUPLEX_PLAYBACK_FAILED)
        self.assertEqual(du.failures[-1]["name"], DUPLEX_PLAYBACK_FAILED)
        self.assertIsNone(du.last_reply_text)


# --------------------------------------------------------------------------
# Echo guard
# --------------------------------------------------------------------------


class TestEchoGuard(unittest.TestCase):
    def test_not_suppressed_before_playback(self):
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: 0.0)
        self.assertFalse(guard.is_suppressed())

    def test_suppressed_during_playback_and_cooldown(self):
        t = [0.0]
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: t[0])
        guard.mark_playback_started()
        self.assertTrue(guard.is_suppressed())  # playing
        guard.mark_playback_ended()             # cooldown starts at t=0
        self.assertTrue(guard.is_suppressed())  # still in cooldown
        t[0] = 1.0                              # 1.0 s < 1.5 s cooldown
        self.assertTrue(guard.is_suppressed())
        t[0] = 2.0                              # past cooldown
        self.assertFalse(guard.is_suppressed())
        self.assertFalse(guard._playing)

    def test_snapshot_shape(self):
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: 0.0)
        snap = guard.snapshot()
        self.assertEqual(snap["suppressed"], False)
        self.assertEqual(snap["cooldown_s"], DEFAULT_ECHO_COOLDOWN_S)
        self.assertEqual(SELF_ECHO_GUARD, "self_echo_guard")


class TestDuplexEchoGuardWiring(unittest.TestCase):
    """DuplexAudioOut notifies the EchoGuard on playback start; suppression
    window is duration-based (PCM bytes / 48000 bytes/sec + cooldown)."""

    def test_play_notifies_guard_started(self):
        clock = [0.0]
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: clock[0])
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out, echo_guard=guard, clock=lambda: clock[0])
        du.on_event(ev(RESPONSE_CREATED))
        pcm = b"\x00\x00" * 4800  # 200 ms of PCM
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(pcm).decode()}))
        du.on_event(ev(RESPONSE_DONE))
        self.assertTrue(guard.is_suppressed())  # playback started

    def test_duration_scheduled_matches_pcm_length(self):
        # The timer interval passed to threading.Timer must equal
        # len(pcm) / PCM16_MONO_24K_BYTES_PER_SEC (duration_s).
        captured = {}

        class FakeTimer:
            def __init__(self, interval, function, args=None, kwargs=None):
                captured["interval"] = interval
                captured["function"] = function
            def start(self):
                pass
            def cancel(self):
                pass

        with mock.patch(
            "reachy_mini_app.phase1.speech.duplex_out.threading.Timer", FakeTimer
        ):
            clock = [0.0]
            guard = EchoGuard(cooldown_s=1.5, clock=lambda: clock[0])
            voice_out = RecordingVoiceOut()
            du = DuplexAudioOut(voice_out, echo_guard=guard, clock=lambda: clock[0])
            du.on_event(ev(RESPONSE_CREATED))
            pcm = b"\x00\x00" * 144000  # 3 s of PCM
            du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(pcm).decode()}))
            du.on_event(ev(RESPONSE_DONE))
            expected_interval = len(pcm) / PCM16_MONO_24K_BYTES_PER_SEC  # 3.0
            self.assertAlmostEqual(captured["interval"], expected_interval, places=6)
            self.assertEqual(captured["function"].__func__, EchoGuard.mark_playback_ended)


class TestDuplexTurnSuppression(unittest.TestCase):
    """Finding 5: turn-level echo suppression.

    When a transcription lands inside the echo-guard window, the trigger marks
    the NEXT reply as suppressed (mark_next_reply_suppressed). DuplexAudioOut
    skips playback of that reply with a named self_echo_guard drop. The
    suppression is consumed by exactly one reply cycle.
    """

    def test_suppressed_turn_reply_not_played_named_drop(self):
        # Transcription inside the echo window -> the following reply is
        # skipped, named drop recorded, no speaker call.
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: 0.0)
        guard.mark_playback_started()  # inside the window
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out, echo_guard=guard, clock=lambda: 0.0)
        du.mark_next_reply_suppressed()  # trigger does this on suppressed transcript

        du.on_event(ev(RESPONSE_CREATED))
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(b"\x01\x02").decode()}))
        du.on_event(ev(RESPONSE_DONE))

        self.assertEqual(voice_out.calls, [])  # nothing played
        self.assertEqual(du.last_outcome, SELF_ECHO_GUARD)
        self.assertEqual(du.failures[-1]["name"], SELF_ECHO_GUARD)
        # Suppression consumed by exactly one reply.
        self.assertFalse(du._suppress_next_reply)

    def test_unsuppressed_turn_reply_plays(self):
        # Transcription outside the echo window -> reply plays normally.
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: 0.0)
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out, echo_guard=guard, clock=lambda: 0.0)
        # No mark_next_reply_suppressed() call.

        du.on_event(ev(RESPONSE_CREATED))
        pcm = b"\x01\x02"
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(pcm).decode()}))
        du.on_event(ev(RESPONSE_DONE))

        self.assertEqual(len(voice_out.calls), 1)
        self.assertEqual(voice_out.calls[0][0], pcm)
        self.assertEqual(du.last_outcome, "ok")

    def test_suppression_consumed_once_next_turn_plays(self):
        # Suppression is consumed by exactly one reply cycle; the next turn
        # plays normally.
        guard = EchoGuard(cooldown_s=1.5, clock=lambda: 0.0)
        guard.mark_playback_started()  # inside the window
        voice_out = RecordingVoiceOut()
        du = DuplexAudioOut(voice_out, echo_guard=guard, clock=lambda: 0.0)

        # First reply: suppressed turn -> skipped.
        du.mark_next_reply_suppressed()
        du.on_event(ev(RESPONSE_CREATED))
        du.on_event(ev(RESPONSE_DONE))
        self.assertEqual(voice_out.calls, [])
        self.assertEqual(du.last_outcome, SELF_ECHO_GUARD)
        self.assertFalse(du._suppress_next_reply)  # consumed

        # Second reply: not suppressed -> plays.
        du.on_event(ev(RESPONSE_CREATED))
        pcm = b"\x01\x02"
        du.on_event(ev(RESPONSE_AUDIO_DELTA, {"delta": base64.b64encode(pcm).decode()}))
        du.on_event(ev(RESPONSE_DONE))
        self.assertEqual(len(voice_out.calls), 1)
        self.assertEqual(voice_out.calls[0][0], pcm)
        self.assertEqual(du.last_outcome, "ok")


if __name__ == "__main__":
    unittest.main()
