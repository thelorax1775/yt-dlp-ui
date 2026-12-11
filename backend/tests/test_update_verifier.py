"""The verifier that outlives the swap: a new build that never starts is rolled back.

Fakes only: the commands, the health probe and the clock are replaced; no
docker, systemd or live host is touched.
"""

import asyncio
import importlib.util
import json
import time
from pathlib import Path

import pytest

from tests.test_update_contract import ADMIN, AUTH, NEW, OLD, Runner, env, github, wait_idle  # noqa: F401


def load_verifier():
    path = Path(__file__).resolve().parents[1] / "scripts" / "update_verifier.py"
    spec = importlib.util.spec_from_file_location("update_verifier_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class World:
    """Fake host. The new build never starts: nothing answers until the old one is back."""

    def __init__(self, data_dir, new_starts=False, fail_on=None):
        self.data_dir, self.new_starts, self.fail_on = data_dir, new_starts, fail_on
        self.checked_out, self.cmds, self.clock = "swapped-new", [], 1000.0

    def probe(self, url):
        if self.checked_out == OLD:
            return True, "2026.12.11"
        return (True, "2099.01.01") if self.new_starts else (False, None)

    def run(self, argv, cwd, env):
        text = " ".join(argv)
        self.cmds.append(text)
        if self.fail_on and self.fail_on in text:
            raise self.V.Failed(f"{text} failed")
        if "checkout" in argv:
            self.checked_out = argv[-1]
        return ""


def arm(monkeypatch, env, world, ctx_extra=None):
    """A swapped update with a real backup, as the app leaves it, and the verifier wired to the fake world."""
    from services import update_backup, update_contract as c

    monkeypatch.setenv("UPDATE_HEALTH_GRACE_SECONDS", "20")
    made = update_backup.create_backup("yt-dlp-ui-x-u1", {})
    (env.data_dir / "notes.txt").write_text("migrated by the new version")
    ctx = {"id": "u_20991231_9", "from": "2026.12.11", "to": "2099.01.01", "from_sha": OLD, "to_sha": NEW,
           "dry_run": False, "backup": made["path"], "phase": "swapped", "phase_at": time.time(), **(ctx_extra or {})}
    c._load()["current"], c._load()["state"] = ctx, "updating"
    c._save()
    spec = c.verifier_spec(ctx, "systemd", env.tmp_path / "app")
    V = load_verifier()
    world.V = V
    monkeypatch.setattr(V, "probe_health", world.probe)
    monkeypatch.setattr(V, "run_cmd", world.run)

    def sleep(s):
        world.clock += s

    monkeypatch.setattr(V, "_sleep", sleep)
    monkeypatch.setattr(V, "_now", lambda: world.clock)
    return V, spec, ctx


def test_new_build_that_never_starts_is_rolled_back(env, monkeypatch):
    from services import update_contract as c

    world = World(env.data_dir)
    V, spec, _ctx = arm(monkeypatch, env, world)
    # the app that ran the job is gone: no resume(), nothing in this process finishes the job
    assert V.run(spec) == "rolled_back"
    assert world.checked_out == OLD
    assert any("pip install" in t or "npm" in t for t in world.cmds)  # rebuilt
    assert any("systemctl restart" in t for t in world.cmds)  # restarted
    assert (env.data_dir / "notes.txt").read_text() == "original"  # data restored from the tar backup
    saved = json.loads((env.data_dir / "update-state.json").read_text())
    assert saved["current"] is None and saved["last_result"]["outcome"] == "rolled_back"
    lines = [json.loads(x) for x in (env.data_dir / "update-history.jsonl").read_text().splitlines()]
    assert lines[-1]["step"] == "finish" and lines[-1]["outcome"] == "rolled_back"
    assert any(x["step"] == "health" and x["outcome"] == "failed" for x in lines)
    # the app reads the same files and agrees
    c._state = None
    assert c._load()["last_result"]["outcome"] == "rolled_back" and c._load()["state"] == "idle"


def test_failing_rollback_ends_rollback_failed(env, monkeypatch):
    world = World(env.data_dir, fail_on="detach " + OLD)
    V, spec, _ctx = arm(monkeypatch, env, world)
    assert V.run(spec) == "rollback_failed"
    saved = json.loads((env.data_dir / "update-state.json").read_text())
    assert saved["last_result"]["outcome"] == "rollback_failed"


def test_healthy_new_build_is_left_alone(env, monkeypatch):
    world = World(env.data_dir, new_starts=True)
    V, spec, _ctx = arm(monkeypatch, env, world)
    assert V.run(spec) == "ok"
    assert world.checked_out == "swapped-new" and not world.cmds
    assert (env.data_dir / "notes.txt").read_text() == "migrated by the new version"


def test_verifier_stands_down_when_the_old_build_never_stopped(env, monkeypatch):
    world = World(env.data_dir)
    world.checked_out = OLD  # the swap did not take: the old build still answers as itself
    V, spec, _ctx = arm(monkeypatch, env, world)
    spec["identify_argv"], spec["identify_prefix"] = ["inspect"], "APP_VERSION="
    monkeypatch.setattr(V, "run_cmd", lambda argv, cwd, e: f"X=1 APP_VERSION={OLD}")
    assert V.run(spec) == "handled_elsewhere"
    assert (env.data_dir / "notes.txt").read_text() == "migrated by the new version"  # no restore


def test_apply_starts_the_verifier_before_the_swap_without_a_secret_in_its_files(client, env, monkeypatch):
    from services.version import read_version

    github(monkeypatch)
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_secretvalue123")
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    from tests.test_update_contract import fake_health

    fake_health(monkeypatch, runner)
    client.post("/api/update/apply", headers=AUTH, json={})
    wait_idle(client)
    texts = runner.text()
    launch = next(i for i, t in enumerate(texts) if t.startswith("systemd-run"))
    swap = next(i for i, t in enumerate(texts) if "systemctl restart" in t)
    assert launch < swap
    assert "update-verifier-" in texts[launch]
    assert "ghp_secretvalue123" not in " ".join(texts)
    for f in env.data_dir.glob("update-verifier-*"):
        assert "ghp_secretvalue123" not in f.read_text() and ADMIN not in f.read_text()
    hist = client.get("/api/update/history", headers=AUTH).json()["entries"]
    assert any(h["step"] == "verifier" and h["outcome"] == "started" for h in hist)
    assert read_version()


def test_docker_verifier_is_a_helper_container_from_the_old_image(client, env, monkeypatch):
    from services import update_contract as c

    monkeypatch.setenv("UPDATE_MODE", "docker")
    monkeypatch.setenv("UPDATE_ADMIN_TOKEN", ADMIN)
    ctx = {"id": "u_20991231_8", "from": "a", "to": "b", "from_sha": OLD, "to_sha": NEW}

    async def fake_run(argv, cwd, extra_env=None):
        fake_run.calls.append(argv)
        if argv[:2] == ["docker", "inspect"]:
            return "sha256:oldimage" if "{{.Image}}" in argv else "net_default "
        return ""

    fake_run.calls = []
    monkeypatch.setattr("services.updater._run", fake_run)
    asyncio.run(c._launch_verifier(ctx, "docker", env.tmp_path / "app"))
    run = next(a for a in fake_run.calls if a[:2] == ["docker", "run"])
    assert "--volumes-from" in run and "sha256:oldimage" in run and "update-verifier-" in " ".join(run)
    spec = json.loads(next(env.data_dir.glob("update-verifier-*.json")).read_text())
    assert spec["identify_argv"][:2] == ["docker", "inspect"] and ADMIN not in json.dumps(spec)
    assert "UPDATE_ADMIN_TOKEN" in spec["pass_env"]


def _app_fails_health(monkeypatch, runner_cmds):
    from services import update_contract as c

    async def no(expected):
        return False

    async def run(argv, cwd, extra_env=None):
        runner_cmds.append(" ".join(argv))
        return ""

    monkeypatch.setattr(c, "health_pass", no)
    monkeypatch.setattr("services.updater._run", run)


def test_app_stands_down_when_the_verifier_holds_the_rollback_lock(env, monkeypatch):
    from services import update_contract as c

    V, spec, ctx = arm(monkeypatch, env, World(env.data_dir))
    V.Files(spec).claim_rollback()  # the verifier got there first
    cmds: list[str] = []
    _app_fails_health(monkeypatch, cmds)
    c._state = None
    asyncio.run(c._verify(ctx))
    assert cmds == []
    assert (env.data_dir / "notes.txt").read_text() == "migrated by the new version"  # no second restore


def test_app_does_not_overwrite_a_result_the_verifier_already_wrote(env, monkeypatch):
    from services import update_contract as c

    world = World(env.data_dir)
    V, spec, ctx = arm(monkeypatch, env, world)
    assert V.run(spec) == "rolled_back"
    cmds: list[str] = []
    _app_fails_health(monkeypatch, cmds)
    # the app still holds the stale in-memory "swapped" record
    c._state = {"state": "updating", "current": dict(ctx), "last_result": None}
    asyncio.run(c._verify(ctx))
    assert cmds == []
    saved = json.loads((env.data_dir / "update-state.json").read_text())
    assert saved["current"] is None and saved["last_result"]["outcome"] == "rolled_back"
    assert c._load()["state"] == "idle"


def test_app_healthy_late_does_not_finish_ok_over_a_verifier_rollback(env, monkeypatch):
    from services import update_contract as c

    V, spec, ctx = arm(monkeypatch, env, World(env.data_dir))
    f = V.Files(spec)
    f.claim_rollback()
    f.set_phase("rolling_back")  # the verifier's window ran out first

    async def yes(expected):
        return True

    monkeypatch.setattr(c, "health_pass", yes)
    pruned: list[int] = []
    monkeypatch.setattr(c.backup, "prune", lambda *a, **k: pruned.append(1) or [])
    c._state = None
    asyncio.run(c._verify(ctx))
    saved = json.loads((env.data_dir / "update-state.json").read_text())
    assert saved["current"] is not None and saved["current"]["phase"] == "rolling_back"
    assert saved["last_result"] is None or saved["last_result"]["outcome"] != "ok"
    assert pruned == []


def test_app_rolls_back_alone_when_no_verifier_is_running(env, monkeypatch):
    from services import update_contract as c

    V, spec, ctx = arm(monkeypatch, env, World(env.data_dir))
    cmds: list[str] = []
    _app_fails_health(monkeypatch, cmds)

    async def ok(expected):
        return expected == OLD or expected is None

    state = {"n": 0}

    async def hp(expected):
        state["n"] += 1
        return state["n"] > 1

    monkeypatch.setattr(c, "health_pass", hp)
    c._state = None
    c._load()["current"] = ctx  # as in the app: ctx is the state's own record
    asyncio.run(c._verify(ctx))
    assert any("checkout" in t for t in cmds)
    assert json.loads((env.data_dir / "update-state.json").read_text())["last_result"]["outcome"] == "rolled_back"
    assert not list(env.data_dir.glob("update-rollback-*.lock"))


def test_status_says_when_the_verifier_is_off(env, monkeypatch):
    from services import update_contract as c

    _V, _spec, ctx = arm(monkeypatch, env, World(env.data_dir))
    monkeypatch.setattr(c.updater, "check", lambda fresh=False: _check())
    assert asyncio.run(c.status())["verifier"] == {"on": False, "unit": None}
    c._load()["current"]["verifier"] = "ytdlp-update-verifier-x"
    assert asyncio.run(c.status())["verifier"]["on"] is True


async def _check():
    return {"state": "up_to_date", "update_available": False, "latest": None, "message": ""}
