"""Duplex realtime probe: does Thor's /v1/realtime session answer with audio?

Feeds the known clean Hebrew phrase through input_audio_buffer.append, arms
response.create (mirroring the app client's duplex mode), and timestamps every
event: transcription.completed, response.created, response.text.done,
response.audio.delta (first + count), response.done, error. Bounded: 35 s.
"""
import asyncio, base64, json, os, pathlib, sys, time, wave

import websockets

# Repo root = parent of scripts/ — portable across hosts (no hardcoded home).
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent))
from reachy_mini_app.phase1.speech.realtime_client import normalize_realtime_url

RAW_URL = os.environ["REACHY_REALTIME_URL"]
URL = normalize_realtime_url(RAW_URL, 16000)
KEY = os.environ.get("REACHY_REALTIME_API_KEY", "")
# Test phrase: WAV path (argv[1]) or the default on-host phrase file.
WAV = sys.argv[1] if len(sys.argv) > 1 else "/tmp/phrase-he-16k.wav"
DEADLINE = 35.0

t0 = time.monotonic()
events = []

def ts():
    return round(time.monotonic() - t0, 2)

def headers():
    h = {}
    if KEY:
        h["Authorization"] = "Bearer " + KEY
    return h

async def main():
    try:
        ws = await websockets.connect(URL, additional_headers=headers(), max_size=2**24)
    except TypeError:
        ws = await websockets.connect(URL, extra_headers=headers(), max_size=2**24)
    print("connected at %.2fs" % ts())

    # wait for session.created
    first = json.loads(await asyncio.wait_for(ws.recv(), timeout=8))
    print("handshake: %s at %.2fs" % (first.get("type"), ts()))
    print("session config: %s" % json.dumps(first)[:400])
    if first.get("type") != "session.created":
        print("UNEXPECTED handshake:", json.dumps(first)[:200])

    # arm duplex (mirrors app client: response.create once, session-level)
    await ws.send(json.dumps({"type": "response.create"}))
    print("response.create armed at %.2fs" % ts())

    # stream the phrase (16 kHz mono PCM16; 100 ms chunks), THEN keep
    # streaming silence like the app's continuous mic stream, so server_vad
    # can judge speech-end and commit the turn.
    with wave.open(WAV, "rb") as w:
        pcm = w.readframes(w.getnframes())
    chunk = 3200  # 100 ms at 16 kHz
    for i in range(0, len(pcm), chunk):
        await ws.send(json.dumps({"type": "input_audio_buffer.append",
                                  "audio": base64.b64encode(pcm[i:i + chunk]).decode()}))
        await asyncio.sleep(0.1)
    print("audio fed: %d bytes (%.2fs) done at %.2fs" % (len(pcm), len(pcm) / 32000, ts()))
    silence = b"\x00" * chunk
    sil_b64 = base64.b64encode(silence).decode()
    for _ in range(40):  # 4 s of trailing silence
        await ws.send(json.dumps({"type": "input_audio_buffer.append", "audio": sil_b64}))
        await asyncio.sleep(0.1)
    print("trailing silence fed at %.2fs" % ts())

    # read events until deadline
    deltas = 0
    delta_bytes = 0
    first_delta_ts = None
    while time.monotonic() - t0 < DEADLINE:
        try:
            raw = await asyncio.wait_for(ws.recv(), timeout=3.0)
        except asyncio.TimeoutError:
            continue
        except websockets.exceptions.ConnectionClosed:
            print("connection closed at %.2fs" % ts())
            break
        try:
            ev = json.loads(raw)
        except json.JSONDecodeError:
            continue
        et = ev.get("type", "?")
        if et == "response.audio.delta":
            deltas += 1
            delta_bytes += len(base64.b64decode(ev.get("delta", "")))
            if first_delta_ts is None:
                first_delta_ts = ts()
                print("FIRST AUDIO DELTA at %.2fs" % first_delta_ts)
        elif et == "conversation.item.input_audio_transcription.completed":
            print("transcription at %.2fs: %r" % (ts(), ev.get("text", "")))
        elif et == "response.text.done":
            print("reply text at %.2fs: %r" % (ts(), ev.get("text", "")))
        elif et in ("response.created", "response.done", "error",
                    "input_audio_buffer.speech_started",
                    "input_audio_buffer.speech_stopped"):
            print("%s at %.2fs %s" % (et, ts(), json.dumps(ev)[:160]))
        if et == "response.done":
            break
        if et == "error":
            break

    print("--- verdict ---")
    print("audio deltas: %d (%d bytes, first at %s)" % (deltas, delta_bytes, first_delta_ts))
    if deltas:
        print("REPLY AUDIO: WORKS — session answered with TTS audio")
    else:
        print("REPLY AUDIO: ABSENT — no response.audio.delta within %.0fs" % DEADLINE)
    await ws.close()

asyncio.run(main())