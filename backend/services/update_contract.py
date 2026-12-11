"""STANDARD Part B update contract on top of the git-build updater.

``GET /api/update/status`` (B1), ``POST /api/update/apply`` (B2), the step
order of B3, the data backup of B4 (see update_backup.py), the health probe of
B5, automatic rollback of B6 and the history log of B7.

The apply job reuses the commands of services/updater.py (git, docker compose
or systemctl, always a fixed argument list). Because the swap replaces this
very process, the job saves its phase to ``<data>/update-state.json`` before
the swap; ``resume()`` runs on startup and finishes the verification (and the
rollback) in the new process.
"""

import asyncio
import base64
import hmac
import json
import logging
import os
import shutil
import sys
import time
from pathlib import Path

import httpx

from services import update_backup as backup
from services import update_watchdog
from services import updater
from services.version import read_version

logger = logging.getLogger(__name__)

CONTRACT = 1
NAME = backup.NAME
METHOD = "git-build"
HEALTH_PATH = "/api/health"
PROBE_INTERVAL = 5
PROBE_SUCCESSES = 3
DEFAULT_GRACE = 120
MAX_GRACE = 600
HISTORY_FILE = "update-history.jsonl"
STATE_FILE = "update-state.json"
WATCHDOG_DIR = "update-watchdog"
# Time the watchdog is given, after it is due, to restore data and rebuild the old build.
WATCHDOG_BUDGET = 1800

_state: dict | None = None
_remote_versions: dict[str, str | None] = {}


# ---- time and probing (tests replace these) ----


def _now() -> float:
    return time.monotonic()


async def _sleep(seconds: float) -> None:
    await asyncio.sleep(seconds)


def health_probe_url() -> str:
    return os.environ.get("UPDATE_HEALTH_URL", "").strip() or f"http://127.0.0.1:8000{HEALTH_PATH}"


async def probe_health() -> tuple[bool, str | None]:
    """One probe of the health URL: (answered 2xx, version it reports)."""
    try:
        async with httpx.AsyncClient(timeout=5) as c:
            r = await c.get(health_probe_url())
    except (httpx.HTTPError, OSError):
        return False, None
    if not 200 <= r.status_code < 300:
        return False, None
    try:
        version = r.json().get("version")
    except ValueError:
        version = None
    return True, version if isinstance(version, str) else None


def grace_seconds() -> int:
    try:
        value = int(os.environ.get("UPDATE_HEALTH_GRACE_SECONDS", DEFAULT_GRACE))
    except ValueError:
        value = DEFAULT_GRACE
    return max(5, min(MAX_GRACE, value))


async def health_pass(expected_version: str | None) -> bool:
    """B5: 3 consecutive successes, 5 s apart, within the grace window."""
    deadline = _now() + grace_seconds()
    streak = 0
    while True:
        ok, version = await probe_health()
        if ok and (expected_version is None or version == expected_version):
            streak += 1
            if streak >= PROBE_SUCCESSES:
                return True
        else:
            streak = 0
        if _now() + PROBE_INTERVAL > deadline:
            return False
        await _sleep(PROBE_INTERVAL)


# ---- auth ----


def _tokens() -> list[str]:
    out = []
    for key in ("UPDATE_TOKEN", "UPDATE_ADMIN_TOKEN"):
        v = os.environ.get(key, "").strip()
        if v:
            out.append(v)
    path = os.environ.get("UPDATE_TOKEN_FILE", "").strip()
    if path:
        try:
            v = Path(path).read_text().strip()
        except OSError:
            v = ""
        if v:
            out.append(v)
    return out


def check_token(authorization: str | None, x_admin_token: str | None) -> bool:
    supplied = []
    if authorization and authorization[:7].lower() == "bearer ":
        supplied.append(authorization[7:].strip())
    if x_admin_token:
        supplied.append(x_admin_token)
    ok = False
    for want in _tokens():
        for got in supplied:
            # no short-circuit: every comparison runs
            ok |= hmac.compare_digest(want.encode(), got.encode())
    return ok


def _redact(text: str) -> str:
    for t in _tokens():
        text = text.replace(t, "***")
    return text


# ---- state, history ----


def _stamp(ts: float | None = None) -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))


def _paths() -> tuple[Path, Path]:
    d = backup.data_dir()
    return d / STATE_FILE, d / HISTORY_FILE


