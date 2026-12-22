"""STANDARD Part B update contract: status, apply, backup, health, rollback, history.

No docker, no network, no real command: GitHub is an httpx mock transport, the
commands are a fake subprocess and the health probe is a fake.
"""

import asyncio
import base64
import hashlib
import json
import os
import sqlite3
import tarfile
import threading
import time

import httpx
import pytest

OLD = "a" * 40
NEW = "b" * 40
NEW_VERSION = "2099.01.01"
TOKEN = "contract-tok-123"
ADMIN = "legacy-admin-456"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
REPO = "/repos/thelorax1775/yt-dlp-ui"


@pytest.fixture
def env(backend, monkeypatch):
    from services import update_backup, update_contract, updater

    app = backend.tmp_path / "app"
    app.mkdir()
    monkeypatch.setenv("APP_VERSION", OLD)
    monkeypatch.setenv("UPDATE_MODE", "systemd")
    monkeypatch.setenv("UPDATE_TOKEN", TOKEN)
    monkeypatch.setenv("UPDATE_ADMIN_TOKEN", ADMIN)
    monkeypatch.setenv("UPDATE_APP_DIR", str(app))
    monkeypatch.setenv("UPDATE_BACKUP_DIR", str(backend.tmp_path / "backups"))
    monkeypatch.setenv("UPDATE_MIN_FREE_MB", "0")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    updater._cache_clear()
    update_contract._remote_versions.clear()
    update_contract._state = None
    updater._job = updater._task = None
    (backend.data_dir / "notes.txt").write_text("original")
    return backend


def github(monkeypatch, newer=True, version=NEW_VERSION):
    from services import updater

    sha = NEW if newer else OLD
    routes = {
        f"{REPO}/releases/latest": (404, {}),
        f"{REPO}/commits/HEAD": (200, {"sha": sha}),
        f"{REPO}/compare/{OLD}...{NEW}": (200, {"status": "ahead"}),
        f"{REPO}/contents/VERSION": (200, {"content": base64.b64encode(version.encode()).decode()}),
    }

    def handler(request):
        r = routes.get(request.url.path)
        return httpx.Response(r[0], json=r[1]) if r else httpx.Response(404, json={})

    monkeypatch.setattr(updater, "_transport", httpx.MockTransport(handler))


class Runner:
    """Fake subprocess. Remembers the last checkout; a swap 'migrates' the data."""

    def __init__(self, data_dir, fail_on=None):
        self.calls, self.data_dir, self.fail_on = [], data_dir, fail_on
        self.checked_out = None

    async def __call__(self, *args, **kwargs):
        argv = list(args)
        self.calls.append(argv)
        text = " ".join(argv)
        if callable(self.fail_on):
            rc = 1 if self.fail_on(text, self) else 0
        else:
            rc = 1 if self.fail_on and self.fail_on in text else 0
        out = b""
        if "rev-parse HEAD" in text:
            out = OLD.encode()
        if "checkout --quiet --detach" in text:
            self.checked_out = argv[-1]
        if "systemctl" in text and self.checked_out == NEW:
            (self.data_dir / "notes.txt").write_text("migrated by the new version")

        class P:
            returncode = rc

            async def communicate(_):
                return out, b""

        return P()

    def text(self):
        return [" ".join(a) for a in self.calls]

    def has(self, needle):
        return any(needle in t for t in self.text())


def fake_health(monkeypatch, runner, new_healthy=True):
    from services import update_contract as c
    from services.version import read_version

    ticks = iter(range(10**6))

    async def probe():
        if runner.checked_out == NEW:
            return (True, NEW_VERSION) if new_healthy else (False, None)
        return True, read_version()

    async def nosleep(_s):
        return None

    monkeypatch.setattr(c, "probe_health", probe)
    monkeypatch.setattr(c, "_sleep", nosleep)
    monkeypatch.setattr(c, "_now", lambda: float(next(ticks)))


