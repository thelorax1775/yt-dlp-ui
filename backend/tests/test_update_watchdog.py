"""The rollback that outlives the swap: a new build that never starts ends rolled_back.

No docker, no systemd, no network: commands are fakes, time is a counter, and
the 'new process that never starts' is the old backend task being cancelled at
the swap (what a service restart does to it) with nothing ever calling resume().
"""

import asyncio
import json
import time

from tests.test_update_contract import NEW, NEW_VERSION, OLD, AUTH, Runner, env, fake_health, github  # noqa: F401


class KilledAtSwap(Runner):
    """Like Runner, but the restart of the backend never returns (the process is replaced)."""

    async def __call__(self, *args, **kwargs):
        if "systemctl restart ytdlp-backend" in " ".join(args) and self.checked_out == NEW:
            await asyncio.Event().wait()
        return await super().__call__(*args, **kwargs)


class WatchdogRunner:
    """Fake command runner of the watchdog: remembers the checkout, can fail steps."""

    def __init__(self, data_dir, fail_on=None):
        self.calls, self.data_dir, self.fail_on = [], data_dir, fail_on
        self.checked_out = NEW

    def __call__(self, argv, cwd, env_set, env_keys):
        text = " ".join(argv)
        self.calls.append((text, dict(env_set), list(env_keys)))
        if self.fail_on and self.fail_on in text:
            return 1, "boom"
        if "checkout --quiet --detach" in text:
            self.checked_out = argv[-1]
        return 0, ""


def swap_and_die(env, monkeypatch, mode="systemd", expect_arm=True, runner_cls=KilledAtSwap):
    """Run a real apply up to the swap, then kill the old process. Returns (ctx, spec, runner)."""
    from services import update_contract as c
    from services import updater

    monkeypatch.setenv("UPDATE_MODE", mode)
    monkeypatch.setenv("UPDATE_HEALTH_GRACE_SECONDS", "10")
    monkeypatch.setenv("HOSTNAME", "abc123")
    github(monkeypatch)
    runner = runner_cls(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)

    async def go():
        await c.start_apply(False, None)
        for _ in range(500):
            ctx = c._load()["current"]
            if ctx and ctx.get("phase") == "swapped":
                await asyncio.sleep(0.05)
                break
            await asyncio.sleep(0.01)
        updater._task.cancel()  # the swap replaced the process
        try:
            await updater._task
        except asyncio.CancelledError:
            pass

    asyncio.run(go())
    ctx = c._load()["current"]
    assert ctx["phase"] == "swapped"
    run_dir = next((env.data_dir / "update-watchdog").glob("*"), None)
    spec = json.loads((run_dir / "spec.json").read_text()) if run_dir else None
    if expect_arm:
        assert spec and ctx.get("watchdog") is True
    return ctx, spec, runner


def make_watchdog(spec, env, probe, runner, clock):
    from services import update_watchdog as w

    def sleep(s):
        clock["t"] += s

    return w.Watchdog(spec, probe=probe, runner=runner, sleep=sleep, now=lambda: clock["t"])


