"""VisionClient — gateway-backed VLM client for the phase1 vision toggle.

Wire contract (inherited, recorded 2026-12-28 via bearer, §10 entries 54-55):
- OpenAI-shaped POST {backend}/v1/chat/completions; model id
  ``nemotron-3.5-super-vl``; image as an ``image_url`` content part carrying
  a ``data:`` URL (base64 JPEG); ``Authorization: Bearer <gateway key>`` —
  the same key the app holds for realtime
  (``REACHY_REALTIME_API_KEY``, resolved presence-only by
  ``phase1/config.py`` ``resolve()``).
- The key never appears in exception text (D3 discipline): transport errors
  are redacted before they surface.

Design:
- Injectable transport: a callable ``(url, headers, body_bytes, timeout) ->
  (status:int, body:bytes)`` that may raise. Tests inject fakes; production
  uses the stdlib urllib POST default (no gateway call in tests).
- ``describe_image(jpeg_bytes, prompt)`` returns an outcome dict
  ``{ok, text, finish_reason?, usage?}`` on success, or raises a typed
  ``VisionError`` subclass (``gateway_error`` / ``timeout`` /
  ``auth_missing`` / ``bad_response``) on failure.
"""

from __future__ import annotations

import base64
import json
import logging
import socket
import urllib.error
import urllib.request
from typing import Any, Callable

LOG = logging.getLogger(__name__)

DEFAULT_MODEL = "nemotron-3.5-super-vl"
DEFAULT_PROMPT = "What is in this image? Answer concisely."
# Nemotron-VL vision inference measured ~10.5 s end-to-end for a 720p frame
# (2026-12-29, Thor -> gateway -> mjolnir worker); the prior 10 s default
# timed out every sample by a ~0.5 s margin, so the lane never succeeded.
# ~3x headroom here. Production resolves PHASE1_VISION_TIMEOUT_S in
# phase1.config and main passes it in, so this default only governs direct
# (test) construction; keep it consistent with config.DEFAULT_VISION_TIMEOUT_S.
DEFAULT_TIMEOUT = 30.0
CHAT_PATH = "/v1/chat/completions"


# --------------------------------------------------------------------------
# Typed failures (the gateway key is redacted from every message)
# --------------------------------------------------------------------------


class VisionError(Exception):
    """Base class for all vision-client failures."""


class VisionAuthMissingError(VisionError):
    """No gateway key available (named failure: ``auth_missing``)."""


class VisionGatewayError(VisionError):
    """The gateway returned a non-success HTTP status or the request failed
    (named failure: ``gateway_error``)."""


class VisionTimeoutError(VisionError):
    """The request timed out (named failure: ``timeout``)."""


class VisionBadResponseError(VisionError):
    """The gateway response was not the expected OpenAI-shaped JSON
    (named failure: ``bad_response``)."""


# --------------------------------------------------------------------------
# Default transport (stdlib urllib; nothing is opened unless called)
# --------------------------------------------------------------------------


def _default_transport(
    url: str, headers: dict[str, str], body: bytes, timeout: float
) -> tuple[int, bytes]:
    """Blocking POST via stdlib urllib. Returns ``(status, body)``."""
    req = urllib.request.Request(url, data=body, headers=dict(headers), method="POST")
    with urllib.request.urlopen(req, timeout=timeout) as resp:  # nosec B310
        return resp.status, resp.read()


# --------------------------------------------------------------------------
# Client
# --------------------------------------------------------------------------


