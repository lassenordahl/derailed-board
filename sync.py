#!/usr/bin/env python3
"""Lasse's Derailed look board: collect standard shots from Downloads/Derailed-board and publish the board.

Runs from a Windows scheduled task every few minutes (install-task.ps1). Each run:
  1. takes new standard shots (image + JSON sidecar) out of the spool that the game's capture tools fill,
     shrinking each to WebP (1200 px, plus a 480 px thumbnail) into a local store;
  2. keeps per subject and angle the newest shots plus the newest one of main's code;
  3. works out which shots main has (squash-merged PRs count) and which subjects main changed since their newest shot;
  4. writes manifest.json and, when it changed, force-pushes the page as one orphan commit to gh-pages.
Cheap when nothing changed, idempotent, and safe offline (a failed push is retried next run).
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import time

HERE = Path(__file__).resolve().parent
HOME = Path(os.environ.get("DERAILED_BOARD_HOME") or Path(os.environ.get("LOCALAPPDATA", Path.home())) / "derailed-board")
SPOOL = Path(os.environ.get("DERAILED_LOOK_BOARD_SPOOL") or Path.home() / "Downloads" / "Derailed-board")
GAME = Path(os.environ.get("DERAILED_BOARD_GAME_REPO", r"D:\dev\derailed"))
REMOTE = os.environ.get("DERAILED_BOARD_REMOTE", "https://github.com/lassenordahl/derailed-board.git")
GAME_SLUG = "lassenordahl/derailed"
STORE, PUBLISH, STATE, LOG, LOCK = HOME / "store", HOME / "publish", HOME / "state.json", HOME / "sync.log", HOME / "sync.lock"
VERSIONS = 6          # Newest shot plus five earlier ones per subject and angle.
FULL, THUMB = 1200, 480
FETCH_EVERY = 600     # Seconds between fetches of the game's origin/main.
BRANCH_RECHECK = 900  # Seconds between asking GitHub whether an unmerged branch has merged.
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def log(message: str) -> None:
    HOME.mkdir(parents=True, exist_ok=True)
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    try:
        lines = LOG.read_text(encoding="utf-8").splitlines()[-999:] if LOG.exists() else []
        LOG.write_text("\n".join(lines + [line]) + "\n", encoding="utf-8")
    except OSError:
        pass


def run(args: list[str], cwd: Path | None = None, timeout: float = 60) -> subprocess.CompletedProcess:
    try:
        return subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout, creationflags=NO_WINDOW,
                              encoding="utf-8", errors="replace")
    except (OSError, subprocess.SubprocessError) as error:
        return subprocess.CompletedProcess(args, 1, "", str(error))


def game_git(*args: str, timeout: float = 60) -> subprocess.CompletedProcess:
    return run(["git", *args], cwd=GAME, timeout=timeout)


# ---------------------------------------------------------------- state

def load_state() -> dict:
    try:
        state = json.loads(STATE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state.setdefault("shots", {})       # "subject/angle" -> [record, newest first]
    state.setdefault("subjects", {})    # subject -> {title, group, paths}
    state.setdefault("branches", {})    # branch -> {merged, mergeCommit, pr, checked}
    return state


def save_state(state: dict) -> None:
    tmp = STATE.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, indent=1, sort_keys=True), encoding="utf-8")
    os.replace(tmp, STATE)


# ---------------------------------------------------------------- ingest

def shrink(source: Path, target: Path, width: int, quality: int) -> None:
    from PIL import Image
    with Image.open(source) as image:
        image = image.convert("RGB")
        if image.width > width:
            image = image.resize((width, round(image.height * width / image.width)), Image.LANCZOS)
        target.parent.mkdir(parents=True, exist_ok=True)
        image.save(target, "WEBP", quality=quality, method=5)


def ingest(state: dict) -> int:
    if not SPOOL.is_dir():
        return 0
    taken = 0
    for sidecar in sorted(SPOOL.glob("*--*--*.json")):
        try:
            shot = json.loads(sidecar.read_text(encoding="utf-8"))
            image = SPOOL / shot["image"]
            if not image.is_file():
                if time.time() - sidecar.stat().st_mtime > 600:
                    sidecar.unlink(missing_ok=True)
                continue
            stamp = sidecar.stem.split("--", 1)[0]
            subject, angle = shot["subject"], shot["angle"]
            rel = f"img/{subject}/{angle}/{stamp}"
            shrink(image, STORE / f"{rel}.webp", FULL, 82)
            shrink(image, STORE / f"{rel}.t.webp", THUMB, 72)
        except (OSError, ValueError, KeyError) as error:
            log(f"skipped {sidecar.name}: {error}")
            if time.time() - sidecar.stat().st_mtime > 600:
                for path in SPOOL.glob(sidecar.stem + ".*"):
                    path.unlink(missing_ok=True)
            continue
        key = f"{subject}/{angle}"
        record = {k: shot.get(k) for k in ("commit", "branch", "merged", "dirty", "tool", "capturedAt", "angleTitle", "repo")}
        record.update(stamp=stamp, full=f"{rel}.webp", thumb=f"{rel}.t.webp")
        versions = [v for v in state["shots"].get(key, []) if v["stamp"] != stamp]
        state["shots"][key] = sorted(versions + [record], key=lambda v: v["stamp"], reverse=True)
        state["subjects"][subject] = {"title": shot.get("title", subject), "group": shot.get("group", "Other"),
                                      "paths": shot.get("paths", [])}
        for path in SPOOL.glob(sidecar.stem + ".*"):
            path.unlink(missing_ok=True)
        taken += 1
    return taken


# ---------------------------------------------------------------- main and branches

def refresh_main(state: dict) -> str:
    """origin/main of the game repo, fetched at most every FETCH_EVERY seconds; offline keeps the last one."""
    if time.time() - state.get("fetched", 0) > FETCH_EVERY:
        if game_git("fetch", "--quiet", "origin", "main", timeout=90).returncode == 0:
            state["fetched"] = time.time()
    return game_git("rev-parse", "origin/main").stdout.strip()


def on_main(commit: str) -> bool:
    return bool(commit) and game_git("merge-base", "--is-ancestor", commit, "origin/main").returncode == 0


def branch_merge(state: dict, branch: str) -> dict:
    """Whether a branch's PR merged, and the squash commit main got from it (asked of GitHub, cached)."""
    known = state["branches"].get(branch, {})
    if known.get("merged") or time.time() - known.get("checked", 0) < BRANCH_RECHECK:
        return known
    found = run(["gh", "pr", "list", "--repo", GAME_SLUG, "--head", branch, "--state", "merged", "--limit", "1",
                 "--json", "number,mergeCommit,mergedAt"], timeout=60)
    if found.returncode != 0:
        return known  # Offline: try again next run.
    try:
        prs = json.loads(found.stdout or "[]")
    except ValueError:
        prs = []
    known = {"checked": time.time(), "merged": bool(prs)}
    if prs:
        known.update(pr=prs[0]["number"], mergeCommit=(prs[0].get("mergeCommit") or {}).get("oid", ""), mergedAt=prs[0].get("mergedAt"))
    state["branches"][branch] = known
    return known


