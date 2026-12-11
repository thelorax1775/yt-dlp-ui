"""The rollback that outlives the swap.

The swap replaces the backend process, so the health check that normally runs
in the NEW build (``update_contract.resume``) can never run if that build does
not start. Before the swap the updater copies this file (and
``update_backup.py``) out of the checkout into ``<data>/update-watchdog/<id>/``
and starts it detached from the backend:

* systemd mode: a transient unit made by ``systemd-run``. It belongs to
  systemd, not to ``ytdlp-backend``, so restarting the backend does not stop it.
* docker mode: a detached helper container started from the OLD image (it has
  python, git and the docker CLI) with ``--volumes-from`` the old container.

It is standard library only (plus ``update_backup``, also standard library
only): it runs from a copy, with no virtualenv, and the checkout under it is
about to change.

What it does (every command is precomputed into the spec file by the updater):

1. Wait until the job is in phase ``swapped`` and ``wait_seconds`` have passed.
   If the job finished, or somebody else owns it, exit without touching
   anything.
2. If the new build answers healthy (reporting the target version), leave the
   job to the new build's own ``resume()``.
3. Otherwise claim the job (phase ``rolling_back``, ``by: watchdog``), restore
   the data from the backup, check out the old commit, rebuild, restart, verify
   the old build answers, and finish the job as ``rolled_back`` (or
   ``rollback_failed``) in the state file, the history and the job file.

Usage: ``python update_watchdog.py <spec.json>``.
"""

import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

try:
    from services import update_backup as backup
except ImportError:  # running from the copy that sits next to update_backup.py
    import update_backup as backup  # type: ignore[no-redef]

STEP_TIMEOUT = 1800
POLL = 5
EARLY_PHASES = ("starting", "backup", "building")
LOG_LINES = 200
SECRETS = ("GITHUB_TOKEN", "UPDATE_ADMIN_TOKEN")


# ---- time, probing and commands (tests replace these) ----