def _load() -> dict:
    global _state
    if _state is None:
        _state = {"state": "idle", "current": None, "last_result": None}
        try:
            saved = json.loads(_paths()[0].read_text())
            _state["current"] = saved.get("current")
            _state["last_result"] = saved.get("last_result")
        except (OSError, ValueError):
            pass
    return _state


def _save() -> None:
    st = _load()
    try:
        tmp = _paths()[0].with_suffix(".tmp")
        tmp.write_text(json.dumps({"current": st["current"], "last_result": st["last_result"]}))
        os.replace(tmp, _paths()[0])
    except OSError:
        logger.warning("could not save update state")


def history_add(ctx: dict, step: str, outcome: str, detail: str = "") -> None:
    line = {
        "id": ctx["id"],
        "ts": _stamp(),
        "step": step,
        "outcome": outcome,
        "from": ctx["from"],
        "to": ctx["to"],
        "dry_run": bool(ctx.get("dry_run")),
        "detail": _redact(detail),
    }
    try:
        with open(_paths()[1], "a", encoding="utf-8") as fh:
            fh.write(json.dumps(line) + "\n")
    except OSError:
        logger.warning("could not write update history")
    if updater._job is not None:
        try:
            updater._log(f"[{step}] {outcome} {line['detail']}".rstrip())
        except AssertionError:
            pass


def history(limit: int = 50) -> list[dict]:
    limit = max(1, min(limit, 1000))
    try:
        lines = _paths()[1].read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    out = []
    for raw in lines[-limit:]:
        try:
            out.append(json.loads(raw))
        except ValueError:
            continue
    return out


def _next_id() -> str:
    day = time.strftime("%Y%m%d", time.gmtime())
    prefix = f"u_{day}_"
    n = 0
    for e in history(1000):
        i = str(e.get("id", ""))
        if i.startswith(prefix) and i[len(prefix):].isdigit():
            n = max(n, int(i[len(prefix):]))
    cur = _load()["current"]
    if cur and str(cur.get("id", "")).startswith(prefix):
        n = max(n, int(str(cur["id"])[len(prefix):] or 0))
    last = _load()["last_result"]
    if last and str(last.get("id", "")).startswith(prefix):
        n = max(n, int(str(last["id"])[len(prefix):] or 0))
    return f"{prefix}{n + 1}"


# ---- B1 status ----


async def remote_version(sha: str) -> str | None:
    """The VERSION file of a commit on GitHub, or None."""
    if sha in _remote_versions:
        return _remote_versions[sha]
    version = None
    try:
        r = await updater._get(f"/repos/{updater.REPO}/contents/VERSION?ref={sha}")
        if r.status_code == 200:
            body = r.json()
            text = base64.b64decode(body.get("content", "")).decode("utf-8", "replace")
            for line in text.splitlines():
                if line.strip():
                    version = line.strip()
                    break
    except (httpx.HTTPError, ValueError, OSError):
        version = None
    if version:
        _remote_versions[sha] = version
    return version


def _short(version: str) -> str:
    return version[:7] if len(version) == 40 else version


def manual_reason() -> str | None:
    if not updater.mode():
        return "UPDATE_MODE is not set (docker or systemd); update the install by hand (see the README)."
    return None


async def status(refresh: bool = False) -> dict:
    expire_stale()
    st = _load()
    info = await updater.check(fresh=refresh)
    latest = info.get("latest")
    latest_version = None
    out = {
        "contract": CONTRACT,
        "name": NAME,
        "current_version": read_version(),
    }
    if latest and info["state"] != "unreachable":
        latest_version = await remote_version(latest["sha"]) or latest.get("label") or _short(latest["sha"])
        if info["state"] == "up_to_date":
            latest_version = read_version() if latest_version == _short(latest["sha"]) else latest_version
    out.update(
        latest_version=latest_version,
        update_available=bool(info["update_available"]) and latest_version is not None,
        checked_at=_stamp(),
        method=METHOD,
        source=f"github.com/{updater.REPO}",
        state=st["state"],
        can_apply=manual_reason() is None,
        manual_reason=manual_reason(),
        backup={"kind": "tar", "location": str(backup.backup_dir()), "last_ok": backup.last_ok()},
        health_url=HEALTH_PATH,
        last_result=st["last_result"],
    )
    if info["state"] == "unreachable":
        out["check_error"] = info["message"]
    return out


# ---- B2 apply ----