def wait_idle(client, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        s = client.get("/api/update/status", headers=AUTH).json()
        if s["state"] in ("idle", "failed") and s["last_result"]:
            return s
        time.sleep(0.02)
    raise AssertionError(f"update did not finish: {s}")


def snapshot(path):
    out = {}
    for p in sorted(path.rglob("*")):
        if p.is_file() and not p.name.startswith("update"):
            out[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


# ---- B1 ----


def test_status_is_valid_b1_json(client, env, monkeypatch):
    github(monkeypatch)
    r = client.get("/api/update/status?refresh=1", headers=AUTH)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/json")
    s = r.json()
    assert s["contract"] == 1 and s["name"] == "yt-dlp-ui" and s["method"] == "git-build"
    from services.version import read_version

    assert s["current_version"] == read_version() != "unknown"
    assert s["latest_version"] == NEW_VERSION and s["update_available"] is True
    assert s["state"] == "idle" and s["can_apply"] is True and s["manual_reason"] is None
    assert s["health_url"] == "/api/health" and s["source"] == "github.com/thelorax1775/yt-dlp-ui"
    assert s["backup"]["kind"] == "tar" and s["backup"]["location"] == str(env.tmp_path / "backups")
    assert s["backup"]["last_ok"] is None and s["last_result"] is None
    time.strptime(s["checked_at"], "%Y-%m-%dT%H:%M:%SZ")


def test_status_cannot_apply_without_update_mode(client, env, monkeypatch):
    monkeypatch.delenv("UPDATE_MODE")
    github(monkeypatch)
    s = client.get("/api/update/status", headers=AUTH).json()
    assert s["can_apply"] is False and s["manual_reason"]
    r = client.post("/api/update/apply", headers=AUTH, json={})
    assert r.status_code == 409 and r.json()["error"] == "manual_only" and r.json()["manual_reason"]


def test_status_reports_check_error(client, env, monkeypatch):
    from services import updater

    monkeypatch.setattr(updater, "_transport", httpx.MockTransport(lambda r: httpx.Response(500, json={})))
    s = client.get("/api/update/status?refresh=1", headers=AUTH).json()
    assert s["latest_version"] is None and s["update_available"] is False and s["check_error"]


# ---- auth ----


@pytest.mark.parametrize(
    "method,path",
    [("get", "/api/update/status"), ("get", "/api/update/history"), ("post", "/api/update/apply")],
)
def test_wrong_or_missing_token_is_401_in_b9_format(client, env, monkeypatch, method, path):
    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    for headers in ({}, {"Authorization": "Bearer nope"}, {"Authorization": TOKEN}, {"X-Admin-Token": "nope"}):
        r = getattr(client, method)(path, headers=headers)
        assert r.status_code == 401, (headers, r.text)
        assert r.json()["error"] == "unauthorized" and r.json()["message"]
    assert runner.calls == []


def test_both_token_styles_and_a_token_file_work(client, env, monkeypatch, tmp_path):
    github(monkeypatch)
    assert client.get("/api/update/status", headers={"X-Admin-Token": ADMIN}).status_code == 200
    assert client.get("/api/update/status", headers={"Authorization": f"Bearer {ADMIN}"}).status_code == 200
    monkeypatch.delenv("UPDATE_TOKEN")
    monkeypatch.delenv("UPDATE_ADMIN_TOKEN")
    assert client.get("/api/update/status", headers=AUTH).status_code == 401  # no token configured at all
    f = tmp_path / "tok"
    f.write_text("from-file-789\n")
    monkeypatch.setenv("UPDATE_TOKEN_FILE", str(f))
    assert client.get("/api/update/status", headers={"Authorization": "Bearer from-file-789"}).status_code == 200


def test_legacy_job_endpoint_still_shows_the_job(client, env):
    assert client.get("/api/update/job").json() == {"job": None}


# ---- B2 ----


def test_skip_backup_is_rejected(client, env, monkeypatch):
    github(monkeypatch)
    r = client.post("/api/update/apply", headers=AUTH, json={"skip_backup": True})
    assert r.status_code == 400 and r.json()["error"] == "bad_request"


def test_apply_with_nothing_newer_is_412(client, env, monkeypatch):
    monkeypatch.setenv("APP_VERSION", NEW)
    github(monkeypatch, newer=False)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    r = client.post("/api/update/apply", headers=AUTH, json={})
    assert r.status_code == 412 and r.json()["error"] == "nothing_to_do"
    assert runner.calls == []


def test_unknown_target_version_is_400(client, env, monkeypatch):
    github(monkeypatch)
    r = client.post("/api/update/apply", headers=AUTH, json={"target_version": "1999.01.01"})
    assert r.status_code == 400


def test_dry_run_ends_dry_run_ok_and_changes_nothing(client, env, monkeypatch):
    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)
    app_before, data_before = snapshot(env.tmp_path / "app"), snapshot(env.data_dir)
    r = client.post("/api/update/apply", headers=AUTH, json={"dry_run": True})
    assert r.status_code == 202 and r.headers["location"] == "/api/update/status"
    body = r.json()
    assert body["state"] == "updating" and body["dry_run"] is True and body["id"].startswith("u_")
    s = wait_idle(client)
    assert s["state"] == "idle" and s["last_result"]["outcome"] == "dry_run_ok"
    assert s["last_result"]["id"] == body["id"] and len(s["last_result"]["plan"]) >= 5
    assert snapshot(env.tmp_path / "app") == app_before and snapshot(env.data_dir) == data_before
    assert not (env.tmp_path / "backups").exists()
    assert not runner.has("checkout") and not runner.has("systemctl") and not runner.has("pip")
    assert runner.has("fetch")


def test_dry_run_fails_when_the_backup_folder_is_not_writable(client, env, monkeypatch):
    github(monkeypatch)
    monkeypatch.setenv("UPDATE_BACKUP_DIR", "/proc/nope/backups")
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    client.post("/api/update/apply", headers=AUTH, json={"dry_run": True})
    assert wait_idle(client)["last_result"]["outcome"] == "dry_run_failed"


def test_second_apply_while_one_runs_is_409(client, env, monkeypatch):
    from services import update_contract as c

    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)
    gate = threading.Event()
    inner = c.probe_health

    async def slow_probe():
        while not gate.is_set():
            await asyncio.sleep(0.01)
        return await inner()

    monkeypatch.setattr(c, "probe_health", slow_probe)
    assert client.post("/api/update/apply", headers=AUTH, json={}).status_code == 202
    second = client.post("/api/update/apply", headers=AUTH, json={})
    assert second.status_code == 409 and second.json()["error"] == "busy"
    assert client.get("/api/update/status", headers=AUTH).json()["state"] == "updating"
    gate.set()
    assert wait_idle(client)["last_result"]["outcome"] == "ok"


