"""Mock-only tests for reachy_mini_app.media_override.

No GStreamer pipeline, no robot, no network: planning, classification,
delegation, the bounded caps poll, primary→fallback chain strategies,
cleanup, and install/uninstall idempotency are exercised with fakes at
the module boundary (``mo.Gst`` / ``mo.GLib`` are swapped per-test).
"""

from types import SimpleNamespace

import pytest

from reachy_mini_app import media_override as mo
from reachy_mini.media.webrtc_client_gstreamer import GstWebRTCClient

# Captured at import time (before any monkeypatch of mo.Gst): the real
# PadLinkReturn enum. The fake Gst namespace carries it so _try_chain's
# ``pad.link(...) != Gst.PadLinkReturn.OK`` resolves under the fake too,
# and FakePad returns the genuine enum (OK is falsy) that the success-path
# tests depend on as the regression guard.
_REAL_PAD_LINK = mo.Gst.PadLinkReturn

RAW_CHAIN = ["videoconvert", "videoscale", "videorate"]
ENCODED_PRIMARY = [
    "queue",
    "rtph264depay",
    "h264parse",
    "avdec_h264",
    "videoconvert",
    "videoscale",
    "videorate",
]
ENCODED_FALLBACK = [
    "rtph264depay",
    "h264parse",
    "avdec_h264",
    "videoconvert",
    "videoscale",
    "videorate",
]


# ---------------------------------------------------------------- fakes


class FakeStructure:
    def __init__(self, name, encoding=None):
        self._name = name
        self._enc = encoding

    def get_name(self):
        return self._name

    def get_string(self, key):
        if key == "encoding-name":
            return self._enc
        return None


class FakeCaps:
    def __init__(self, structure):
        self._s = structure

    def get_size(self):
        return 1

    def get_structure(self, _index):
        return self._s

    def to_string(self):
        return f"<{self._s.get_name()}>"


class FakePad:
    def __init__(self, name, caps_sequence=(), link_ok=True):
        self._name = name
        self._caps = list(caps_sequence)
        self._linked = False
        self._link_ok = link_ok
        self.linked_to = []
        self.unlinked_from = []

    def get_name(self):
        return self._name

    def get_current_caps(self):
        return self._caps.pop(0) if self._caps else None

    def is_linked(self):
        return self._linked

    def link(self, target):
        # Mirror the real binding: Gst.Pad.link returns a PadLinkReturn
        # ENUM, not a bool — and PadLinkReturn.OK (value 0) is FALSY in
        # PyGObject. Returning the genuine enum here makes every success-
        # path test a regression guard: a truthiness check in _try_chain
        # would raise on these "successful" links.
        if not self._link_ok:
            return _REAL_PAD_LINK.REFUSED
        self._linked = True
        self.linked_to.append(target)
        return _REAL_PAD_LINK.OK

    def unlink(self, target):
        self._linked = False
        self.unlinked_from.append(target)


class FakeElement:
    def __init__(self, name):
        self._name = name
        self.synced = False
        self.links = []

    def get_name(self):
        return self._name

    def get_static_pad(self, direction):
        return f"{self._name}:{direction}"

    def link(self, other):
        # Mirror Gst.Element.link's type enforcement: it takes an ELEMENT,
        # not a pad (the deployed-run bug PR #30 exposed: mocks accepted
        # pads and never caught it).
        if not isinstance(other, FakeElement):
            raise TypeError(f"argument dest: Expected Gst.Element, but got {type(other).__name__}")
        self.links.append(other)
        return True

    def sync_state_with_parent(self):
        self.synced = True


class FakePipeline:
    def __init__(self):
        self.added = []
        self.removed = []

    def add(self, element):
        self.added.append(element)

    def remove(self, element):
        self.removed.append(element)


class FakeLogger:
    def __init__(self):
        self.records = []

    def _record(self, level, msg, args):
        self.records.append((level, msg % args if args else msg))

    def info(self, msg, *args):
        self._record("info", msg, args)

    def warning(self, msg, *args):
        self._record("warning", msg, args)


class FakeClient:
    def __init__(self):
        self.logger = FakeLogger()
        self._pipeline_record = FakePipeline()
        self._appsink_video = FakeElement("appsink_video")
        self.configured = 0

    def _configure_webrtcbin(self, _webrtcsrc):
        self.configured += 1


def fake_gst(make_results):
    """A fake ``Gst`` whose ElementFactory.make serves ``make_results``
    (name → element or None), recording creation order."""
    created_order = []

    def make(name, _factory_id=None):
        created_order.append(name)
        return make_results.get(name)

    return (
        SimpleNamespace(
            ElementFactory=SimpleNamespace(make=make),
            PadLinkReturn=_REAL_PAD_LINK,
        ),
        created_order,
    )


# ------------------------------------------------- plan_video_chain (pure)