class ApplyError(Exception):
    def __init__(self, status: int, code: str, message: str):
        super().__init__(message)
        self.status, self.code, self.message = status, code, message


def _matches(target: str, latest: dict, version: str | None) -> bool:
    t = target.strip().lower()
    if not t:
        return False
    sha = latest["sha"].lower()
    if t == sha or (len(t) >= 7 and sha.startswith(t)):
        return True
    return t in {str(latest.get("label", "")).lower(), (version or "").lower()}


async def start_apply(dry_run: bool, target_version: str | None) -> dict:
    """Validate, then start the job. Raises ApplyError (409, 412, 400, 502)."""
    if updater._start_update_lock.locked():
        raise ApplyError(409, "busy", "An update is already running.")
    async with updater._start_update_lock:
        expire_stale()
        st = _load()
        if st["state"] != "idle" or (updater._task and not updater._task.done()):
            msg = "An update is already running."
            if st["state"] == "failed":
                msg = "The last update failed and needs an operator; restart the backend after fixing it."
            raise ApplyError(409, "busy", msg)
        reason = manual_reason()
        if reason:
            raise ApplyError(409, "manual_only", reason)
        info = await updater.check(fresh=True)
        if info["state"] == "unreachable" or not info.get("latest"):
            raise ApplyError(502, "internal", info["message"] or "Cannot reach GitHub.")
        latest = info["latest"]
        to_version = await remote_version(latest["sha"]) or latest.get("label") or _short(latest["sha"])
        if target_version is not None and not _matches(target_version, latest, to_version):
            raise ApplyError(400, "bad_request", "target_version must name the newest version; no other version can be installed.")
        if not info["update_available"]:
            raise ApplyError(412, "nothing_to_do", "Already up to date.")
        ctx = {
            "id": _next_id(),
            "from": read_version(),
            "to": to_version,
            "from_sha": info["installed"],
            "to_sha": latest["sha"],
            "dry_run": dry_run,
            "backup": None,
            "phase": "starting",
            "started": _stamp(),
        }
        st["state"], st["current"] = "updating", ctx
        updater._job = {
            "status": "running",
            "target": ctx["to_sha"],
            "from": ctx["from_sha"],
            "started_at": time.time(),
            "error": None,
            "log": [f"Update {ctx['id']}: {ctx['from']} -> {ctx['to']} ({updater.mode()}{', dry run' if dry_run else ''})"],
        }
        updater._save()
        _save()
        updater._task = asyncio.create_task(_run_job(ctx))
        return {"id": ctx["id"], "state": "updating", "dry_run": dry_run}


def _set_phase(ctx: dict, phase: str) -> None:
    ctx["phase"] = phase
    ctx["phase_at"] = time.time()
    _save()


def stale_after() -> int:
    """Seconds after a swap when nobody has finished the job: grace twice, plus a minute."""
    return 2 * grace_seconds() + 60


def expire_stale() -> bool:
    """End a job that was swapped but that no process is finishing.

    The swap replaces the process that runs the job, and only the NEW build
    can finish it (resume()). If that build never starts, nothing rolls back;
    an operator restarting any version later must not see 'updating' forever.
    """
    st = _load()
    ctx = st["current"]
    if not ctx or st["state"] not in ("updating", "rolling_back"):
        return False
    if updater._task is not None and not updater._task.done():
        return False
    if ctx.get("phase") not in ("swapped", "rollback_swapped", "rolling_back"):
        return False
    # An armed watchdog is due at stale_after() and then needs time to roll back.
    limit = stale_after() + (WATCHDOG_BUDGET if ctx.get("watchdog") else 0)
    if time.time() - float(ctx.get("phase_at") or 0) <= limit:
        return False
    if ctx["phase"] in ("rollback_swapped", "rolling_back"):
        _finish(ctx, "rollback_failed", "A rollback was started and nobody finished it. " + _restore_hint(ctx))
    else:
        _finish(ctx, "failed", _STALE_MSG(ctx))
    return True


def _restore_hint(ctx: dict) -> str:
    where = f" The data backup is {ctx['backup']}." if ctx.get("backup") else ""
    return f"Restore by hand: git checkout {str(ctx.get('from_sha'))[:7]}, rebuild, restart.{where}"


def _STALE_MSG(ctx: dict) -> str:
    return (
        "The swap happened but the new version never reported healthy, and nothing rolled it back "
        "(the automatic rollback needs the new build to start or the watchdog that outlives the swap to run). "
        + _restore_hint(ctx)
    )