# ---- B3/B4/B5/B6/B7 ----


def test_successful_update_backs_up_first_then_swaps(client, env, monkeypatch):
    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)
    r = client.post("/api/update/apply", headers=AUTH, json={})
    s = wait_idle(client)
    assert s["last_result"]["outcome"] == "ok" and s["last_result"]["to"] == NEW_VERSION
    assert s["backup"]["last_ok"]
    tars = list((env.tmp_path / "backups").glob("yt-dlp-ui-*.tar.gz"))
    assert len(tars) == 1 and r.json()["id"] in tars[0].name
    steps = [e["step"] for e in client.get("/api/update/history", headers=AUTH).json()["entries"]]
    assert steps.index("backup") < steps.index("swap") < steps.index("health") and steps[-1] == "finish"
    # the backup holds the data as it was BEFORE the swap
    with tarfile.open(tars[0]) as t:
        assert t.extractfile("data/notes.txt").read() == b"original"


def test_backup_failure_aborts_before_anything_changes(client, env, monkeypatch):
    from services import update_backup

    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)

    def boom(*a, **k):
        raise update_backup.BackupError("disk full")

    monkeypatch.setattr(update_backup, "create_backup", boom)
    client.post("/api/update/apply", headers=AUTH, json={})
    s = wait_idle(client)
    assert s["last_result"]["outcome"] == "backup_failed" and s["state"] == "idle"
    assert not runner.has("checkout") and not runner.has("systemctl")


