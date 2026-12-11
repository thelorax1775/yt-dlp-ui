#!/usr/bin/env python3
"""Standalone verifier/rollback that outlives the update swap.

The in-app updater swaps the running build for the new one. The post-swap
health check normally runs inside the NEW build (services/update_contract.py
resume()), which cannot help when that build never starts. This script is
copied from the OLD build before the swap and started detached (a transient
systemd unit, or a helper container made from the old image), so it runs
whatever happens to the new code.

It needs nothing from the app: Python standard library only. Usage::

    python update_verifier.py <spec.json>

The spec (written by the updater, never holding a secret) names the update,
the health URL, the backup and the exact commands for the rollback. Secrets
the commands need are inherited from this process's environment, by name.

Steps: wait for the swap (state phase ``swapped``), probe the health URL (3
successes 5 s apart within the grace window, the answer must be the target
build), and on failure: restore the data from the tar backup, check out the
old commit, rebuild, restart, probe again, and record ``rolled_back`` or
``rollback_failed`` in update-state.json and update-history.jsonl (the same
files and shapes the app writes).
"""

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.request
from pathlib import Path

PROBE_INTERVAL = 5
PROBE_SUCCESSES = 3
KEEP = 3
SUFFIX = ".tar.gz"
MAX_WAIT_FOR_SWAP = 3 * 3600
OK_FINISH_DELAY = 60
STEP_TIMEOUT = 1800
SECRET_ENV = ("GITHUB_TOKEN", "UPDATE_ADMIN_TOKEN", "UPDATE_TOKEN")


class Failed(Exception):
    pass


# ---- seams (tests replace these) ----


def _now() -> float:
    return time.time()  # wall clock: the state file's phase_at is wall clock too


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


def probe_health(url: str) -> tuple[bool, str | None]:
    try:
        with urllib.request.urlopen(url, timeout=5) as r:  # noqa: S310 (operator-set URL)
            if not 200 <= r.status < 300:
                return False, None
            body = r.read(65536)
    except (urllib.error.URLError, OSError, ValueError):
        return False, None
    try:
        version = json.loads(body).get("version")
    except (ValueError, AttributeError):
        version = None
    return True, version if isinstance(version, str) else None


def run_cmd(argv: list[str], cwd: str, env: dict) -> str:
    if argv[0] == "git":
        argv = ["git", "-c", f"safe.directory={cwd}", *argv[1:]]
    full = {k: v for k, v in os.environ.items() if k not in SECRET_ENV or k in env or k in PASS_ENV}
    full.update(env)
    try:
        p = subprocess.run(argv, cwd=cwd, env=full, capture_output=True, text=True, timeout=STEP_TIMEOUT)
    except (OSError, subprocess.TimeoutExpired) as e:
        raise Failed(f"{argv[0]} could not run: {type(e).__name__}") from e
    if p.returncode != 0:
        raise Failed(f"{' '.join(argv[:3])} failed (exit {p.returncode})")
    return (p.stdout or "").strip()


PASS_ENV: tuple = ()


# ---- state files (same shapes as services/update_contract.py) ----


