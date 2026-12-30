# Deploying reachy-mini-app on Jetson Thor — operator runbook

Status: assets landed 2026-12-28 (task W3). **Executed** — Thor install
(INT-2) and the first supervised session (INT-3) ran against the robot
2026-12-28; §3.1/§6/§8 carry the measured results (runbook entries 53 in
`phase1-integrate.md` §10). The robot side (daemon + behavior engine)
remains untouched by this deployment.

Operator directive of record: *"The app installed on Thor controlling the
robot over wifi. The robot side or cm4 has the daemon and support side."*

## 1. Topology

```
┌─────────────────────────┐        Wi-Fi (wlP1p1s0)         ┌──────────────────────┐
│ Jetson AGX Thor          │  192.168.1.146/24              │ Reachy Mini (CM4)   │
│ Ubuntu, Python 3.12.3    │        ✗ AP client isolation  │ daemon :8000        │
│ tailscale 100.105.216.63 │  ─────── tailscale ───────►   │ :8000 (HTTP)        │
│ reachy-mini-app (:8042)  │  100.68.142.13:8000 ✓ HTTP200 │ :8443 (media)       │
└─────────────────────────┘                                └──────────────────────┘
        │
        └── core (wired, 192.168.1.140) reaches BOTH paths; orin (wired,
            192.168.1.138) too. The isolation blocks Thor→robot only.
```

- App runtime lives on **Thor**; the daemon + behavior engine live on the
  **robot side (CM4)** and are untouched by this deployment.
- The app connects remotely via the `REACHY_APP_HOST` pin → the SessionFlow
  path in `reachy_mini_app/main.py` (health gate → state read → bounded media
  acquire → explicit webrtc + host pin → release on shutdown).

## 2. Measured isolation evidence (2026-12-28, recorded from Thor)

Measured by the main agent, read-only, from Thor (`ssh thor`):

| Probe | Result |
|---|---|
| `ping 192.168.1.162` from Thor | **FAILS** |
| `curl http://192.168.1.162:8000/api/daemon/status` from Thor | **exit 7** (connection refused/unreachable) |
| Thor → wired peers: core `192.168.1.140`, orin `192.168.1.138` | **reachable** |
| `curl http://100.68.142.13:8000/api/daemon/status` from Thor (tailscale) | **HTTP 200**, `daemon_status` `state=running`, `backend_status.ready=true` |
| core (wired) → both robot paths | reachable |

Conclusion: Thor's Wi-Fi cannot reach the robot's LAN IP because of **AP
client isolation** on the router (Thor reaches wired peers but not the
wireless robot). The deployment host pin is therefore the **tailscale
address**, `http://100.68.142.13:8000`. Fixing AP isolation is a
router/infra item for the operator (§9) — documented, not applied here.

**Update (INT-3, 2026-12-28, measured later the same day):** `curl
http://192.168.1.162:8000/api/daemon/status` from Thor now answers
**HTTP 200**, and gate-faithful TCP probes reach the robot's `:8443`
from Thor on BOTH paths. The isolation posture has changed (router
config or an earlier probe artifact — not re-litigated here); the
configured pin stays tailscale (it is the measured-good path of record).
Re-measure before switching the pin to the LAN alternative.

## 3. Install (idempotent)

On Thor, as the operator user:

```bash
git clone https://github.com/OriNachum/reachy-mini-app ~/reachy-mini-app  # first time only
bash ~/reachy-mini-app/deploy/thor/install.sh
```

`deploy/thor/install.sh` is idempotent (`set -euo pipefail`):

1. clone-or-pull: fast-forward `git pull --ff-only` if `~/reachy-mini-app`
   exists, otherwise clone;
2. `uv sync` in it (uv 0.13.5 at `/snap/bin/uv` on Thor; 147G free measured
   2026-12-28);
3. create `~/.config/reachy-app/reachy-app.env` from
   `deploy/thor/reachy-app.env.template` **only if absent** — an existing
   operator config is never overwritten;
4. print the next-step commands.

It installs **no autostart** and reads/writes **no secrets**.

Re-run any time to update: the pull + `uv sync` repeat safely; the env file
is left alone.

### 3.1 Media-stack prerequisites (INT-3, measured 2026-12-28)

The app's WebRTC media backend needs two system pieces that `install.sh`
does NOT install (they are robot-stack binaries, pinned + checksummed —
install once per host, disclosed to the operator):

1. **libnice GStreamer elements** (`nicesrc`/`nicesink`, required by
   `webrtcbin`): `sudo apt-get install -y gstreamer1.0-nice`.