def test_unhealthy_before_the_update_aborts(client, env, monkeypatch):
    from services import update_contract as c

    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)

    async def down():
        return False, None

    monkeypatch.setattr(c, "probe_health", down)
    client.post("/api/update/apply", headers=AUTH, json={})
    assert wait_idle(client)["last_result"]["outcome"] == "preflight_failed"
    assert not runner.has("checkout")


def test_health_failure_rolls_back_code_and_restores_data(client, env, monkeypatch):
    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner, new_healthy=False)
    client.post("/api/update/apply", headers=AUTH, json={})
    s = wait_idle(client)
    assert s["last_result"]["outcome"] == "rolled_back" and s["state"] == "idle"
    assert runner.checked_out == OLD
    assert (env.data_dir / "notes.txt").read_text() == "original"  # data came back from the tar
    entries = client.get("/api/update/history", headers=AUTH).json()["entries"]
    assert [e["outcome"] for e in entries if e["step"] == "health"] == ["failed"]
    assert any(e["step"] == "rollback" and e["outcome"] == "ok" for e in entries)


def test_build_failure_keeps_data_and_ends_rolled_back(client, env, monkeypatch):
    github(monkeypatch)
    # the new build's npm fails; rebuilding the old one afterwards works
    runner = Runner(env.data_dir, fail_on=lambda text, r: "npm" in text and r.checked_out == NEW)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)
    client.post("/api/update/apply", headers=AUTH, json={})
    assert wait_idle(client)["last_result"]["outcome"] == "rolled_back"
    assert not runner.has("systemctl") and (env.data_dir / "notes.txt").read_text() == "original"


def test_failed_rollback_leaves_state_failed_and_is_not_retried(client, env, monkeypatch):
    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner, new_healthy=False)
    from services import update_contract as c

    # healthy at preflight only
    calls = {"n": 0}

    async def once():
        calls["n"] += 1
        return (True, None) if calls["n"] == 1 else (False, None)

    monkeypatch.setattr(c, "probe_health", once)
    client.post("/api/update/apply", headers=AUTH, json={})
    s = wait_idle(client)
    assert s["last_result"]["outcome"] == "rollback_failed" and s["state"] == "failed"
    assert client.post("/api/update/apply", headers=AUTH, json={}).status_code == 409


def test_history_lines_are_json_and_never_contain_a_token(client, env, monkeypatch):
    github(monkeypatch)
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner, new_healthy=False)
    client.post("/api/update/apply", headers=AUTH, json={})
    wait_idle(client)
    raw = (env.data_dir / "update-history.jsonl").read_text()
    lines = [json.loads(x) for x in raw.splitlines()]
    assert len(lines) >= 6
    for line in lines:
        assert {"id", "ts", "step", "outcome", "from", "to", "dry_run", "detail"} <= set(line)
    for secret in (TOKEN, ADMIN):
        assert secret not in raw
        assert secret not in client.get("/api/update/status", headers=AUTH).text
        assert secret not in json.dumps(client.get("/api/update/job").json())
    limited = client.get("/api/update/history?limit=2", headers=AUTH).json()["entries"]
    assert limited == lines[-2:]


# ---- the backup module ----