def test_pad_link_ok_enum_is_falsy_in_pygobject():
    """Pins the trap that broke v1 / PR #30 / PR #32.

    Gst.Pad.link() returns a PadLinkReturn ENUM, not a bool — and
    PadLinkReturn.OK has value 0 and is FALSY in PyGObject (measured
    2026-12-29). ``if not pad.link(x)`` is therefore exactly inverted:
    it raises on success and proceeds on refusal. _try_chain must compare
    against the enum, never truthiness.
    """
    ok = mo.Gst.PadLinkReturn.OK
    assert int(ok) == 0
    assert bool(ok) is False
    assert mo.Gst.PadLinkReturn.REFUSED != ok


def test_plan_encoded_h264_primary_is_queue_then_depay_decode(monkeypatch):
    monkeypatch.setattr(mo, "_pick_decoder", lambda: "avdec_h264")
    primary, fallback, reason = mo.plan_video_chain("application/x-rtp", "H264")
    # Primary: the queue link that empirically persists (probe v2), linked
    # after caps exist, then webrtcsrc's own internal-chain shape
    # (parsebin ! encoded_filter ! decodebin3 per the strings map).
    assert primary == ENCODED_PRIMARY
    assert fallback == ENCODED_FALLBACK
    assert reason == "encoded H264 RTP"


def test_plan_encoded_other_codec_degrades_by_name(monkeypatch):
    monkeypatch.setattr(mo, "_pick_decoder", lambda: "avdec_h264")
    primary, fallback, reason = mo.plan_video_chain("application/x-rtp", "VP8")
    assert primary is None and fallback is None
    assert "unsupported" in reason


def test_plan_no_decoder_degrades_by_name(monkeypatch):
    monkeypatch.setattr(mo, "_pick_decoder", lambda: None)
    primary, fallback, reason = mo.plan_video_chain("application/x-rtp", "H264")
    # Encoded media cannot be decoded without a decoder — degrade by name.
    assert primary is None and fallback is None
    assert "no H264 decoder" in reason


def test_plan_raw_video_passthrough():
    primary, fallback, reason = mo.plan_video_chain("video/x-raw", None)
    assert primary == RAW_CHAIN
    assert fallback is None
    assert reason == "raw video"


def test_plan_unsupported_caps_degrades():
    primary, fallback, reason = mo.plan_video_chain("audio/x-rtp", "OPUS")
    assert primary is None and fallback is None
    assert "unsupported" in reason


# ------------------------------------------------- patched callback routing


def test_patched_cb_delegates_audio_to_sdk_original(monkeypatch):
    calls = []
    monkeypatch.setattr(mo, "_original_pad_added_cb", lambda *args: calls.append(args) or "orig")
    monkeypatch.setattr(
        mo, "_handle_video_pad", lambda *args: pytest.fail("video path must not run")
    )
    client = FakeClient()
    pad = FakePad("audio_0")
    result = mo._patched_pad_added_cb(client, "webrtcsrc", pad)
    assert result == "orig"
    assert calls == [(client, "webrtcsrc", pad)]
    assert client.configured == 0


def test_patched_cb_routes_video_to_override(monkeypatch):
    handled = []
    monkeypatch.setattr(
        mo, "_original_pad_added_cb", lambda *a: pytest.fail("audio path must not run")
    )
    monkeypatch.setattr(mo, "_handle_video_pad", lambda c, p: handled.append((c, p)))
    client = FakeClient()
    pad = FakePad("video_0")
    mo._patched_pad_added_cb(client, "webrtcsrc", pad)
    assert handled == [(client, pad)]
    assert client.configured == 1  # _configure_webrtcbin parity with the SDK


# ------------------------------------------------- chain build (fake Gst)


def test_build_chain_encoded_primary_links_and_syncs(monkeypatch):
    monkeypatch.setattr(mo, "_pick_decoder", lambda: "avdec_h264")
    elements = {name: FakeElement(name) for name in ENCODED_PRIMARY}
    fake_gst_mod, order = fake_gst(elements)
    monkeypatch.setattr(mo, "Gst", fake_gst_mod)
    client = FakeClient()
    pad = FakePad("video_0")
    caps = FakeCaps(FakeStructure("application/x-rtp", "H264"))

    assert mo._build_video_chain(client, pad, caps) is True
    assert order == ENCODED_PRIMARY  # primary succeeded — fallback never ran
    assert client._pipeline_record.added == [elements[n] for n in ENCODED_PRIMARY]
    # pad → queue (the persisting link, made after caps exist); chain hops
    # element-to-element; tail → appsink.
    assert pad.linked_to == ["queue:sink"]
    chain = [elements[n] for n in ENCODED_PRIMARY]
    for first, second in zip(chain, chain[1:]):
        assert second in first.links  # element-to-element
    assert chain[-1].links == [client._appsink_video]
    assert all(e.synced for e in chain)
    assert client._appsink_video.synced
    assert any(
        "video chain built (primary)" in msg for lvl, msg in client.logger.records if lvl == "info"
    )


def test_build_chain_falls_back_when_primary_link_fails(monkeypatch):
    monkeypatch.setattr(mo, "_pick_decoder", lambda: "avdec_h264")
    labels = []

    def fake_try(client, pad, caps, elements, label):
        labels.append(label)
        return label == "fallback"

    monkeypatch.setattr(mo, "_try_chain", fake_try)
    client = FakeClient()
    pad = FakePad("video_0")
    caps = FakeCaps(FakeStructure("application/x-rtp", "H264"))

    assert mo._build_video_chain(client, pad, caps) is True
    assert labels == ["primary", "fallback"]