def test_new_build_never_starts_watchdog_rolls_back(env, monkeypatch):
    from services import update_contract as c

    ctx, spec, _ = swap_and_die(env, monkeypatch)
    (env.data_dir / "notes.txt").write_text("migrated by the new version")
    # nothing ever starts the new build, so resume() is never called; only the watchdog acts
    wr = WatchdogRunner(env.data_dir)
    clock = {"t": ctx["phase_at"]}

    def probe(url):
        return (True, spec["from"]) if wr.checked_out == OLD and any("systemctl" in t for t, *_ in wr.calls) else (False, None)

    dog = make_watchdog(spec, env, probe, wr, clock)
    assert dog.run() == "rolled_back"
    assert clock["t"] >= ctx["phase_at"] + spec["wait_seconds"]  # it waited the new build's time
    assert (env.data_dir / "notes.txt").read_text() == "original"  # data restored from the backup
    texts = [t for t, *_ in wr.calls]
    assert any(f"checkout --quiet --detach {OLD}" in t for t in texts)
    assert any("pip" in t for t in texts) and any("systemctl restart ytdlp-backend" in t for t in texts)
    c._state = None  # what any backend that starts later reads from disk
    last = c._load()["last_result"]
    assert last["outcome"] == "rolled_back" and last["by"] == "watchdog" and c._load()["current"] is None
    hist = [json.loads(line) for line in (env.data_dir / "update-history.jsonl").read_text().splitlines()]
    assert [h["step"] for h in hist][-1] == "finish" and hist[-1]["outcome"] == "rolled_back"
    assert any(h["step"] == "watchdog" and h["outcome"] == "ok" for h in hist)
    job = json.loads((env.data_dir / "update_job.json").read_text())
    assert job["status"] == "failed"


def test_watchdog_leaves_a_healthy_new_build_alone(env, monkeypatch):
    ctx, spec, _ = swap_and_die(env, monkeypatch)
    wr = WatchdogRunner(env.data_dir)
    clock = {"t": ctx["phase_at"]}
    dog = make_watchdog(spec, env, lambda url: (True, NEW_VERSION), wr, clock)
    assert dog.run() == "healthy"
    assert wr.calls == []  # nothing touched
    from services import update_contract as c

    c._state = None
    assert c._load()["current"]["phase"] == "swapped"  # the new build's resume() finishes it


def test_watchdog_does_nothing_when_the_job_already_finished(env, monkeypatch):
    from services import update_contract as c

    ctx, spec, _ = swap_and_die(env, monkeypatch)
    c._state = None
    c._finish(c._load()["current"], "ok")  # the new build finished it
    wr = WatchdogRunner(env.data_dir)
    dog = make_watchdog(spec, env, lambda url: (False, None), wr, {"t": ctx["phase_at"]})
    assert dog.run() == "finished" and wr.calls == []


def test_watchdog_failing_rollback_ends_rollback_failed(env, monkeypatch):
    from services import update_contract as c

    ctx, spec, _ = swap_and_die(env, monkeypatch)
    wr = WatchdogRunner(env.data_dir, fail_on=f"detach {OLD}")
    dog = make_watchdog(spec, env, lambda url: (False, None), wr, {"t": ctx["phase_at"]})
    assert dog.run() == "rollback_failed"
    c._state = None
    assert c._load()["last_result"]["outcome"] == "rollback_failed" and c._load()["state"] == "idle"
    # the loaded state reports `failed` through resume/status paths of rollback_failed
    c._load()["state"] = "failed"


def test_old_build_not_healthy_after_rollback_is_rollback_failed(env, monkeypatch):
    from services import update_contract as c

    ctx, spec, _ = swap_and_die(env, monkeypatch)
    wr = WatchdogRunner(env.data_dir)
    dog = make_watchdog(spec, env, lambda url: (False, None), wr, {"t": ctx["phase_at"]})
    assert dog.run() == "rollback_failed"
    c._state = None
    assert c._load()["last_result"]["outcome"] == "rollback_failed"


def test_status_does_not_call_it_failed_while_the_watchdog_is_due(client, env, monkeypatch):
    from services import update_contract as c

    ctx, spec, _ = swap_and_die(env, monkeypatch)
    c._load()["state"] = "updating"
    ctx["phase_at"] = time.time() - c.stale_after() - 1  # past the old limit
    s = client.get("/api/update/status", headers=AUTH).json()
    assert s["state"] == "updating"  # the watchdog still has its time
    ctx["phase_at"] = time.time() - c.stale_after() - c.WATCHDOG_BUDGET - 1
    s = client.get("/api/update/status", headers=AUTH).json()
    assert s["state"] == "idle" and s["last_result"]["outcome"] == "failed"