def test_backup_is_created_verified_checksummed_and_pruned_to_three(backend, monkeypatch):
    from services import update_backup as b

    monkeypatch.setenv("UPDATE_BACKUP_DIR", str(backend.tmp_path / "bk"))
    # a real SQLite file in the data folder, copied consistently
    conn = sqlite3.connect(backend.data_dir / "app.sqlite")
    conn.execute("create table t(x)")
    conn.execute("insert into t values (42)")
    conn.commit()
    conn.close()
    (backend.data_dir / "update-history.jsonl").write_text("keep me out\n")
    made = [b.create_backup(f"yt-dlp-ui-1.0-u_{i}") for i in range(5)]
    first = made[0]
    assert first["size"] > 0
    sums = (backend.tmp_path / "bk" / "yt-dlp-ui-1.0-u_0.tar.gz.sha256").read_text().split()
    assert sums[0] == first["sha256"] == hashlib.sha256(open(first["path"], "rb").read()).hexdigest()
    with tarfile.open(first["path"]) as t:
        names = t.getnames()
        assert "data/app.sqlite" in names and "update-manifest.json" in names
        assert not any("update-history" in n or "update-backups" in n for n in names)
    b.verify_backup(first["path"])
    removed = b.prune()
    assert len(removed) == 2
    left = sorted(p.name for p in (backend.tmp_path / "bk").glob("*.tar.gz"))
    assert left == [f"yt-dlp-ui-1.0-u_{i}.tar.gz" for i in (2, 3, 4)]
    assert not (backend.tmp_path / "bk" / "yt-dlp-ui-1.0-u_0.tar.gz.sha256").exists()
    # corrupt archive fails verification
    with open(made[4]["path"], "ab") as fh:
        fh.write(b"junk")
    with pytest.raises(b.BackupError):
        b.verify_backup(made[4]["path"])
    assert b.last_ok()


def test_restore_puts_the_data_back_and_refuses_path_escape(backend, monkeypatch):
    from services import update_backup as b

    monkeypatch.setenv("UPDATE_BACKUP_DIR", str(backend.tmp_path / "bk"))
    (backend.data_dir / "notes.txt").write_text("original")
    (backend.data_dir / "update-history.jsonl").write_text("line\n")
    made = b.create_backup("yt-dlp-ui-1.0-u_1")
    (backend.data_dir / "notes.txt").write_text("changed")
    (backend.data_dir / "update-history.jsonl").write_text("line\nmore\n")
    b.restore_backup(made["path"])
    assert (backend.data_dir / "notes.txt").read_text() == "original"
    # the update's own history is never rewound by a restore
    assert (backend.data_dir / "update-history.jsonl").read_text() == "line\nmore\n"
    # a tampered archive that points outside the data folder is refused
    evil = backend.tmp_path / "evil.tar.gz"
    import io

    with tarfile.open(evil, "w:gz") as t:
        info = tarfile.TarInfo("data/../../escape.txt")
        info.size = 1
        t.addfile(info, io.BytesIO(b"x"))
    (backend.tmp_path / "evil.tar.gz.sha256").write_text(hashlib.sha256(evil.read_bytes()).hexdigest() + "  evil\n")
    with pytest.raises(b.BackupError):
        b.restore_backup(evil)
    assert not (backend.tmp_path / "escape.txt").exists()


# ---- the swap replaces the process: the new one finishes the job ----


def test_resume_after_restart_finishes_a_swapped_update(env, monkeypatch):
    from services import update_contract as c

    github(monkeypatch)
    runner = Runner(env.data_dir)
    runner.checked_out = NEW
    monkeypatch.setenv("APP_VERSION", NEW)  # the new build is what runs now
    fake_health(monkeypatch, runner)
    ctx = {"id": "u_20991231_1", "from": "2026.12.11", "to": NEW_VERSION, "from_sha": OLD, "to_sha": NEW,
           "dry_run": False, "backup": None, "phase": "swapped"}
    c._load()["current"] = ctx
    c._save()
    c._state = None  # a fresh process reads the saved file

    async def go():
        c.resume()
        from services import updater

        await updater._task

    asyncio.run(go())
    assert c._load()["last_result"]["outcome"] == "ok" and c._load()["state"] == "idle"
    assert c._load()["current"] is None