def _stamp(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def probe_health(url: str) -> tuple[bool, str | None]:
    """One probe: (answered 2xx, version it reports)."""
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


def run_command(argv: list[str], cwd: str, env_set: dict, env_keys: list[str]) -> tuple[int, str]:
    """Run one fixed argument list; returns (exit code, tail of its output)."""
    if argv[0] == "git":
        argv = ["git", "-c", f"safe.directory={cwd}", *argv[1:]]
    env = {k: v for k, v in os.environ.items() if k not in SECRETS}
    for k in env_keys:  # a secret goes only to the step that needs it
        if k in os.environ:
            env[k] = os.environ[k]
    env.update(env_set)
    try:
        p = subprocess.run(  # noqa: S603
            argv, cwd=cwd, env=env, capture_output=True, text=True, timeout=STEP_TIMEOUT, check=False
        )
    except (OSError, subprocess.TimeoutExpired) as e:
        return 127, type(e).__name__
    return p.returncode, ((p.stdout or "") + (p.stderr or ""))[-400:]


class Watchdog:
    def __init__(self, spec: dict, probe=probe_health, runner=run_command, sleep=time.sleep, now=time.time):
        self.spec = spec
        self.probe, self.runner, self.sleep, self.now = probe, runner, sleep, now
        os.environ["DATABASE_PATH"] = str(Path(spec["data_dir"]) / "ytdlp_ui.db")
        os.environ["UPDATE_BACKUP_DIR"] = spec["backup_dir"]

    # -- files --

    def _state(self) -> dict:
        try:
            return json.loads(Path(self.spec["state_file"]).read_text())
        except (OSError, ValueError):
            return {}

    def _write_state(self, st: dict) -> None:
        p = Path(self.spec["state_file"])
        tmp = p.with_suffix(".wd.tmp")
        tmp.write_text(json.dumps(st))
        os.replace(tmp, p)

    def _history(self, step: str, outcome: str, detail: str = "") -> None:
        s = self.spec
        line = {
            "id": s["id"], "ts": _stamp(self.now()), "step": step, "outcome": outcome,
            "from": s["from"], "to": s["to"], "dry_run": False, "detail": detail,
        }
        try:
            with open(s["history_file"], "a", encoding="utf-8") as fh:
                fh.write(json.dumps(line) + "\n")
        except OSError:
            pass

    def _job_file(self, error: str, line: str) -> None:
        p = Path(self.spec["job_file"])
        try:
            job = json.loads(p.read_text())
        except (OSError, ValueError):
            return
        job["status"], job["error"] = "failed", error
        job.setdefault("log", []).append(line)
        del job["log"][:-LOG_LINES]
        try:
            p.write_text(json.dumps(job))
        except OSError:
            pass

    def _mine(self) -> dict | None:
        """The state's current job, when it is still this watchdog's job."""
        cur = self._state().get("current")
        return cur if cur and cur.get("id") == self.spec["id"] else None

    def _set_phase(self, phase: str) -> None:
        st = self._state()
        cur = st.get("current")
        if cur and cur.get("id") == self.spec["id"]:
            cur.update(phase=phase, phase_at=self.now(), by="watchdog")
            self._write_state(st)

    # -- health --

    def healthy(self, expected: str | None, window: float | None = None) -> bool:
        """3 consecutive healthy answers (reporting ``expected`` when given) inside the window."""
        s = self.spec
        deadline = self.now() + (s["grace"] if window is None else window)
        streak = 0
        while True:
            ok, version = self.probe(s["health_url"])
            if ok and (expected is None or version == expected):
                streak += 1
                if streak >= s["successes"]:
                    return True
            else:
                streak = 0
            if self.now() + s["interval"] > deadline:
                return False
            self.sleep(s["interval"])

    # -- the job --

    def wait_for_deadline(self) -> str:
        """'due' once the swapped build had its time, else why not to act."""
        armed = float(self.spec.get("armed_at") or self.now())
        while True:
            cur = self._mine()
            if cur is None:
                return "finished"
            phase = cur.get("phase")
            if phase == "swapped":
                at = float(cur.get("phase_at") or self.now())
                if self.now() >= at + self.spec["wait_seconds"]:
                    return "due"
            elif phase in EARLY_PHASES:
                if self.now() > armed + self.spec.get("early_limit", 7200):
                    return "abandoned"
            else:
                return "owned"  # the job is rolling back or being judged by someone else
            self.sleep(POLL)

    def run(self) -> str:
        why = self.wait_for_deadline()
        if why != "due":
            return why
        if self.healthy(self.spec.get("expected_to"), window=self.spec.get("recheck_window", 15)):
            self._history("watchdog", "ok", "the new build is healthy; its own startup check finishes the job")
            return "healthy"
        cur = self._mine()
        if cur is None or cur.get("phase") != "swapped":
            return "owned"
        return self._rollback()

    def _steps(self, key: str) -> str | None:
        """Run the precomputed commands of ``key``; the failure text, or None."""
        s = self.spec
        for argv, env_set, env_keys in s[key]:
            rc, _out = self.runner(argv, s["app_dir"], env_set, env_keys)
            if rc != 0:
                return f"{' '.join(argv[:3])} failed (exit {rc})"
        return None

    def _fail(self, why: str, detail: str) -> str:
        self._history("rollback", "failed", detail)
        self._finish("rollback_failed", f"{why}; rollback failed: {detail}")
        return "rollback_failed"

    def _rollback(self) -> str:
        s = self.spec
        why = "the new build never reported healthy (rolled back by the watchdog that outlives the swap)"
        st = self._state()
        st["current"].update(phase="rolling_back", phase_at=self.now(), by="watchdog")
        self._write_state(st)
        self._history("rollback", "started", why)
        try:
            if not s.get("backup"):
                raise backup.BackupError("no backup recorded to restore the data from")
            n = backup.restore_backup(s["backup"])
            self._history("rollback", "ok", f"data restored from backup ({n} files)")
        except backup.BackupError as e:
            return self._fail(why, str(e))
        failed = self._steps("rollback_build")
        if failed:
            return self._fail(why, failed)
        self._set_phase("rollback_swapped")
        failed = self._steps("rollback_apply")
        if failed:
            return self._fail(why, failed)
        if self.healthy(s.get("expected_from")):
            self._history("rollback", "ok", "previous version is healthy again")
            self._finish("rolled_back", why)
            return "rolled_back"
        self._history("rollback", "failed", "previous version is not healthy after rollback")
        self._finish("rollback_failed", f"{why}; the restored version is not healthy")
        return "rollback_failed"

    def _finish(self, outcome: str, detail: str) -> None:
        s = self.spec
        st = self._state()
        last = st.get("last_result") or {}
        if last.get("id") == s["id"] and not st.get("current"):
            return  # the restarted old build already finished this job
        st["last_result"] = {
            "id": s["id"], "outcome": outcome, "from": s["from"], "to": s["to"],
            "finished_at": _stamp(self.now()), "by": "watchdog",
        }
        st["current"] = None
        self._write_state(st)
        self._history("finish", outcome, detail)
        self._job_file(detail, f"[finish] {outcome} {detail}")


def main(argv: list[str]) -> int:
    if len(argv) != 2:
        print("usage: update_watchdog.py <spec.json>", file=sys.stderr)
        return 2
    spec = json.loads(Path(argv[1]).read_text())
    print(f"update watchdog {spec['id']}: {Watchdog(spec).run()}")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