2. **`webrtcsrc`/`webrtcsink`** (gst-plugins-rs WebRTC — not in any Debian
   suite): the vendor's prebuilt aarch64 release
   `pollen-robotics/microduck-gst-plugins` **v3** (pinned; MANIFEST: gst-plugins-rs
   0.15.3 + one webrtcsink patch; build scripts Apache-2.0):

   ```bash
   curl -sL -o mgp.tar.gz https://github.com/pollen-robotics/microduck-gst-plugins/releases/download/v3/microduck-gst-plugins-v3-aarch64.tar.gz
   curl -sL -o mgp.tar.gz.sha256 https://github.com/pollen-robotics/microduck-gst-plugins/releases/download/v3/microduck-gst-plugins-v3-aarch64.tar.gz.sha256
   sha256sum -c mgp.tar.gz.sha256   # must print OK — pin the version, verify every time
   sudo mkdir -p /usr/local/lib/gstreamer-1.0
   sudo tar -xzf mgp.tar.gz -C /usr/local/lib/gstreamer-1.0 --strip-components=1
   ```

   On Thor the `libgstrockchipmpp.so` was then REMOVED from the plugin dir
   (no Rockchip SoC on Thor; it only produced a load warning).

3. **`GST_PLUGIN_PATH` must point at the plugin dir** — `/usr/local/lib/
   gstreamer-1.0` is NOT in Thor's default GStreamer scan path (measured:
   bare `gst-inspect-1.0 webrtcsrc` fails until the env var is set). The
   start command (§6) exports it; the SDK's own robot-side launcher does
   the same (`daemon/app/services/wireless/launcher.sh`).

Verify after install: `GST_PLUGIN_PATH=/usr/local/lib/gstreamer-1.0 gst-inspect-1.0 webrtcsrc`
→ factory details, no warnings.

## 4. Config (the only place IPs live)

`~/.config/reachy-app/reachy-app.env` (template:
`deploy/thor/reachy-app.env.template`):

- `REACHY_APP_HOST=http://100.68.142.13:8000` — the measured-good tailscale
  pin. The LAN alternative `http://192.168.1.162:8000` ships **commented**,
  to be switched on only once AP client isolation is fixed.
- `REACHY_REALTIME_URL` — commented placeholder (`wss://…`); the operator
  fills in their gateway. Measured on Thor (2026-12-28, §10 entry 45): the
  gateway runs on this host → set `REACHY_REALTIME_URL=ws://localhost:8000`.
- `REACHY_REALTIME_API_KEY` — **protected (D3)**: never in the template,
  never committed, never printed. Operator sets it in the local uncommitted
  env file only; the runtime reads it by env presence and never logs it.
- `PHASE1_MIC_SOURCE=none`, `PHASE1_FEATURE_DEMO_MOTION=off` — supervised
  posture (§6).
- `PHASE1_SPOOL_DIR` / `PHASE1_HAT_DIR` — **O1 RESOLVED (2026-12-30, §10
  entry 68): Thor-local spool.** sshfs / spool-on-orin was rejected on
  robustness (a dropped mount is a silent failure; the spool is
  runtime/observational state, durable models stay on orin). On operator go,
  uncomment with the decided value:
  `PHASE1_SPOOL_DIR=/home/thor/.local/state/reachy-spool` (absolute path —
  systemd EnvironmentFile does not expand `~`). `PHASE1_HAT_DIR` stays
  commented until a hat is configured.

## 5. Pre-start gate checks (exit code IS the contract)

Before **every** session, from the repo on Thor:

```bash
set -a; . ~/.config/reachy-app/reachy-app.env; set +a

# 1. T3 health gate (scripts/unit_health.py — exit 0 = start, exit 1 = do NOT start)
python3 scripts/unit_health.py "$REACHY_APP_HOST"

# 2. read-only supervision snapshot (JSON line + human summary)
bash deploy/thor/supervise.sh
```

`unit_health.py` checks: daemon answers, `state=running`, `no_media` false,
`camera_specs_name` set, backend error unset, and the media half — either
`:8443` open, or the documented resting state (`media_released=true`).
`supervise.sh` additionally reports motor mode and media ownership (§6).

**Do not start a session if either check fails.** The gate is the same one
the SessionFlow runs internally first; failing it pre-start avoids a
mid-session abort.

## 6. Operator-start discipline (D4) and supervised posture

**D4 (decided 2026-12-28): operator-started sessions, NO boot autostart.**
The app is started by hand, in the foreground, and stopped by hand
(Ctrl-C). Nothing in these assets enables autostart.

What *supervised posture* means:

- The app runs as a **proposer / speech bridge**: it listens to the operator
  lane and proposes actions; the **deterministic behavior engine on the
  robot remains the motion authority**.
- `PHASE1_FEATURE_DEMO_MOTION=off` — the demo motion loop is OFF. (Forward-
  compat flag: the current runtime gates the demo loop in code; the flag
  documents the intended posture.)
- **Single media owner**: one owner of the media hardware at a time. If
  `media_released=false` (`supervise.sh` reports who holds it — e.g. the
  presence engine), **do not start a media session over it**. Wait for the
  owner to release.