def test_resume_marks_an_interrupted_early_phase_failed(env):
    from services import update_contract as c

    ctx = {"id": "u_20991231_2", "from": "x", "to": "y", "from_sha": OLD, "to_sha": NEW, "dry_run": False, "phase": "backup"}
    c._load()["current"] = ctx
    c._save()
    c._state = None
    c.resume()
    assert c._load()["last_result"]["outcome"] == "failed" and c._load()["state"] == "idle"


# ---- review round 2: never judge the new build from the old process ----


def test_docker_swap_is_not_verified_by_the_old_process(client, env, monkeypatch):
    """Same VERSION, `up -d` returns at once, the old container still answers: not 'ok'."""
    from services.version import read_version

    monkeypatch.setenv("UPDATE_MODE", "docker")
    monkeypatch.setenv("UPDATE_HEALTH_GRACE_SECONDS", "10")
    github(monkeypatch, version=read_version())  # no VERSION bump on the new commit
    runner = Runner(env.data_dir)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)  # old process keeps answering healthy
    client.post("/api/update/apply", headers=AUTH, json={})
    s = wait_idle(client)
    assert s["last_result"]["outcome"] != "ok"
    assert s["last_result"]["outcome"] == "failed" and s["state"] == "idle"
    assert runner.checked_out == OLD  # checkout put back
    assert list((env.tmp_path / "backups").glob("*.tar.gz"))  # backup not pruned/removed


def test_resume_on_the_wrong_build_is_not_ok(env, monkeypatch):
    from services import update_contract as c

    github(monkeypatch)
    runner = Runner(env.data_dir)
    fake_health(monkeypatch, runner)
    # APP_VERSION is still OLD: the swap did not put the target build in place
    ctx = {"id": "u_20991231_3", "from": "x", "to": "y", "from_sha": OLD, "to_sha": NEW,
           "dry_run": False, "backup": "/b/x.tar.gz", "phase": "swapped", "phase_at": time.time()}
    c._load()["current"] = ctx
    c._save()
    c._state = None
    c.resume()
    last = c._load()["last_result"]
    assert last["outcome"] == "failed" and c._load()["state"] == "idle"


def test_swapped_job_nobody_finishes_times_out_to_failed(client, env, monkeypatch):
    """The new build never starts: status must not say 'updating' forever."""
    from services import update_contract as c

    github(monkeypatch)
    ctx = {"id": "u_20991231_4", "from": "x", "to": "y", "from_sha": OLD, "to_sha": NEW,
           "dry_run": False, "backup": "/b/x.tar.gz", "phase": "swapped", "phase_at": time.time()}
    c._load()["current"] = ctx
    c._load()["state"] = "updating"
    c._save()
    s = client.get("/api/update/status", headers=AUTH).json()
    assert s["state"] == "updating"  # still inside the window
    ctx["phase_at"] = time.time() - c.stale_after() - 1
    s = client.get("/api/update/status", headers=AUTH).json()
    assert s["state"] == "idle" and s["last_result"]["outcome"] == "failed"
    hist = client.get("/api/update/history", headers=AUTH).json()["entries"]
    assert hist[-1]["step"] == "finish" and "Restore by hand" in hist[-1]["detail"]


def test_failed_rollback_after_build_failure_is_rollback_failed(client, env, monkeypatch):
    github(monkeypatch)
    # the new build fails, and so does putting the old one back
    runner = Runner(
        env.data_dir,
        fail_on=lambda text, r: ("npm" in text and r.checked_out == NEW) or ("detach " + OLD) in text,
    )
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)
    fake_health(monkeypatch, runner)
    client.post("/api/update/apply", headers=AUTH, json={})
    s = wait_idle(client)
    assert s["last_result"]["outcome"] == "rollback_failed" and s["state"] == "failed"
