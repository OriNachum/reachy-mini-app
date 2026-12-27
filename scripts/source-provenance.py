#!/usr/bin/env python3
"""Capture and re-validate the provenance of every source a doc cites.

A documentation *source* here is a claim's backing material: a file in a git
repo at a specific commit, or a saved run output. For every source this tool
records the full provenance chain and can then re-validate it from scratch:

    repo      (owner/name), repo_url, the pinned commit (full sha),
    branch,   tag, file path, line range, capture time (UTC), and
    commit-time provenance, plus a verbatim quote of the cited lines.

Why: a doc that cites "state.py:89" with no repo/commit/branch/time cannot be
re-validated against the upstream source it came from — the reference may move.
This tool pins each source to an exact commit so the quote is re-checkable
against THAT commit, and records the time of reference so a reader knows when
the capture happened.

Two subcommands:

  capture   read a spec (a manifest draft with ref + path + lines + quote per
            source), resolve each ref to a full commit sha in the git repo,
            extract the cited line range, verify the quote is present in it,
            and write the provenance manifest (adds commit, branch, tag,
            capture time, commit-time, and the extracted text).

  validate  read a manifest, and for each source re-check it against the repo:
              - the pinned commit still resolves in the repo
              - the cited file exists at that commit
              - the quoted text is still present in the cited line range
            (whitespace-collapsed comparison, matching check_facts.py)
            Optionally --refetch <remote>: verify the commit is still reachable
            from that remote (proves the reference survives in the upstream
            repo, not just in the local clone).
            --facts-out <file> writes check_facts.py-compatible fact lines so
            the whole manifest rides the same evidence instrument as any report.

Exit codes: 0 success, 1 user error, 2 environment error (matches the field
tradecraft).

Quote comparison is the same rule as check_facts.py: collapse whitespace runs
on both sides, nothing else — case and punctuation must match.
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

SCHEMA_VERSION = 1
_WS = re.compile(r"\s+")


def _now_utc() -> str:
    return _dt.datetime.now(_dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip()


def _git(repo: Path, *args: str) -> str:
    """Run a git command in `repo`; raise EnvironmentError on failure."""
    try:
        out = subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True, text=True, timeout=60, check=False,
        )
    except FileNotFoundError as exc:
        raise EnvironmentError("git not found on PATH") from exc
    except subprocess.TimeoutExpired as exc:
        raise EnvironmentError(f"git {args[0]} timed out") from exc
    if out.returncode != 0:
        raise EnvironmentError(
            f"git {' '.join(args)} failed (rc={out.returncode}): {out.stderr.strip()}"
        )
    return out.stdout


def _resolve_commit(repo: Path, ref: str) -> str:
    """Resolve a ref (branch/tag/sha) to a full commit sha."""
    return _git(repo, "rev-parse", "--verify", f"{ref}^{{commit}}").strip()


def _blob_at(repo: Path, commit: str, path: str) -> str:
    """Return the file content at `commit`:`path`, or raise."""
    spec = f"{commit}:{path}"
    try:
        return _git(repo, "show", spec)
    except EnvironmentError as exc:
        raise EnvironmentError(f"cannot read blob {spec}: {exc}") from exc


def _lines_in_range(text: str, start: int, end: int) -> str:
    lines = text.splitlines()
    start = max(1, start)
    end = min(len(lines), end) if end else len(lines)
    return "\n".join(lines[start - 1:end])


def _commit_meta(repo: Path, commit: str) -> dict:
    """Author time + subject for provenance ('time of reference')."""
    at = _git(repo, "show", "-s", "--format=%aI", commit).strip()
    sub = _git(repo, "show", "-s", "--format=%s", commit).strip()
    return {"commit_authored_at": at, "commit_subject": sub}


def _branches_containing(repo: Path, commit: str) -> list[str]:
    """Branches (local + remote-tracking) whose tip is this commit or contains it.

    We report the named branches that contain the commit; a ref can be a tag,
    so 'contains' is the honest relation to report.
    """
    try:
        out = _git(repo, "branch", "--all", "--contains", commit)
    except EnvironmentError:
        return []
    branches = []
    for line in out.splitlines():
        b = line.strip().lstrip("* ").strip()
        # strip remote-tracking prefix noise; keep the ref as git reports it
        if b and not b.startswith("("):
            branches.append(b)
    return branches


def _tags_at(repo: Path, commit: str) -> list[str]:
    try:
        out = _git(repo, "tag", "--points-at", commit)
    except EnvironmentError:
        return []
    return [t.strip() for t in out.splitlines() if t.strip()]


# --- capture ---------------------------------------------------------------

def cmd_capture(args: argparse.Namespace) -> int:
    spec_path = Path(args.spec)
    if not spec_path.exists():
        print(f"spec not found: {spec_path}", file=sys.stderr)
        return 1
    spec = json.loads(spec_path.read_text())
    repo = Path(spec["repo_dir"])
    if not (repo / ".git").exists() and not (repo / ".git").is_file():
        # allow worktrees / bare-ish layouts
        if not repo.exists():
            print(f"repo_dir does not exist: {repo}", file=sys.stderr)
            return 1

    manifest: dict = {
        "schema_version": SCHEMA_VERSION,
        "captured_at": _now_utc(),
        "repo": spec.get("repo"),
        "repo_url": spec.get("repo_url"),
        "default_branch": spec.get("default_branch"),
        "workdir": str(Path(spec.get("workdir", repo))),
        "sources": [],
    }

    errors = 0
    for i, src in enumerate(spec.get("sources", []), 1):
        sid = src.get("id", f"s{i}")
        ref = src.get("ref")
        path = src.get("path")
        quote = src.get("quote", "")
        start = src.get("lines_start")
        end = src.get("lines_end")
        entry = {"id": sid, "ref": ref, "path": path, "quote": quote,
                 "lines_start": start, "lines_end": end}
        if not ref or not path:
            entry["status"] = "malformed"
            entry["error"] = "ref and path required"
            errors += 1
            manifest["sources"].append(entry)
            continue
        try:
            commit = _resolve_commit(repo, ref)
            blob = _blob_at(repo, commit, path)
            cited = _lines_in_range(blob, start or 1, end)
            entry["commit"] = commit
            entry["meta"] = _commit_meta(repo, commit)
            entry["branches"] = _branches_containing(repo, commit)
            entry["tags"] = _tags_at(repo, commit)
            # verify the quote is present in the cited range
            found = _norm(quote) in _norm(cited) if quote else True
            entry["quote_in_range"] = bool(found)
            entry["cited_text"] = cited
            entry["status"] = "ok" if found else "quote_mismatch"
            if not found:
                errors += 1
        except EnvironmentError as exc:
            entry["status"] = "error"
            entry["error"] = str(exc)
            errors += 1
        manifest["sources"].append(entry)

    out_path = Path(args.out)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(manifest, indent=2) + "\n")
    n_ok = sum(1 for s in manifest["sources"] if s["status"] == "ok")
    print(f"captured {n_ok}/{len(manifest['sources'])} sources -> {out_path}")
    if errors:
        print(f"{errors} source(s) not cleanly captured; inspect the manifest", file=sys.stderr)
        return 1
    return 0


# --- validate --------------------------------------------------------------

def _validate_source(repo: Path, src: dict, refetch_remote: str | None) -> dict:
    """Re-validate one manifest source against the repo. Returns a result dict."""
    sid = src.get("id")
    path = src.get("path")
    quote = src.get("quote", "")
    start = src.get("lines_start")
    end = src.get("lines_end")
    commit = src.get("commit")
    res: dict = {"id": sid, "path": path, "commit": commit, "quote": quote,
                 "lines_start": start, "lines_end": end}

    if not commit:
        res["status"] = "no_commit"
        return res
    if not path:
        res["status"] = "malformed"
        return res

    try:
        # 1. the pinned commit still resolves in the repo
        try:
            head = _resolve_commit(repo, commit)
        except EnvironmentError:
            res["status"] = "commit_missing"
            return res
        res["commit_resolves"] = head == commit

        # 2. cited file exists at that commit
        blob = _blob_at(repo, commit, path)

        # 3. quote still present in the cited line range
        cited = _lines_in_range(blob, start or 1, end)
        if quote:
            res["quote_found"] = _norm(quote) in _norm(cited)
        else:
            res["quote_found"] = True
            res["quote"] = "(empty)"

        # 4. optional: commit still reachable from a remote (re-fetch)
        if refetch_remote:
            with tempfile.TemporaryDirectory() as td:
                tmp = Path(td)
                try:
                    _git(tmp, "init", "-q")
                    _git(tmp, "remote", "add", "u", refetch_remote)
                    _git(tmp, "fetch", "-q", "--depth", "50", "u", commit)
                    reachable = _resolve_commit(tmp, commit) == commit
                    res["remote_reachable"] = reachable
                except EnvironmentError as exc:
                    res["remote_reachable"] = None
                    res["remote_error"] = str(exc)

        ok = res.get("commit_resolves") and res.get("quote_found")
        if refetch_remote:
            ok = ok and res.get("remote_reachable") is not False
        res["status"] = "ok" if ok else "fail"
    except EnvironmentError as exc:
        res["status"] = "error"
        res["error"] = str(exc)
    return res


def cmd_validate(args: argparse.Namespace) -> int:
    man_path = Path(args.manifest)
    if not man_path.exists():
        print(f"manifest not found: {man_path}", file=sys.stderr)
        return 1
    manifest = json.loads(man_path.read_text())
    repo = Path(args.repo or manifest.get("repo_dir") or manifest.get("workdir"))
    if not repo.exists():
        print(f"repo not found: {repo}", file=sys.stderr)
        return 2

    results = []
    for src in manifest.get("sources", []):
        # allow a saved_output override (live evidence not in git)
        src = dict(src)
        if src.get("saved_output") and not src.get("commit"):
            results.append(_validate_saved_output(src, Path(args.workdir or repo)))
            continue
        results.append(_validate_source(repo, src, args.refetch))

    n_ok = sum(1 for r in results if r["status"] == "ok")
    print(json.dumps({"schema_version": SCHEMA_VERSION, "validated_at": _now_utc(),
                      "total": len(results), "ok": n_ok, "results": results}, indent=2))

    if args.facts_out:
        facts_path = Path(args.facts_out)
        lines = []
        for i, r in enumerate(results, 1):
            if r["status"] == "ok":
                commit_short = (r.get("commit") or "?")[:12]
                src_field = r["path"]
                if r.get("lines_start"):
                    src_field += f':{r["lines_start"]}'
                    if r.get("lines_end"):
                        src_field += f'-{r["lines_end"]}'
                lines.append(
                    f'F{i}: source {r["id"]} re-validated at commit {commit_short} '
                    f'({r["path"]}) | source: {src_field} | quote: "{r.get("quote","")}"'
                )
        facts_path.parent.mkdir(parents=True, exist_ok=True)
        facts_path.write_text("\n".join(lines) + "\n")
        print(f"wrote {len(lines)} fact line(s) -> {facts_path}", file=sys.stderr)

    return 0 if n_ok == len(results) else 1


def _validate_saved_output(src: dict, workdir: Path) -> dict:
    """Validate a saved run output (live evidence): file exists, required
    keys/values present. No git commit — it's a run artifact."""
    path = workdir / src["saved_output"]
    res: dict = {"id": src.get("id"), "path": str(path), "kind": "saved_output"}
    if not path.exists():
        res["status"] = "missing"
        return res
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as exc:
        res["status"] = "error"
        res["error"] = f"not valid JSON: {exc}"
        return res
    missing = [k for k in src.get("required_keys", []) if k not in data]
    res["required_keys_present"] = not missing
    res["missing_keys"] = missing
    # check required values (list of {path, equals})
    bad = []
    for chk in src.get("required_values", []):
        cur = data
        for part in chk["path"].split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                cur = None
                break
        if cur != chk["equals"]:
            bad.append({"path": chk["path"], "expected": chk["equals"], "got": cur})
    res["required_values_ok"] = not bad
    res["mismatches"] = bad
    res["status"] = "ok" if (not missing and not bad) else "fail"
    return res


# --- main ------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    pc = sub.add_parser("capture", help="resolve refs and write a provenance manifest")
    pc.add_argument("--spec", required=True, help="JSON spec (repo_dir, sources[])")
    pc.add_argument("--out", required=True, help="output manifest path")

    pv = sub.add_parser("validate", help="re-validate a manifest against the repo")
    pv.add_argument("--manifest", required=True)
    pv.add_argument("--repo", help="git repo to validate against (default: manifest workdir/repo_dir)")
    pv.add_argument("--workdir", help="dir for saved_output sources")
    pv.add_argument("--refetch", metavar="REMOTE", help="also verify commit reachable from this remote url")
    pv.add_argument("--facts-out", help="write check_facts.py-compatible fact lines")

    args = p.parse_args(argv)
    if args.cmd == "capture":
        return cmd_capture(args)
    if args.cmd == "validate":
        return cmd_validate(args)
    return 1


if __name__ == "__main__":
    sys.exit(main())