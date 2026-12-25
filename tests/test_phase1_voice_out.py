"""B6b: voice-out path tests (stdlib unittest, mock backend only).

NO network, NO unit interaction: every backend is a mock that records what
it was handed. The daemon-HTTP backend is never exercised over the wire.
"""
from __future__ import annotations

import io
import struct
import unittest
import wave

from reachy_mini_app.phase1.config import Phase1Config
from reachy_mini_app.phase1.speech.voice_out import (
    TONE_SAMPLE_RATE,
    DaemonHttpSoundBackend,
    SdkSoundBackend,
    VoiceOut,
    VoiceOutBackendError,
    VoiceOutConfigError,
    VoiceOutFormatError,
)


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


class MockBackend:
    """Records every play() call; optionally raises on demand."""

    def __init__(self, fail: bool = False) -> None:
        self.calls: list[str] = []
        self.payloads: list[bytes] = []
        self._fail = fail

    def play(self, file_path: str) -> None:
        self.calls.append(file_path)
        with open(file_path, "rb") as fh:
            self.payloads.append(fh.read())
        if self._fail:
            raise RuntimeError("speaker exploded")


class FakeMedia:
    """Stands in for the SDK's ReachyMini.media (MediaManager)."""

    def __init__(self) -> None:
        self.calls: list[str] = []

    def play_sound(self, file: str) -> None:
        self.calls.append(file)


def pcm16(samples: list[int]) -> bytes:
    return b"".join(struct.pack("<h", s) for s in samples)


