"""phase1 vision consumer — observation-only, default-OFF (W1).

Exposes the VLM client, the bounded observation worker, and the frame source
protocol behind the ``vision`` feature toggle
(``PHASE1_FEATURE_VISION`` / ``PHASE1_VISION_BACKEND``).
"""

from reachy_mini_app.phase1.vision.client import (
    DEFAULT_MODEL,
    DEFAULT_PROMPT,
    VisionAuthMissingError,
    VisionBadResponseError,
    VisionClient,
    VisionError,
    VisionGatewayError,
    VisionTimeoutError,
)
from reachy_mini_app.phase1.vision.worker import (
    DEFAULT_SAMPLE_HZ,
    MAX_SAMPLE_HZ,
    FrameSource,
    FrameSourceUnavailableError,
    SdkFrameSource,
    VisionWorker,
)

__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_PROMPT",
    "DEFAULT_SAMPLE_HZ",
    "MAX_SAMPLE_HZ",
    "FrameSource",
    "FrameSourceUnavailableError",
    "SdkFrameSource",
    "VisionAuthMissingError",
    "VisionBadResponseError",
    "VisionClient",
    "VisionError",
    "VisionGatewayError",
    "VisionTimeoutError",
    "VisionWorker",
]