def merges_due(state: dict) -> bool:
    """Whether a branch with shots main does not have yet is due to be asked about again."""
    waiting = {v.get("branch") for vs in state["shots"].values() for v in vs if not v.get("mainCommit")}
    return any(time.time() - state["branches"].get(b, {}).get("checked", 0) >= BRANCH_RECHECK
               for b in waiting if b not in (None, "", "main", "detached"))


def settle_merges(state: dict) -> None:
    """Mark shots whose code main now has. A branch shot counts once its PR merged, with the squash commit as its main commit."""
    for versions in state["shots"].values():
        for v in versions:
            if v.get("mainCommit"):
                if v.get("branch") in (None, "", "detached"):
                    v["branch"] = "main"
                continue
            if on_main(v.get("commit", "")):
                v["merged"], v["mainCommit"] = True, v["commit"]
                if v.get("branch") in (None, "", "detached"):
                    v["branch"] = "main"  # shot from a checkout of main itself
            elif v.get("branch") not in (None, "", "main", "detached"):
                merge = branch_merge(state, v["branch"])
                if merge.get("merged") and merge.get("mergeCommit"):
                    v["merged"], v["mainCommit"], v["pr"] = True, merge["mergeCommit"], merge.get("pr")
                    # A shot taken before later pushes to the branch may not be exactly what merged; still the branch's code.
            else:
                v["merged"] = False


