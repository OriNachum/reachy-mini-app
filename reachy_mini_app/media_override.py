"""App-level override for the SDK's WebRTC video pad routing.

Root cause (probe-confirmed, §10 entry 58 gate — read-only pad probe run
against the live daemon, logged in /tmp/probe-pads2.log on Thor):

  * webrtcsrc exposes received pads named ``video_%u`` / ``audio_%u`` and
    hands the consumer ENCODED media — the video pad's caps are
    ``application/x-rtp`` (H264, pt=97, constrained-baseline) while
    unlinked; its internal decode path (rtph264depay/h264parse/decodebin3)
    is lazy and not wired to the output pad.
  * The SDK's ``_webrtcsrc_pad_added_cb`` builds
    ``queue → videoconvert → videoscale → videorate → appsink(BGR)`` and
    links at pad-added time — BEFORE caps exist. The link negotiates
    nothing: the pad ends up linked with ``caps=None``, webrtcsrc's decode
    output never propagates through it, ``appsink_video`` never sees a
    sample, ``get_frame_jpeg()`` returns None, and the vision lane
    degrades by name (``frame_source_unavailable``).

Operator decision (2026-12-29, verbatim): "But old code can be controlled
by our app. So we retain and and use it for now?" → "I confirm that
change." Design: retain the vendor SDK untouched; ship the corrected
routing as a startup override in reachy-mini-app — the same pattern as
the shipped ``app.daemon_on_localhost = False`` pin override. The
SDK-fork patch (OriNachum/reachy_mini) is the eventual home for this
fix; the override is then removed.

What the override does:

  * Wraps ``GstWebRTCClient._webrtcsrc_pad_added_cb``.
  * Audio pads delegate to the untouched original handler (the audio
    receive defect stays entry 53 / V3 wave — not this fix).
  * Video pads get caps-driven chain construction: wait for caps
    (bounded poll — pad-added fires before caps), then build a chain
    that can actually negotiate the offered caps:

      encoded (application/x-rtp, H264):
        rtph264depay → h264parse → avdec_h264 → videoconvert →
        videoscale → videorate → appsink(BGR)
      raw (video/x-raw):
        videoconvert → videoscale → videorate → appsink(BGR)

  * The ``get_frame_jpeg()`` contract is preserved; on any failure the
    lane degrades by name (``frame_source_unavailable``) exactly as
    before — no crash, no retry storm, no silent state.

Decoder note: ``avdec_h264`` (libav) is preferred — system-memory
output, negotiates directly into ``videoconvert``. Jetson hardware
decode (``nvv4l2decoder``) is deliberately NOT used here: its NVMM
output would need an ``nvvidconv`` hop; 720p30 CPU decode is trivial
on Thor. ``openh264dec`` is the fallback if libav is absent.
"""

from __future__ import annotations

import logging
from typing import Callable, Optional

from gi.repository import GLib, Gst  # noqa: E402

from reachy_mini.media.webrtc_client_gstreamer import GstWebRTCClient

LOG = logging.getLogger(__name__)

VIDEO_PAD_PREFIX = "video"

# Bounded caps wait: pad-added fires before caps exist (probe-confirmed).
CAPS_POLL_INTERVAL_MS = 200
CAPS_POLL_MAX_TRIES = 75  # 75 × 200 ms = 15 s

# Decoder preference order; nvv4l2decoder excluded on purpose (NVMM output
# would need an nvvidconv hop — see module docstring).
DECODER_CANDIDATES = ("avdec_h264", "openh264dec")

# The SDK handler captured at import time; audio pads (and anything not
# video-named) delegate to it untouched.
_original_pad_added_cb: Callable = GstWebRTCClient._webrtcsrc_pad_added_cb

_installed = False


def _pick_decoder() -> Optional[str]:
    """First available H264 decoder, else None (named degradation)."""
    for name in DECODER_CANDIDATES:
        if Gst.ElementFactory.find(name) is not None:
            return name
    return None


def plan_video_chain(cap_name: str, encoding_name: str) -> tuple[Optional[list[str]], str]:
    """Pure planning: caps structure name (+ encoding) → chain element names.

    Returns ``(elements, reason)``; ``elements is None`` means the lane
    degrades by name with ``reason``. Testable without GStreamer objects.
    """
    if cap_name == "application/x-rtp":
        if (encoding_name or "").upper() != "H264":
            return None, f"unsupported RTP encoding {encoding_name!r}"
        decoder = _pick_decoder()
        if decoder is None:
            return None, "no H264 decoder available"
        return (
            ["rtph264depay", "h264parse", decoder, "videoconvert", "videoscale", "videorate"],
            "encoded H264 RTP",
        )
    if cap_name.startswith("video/x-raw"):
        return ["videoconvert", "videoscale", "videorate"], "raw video"
    return None, f"unsupported caps {cap_name!r}"