class PlayReplyTests(unittest.TestCase):
    def setUp(self) -> None:
        self.backend = MockBackend()
        self.vo = VoiceOut(make_cfg(), backend=self.backend)

    def test_happy_path_pcm16(self) -> None:
        audio = pcm16([0, 1000, -1000, 32767, -32768])
        self.vo.play_reply(audio, "pcm16")
        self.assertEqual(len(self.backend.calls), 1)
        payload = self.backend.payloads[0]
        # The backend receives a real RIFF/WAVE file, not raw PCM.
        self.assertEqual(payload[:4], b"RIFF")
        self.assertEqual(payload[8:12], b"WAVE")
        with wave.open(io.BytesIO(payload), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)          # mono
            self.assertEqual(wav.getsampwidth(), 2)          # PCM16
            self.assertEqual(wav.getframerate(), TONE_SAMPLE_RATE)
            self.assertEqual(wav.readframes(wav.getnframes()), audio)
        self.assertEqual(self.vo.failures, [])

    def test_default_fmt_is_pcm16(self) -> None:
        self.vo.play_reply(pcm16([1, -1]))
        self.assertEqual(len(self.backend.calls), 1)

    def test_empty_pcm_is_noop(self) -> None:
        self.vo.play_reply(b"", "pcm16")
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.vo.failures, [])

    def test_format_rejected_before_backend(self) -> None:
        for bad in ("mp3", "flac", "", "PCM16", None):
            with self.subTest(fmt=bad):
                backend = MockBackend()
                vo = VoiceOut(make_cfg(), backend=backend)
                with self.assertRaises(VoiceOutFormatError):
                    vo.play_reply(pcm16([1, 2]), bad)
                self.assertEqual(backend.calls, [])  # backend never touched
                self.assertEqual(len(vo.failures), 1)
                self.assertEqual(vo.failures[0].code, "unsupported_format")
                self.assertEqual(vo.failures[0].kind, "format")

    def test_non_bytes_audio_rejected(self) -> None:
        with self.assertRaises(VoiceOutFormatError):
            self.vo.play_reply("not bytes", "pcm16")  # type: ignore[arg-type]
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.vo.failures[0].code, "bad_audio_type")

    def test_odd_length_pcm_rejected(self) -> None:
        with self.assertRaises(VoiceOutFormatError):
            self.vo.play_reply(b"\x01\x02\x03", "pcm16")
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.vo.failures[0].code, "odd_pcm_length")

    def test_wav_passthrough_ok(self) -> None:
        buf = io.BytesIO()
        with wave.open(buf, "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(TONE_SAMPLE_RATE)
            wav.writeframes(pcm16([5, -5]))
        self.vo.play_reply(buf.getvalue(), "wav")
        self.assertEqual(len(self.backend.calls), 1)
        self.assertEqual(self.vo.failures, [])

    def test_wav_header_rejected(self) -> None:
        with self.assertRaises(VoiceOutFormatError):
            self.vo.play_reply(b"NOT_A_WAV_FILE_AT_ALL...", "wav")
        self.assertEqual(self.backend.calls, [])
        self.assertEqual(self.vo.failures[0].code, "bad_wav_header")

    def test_backend_failure_is_named_and_single(self) -> None:
        failing = MockBackend(fail=True)
        vo = VoiceOut(make_cfg(), backend=failing)
        with self.assertRaises(VoiceOutBackendError):
            vo.play_reply(pcm16([1, -1]), "pcm16")
        # Exactly one backend call — no retry storm.
        self.assertEqual(len(failing.calls), 1)
        self.assertEqual(len(vo.failures), 1)
        self.assertEqual(vo.failures[0].kind, "backend")
        self.assertEqual(vo.failures[0].code, "backend_failed")

    def test_no_backend_configured(self) -> None:
        vo = VoiceOut(make_cfg())
        with self.assertRaises(VoiceOutConfigError):
            vo.play_reply(pcm16([1, -1]), "pcm16")
        self.assertEqual(len(vo.failures), 1)
        self.assertEqual(vo.failures[0].code, "no_backend")


class BackendSelectionTests(unittest.TestCase):
    def test_media_gives_sdk_backend(self) -> None:
        media = FakeMedia()
        vo = VoiceOut(make_cfg(), media=media)
        vo.play_reply(pcm16([1, -1]), "pcm16")
        self.assertEqual(len(media.calls), 1)
        self.assertTrue(media.calls[0].endswith("phase1_reply.wav"))

    def test_daemon_url_gives_http_backend_without_network(self) -> None:
        vo = VoiceOut(make_cfg(), daemon_url="http://robot.invalid:8080")
        self.assertIsInstance(vo._backend, DaemonHttpSoundBackend)

    def test_explicit_backend_wins(self) -> None:
        backend = MockBackend()
        vo = VoiceOut(make_cfg(), backend=backend, media=FakeMedia())
        vo.play_reply(pcm16([1]), "pcm16")
        self.assertEqual(len(backend.calls), 1)


class ToneSynthesisTests(unittest.TestCase):
    def setUp(self) -> None:
        self.vo = VoiceOut(make_cfg(), backend=MockBackend())

    def test_shape_pcm16_mono_le_size(self) -> None:
        duration = 0.25
        data = self.vo.synthesize_tone(440.0, duration)
        self.assertIsInstance(data, bytes)
        self.assertEqual(len(data), 2 * TONE_SAMPLE_RATE * duration)  # mono x 2 bytes
        self.assertEqual(len(data) % 2, 0)
        # Every sample decodable as signed LE int16 (struct never fails here,
        # but a value check proves little-endian packing round-trips).
        (lo, hi) = struct.unpack("<hh", data[:4])
        self.assertGreaterEqual(hi, -32768)
        self.assertLessEqual(hi, 32767)

    def test_duration_matches(self) -> None:
        for duration in (0.05, 0.5, 1.0):
            data = self.vo.synthesize_tone(440.0, duration)
            self.assertAlmostEqual(
                len(data) / (2 * TONE_SAMPLE_RATE), duration, places=6
            )

    def test_tone_is_not_silent_and_in_range(self) -> None:
        data = self.vo.synthesize_tone(440.0, 0.1)
        values = struct.unpack("<%dh" % (len(data) // 2), data)
        self.assertTrue(any(v != 0 for v in values))
        self.assertTrue(all(-32768 <= v <= 32767 for v in values))

    def test_tone_plays_as_valid_wav(self) -> None:
        backend = MockBackend()
        vo = VoiceOut(make_cfg(), backend=backend)
        vo.play_tone(440.0, 0.1)
        with wave.open(io.BytesIO(backend.payloads[0]), "rb") as wav:
            self.assertEqual(wav.getnchannels(), 1)
            self.assertEqual(wav.getsampwidth(), 2)
            self.assertEqual(wav.getframerate(), TONE_SAMPLE_RATE)
            self.assertEqual(wav.getnframes(), int(round(TONE_SAMPLE_RATE * 0.1)))

    def test_invalid_params_rejected(self) -> None:
        for freq, dur in ((0.0, 0.1), (-440.0, 0.1), (440.0, 0.0), (440.0, -1.0),
                          (440.0, 99.0)):
            with self.subTest(freq=freq, dur=dur):
                vo = VoiceOut(make_cfg(), backend=MockBackend())
                with self.assertRaises(VoiceOutFormatError):
                    vo.synthesize_tone(freq, dur)
                self.assertEqual(len(vo.failures), 1)
                self.assertEqual(vo.failures[0].code, "invalid_tone_params")


if __name__ == "__main__":
    unittest.main()