def prune_versions(state: dict) -> None:
    """Keep the newest VERSIONS shots per angle, plus the newest shot of main's code if it is older than those."""
    for key, versions in state["shots"].items():
        keep = versions[:VERSIONS]
        newest_main = next((v for v in versions if v.get("merged") and not v.get("dirty")), None)
        if newest_main and newest_main not in keep:
            keep.append(newest_main)
        for gone in versions:
            if gone not in keep:
                for rel in (gone["full"], gone["thumb"]):
                    (STORE / rel).unlink(missing_ok=True)
        state["shots"][key] = keep


def stale_since(state: dict, main: str) -> dict:
    """Per subject: how many main commits changed its files since its newest shot (cached per main commit)."""
    cache = state.setdefault("staleCache", {})
    if cache.get("main") != main:
        cache.clear()
        cache["main"] = main
    out = {}
    for subject, info in state["subjects"].items():
        paths = info.get("paths") or []
        newest = max((v for k, vs in state["shots"].items() if k.split("/")[0] == subject for v in vs[:1]),
                     key=lambda v: v["stamp"], default=None)
        base = newest and (newest.get("mainCommit") or newest.get("commit"))
        if not paths or not base or not main:
            continue
        token = f"{subject}@{base}"
        if token not in cache:
            counted = game_git("rev-list", "--count", f"{base}..{main}", "--", *[f":(glob){p}" if "*" in p else p for p in paths])
            cache[token] = int(counted.stdout.strip()) if counted.returncode == 0 and counted.stdout.strip().isdigit() else None
        if cache[token]:
            last = game_git("log", "-1", "--format=%cI%x09%s", main, "--", *[f":(glob){p}" if "*" in p else p for p in paths])
            when, _, subjectline = last.stdout.strip().partition("\t")
            out[subject] = {"commits": cache[token], "at": when, "change": subjectline[:120]}
    return out


# ---------------------------------------------------------------- manifest and publish

def manifest(state: dict, main: str) -> dict:
    stale = stale_since(state, main)
    subjects = []
    for subject, info in state["subjects"].items():
        angles = []
        for key, versions in state["shots"].items():
            if key.split("/")[0] != subject or not versions:
                continue
            main_index = next((i for i, v in enumerate(versions) if v.get("merged") and not v.get("dirty")), None)
            angles.append({"id": key.split("/", 1)[1], "title": versions[0].get("angleTitle") or key, "main": main_index,
                           "versions": [{"full": v["full"], "thumb": v["thumb"], "at": v.get("capturedAt"), "branch": v.get("branch"),
                                         "commit": (v.get("commit") or "")[:8], "merged": bool(v.get("merged")),
                                         "dirty": bool(v.get("dirty")), "pr": v.get("pr"), "tool": v.get("tool")} for v in versions]})
        if not angles:
            continue
        order = {"outside": 0, "side": 1, "aisle": 2, "drone": 0, "across": 1, "window": 2}
        angles.sort(key=lambda a: order.get(a["id"], 9))
        newest = max(a["versions"][0]["at"] or "" for a in angles)
        subjects.append({"id": subject, "title": info["title"], "group": info["group"], "updated": newest,
                         "stale": stale.get(subject), "angles": angles})
    groups = ["Locomotives", "Cars", "Freight", "Regions"]
    subjects.sort(key=lambda s: (groups.index(s["group"]) if s["group"] in groups else 9, s["title"].lower()))
    return {"main": main[:8], "subjects": subjects}