def _finish(ctx: dict, outcome: str, detail: str = "", plan: list[str] | None = None) -> None:
    st = _load()
    result = {"id": ctx["id"], "outcome": outcome, "from": ctx["from"], "to": ctx["to"], "finished_at": _stamp()}
    if plan is not None:
        result["plan"] = plan
    st["last_result"] = result
    st["current"] = None
    st["state"] = "failed" if outcome == "rollback_failed" else "idle"
    history_add(ctx, "finish", outcome, detail)
    job = updater._job
    if job is not None:
        good = outcome in ("ok", "dry_run_ok")
        job["status"] = "succeeded" if good else "failed"
        job["error"] = None if good else (_redact(detail) or outcome)
    _save()
    updater._save()


def _plan(ctx: dict, m: str) -> list[str]:
    d = updater.app_dir()
    label = backup.label_for(ctx["from"], ctx["id"])
    steps = [
        f"preflight: enough free disk space and {backup.NAME} answers {HEALTH_PATH}",
        f"backup {backup.data_dir()} to {backup.backup_dir() / (label + backup.SUFFIX)} (keep the last {backup.KEEP})",
        "git fetch origin; refuse if tracked files changed",
        f"git checkout --detach {ctx['to_sha'][:7]} ({ctx['to']})",
    ]
    for argv, _ in updater._build_steps(m, d, ctx["to_sha"]):
        steps.append("build: " + " ".join(argv[:4]))
    for argv, _ in updater._apply_steps(m, d, ctx["to_sha"]):
        steps.append("swap: " + " ".join(argv[:3]))
    steps.append(f"health: {PROBE_SUCCESSES} successes {PROBE_INTERVAL}s apart within {grace_seconds()}s")
    steps.append(f"on failure: restore data from the backup, git checkout {ctx['from_sha'][:7]}, rebuild and restart")
    return steps


async def _run_job(ctx: dict) -> None:
    try:
        if ctx["dry_run"]:
            await _dry_run(ctx)
        else:
            await _real(ctx)
    except Exception as e:  # never leave the state 'updating'
        logger.exception("update job crashed")
        if ctx.get("phase") in ("swapped", "rollback_swapped"):
            _finish(ctx, "rollback_failed", f"unexpected error ({type(e).__name__})")
        else:
            _finish(ctx, "failed", f"unexpected error ({type(e).__name__})")


async def _dry_run(ctx: dict) -> None:
    m, d = updater.mode(), updater.app_dir()
    plan = _plan(ctx, m)
    history_add(ctx, "start", "ok", "dry run")
    try:
        backup.check_space()
        history_add(ctx, "preflight", "ok", "disk space")
        backup.check_writable()
        history_add(ctx, "backup", "ok", "backup folder is writable (dry run: no backup taken)")
        await updater._run(["git", "fetch", "--quiet", "origin"], d)
        await updater._run(["git", "cat-file", "-e", f"{ctx['to_sha']}^{{commit}}"], d)
        history_add(ctx, "fetch", "ok", "target commit is available")
    except (backup.BackupError, updater.StepFailed) as e:
        _finish(ctx, "dry_run_failed", str(e), plan)
        return
    _finish(ctx, "dry_run_ok", "", plan)