class Files:
    def __init__(self, spec: dict):
        self.spec = spec
        d = Path(spec["data_dir"])
        self.state = d / "update-state.json"
        self.history = d / "update-history.jsonl"
        self.lock = d / f"update-rollback-{spec['id']}.lock"

    def load(self) -> dict:
        try:
            return json.loads(self.state.read_text())
        except (OSError, ValueError):
            return {}

    def current(self) -> dict | None:
        cur = self.load().get("current")
        return cur if isinstance(cur, dict) and cur.get("id") == self.spec["id"] else None

    def save(self, current: dict | None, last_result: dict | None = None) -> None:
        saved = self.load()
        data = {"current": current, "last_result": last_result if last_result is not None else saved.get("last_result")}
        tmp = self.state.with_suffix(".tmp")
        tmp.write_text(json.dumps(data))
        os.replace(tmp, self.state)

    def set_phase(self, phase: str) -> None:
        cur = self.current()
        if cur is not None:
            cur["phase"], cur["phase_at"] = phase, _now()
            self.save(cur)

    def add(self, step: str, outcome: str, detail: str = "") -> None:
        s = self.spec
        for secret in (os.environ.get(k, "") for k in SECRET_ENV):
            if secret:
                detail = detail.replace(secret, "***")
        line = {
            "id": s["id"], "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "step": step, "outcome": outcome, "from": s["from"], "to": s["to"],
            "dry_run": False, "detail": detail,
        }
        with open(self.history, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")

    def finish(self, outcome: str, detail: str = "") -> None:
        s = self.spec
        result = {
            "id": s["id"], "outcome": outcome, "from": s["from"], "to": s["to"],
            "finished_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        }
        self.add("finish", outcome, detail)
        self.save(None, result)
        try:
            self.lock.unlink()
        except OSError:
            pass

    def claim_rollback(self) -> bool:
        try:
            fd = os.open(self.lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            return False
        os.close(fd)
        return True


# ---- backup restore (same archive as services/update_backup.py) ----


def restore_backup(path: str, dest: str) -> int:
    p = Path(path)
    try:
        want = Path(str(p) + ".sha256").read_text().split()[0]
        h = hashlib.sha256()
        with open(p, "rb") as fh:
            for chunk in iter(lambda: fh.read(1 << 20), b""):
                h.update(chunk)
        if p.stat().st_size <= 0 or h.hexdigest() != want:
            raise Failed("backup checksum does not match")
        root = Path(dest).resolve()
        written = 0
        with tarfile.open(p, "r:gz") as tar:
            for m in tar.getmembers():
                if not m.name.startswith("data/") and m.name != "data":
                    continue
                rel = Path(m.name[len("data/"):]) if m.name != "data" else Path(".")
                target = (root / rel).resolve()
                if target != root and root not in target.parents:
                    raise Failed("backup contains a path outside the data folder")
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    for side in ("-wal", "-shm", "-journal"):
                        try:
                            target.with_name(target.name + side).unlink()
                        except OSError:
                            pass
                    src = tar.extractfile(m)
                    tmp = target.with_name(target.name + ".restoring")
                    with open(tmp, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.replace(tmp, target)
                    written += 1
        return written
    except (OSError, tarfile.TarError, IndexError) as e:
        raise Failed(f"restore failed ({type(e).__name__})") from e


def prune(backup_dir: str, keep: int = KEEP) -> int:
    try:
        found = sorted(Path(backup_dir).glob("yt-dlp-ui-*" + SUFFIX), key=lambda f: f.stat().st_mtime, reverse=True)
    except OSError:
        return 0
    for f in found[keep:]:
        stem = f.name[: -len(SUFFIX)]
        for side in (f, f.with_name(f.name + ".sha256"), f.with_name(stem + ".json")):
            try:
                side.unlink()
            except OSError:
                pass
    return max(0, len(found) - keep)


# ---- probing ----


def build_is_target(spec: dict, which: str) -> bool:
    """Does the running build carry the commit this phase expects (APP_VERSION)?"""
    argv = spec.get("identify_argv")
    if not argv:
        return True
    want = spec["to_sha"] if which == "to" else spec["from_sha"]
    try:
        out = run_cmd(argv, spec["app_dir"], {})
    except Failed:
        return False
    return f"{spec.get('identify_prefix', '')}{want}" in out.split()


def health_pass(spec: dict, which: str) -> bool:
    expected = spec["expected_to"] if which == "to" else spec["expected_from"]
    deadline = _now() + spec["grace"]
    streak = 0
    while True:
        ok, version = probe_health(spec["health_url"])
        if ok and (expected is None or version == expected) and build_is_target(spec, which):
            streak += 1
            if streak >= PROBE_SUCCESSES:
                return True
        else:
            streak = 0
        if _now() + PROBE_INTERVAL > deadline:
            return False
        _sleep(PROBE_INTERVAL)


# ---- the job ----


def wait_for_swap(f: Files) -> dict | None:
    """The state entry once the swap happened; None when the update ended some other way."""
    started = _now()
    while True:
        cur = f.current()
        if cur is None:
            return None
        if cur.get("phase") == "swapped":
            return cur
        if cur.get("phase") not in ("starting", "backup", "building"):
            return None  # someone else is already handling it
        if _now() - started > MAX_WAIT_FOR_SWAP:
            return None
        _sleep(PROBE_INTERVAL)


def old_build_still_runs(spec: dict) -> bool:
    """The swap never replaced the old build: it still answers as itself."""
    if not spec.get("identify_argv"):
        return False
    ok, _v = probe_health(spec["health_url"])
    return ok and build_is_target(spec, "from")


def rollback(f: Files, why: str) -> None:
    spec = f.spec
    if not f.claim_rollback():
        f.add("verifier", "ok", "another process is rolling this update back; standing down")
        return
    cur = f.current()
    if cur is None or cur.get("phase") != "swapped":
        try:
            f.lock.unlink()
        except OSError:
            pass
        return
    f.set_phase("rolling_back")
    f.add("rollback", "started", why)
    try:
        if not cur.get("backup"):
            raise Failed("no backup recorded to restore the data from")
        n = restore_backup(cur["backup"], spec["data_dir"])
        f.add("rollback", "ok", f"data restored from backup ({n} files)")
        for argv, env in spec["rollback_prepare"]:
            run_cmd(argv, spec["app_dir"], env)
        f.set_phase("rollback_swapped")
        for argv, env in spec["rollback_apply"]:
            run_cmd(argv, spec["app_dir"], env)
    except Failed as e:
        f.add("rollback", "failed", str(e))
        f.finish("rollback_failed", f"{why}; rollback failed: {e}")
        return
    healthy = health_pass(spec, "from")
    if f.current() is None:
        return  # the restarted old build finished the job itself
    if healthy:
        f.add("rollback", "ok", "previous version is healthy again")
        f.finish("rolled_back", why)
    else:
        f.add("rollback", "failed", "previous version is not healthy after rollback")
        f.finish("rollback_failed", f"{why}; the restored version is not healthy")


def run(spec: dict) -> str:
    """Verify the swap; returns what happened (for logs and tests)."""
    f = Files(spec)
    cur = wait_for_swap(f)
    if cur is None:
        return "nothing_to_do"
    f.add("verifier", "ok", "watching the swap from outside the new build")
    # the clock starts at the swap, not at the moment this process looked
    window_start = float(cur.get("phase_at") or _now())
    if health_pass({**spec, "grace": max(5, spec["grace"] - max(0, _now() - window_start))}, "to"):
        f.add("health", "ok", "verified by the verifier")
        # the new build normally ends the job itself; give it a moment first
        waited = 0
        while f.current() is not None and waited < OK_FINISH_DELAY:
            _sleep(PROBE_INTERVAL)
            waited += PROBE_INTERVAL
        if f.current() is not None and f.current().get("phase") == "swapped":
            pruned = prune(spec["backup_dir"])
            f.finish("ok", f"pruned {pruned} old backup(s)" if pruned else "")
            return "ok"
        return "ok_by_app"
    f.add("health", "failed", f"no {PROBE_SUCCESSES} healthy answers from the target build within {spec['grace']}s")
    # the new build may have finished the job in the meantime
    if f.current() is None or f.current().get("phase") != "swapped":
        return "handled_elsewhere"
    if old_build_still_runs(spec):
        f.add("verifier", "ok", "the old build is still running: the swap did not happen, standing down")
        return "handled_elsewhere"
    rollback(f, "health check failed (the new build did not start healthy)")
    return (f.load().get("last_result") or {}).get("outcome", "unknown")


def main(argv: list[str]) -> int:
    global PASS_ENV
    if len(argv) != 2:
        print("usage: update_verifier.py <spec.json>", file=sys.stderr)
        return 2
    spec = json.loads(Path(argv[1]).read_text())
    PASS_ENV = tuple(spec.get("pass_env", ()))
    outcome = run(spec)
    print(f"update verifier: {outcome}")
    for leftover in (Path(argv[1]), Path(__file__)):
        if leftover.name.startswith("update-verifier-"):
            try:
                leftover.unlink()
            except OSError:
                pass
    return 0 if outcome in ("ok", "ok_by_app", "rolled_back", "nothing_to_do", "handled_elsewhere") else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv))