class VisionClient:
    """Synchronous VLM client to the gateway ``/v1/chat/completions`` endpoint.

    ``api_key_getter`` is a callable ``() -> str | None`` resolving the bearer
    key presence-only (it is never logged or printed). ``transport`` is
    injectable ``(url, headers, body, timeout) -> (status, body)``; tests
    inject fakes, production uses the stdlib urllib default.
    """

    def __init__(
        self,
        backend_url: str,
        api_key_getter: Callable[[], str | None],
        transport: Callable[[str, dict[str, str], bytes, float], tuple[int, bytes]] | None = None,
        model: str = DEFAULT_MODEL,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.backend_url = backend_url.rstrip("/")
        self._api_key_getter = api_key_getter
        self._transport = transport if transport is not None else _default_transport
        self.model = model
        self.timeout = float(timeout)

    # -- internal -----------------------------------------------------------

    def _key(self) -> str | None:
        try:
            return self._api_key_getter()
        except Exception:
            return None

    def _redact(self, text: str) -> str:
        """Scrub the gateway key out of any string before it surfaces."""
        key = self._key()
        if key:
            text = text.replace(key, "***REDACTED***")
        return text

    def _auth_headers(self) -> dict[str, str]:
        """Presence-resolved auth: unset key -> no header; a set key travels
        verbatim as the Bearer value."""
        key = self._key()
        if not key:
            return {}
        return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}

    def _payload(self, jpeg_bytes: bytes, prompt: str) -> bytes:
        b64 = base64.b64encode(bytes(jpeg_bytes)).decode("ascii")
        payload = {
            "model": self.model,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": prompt},
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:image/jpeg;base64,{b64}"},
                        },
                    ],
                }
            ],
        }
        return json.dumps(payload).encode("utf-8")

    # -- public API ---------------------------------------------------------

    def describe_image(self, jpeg_bytes: bytes, prompt: str = DEFAULT_PROMPT) -> dict[str, Any]:
        """Describe one JPEG frame.

        Returns an outcome dict ``{ok, text, finish_reason?, usage?}`` on
        success. Raises a typed :class:`VisionError` subclass on any failure;
        the key value never appears in any exception message.
        """
        key = self._key()
        if not key:
            raise VisionAuthMissingError("auth_missing: no vision gateway key configured")
        url = self.backend_url + CHAT_PATH
        headers = self._auth_headers()
        body = self._payload(jpeg_bytes, prompt)
        try:
            status, raw = self._transport(url, headers, body, self.timeout)
        except socket.timeout as exc:
            raise VisionTimeoutError(
                self._redact(f"timeout: gateway request timed out ({exc})")
            ) from exc
        except urllib.error.URLError as exc:
            reason = getattr(exc, "reason", exc)
            if isinstance(reason, socket.timeout):
                raise VisionTimeoutError(
                    self._redact(f"timeout: gateway request timed out ({reason})")
                ) from exc
            raise VisionGatewayError(
                self._redact(f"gateway_error: gateway request failed ({reason})")
            ) from exc
        except Exception as exc:  # any other transport failure -> gateway_error
            raise VisionGatewayError(
                self._redact(f"gateway_error: gateway request failed ({exc})")
            ) from exc

        if not (200 <= status < 300):
            raise VisionGatewayError(self._redact(f"gateway_error: gateway returned HTTP {status}"))
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
            raise VisionBadResponseError(
                self._redact(f"bad_response: gateway body is not JSON ({exc})")
            ) from exc
        if not isinstance(payload, dict) or "choices" not in payload:
            raise VisionBadResponseError("bad_response: gateway body lacks 'choices'")
        choices = payload["choices"]
        if not isinstance(choices, list) or not choices:
            raise VisionBadResponseError("bad_response: gateway 'choices' is empty")
        first = choices[0]
        message = first.get("message") if isinstance(first, dict) else None
        text = message.get("content") if isinstance(message, dict) else None
        if not isinstance(text, str):
            text = ""
        outcome: dict[str, Any] = {"ok": True, "text": text}
        if "finish_reason" in first:
            outcome["finish_reason"] = first["finish_reason"]
        if isinstance(payload.get("usage"), dict):
            outcome["usage"] = payload["usage"]
        return outcome


__all__ = [
    "DEFAULT_MODEL",
    "DEFAULT_PROMPT",
    "VisionAuthMissingError",
    "VisionBadResponseError",
    "VisionClient",
    "VisionError",
    "VisionGatewayError",
    "VisionTimeoutError",
]