def test_resume_leaves_a_watchdog_rollback_to_the_watchdog(env, monkeypatch):
    from services import update_contract as c

    ctx, spec, _ = swap_and_die(env, monkeypatch)
    ctx.update(phase="rolling_back", by="watchdog", phase_at=time.time())
    c._save()
    c._state = None
    c.resume()
    assert c._load()["current"]["phase"] == "rolling_back" and c._load()["state"] == "rolling_back"


def test_systemd_launch_is_a_transient_unit_and_secrets_stay_out_of_argv(env, monkeypatch):
    monkeypatch.setenv("UPDATE_ADMIN_TOKEN", "super-secret-admin")
    ctx, spec, runner = swap_and_die(env, monkeypatch)
    launch = next(t for t in runner.text() if t.startswith("systemd-run"))
    assert "--unit=ytdlp-update-watchdog-" in launch and "--collect" in launch
    assert "update-watchdog" in launch and "spec.json" in launch
    assert "super-secret-admin" not in launch and "super-secret-admin" not in json.dumps(spec)
    # the copy runs on its own: the script and its one import sit next to the spec
    run_dir = next((env.data_dir / "update-watchdog").glob("*"))
    assert (run_dir / "update_watchdog.py").is_file() and (run_dir / "update_backup.py").is_file()
    # the rollback commands are precomputed for the OLD commit
    flat = json.dumps(spec["rollback_build"] + spec["rollback_apply"])
    assert "pip" in flat and "systemctl" in flat


def test_docker_launch_is_a_detached_helper_from_the_old_image(env, monkeypatch):
    monkeypatch.setenv("UPDATE_ADMIN_TOKEN", "super-secret-admin")
    monkeypatch.setenv("UPDATE_COMPOSE_FILES", "docker-compose.yml")
    from services import updater

    class DockerRunner(KilledAtSwap):
        async def __call__(self, *args, **kwargs):
            text = " ".join(args)
            if "docker run" in text and "docker:27-cli" in text and self.checked_out == NEW:
                await asyncio.Event().wait()  # the swap helper: replaces the container
            return await call(self, *args, **kwargs)

    # `docker inspect` answers with an image id through the Runner's stdout
    orig = Runner.__call__

    async def call(self, *args, **kwargs):
        p = await orig(self, *args, **kwargs)
        if args[:2] == ("docker", "inspect"):
            async def comm(_):
                return b"sha256:oldimage ytdlp_default ", b""
            p.communicate = comm.__get__(p)
        return p

    monkeypatch.setattr(Runner, "__call__", call)
    ctx, spec, runner = swap_and_die(env, monkeypatch, mode="docker", runner_cls=DockerRunner)
    launch = next(t for t in runner.text() if t.startswith("docker run") and "ytdlp-update-watchdog" in t)
    assert "--network ytdlp_default" in launch and spec["health_url"] == "http://backend:8000/api/health"
    assert "-d --rm" in launch and "--volumes-from abc123" in launch
    assert "sha256:oldimage" in launch and "spec.json" in launch
    assert "super-secret-admin" not in launch and "super-secret-admin" not in json.dumps(spec)
    # the docker rollback restarts through the detached compose helper with the old commit
    assert any("docker:27-cli" in " ".join(a[0]) for a in spec["rollback_apply"])
    assert updater.mode() == "docker"


def test_missing_systemd_run_does_not_stop_the_update(env, monkeypatch):
    from services import update_contract as c
    from services import updater

    monkeypatch.setenv("UPDATE_HEALTH_GRACE_SECONDS", "10")
    github(monkeypatch)
    runner = Runner(env.data_dir, fail_on="systemd-run")
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)

    async def go():
        await c.start_apply(False, None)
        await updater._task

    asyncio.run(go())
    assert c._load()["last_result"]["outcome"] == "ok"
    hist = c.history()
    assert any(h["step"] == "watchdog" and h["outcome"] == "failed" for h in hist)