def publish(state: dict, board: dict, force: bool = False) -> bool:
    body = json.dumps(board, indent=1, sort_keys=True)
    digest = hashlib.sha256((body + (HERE / "index.html").read_text(encoding="utf-8")).encode()).hexdigest()
    if digest == state.get("published") and not force:
        return False
    PUBLISH.mkdir(parents=True, exist_ok=True)
    if not (PUBLISH / ".git").exists():
        run(["git", "init", "-q"], cwd=PUBLISH)
        run(["git", "remote", "add", "origin", REMOTE], cwd=PUBLISH)
    wanted = {v[k] for a in board["subjects"] for angle in a["angles"] for v in angle["versions"] for k in ("full", "thumb")}
    for path in (PUBLISH / "img").rglob("*.webp") if (PUBLISH / "img").exists() else []:
        if path.relative_to(PUBLISH).as_posix() not in wanted:
            path.unlink()
    for rel in wanted:
        target = PUBLISH / rel
        if not target.exists():
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(STORE / rel, target)
    shutil.copyfile(HERE / "index.html", PUBLISH / "index.html")
    (PUBLISH / ".nojekyll").write_text("")
    (PUBLISH / "robots.txt").write_text("User-agent: *\nDisallow: /\n")
    stamped = dict(board, published=datetime.now(timezone.utc).isoformat(timespec="seconds"))
    (PUBLISH / "manifest.json").write_text(json.dumps(stamped, indent=1), encoding="utf-8")
    steps = [["git", "add", "-A"], ["git", "write-tree"]]
    for step in steps:
        done = run(step, cwd=PUBLISH)
        if done.returncode:
            log(f"publish: {' '.join(step)} failed: {done.stderr.strip()}")
            return False
    tree = done.stdout.strip()
    env_commit = run(["git", "-c", "user.name=Derailed board", "-c", "user.email=board@localhost", "commit-tree", tree,
                      "-m", f"Board {stamped['published']}"], cwd=PUBLISH)
    commit = env_commit.stdout.strip()
    if env_commit.returncode or not commit:
        log(f"publish: commit-tree failed: {env_commit.stderr.strip()}")
        return False
    pushed = run(["git", "push", "--force", "--quiet", "origin", f"{commit}:refs/heads/gh-pages"], cwd=PUBLISH, timeout=600)
    if pushed.returncode:
        log(f"publish: push failed (offline?), retrying next run: {pushed.stderr.strip()[:300]}")
        return False
    # Keep only this snapshot locally (the remote-tracking ref holds it, so the next push sends only new images).
    run(["git", "update-ref", "refs/remotes/origin/gh-pages", commit], cwd=PUBLISH)
    run(["git", "update-ref", "refs/heads/gh-pages", commit], cwd=PUBLISH)
    if state.get("gcAt", 0) < time.time() - 86400:
        run(["git", "reflog", "expire", "--expire=now", "--all"], cwd=PUBLISH)
        run(["git", "gc", "--prune=now", "--quiet"], cwd=PUBLISH, timeout=600)
        state["gcAt"] = time.time()
    state["published"] = digest
    log(f"published {commit[:8]}: {len(board['subjects'])} subjects, {len(wanted) // 2} images")
    return True


# ---------------------------------------------------------------- run

def locked() -> bool:
    try:
        if LOCK.exists() and time.time() - LOCK.stat().st_mtime < 1800:
            return True
        LOCK.write_text(str(os.getpid()))
        return False
    except OSError:
        return True


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--force", action="store_true", help="Publish even if nothing changed")
    args = parser.parse_args(argv)
    HOME.mkdir(parents=True, exist_ok=True)
    if locked():
        return 0
    try:
        state = load_state()
        taken = ingest(state)
        main_head = refresh_main(state)
        moved = main_head != state.get("mainSeen")
        page = hashlib.sha256((HERE / "index.html").read_bytes()).hexdigest()
        if page != state.get("pageSeen"):  # an edit to the page alone publishes too
            state["pending"] = True
        if taken or moved or args.force or state.get("published") is None or state.get("pending") or merges_due(state):
            settle_merges(state)
            prune_versions(state)
            board = manifest(state, main_head)
            state["pending"] = True
            save_state(state)
            publish(state, board, force=args.force)
            state["pending"] = not _same(state, board)
            state["mainSeen"] = main_head
            state["pageSeen"] = page
            if taken:
                log(f"took {taken} new standard shot(s)")
        save_state(state)
        return 0
    finally:
        LOCK.unlink(missing_ok=True)


def _same(state: dict, board: dict) -> bool:
    body = json.dumps(board, indent=1, sort_keys=True)
    return hashlib.sha256((body + (HERE / "index.html").read_text(encoding="utf-8")).encode()).hexdigest() == state.get("published")


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except Exception as error:  # A scheduled run must leave a trace, never a dialog.
        log(f"sync failed: {type(error).__name__}: {error}")
        raise SystemExit(1)
