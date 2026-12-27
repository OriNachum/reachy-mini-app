"""Phase 1 runtime package for reachy-mini-app.

Skeleton per the verified Phase 1 design brief
(/tmp/opencode/phase1-exec/runtime-design.md, section 1 MODULE LAYOUT)
and the recorded decisions:

- D2: the runtime lives in reachy-mini-app on the ReachyMiniApp scaffold.
- D3: speech goes to the gateway /v1/realtime via REACHY_REALTIME_URL and
  REACHY_REALTIME_API_KEY.
- D4: the decider host is orin; the proposer targets the gateway
  POST /v1/systemone with header X-Lobes-Model: decider:general.
- D5: the spool comes up as an ssh-mount; invariants: proposer-only writer,
  CM4 limits are the final validator, a failed proposal escalates or
  abstains and is never executed.

Config discipline: env resolution uses PRESENCE, not truthiness.
Mic routing is unresolved (operator item): mic_source is config-driven
("sdk" | "local" | "none") so the answer changes config, never code.

This wave lands config.py and speech/mic_source.py functionally; every
other module is a stub that raises NotImplementedError until the
B-wave fills it in.
"""