async def _real(ctx: dict) -> None:
    m, d = updater.mode(), updater.app_dir()
    history_add(ctx, "start", "ok")
    # 1. preflight
    try:
        backup.check_space()
    except backup.BackupError as e:
        history_add(ctx, "preflight", "failed", str(e))
        _finish(ctx, "preflight_failed", str(e))
        return
    ok, _v = await probe_health()
    if not ok:
        history_add(ctx, "preflight", "failed", "the app is not healthy before the update")
        _finish(ctx, "preflight_failed", "the app is not healthy before the update; nothing was changed")
        return
    history_add(ctx, "preflight", "ok")
    # 2. backup
    _set_phase(ctx, "backup")
    try:
        made = backup.create_backup(
            backup.label_for(ctx["from"], ctx["id"]),
            {"id": ctx["id"], "from": ctx["from"], "to": ctx["to"], "from_sha": ctx["from_sha"]},
        )
    except backup.BackupError as e:
        history_add(ctx, "backup", "failed", str(e))
        _finish(ctx, "backup_failed", str(e))
        return
    ctx["backup"] = made["path"]
    history_add(ctx, "backup", "ok", f"{made['label']} {made['size']} bytes sha256 {made['sha256'][:12]}")
    # 3. fetch + build, nothing stopped yet
    _set_phase(ctx, "building")
    prev = None
    try:
        await updater._run(["git", "fetch", "--quiet", "origin"], d)
        dirty = await updater._run(["git", "status", "--porcelain", "--untracked-files=no"], d)
        if dirty:
            raise updater.StepFailed("the install has local changes to tracked files; refusing to overwrite them")
        prev = await updater._run(["git", "rev-parse", "HEAD"], d)
        await updater._run(["git", "cat-file", "-e", f"{ctx['to_sha']}^{{commit}}"], d)
        await updater._run(["git", "checkout", "--quiet", "--detach", ctx["to_sha"]], d)
        for argv, env in updater._build_steps(m, d, ctx["to_sha"]):
            await updater._run(argv, d, env)
        history_add(ctx, "fetch", "ok")
    except updater.StepFailed as e:
        history_add(ctx, "fetch", "failed", str(e))
        if prev:
            try:
                await _revert_checkout(m, d, prev)
            except updater.StepFailed as e2:
                history_add(ctx, "rollback", "failed", str(e2))
                _finish(ctx, "rollback_failed", f"{e}; putting the previous version back failed: {e2}")
                return
        _finish(ctx, "rolled_back", f"{e}; the old version was never stopped")
        return
    # 4. swap (this process may be replaced here; resume() finishes the job)
    await _arm_watchdog(ctx, m, d)
    _set_phase(ctx, "swapped")
    updater._job["status"] = "restarting"
    history_add(ctx, "swap", "started")
    try:
        for argv, env in updater._apply_steps(m, d, ctx["to_sha"]):
            await updater._run(argv, d, env)
    except updater.StepFailed as e:
        history_add(ctx, "swap", "failed", str(e))
        await _rollback(ctx, f"swap failed: {e}", restore_data=False)
        return
    history_add(ctx, "swap", "ok")
    if m == "docker":
        # `up -d` runs in a detached helper: this container is still the OLD
        # build for a while. Never judge the new build from the old process.
        await _await_replacement(ctx)
        return
    await _verify(ctx)


async def _revert_checkout(m: str | None, d, prev: str) -> None:
    """Put the checkout (and, for systemd, the build) back on ``prev``; raises StepFailed."""
    await updater._run(["git", "checkout", "--quiet", "--detach", prev], d)
    if m == "systemd":
        for argv, env in updater._build_steps(m, d, prev):
            await updater._run(argv, d, env)


async def _await_replacement(ctx: dict) -> None:
    """Docker: wait to be replaced. If we are still alive after the grace window the swap never happened."""
    deadline = _now() + grace_seconds()
    while _now() < deadline:
        await _sleep(PROBE_INTERVAL)
    history_add(ctx, "swap", "failed", "the running container was not replaced")
    try:
        await _revert_checkout(updater.mode(), updater.app_dir(), ctx["from_sha"])
    except updater.StepFailed as e:
        _finish(ctx, "rollback_failed", f"the swap did not replace this container; restoring the checkout failed: {e}")
        return
    _finish(ctx, "failed", "the swap did not replace the running container; the old version is still running")


def _expected(ctx: dict, which: str) -> str | None:
    """The version the health answer must report, when it is distinguishable."""
    want, other = (ctx["to"], ctx["from"]) if which == "to" else (ctx["from"], ctx["to"])
    return None if want == other or not want else want


async def _verify(ctx: dict) -> None:
    ok = await health_pass(_expected(ctx, "to"))
    if ok:
        history_add(ctx, "health", "ok")
        pruned = backup.prune()
        _finish(ctx, "ok", f"pruned {len(pruned)} old backup(s)" if pruned else "")
        return
    history_add(ctx, "health", "failed", f"no {PROBE_SUCCESSES} healthy answers within {grace_seconds()}s")
    await _rollback(ctx, "health check failed", restore_data=True)


