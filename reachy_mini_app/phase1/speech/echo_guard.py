"""Echo guard for the realtime duplex session.

The robot's session uses ``aec_mode: none``: it hears its own reply through
its own speaker. Without a guard it would transcribe and react to itself in a
loop. While reply audio is playing, and for a cooldown window after playback,
reaction processing is suppressed (named suppression ``self_echo_guard``).
The mic stream itself keeps flowing (the producer is never stopped).
"""

from __future__ import annotations

import logging
import time
from typing import Callable

log = logging.getLogger(__name__)

#: Default echo-guard cooldown after playback ends (seconds).
DEFAULT_ECHO_COOLDOWN_S = 1.5

#: Named suppression surfaced in the status block.
SELF_ECHO_GUARD = "self_echo_guard"


class EchoGuard:
    """Suppresses reaction processing during reply playback + cooldown.

    :meth:`mark_playback_started` is called when the reply begins playing;
    :meth:`mark_playback_ended` when it finishes (cooldown starts then).
    :meth:`is_suppressed` is true while playing and during the cooldown.
    """

    def __init__(
        self,
        cooldown_s: float = DEFAULT_ECHO_COOLDOWN_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.cooldown_s = float(cooldown_s)
        self._clock = clock
        self._playing = False
        self._cooldown_until: float = 0.0

    def mark_playback_started(self) -> None:
        self._playing = True

    def mark_playback_ended(self) -> None:
        self._playing = False
        self._cooldown_until = self._clock() + self.cooldown_s
        log.info("echo guard cooldown until %f", self._cooldown_until)

    def is_suppressed(self) -> bool:
        return self._playing or self._clock() < self._cooldown_until

    def snapshot(self) -> dict[str, object]:
        return {
            "suppressed": self.is_suppressed(),
            "playing": self._playing,
            "cooldown_until": self._cooldown_until,
            "cooldown_s": self.cooldown_s,
        }


__all__ = ["DEFAULT_ECHO_COOLDOWN_S", "SELF_ECHO_GUARD", "EchoGuard"]
