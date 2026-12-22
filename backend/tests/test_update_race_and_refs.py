import asyncio
import subprocess
import httpx
import pytest

from tests.test_update import sync, OLD, NEW, BRANCH, Runner, github, upd  # noqa: F401

CMP = {f"/repos/thelorax1775/yt-dlp-ui/compare/{OLD}...{NEW}": (200, {"status": "ahead"})}


class SlowRunner:
    def __init__(self, fail_on=None, dirty=False):
        self.calls, self.fail_on, self.dirty = [], fail_on, dirty
        self._job_started = asyncio.Event()
        self._release_job = asyncio.Event()

    async def __call__(self, *args, **kwargs):
        argv = list(args)
        self.calls.append((argv, kwargs.get("env") or {}))
        text = " ".join(argv)
        rc = 1 if self.fail_on and self.fail_on in text else 0
        out = b""
        if "status --porcelain" in text and self.dirty:
            out = b" M backend/main.py\n"
        if "rev-parse HEAD" in text:
            out = OLD.encode()
        if "cat-file -e" in text:
            out = b""
        if "checkout --quiet --detach" in text:
            self._job_started.set()
            await self._release_job.wait()
            self._job_started.clear()

        class P:
            returncode = rc

            async def communicate(_):
                return out, b""

        return P()

    def text(self):
        return [" ".join(a) for a, _ in self.calls]

    async def release(self):
        self._release_job.set()


@sync
async def test_two_concurrent_start_update_calls_only_one_job(upd, monkeypatch):
    async def slow(request):
        await asyncio.sleep(0.2)
        r = {**BRANCH, **CMP}.get(request.url.path, (404, {}))
        return httpx.Response(r[0], json=r[1])

    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return await slow(request)

    r = SlowRunner()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", r)
    monkeypatch.setattr(upd, "_transport", SlowTransport())
    upd._job = upd._task = None

    a, b = await asyncio.gather(upd.start_update(), upd.start_update(), return_exceptions=True)

    await r.release()

    checkouts = [c for c in r.text() if f"checkout --quiet --detach {NEW}" in c]
    assert len(checkouts) == 1, f"Expected 1 checkout, got {len(checkouts)}: {checkouts}"

    successes = [x for x in (a, b) if not isinstance(x, Exception)]
    errors = [x for x in (a, b) if isinstance(x, RuntimeError) and "busy" in str(x)]
    assert len(successes) == 1, f"Expected 1 success, got {len(successes)}"
    assert len(errors) == 1, f"Expected 1 busy error, got {len(errors)}: {errors}"


@sync
async def test_post_update_while_starting_returns_409(backend, upd, monkeypatch):
    from httpx import ASGITransport, AsyncClient

    async def slow(request):
        await asyncio.sleep(0.2)
        r = {**BRANCH, **CMP}.get(request.url.path, (404, {}))
        return httpx.Response(r[0], json=r[1])

    class SlowTransport(httpx.AsyncBaseTransport):
        async def handle_async_request(self, request):
            return await slow(request)

    r = SlowRunner()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", r)
    monkeypatch.setattr(upd, "_transport", SlowTransport())
    upd._job = upd._task = None

    transport = ASGITransport(app=backend.app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        first_task = asyncio.create_task(upd.start_update())

        await asyncio.sleep(0.05)

        response = await ac.post("/api/update", headers={"X-Admin-Token": "s3cret-admin"})

        await r._job_started.wait()
        await r.release()

        await first_task

    assert response.status_code == 409, f"Expected 409, got {response.status_code}: {response.text}"
    assert "An update is already running" in response.json()["detail"]


def test_installed_version_with_packed_refs(upd, monkeypatch, tmp_path):
    monkeypatch.delenv("APP_VERSION", raising=False)
    d = tmp_path / "repo"
    d.mkdir()

    run = lambda *a: subprocess.run(
        ["git", "-C", str(d), *a], check=True, capture_output=True, text=True
    ).stdout.strip()

    run("init", "-q", "-b", "main")
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x")

    monkeypatch.setenv("UPDATE_APP_DIR", str(d))

    expected_sha = run("rev-parse", "HEAD")
    assert upd.installed_version() == expected_sha

    run("pack-refs", "--all")
    assert not (d / ".git" / "refs" / "heads" / "main").exists()
    packed = (d / ".git" / "packed-refs").read_text()
    assert f"{expected_sha} refs/heads/main" in packed

    assert upd.installed_version() == expected_sha


def test_installed_version_missing_from_both_returns_unknown(upd, monkeypatch, tmp_path):
    monkeypatch.delenv("APP_VERSION", raising=False)
    d = tmp_path / "repo"
    d.mkdir()

    run = lambda *a: subprocess.run(
        ["git", "-C", str(d), *a], check=True, capture_output=True, text=True
    ).stdout.strip()

    run("init", "-q", "-b", "main")
    run("-c", "user.email=a@b", "-c", "user.name=a", "commit", "-q", "--allow-empty", "-m", "x")

    monkeypatch.setenv("UPDATE_APP_DIR", str(d))

    (d / ".git" / "HEAD").write_text("ref: refs/heads/nonexistent\n")
    run("pack-refs", "--all")

    assert upd.installed_version() == "unknown"