async def _rollback(ctx: dict, why: str, restore_data: bool) -> None:
    m, d = updater.mode(), updater.app_dir()
    st = _load()
    st["state"] = "rolling_back"
    _set_phase(ctx, "rolling_back")
    history_add(ctx, "rollback", "started", why)
    try:
        if restore_data:
            if not ctx.get("backup"):
                raise backup.BackupError("no backup recorded to restore the data from")
            n = backup.restore_backup(ctx["backup"])
            history_add(ctx, "rollback", "ok", f"data restored from backup ({n} files)")
        await updater._run(["git", "checkout", "--quiet", "--detach", ctx["from_sha"]], d)
        for argv, env in updater._build_steps(m, d, ctx["from_sha"]):
            await updater._run(argv, d, env)
        _set_phase(ctx, "rollback_swapped")
        for argv, env in updater._apply_steps(m, d, ctx["from_sha"]):
            await updater._run(argv, d, env)
    except (backup.BackupError, updater.StepFailed) as e:
        history_add(ctx, "rollback", "failed", str(e))
        _finish(ctx, "rollback_failed", f"{why}; rollback failed: {e}")
        return
    await _verify_rollback(ctx, why)


async def _verify_rollback(ctx: dict, why: str) -> None:
    if await health_pass(_expected(ctx, "from")):
        history_add(ctx, "rollback", "ok", "previous version is healthy again")
        _finish(ctx, "rolled_back", why)
    else:
        history_add(ctx, "rollback", "failed", "previous version is not healthy after rollback")
        _finish(ctx, "rollback_failed", f"{why}; the restored version is not healthy")


# ---- the rollback that outlives the swap ----


def _split_env(env: dict) -> tuple[dict, list[str]]:
    """Values that may sit in the spec file, and secrets that are copied from the environment."""
    plain = {k: v for k, v in env.items() if k not in update_watchdog.SECRETS}
    return plain, [k for k in env if k in update_watchdog.SECRETS]


def _watchdog_commands(m: str | None, d, sha: str) -> tuple[list, list]:
    """The commands that put ``sha`` back: (build steps, restart steps), secrets by name only."""
    build = [[["git", "checkout", "--quiet", "--detach", sha], {}, []]]
    build += [[argv, *_split_env(env)] for argv, env in updater._build_steps(m, d, sha)]
    apply_ = [[argv, *_split_env(env)] for argv, env in updater._apply_steps(m, d, sha)]
    return build, apply_


def _watchdog_launch(
    m: str | None, ident: str, script: Path, spec_file: Path, image: str | None, network: str | None = None
) -> list[str]:
    name = f"ytdlp-update-watchdog-{backup.safe(ident)}"
    if m == "docker":
        # Detached helper from the OLD image (python, git and the docker CLI are in it), with the
        # old container's mounts: data, backups, the docker socket and the checkout. The nested
        # `compose up` replaces the old container, not this helper.
        host = os.environ.get("HOSTNAME", "")
        argv = ["docker", "run", "-d", "--rm", "--name", name, "--volumes-from", host]
        if network:  # the compose network, so the replaced container is reachable by its service name
            argv += ["--network", network]
        for k in update_watchdog.SECRETS:
            if os.environ.get(k):
                argv += ["-e", k]
        return [*argv, "--entrypoint", "python", image or "", str(script), str(spec_file)]
    # A transient unit belongs to systemd, so restarting ytdlp-backend does not stop it.
    argv = ["systemd-run", f"--unit={name}", "--collect", f"--uid={os.getuid()}", f"--gid={os.getgid()}",
            "--description=yt-dlp-ui update watchdog", f"--setenv=PATH={os.environ.get('PATH', '')}",
            f"--setenv=HOME={os.environ.get('HOME', '')}"]
    for k in update_watchdog.SECRETS:
        if os.environ.get(k):
            argv.append(f"--setenv={k}")  # no value: systemd-run copies it from this environment
    return [*argv, sys.executable, str(script), str(spec_file)]


