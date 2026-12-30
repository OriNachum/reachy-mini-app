"""Speech path: mic source, gateway realtime client, voice-out (D3).

V3 audio wave (default-OFF ``audio_in`` feature): also exports the
mic-capture producer and the speech→proposal trigger.
"""

from reachy_mini_app.phase1.speech.mic_capture import (  # noqa: F401
    DEFAULT_SAMPLE_HZ,
    MAX_OUTCOMES,
    MAX_SAMPLE_HZ,
    MIC_SOURCE_UNAVAILABLE,
    REALTIME_INPUT_SAMPLE_RATE,
    SINGLE_TAKE_VIOLATED,
    SINK_FAILURE,
    AudioPumpMediaAdapter,
    MicCaptureProducer,
    MicSource,
    MicSourceUnavailableError,
    PumpMicSource,
    SdkMicSource,
    SingleTakeError,
    to_pcm16_mono_le,
)
from reachy_mini_app.phase1.speech.speech_trigger import (  # noqa: F401
    DEFAULT_QUESTIONS,
    EMPTY_TRANSCRIPT,
    MAX_CONTEXT,
    PROPOSER_DROP,
    TRANSCRIPTION_COMPLETED,
    WRITE_FAILURE,
    EventSource,
    Proposer,
    SpeechTrigger,
)
