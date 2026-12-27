# Evidence — provenance for the Phase 1 execution log

This directory holds the **re-validatable provenance** for the sources cited in
`docs/phase1-integrate.md` §10 (the append-only execution log). Every code
source a doc cites is pinned to an exact upstream commit so the citation can be
re-checked against *that* commit, not a moving branch.

## Files

| File | What it is |
|---|---|
| `provenance-manifest.json` | The provenance record. One entry per cited source: `repo`, `repo_url`, `ref` (tag/branch), resolved full `commit` sha, `path`, `lines_start`/`lines_end`, verbatim `quote`, `tags`, containing `branches`, `captured_at` (capture time, UTC), and `meta` (the commit's own author time + subject — the upstream "time of reference"). |
| `provenance-spec.json` | The capture input (repo_dir + sources). Re-running `capture` on this spec regenerates the manifest. |
| `provenance-facts.txt` | `check_facts.py`-compatible fact lines (`F<n>: … | source: path:start-end | quote: …`) emitted by `validate --facts-out`. These ride the same evidence instrument as any subagent report. |

## The instrument

`scripts/source-provenance.py` has two subcommands:

- **`capture`** — resolves each `ref` to a full commit sha in the git repo,
  extracts the cited line range, verifies the quote is present, and writes the
  manifest (adds commit, branch/tag membership, capture time, commit-time).
- **`validate`** — re-checks every manifest source against a repo:
  1. the pinned commit still resolves,
  2. the cited file exists at that commit,
  3. the quoted text is still present in the cited line range
     (whitespace-collapsed, the same rule `check_facts.py` uses),
  4. optionally `--refetch <remote-url>` verifies the commit is still reachable
     from that remote (a targeted fetch — proves the reference survives in the
     public upstream repo, not just a local clone).

Exit codes: `0` success, `1` user error, `2` environment error.

## Re-validate (from a clone)

```bash
# point --repo at any clone of pollen-robotics/reachy_mini
python3 scripts/source-provenance.py validate \
  --manifest docs/evidence/provenance-manifest.json \
  --repo /path/to/reachy_mini

# …and prove the commits are still reachable from upstream:
python3 scripts/source-provenance.py validate \
  --manifest docs/evidence/provenance-manifest.json \
  --repo /path/to/reachy_mini \
  --refetch https://github.com/pollen-robotics/reachy_mini.git
```

## Re-validate (the emitted fact lines, via check_facts.py)

```bash
python3 /home/ori/.agents/skills/take-note/scripts/check_facts.py \
  --root /path/to/reachy_mini \
  docs/evidence/provenance-facts.txt
```

## Honest limits

- A `found` quote proves the text is in the cited file at the cited commit. It
  does **not** prove the doc's *interpretation* of that text is true, or that
  the quote supports the claim. That judgement stays with the reader.
- The **live unit probe** cited in §10 (the `/state/full` readout at rest) is a
  time-dependent runtime observation, not a git source. It is *recorded* in the
  §10 entry with its caveat (rest gap ≠ the 4.61° tracking deviation); it is
  not re-runnable from this directory, and the unit was offline at capture time.
- `repo_dir`/`workdir` in the manifest are the capture host's local paths; they
  are defaults for the tool, not requirements for a reader re-validating
  elsewhere (pass `--repo`).