- Start/stop is manual and bounded: start → work → Ctrl-C → SessionFlow
  releases media exactly once (only if this session acquired).

**The start command (verified working on Thor, INT-3 2026-12-28):**

```bash
cd ~/reachy-mini-app
set -a; . ~/.config/reachy-app/reachy-app.env; set +a
export GST_PLUGIN_PATH=/usr/local/lib/gstreamer-1.0   # §3.1 — required
uv run python -m reachy_mini_app.main                  # foreground; Ctrl-C to stop
```

Foreground is deliberate (D4): the operator watches the first session's
log lines. For a background supervised run, redirect to a log file and
detach stdin (`nohup ... > session.log 2>&1 < /dev/null &`) — without
`< /dev/null` the ssh channel hangs on the background process.

## 7. Stop / restore

- Stop: Ctrl-C in the app's foreground. SessionFlow releases media exactly
  once, and only if this session acquired it; the daemon and its engine are
  never touched by the app.
- Restore target state: daemon `state=running` with the behavior engine
  holding the unit, media released at rest — verify with
  `bash deploy/thor/supervise.sh` after stopping (`state=running`,
  `media_owner: at rest`).

### Droop warning

If the daemon's `motor_control_mode` is not `enabled` (torque off), the head
has **droop risk ~24° if left unattended** (`supervise.sh` names this
warning). The boot torque-enabler on the robot re-holds the head when its
service runs; a supervised app session must never leave the unit
torque-off unattended.

## 8. Troubleshooting

| Symptom | Cause / fix |
|---|---|
| `unit_health.py` / `supervise.sh` cannot reach the daemon from Thor | AP client isolation (§2): use the tailscale pin `http://100.68.142.13:8000` (default in the template). The LAN pin only works after the router fix (§9). |
| HTTP `:8000` answers but `:8443` refuses while `media_released=false` | The documented **media-half failure mode**: the media half never started. `unit_health.py` exits 1 on this — do not start; restart the daemon side is an operator move on the robot. |
| `media_released=false`, media held | Another owner (presence engine) holds media. Single-media-owner rule: wait for release; never steal. |
| `state != running` | Daemon not running on the robot side — operator move on the robot; the app side cannot fix it. |
| `backend_status.ready=false` | Observed as the at-rest resting state (T4); decide with the operator whether the engine should run at idle. |
| `supervise.sh` reports `:8042 down` | Informational — the app simply isn't running yet (supervise is usable pre-start). |
| `Failed to create webrtcsrc element. Is the GStreamer webrtc rust plugin installed?` | The media-stack prerequisites (§3.1) are missing on this host. Install them; the pin fix alone does not provide the plugin. |
| `libnice elements are not available` (inside a webrtcsrc/gst error) | `gstreamer1.0-nice` missing (§3.1 item 1). |
| `ws://127.0.0.1:8000/ws/sdk ... HTTP 404` at construction | Something ELSE listens on the host's localhost `:8000` (measured on Thor: the gateway) and fooled the SDK's TCP localhost probe. Fixed in #19: a `REACHY_APP_HOST` pin now forces network mode. If it recurs, check `main.py` still sets `app.daemon_on_localhost = False` under the pin. |
| `audio_recorder ... nicesrc0: streaming stopped, reason not-negotiated` | Recorded INT-3 defect (receive-side pipeline; one occurrence, no retry storm, app stays healthy — `:8042` serves and supervision is green). Send chain comes up ready. Scope: the audio wave (V3), not the supervised session. |

### Sim-lane smoke alternative (no robot involved)

To exercise the stack without touching the physical unit (verified
2026-12-27, recorded):

```bash
reachy-mini-daemon --sim --headless   # loopback daemon (127.0.0.1), state=running, motors enabled
```

Point a local `REACHY_APP_HOST` at the loopback daemon for smoke runs.
The orchestrator lane (`deploy/handoff_orchestrate.py --target sim`) covers
the handoff shape; for Thor smoke purposes the bare sim daemon suffices.

## 9. Operator infra item (their call — NOT applied here)

**Router AP client isolation**: Thor's Wi-Fi client is isolated from the
wireless robot (measured §2). Fixing AP client isolation on the router would
let the LAN pin `http://192.168.1.162:8000` work from Thor; until then the
tailscale pin is the deployment path. This is an operator/infra decision —
these assets document it and do not change router state.

## 10. Static-check record (this task)

- `bash -n deploy/thor/install.sh` and `bash -n deploy/thor/supervise.sh` —
  clean (run 2026-12-28; outputs saved in the W3 evidence dir).
- `shellcheck`: **not installed** on the authoring machine — noted as an
  absence, not a pass.
- No execution of either script against Thor or the robot was performed in
  the authoring task (hard rule); execution is the integration step.