async def _arm_watchdog(ctx: dict, m: str | None, d) -> None:
    """Start the verifier that runs from the OLD checkout and survives the swap.

    Never fatal: without it the update still works and the status times out to
    ``failed`` as before. The outcome is in the history.
    """
    try:
        image = network = None
        health_url = health_probe_url()
        if m == "docker":
            host = os.environ.get("HOSTNAME", "")
            if not host:
                raise updater.StepFailed("HOSTNAME is not set; cannot find this container")
            fmt = "{{.Image}} {{range $k, $v := .NetworkSettings.Networks}}{{$k}} {{end}}"
            info = (await updater._run(["docker", "inspect", "--format", fmt, host], d)).split()
            image, network = info[0], (info[1] if len(info) > 1 else None)
            if not os.environ.get("UPDATE_HEALTH_URL", "").strip():
                # 127.0.0.1 inside the helper is the helper itself
                health_url = f"http://backend:8000{HEALTH_PATH}"
        wd = backup.data_dir() / WATCHDOG_DIR
        run_dir = wd / backup.safe(ctx["id"])
        for old in wd.glob("*") if wd.is_dir() else []:
            shutil.rmtree(old, ignore_errors=True)
        run_dir.mkdir(parents=True)
        src = Path(update_watchdog.__file__).resolve().parent
        for f in ("update_watchdog.py", "update_backup.py"):
            shutil.copy2(src / f, run_dir / f)
        build, apply_ = _watchdog_commands(m, d, ctx["from_sha"])
        spec = {
            "id": ctx["id"], "from": ctx["from"], "to": ctx["to"], "armed_at": time.time(),
            "app_dir": str(d), "data_dir": str(backup.data_dir()), "backup_dir": str(backup.backup_dir()),
            "backup": ctx.get("backup"),
            "state_file": str(_paths()[0]), "history_file": str(_paths()[1]),
            "job_file": str(updater._state_file()),
            "health_url": health_url, "grace": grace_seconds(),
            "interval": PROBE_INTERVAL, "successes": PROBE_SUCCESSES,
            "wait_seconds": stale_after(),
            "expected_to": _expected(ctx, "to"), "expected_from": _expected(ctx, "from"),
            "rollback_build": build, "rollback_apply": apply_,
        }
        spec_file = run_dir / "spec.json"
        spec_file.write_text(json.dumps(spec))
        await updater._run(_watchdog_launch(m, ctx["id"], run_dir / "update_watchdog.py", spec_file, image, network), d)
    except (updater.StepFailed, OSError) as e:
        history_add(ctx, "watchdog", "failed", f"no rollback outside the new build: {e}")
        return
    ctx["watchdog"] = True
    history_add(ctx, "watchdog", "ok", "rollback that outlives the swap is armed")


# ---- startup ----


def resume() -> None:
    """Finish an update whose process was replaced by the swap itself."""
    st = _load()
    ctx = st["current"]
    if not ctx:
        return
    phase = ctx.get("phase")
    existing = updater.get_job()
    updater._job = existing or {
        "status": "restarting",
        "target": ctx.get("to_sha"),
        "from": ctx.get("from_sha"),
        "started_at": time.time(),
        "error": None,
        "log": [f"Resuming update {ctx['id']} after restart ({phase})"],
    }
    updater._job["status"], updater._job["error"] = "restarting", None
    if phase == "rolling_back" and ctx.get("by") == "watchdog" and not ctx.get("dry_run"):
        # The watchdog that outlives the swap is rolling this update back; it finishes the job.
        st["state"] = "rolling_back"
        return
    wrong = _wrong_build(ctx, phase)
    if wrong and not ctx.get("dry_run"):
        _finish(ctx, "rollback_failed" if phase == "rollback_swapped" else "failed", f"{wrong} {_restore_hint(ctx)}")
    elif phase == "swapped" and not ctx.get("dry_run"):
        st["state"] = "updating"
        updater._task = asyncio.create_task(_guard(ctx, _verify(ctx)))
    elif phase == "rollback_swapped":
        st["state"] = "rolling_back"
        updater._task = asyncio.create_task(_guard(ctx, _verify_rollback(ctx, "resumed after restart")))
    else:
        _finish(ctx, "failed", f"interrupted in step '{phase}' by a restart")


def _wrong_build(ctx: dict, phase: str | None) -> str | None:
    """After a restart: is the running build the one this phase should be running?"""
    if phase not in ("swapped", "rollback_swapped"):
        return None
    want = ctx.get("to_sha") if phase == "swapped" else ctx.get("from_sha")
    have = updater.installed_version()
    if time.time() - float(ctx.get("phase_at") or time.time()) > stale_after():
        return "Restarted long after the swap; the result of the update can no longer be judged."
    if want and have != "unknown" and have != want:
        return f"The backend restarted on build {have[:7]}, not the expected {str(want)[:7]}: the swap did not take."
    return None


async def _guard(ctx: dict, coro) -> None:
    try:
        await coro
    except Exception as e:
        logger.exception("resumed update crashed")
        _finish(ctx, "rollback_failed", f"unexpected error ({type(e).__name__})")