def test_build_chain_all_strategies_fail_degrades_by_name(monkeypatch):
    monkeypatch.setattr(mo, "_pick_decoder", lambda: "avdec_h264")
    monkeypatch.setattr(mo, "_try_chain", lambda client, pad, caps, elements, label: False)
    client = FakeClient()
    pad = FakePad("video_0")
    caps = FakeCaps(FakeStructure("application/x-rtp", "H264"))

    assert mo._build_video_chain(client, pad, caps) is False
    assert any(
        "all chain strategies failed" in msg
        for lvl, msg in client.logger.records
        if lvl == "warning"
    )


def test_build_chain_idempotent_when_pad_linked():
    client = FakeClient()
    pad = FakePad("video_0")
    pad._linked = True
    assert mo._build_video_chain(client, pad, FakeCaps(FakeStructure("video/x-raw"))) is True
    assert client._pipeline_record.added == []


def test_build_chain_unsupported_caps_degrades_by_name():
    client = FakeClient()
    pad = FakePad("video_0")
    caps = FakeCaps(FakeStructure("audio/x-rtp", "OPUS"))
    assert mo._build_video_chain(client, pad, caps) is False
    assert client._pipeline_record.added == []
    assert any("degraded by name" in msg for lvl, msg in client.logger.records if lvl == "warning")


def test_try_chain_failure_cleans_up_and_unlinks(monkeypatch):
    elements = {name: FakeElement(name) for name in RAW_CHAIN}
    fake_gst_mod, _order = fake_gst(elements)
    monkeypatch.setattr(mo, "Gst", fake_gst_mod)
    client = FakeClient()
    pad = FakePad("video_0", link_ok=False)  # first hop fails
    caps = FakeCaps(FakeStructure("video/x-raw"))

    assert mo._try_chain(client, pad, caps, RAW_CHAIN, "primary") is False
    # Everything created is removed again; nothing left linked.
    assert client._pipeline_record.removed == client._pipeline_record.added
    assert len(client._pipeline_record.added) == len(RAW_CHAIN)
    assert pad.is_linked() is False
    assert any("cleaning up" in msg for lvl, msg in client.logger.records if lvl == "warning")


# ------------------------------------------------- bounded caps poll


def test_handle_video_pad_builds_immediately_when_caps_present(monkeypatch):
    built = []
    monkeypatch.setattr(mo, "_build_video_chain", lambda c, p, caps: built.append(caps) or True)
    monkeypatch.setattr(
        mo.GLib,
        "timeout_add",
        lambda *a, **k: pytest.fail("no poll needed when caps exist"),
    )
    client = FakeClient()
    caps = FakeCaps(FakeStructure("video/x-raw"))
    mo._handle_video_pad(client, FakePad("video_0", caps_sequence=[caps]))
    assert built == [caps]


def test_handle_video_pad_polls_until_caps_appear(monkeypatch):
    scheduled = []
    monkeypatch.setattr(mo.GLib, "timeout_add", lambda interval, cb: scheduled.append(cb) or 1)
    built = []
    monkeypatch.setattr(mo, "_build_video_chain", lambda c, p, caps: built.append(caps) or True)
    client = FakeClient()
    caps = FakeCaps(FakeStructure("application/x-rtp", "H264"))
    pad = FakePad("video_0", caps_sequence=[None, None, caps])  # entry + poll1 None, poll2 caps

    mo._handle_video_pad(client, pad)
    assert len(scheduled) == 1
    assert scheduled[0]() is True  # poll 1: caps still None → keep polling
    assert scheduled[0]() is False  # poll 2: caps appeared → build, stop
    assert built == [caps]


def test_handle_video_pad_poll_timeout_degrades_by_name(monkeypatch):
    monkeypatch.setattr(mo, "CAPS_POLL_MAX_TRIES", 2)
    scheduled = []
    monkeypatch.setattr(mo.GLib, "timeout_add", lambda interval, cb: scheduled.append(cb) or 1)
    client = FakeClient()
    mo._handle_video_pad(client, FakePad("video_0"))  # caps never appear

    assert scheduled[0]() is True
    assert scheduled[0]() is False  # tries exhausted → stop
    assert any("never appeared" in msg for lvl, msg in client.logger.records if lvl == "warning")


# ------------------------------------------------- install / uninstall


def test_install_uninstall_idempotent_and_restores():
    original = GstWebRTCClient._webrtcsrc_pad_added_cb
    try:
        assert mo.install_media_override() is True
        assert GstWebRTCClient._webrtcsrc_pad_added_cb is mo._patched_pad_added_cb
        assert mo.install_media_override() is False  # idempotent
        mo.uninstall_media_override()
        assert GstWebRTCClient._webrtcsrc_pad_added_cb is original
        mo.uninstall_media_override()  # no-op, must not raise
        assert mo._installed is False
    finally:
        GstWebRTCClient._webrtcsrc_pad_added_cb = original
        mo._installed = False