def _caps_brief(caps) -> str:
    """Short caps description for logs (never raises)."""
    try:
        structure = caps.get_structure(0)
        name = structure.get_name()
        enc = structure.get_string("encoding-name")
        return f"{name}" + (f"/{enc}" if enc else "")
    except Exception:  # noqa: BLE001
        return "<unprintable caps>"


def _build_video_chain(client: GstWebRTCClient, pad, caps) -> bool:
    """Create + link the video chain for negotiated ``caps``. Idempotent."""
    if pad.is_linked():
        return True
    structure = caps.get_structure(0)
    elements, reason = plan_video_chain(
        structure.get_name(), structure.get_string("encoding-name") or ""
    )
    if elements is None:
        client.logger.warning(
            "media_override: video pad degraded by name (%s) — "
            "get_frame_jpeg stays None, lane reports frame_source_unavailable",
            reason,
        )
        return False

    created = []
    try:
        client.logger.info(
            "media_override: pad %r caps=%s → planned chain: %s",
            pad.get_name(),
            _caps_brief(caps),
            " → ".join(elements),
        )
        for name in elements:
            element = Gst.ElementFactory.make(name)
            if element is None:
                raise RuntimeError(f"element {name!r} unavailable")
            client._pipeline_record.add(element)
            created.append(element)
        if not pad.link(created[0].get_static_pad("sink")):
            raise RuntimeError("pad → chain-head link failed")
        for first, second in zip(created, created[1:]):
            if not first.link(second.get_static_pad("sink")):
                raise RuntimeError(f"{first.get_name()} → {second.get_name()} link failed")
        if not created[-1].link(client._appsink_video):
            raise RuntimeError("chain tail → appsink link failed")
        for element in created:
            element.sync_state_with_parent()
        client._appsink_video.sync_state_with_parent()
    except Exception as exc:  # noqa: BLE001
        client.logger.warning(
            "media_override: video chain build failed (%s) — pad %r caps=%s, "
            "planned=%s — degrading by name",
            exc,
            pad.get_name(),
            _caps_brief(caps),
            " → ".join(elements) if elements else "<none>",
        )
        for element in created:
            try:
                client._pipeline_record.remove(element)
            except Exception:  # noqa: BLE001
                pass
        return False

    client.logger.info(
        "media_override: video chain built: %s (pad caps: %s)",
        " → ".join(elements),
        _caps_brief(caps),
    )
    return True


def _handle_video_pad(client: GstWebRTCClient, pad) -> None:
    """Caps-driven video handling: build now if caps exist, else bounded poll."""
    caps = pad.get_current_caps()
    if caps is not None and caps.get_size() > 0:
        _build_video_chain(client, pad, caps)
        return

    state = {"tries": 0}

    def _poll() -> bool:
        state["tries"] += 1
        current = pad.get_current_caps()
        if current is not None and current.get_size() > 0:
            _build_video_chain(client, pad, current)
            return False
        if state["tries"] >= CAPS_POLL_MAX_TRIES:
            client.logger.warning(
                "media_override: video pad caps never appeared within %d ms — "
                "lane degrades by name (frame_source_unavailable)",
                CAPS_POLL_INTERVAL_MS * CAPS_POLL_MAX_TRIES,
            )
            return False
        return True

    GLib.timeout_add(CAPS_POLL_INTERVAL_MS, _poll)


def _patched_pad_added_cb(self: GstWebRTCClient, webrtcsrc, pad):
    """Classified by pad name at pad-added time (caps not yet present);
    caps drive chain construction. Audio delegates to the SDK original."""
    name = pad.get_name() or ""
    if name.startswith(VIDEO_PAD_PREFIX):
        self._configure_webrtcbin(webrtcsrc)
        _handle_video_pad(self, pad)
        return None
    return _original_pad_added_cb(self, webrtcsrc, pad)


def install_media_override() -> bool:
    """Install the override on ``GstWebRTCClient``. Idempotent.

    Returns True if newly installed, False if already installed.
    """
    global _installed
    if _installed:
        return False
    GstWebRTCClient._webrtcsrc_pad_added_cb = _patched_pad_added_cb
    _installed = True
    LOG.info("media_override installed: caps-driven video pad routing (audio untouched)")
    return True


def uninstall_media_override() -> None:
    """Restore the SDK's original handler (used by tests / rollback)."""
    global _installed
    if not _installed:
        return
    GstWebRTCClient._webrtcsrc_pad_added_cb = _original_pad_added_cb
    _installed = False
