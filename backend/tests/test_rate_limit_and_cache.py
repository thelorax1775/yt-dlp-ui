import asyncio
import time

from tests.test_update import sync, OLD, NEW, BRANCH, github, upd


CMP = {f"/repos/thelorax1775/yt-dlp-ui/compare/{OLD}...{NEW}": (200, {"status": "ahead"})}
RATE_LIMIT_MSG = "GitHub's request limit is used up; try again later or set GITHUB_TOKEN on the backend."


@sync
async def test_rate_limit_403_with_header_returns_unreachable(upd, monkeypatch):
    routes = {
        "/repos/thelorax1775/yt-dlp-ui/releases/latest": (
            403,
            {"message": "API rate limit exceeded"},
            {"x-ratelimit-remaining": "0"},
        )
    }
    github(monkeypatch, upd, routes)
    r = await upd.check()
    assert r["state"] == "unreachable"
    assert r["message"] == RATE_LIMIT_MSG
    assert "private" not in r["message"].lower()


@sync
async def test_rate_limit_429_returns_unreachable(upd, monkeypatch):
    routes = {
        "/repos/thelorax1775/yt-dlp-ui/releases/latest": (
            429,
            {"message": "API rate limit exceeded"},
            {"x-ratelimit-remaining": "0"},
        )
    }
    github(monkeypatch, upd, routes)
    r = await upd.check()
    assert r["state"] == "unreachable"
    assert r["message"] == RATE_LIMIT_MSG
    assert "private" not in r["message"].lower()


@sync
async def test_403_without_ratelimit_header_still_says_private(upd, monkeypatch):
    routes = {
        "/repos/thelorax1775/yt-dlp-ui/releases/latest": (
            403,
            {"message": "Forbidden"},
        )
    }
    github(monkeypatch, upd, routes)
    r = await upd.check()
    assert r["state"] == "unreachable"
    assert "GITHUB_TOKEN" in r["message"]
    assert "private" in r["message"].lower()


@sync
async def test_check_caches_latest_version_and_relation(upd, monkeypatch):
    routes = {**BRANCH, **CMP}
    seen = github(monkeypatch, upd, routes)

    r1 = await upd.check()
    assert r1["state"] == "update_available"

    r2 = await upd.check()
    assert r2["state"] == "update_available"

    assert len(seen) == 3, f"Expected 3 requests, got {len(seen)}"


@sync
async def test_cache_expires_after_600_seconds(upd, monkeypatch):
    routes = {**BRANCH, **CMP}
    seen = github(monkeypatch, upd, routes)

    r1 = await upd.check()
    assert r1["state"] == "update_available"

    r2 = await upd.check()
    assert r2["state"] == "update_available"
    assert len(seen) == 3

    import services.updater as updater_module
    base_time = time.monotonic()
    monkeypatch.setattr(updater_module.time, "monotonic", lambda: base_time + 601)

    r3 = await upd.check()
    assert r3["state"] == "update_available"

    assert len(seen) == 6, f"Expected 6 requests after cache expiry, got {len(seen)}"


@sync
async def test_start_update_does_not_use_cache(upd, monkeypatch):
    routes = {**BRANCH, **CMP}
    seen = github(monkeypatch, upd, routes)

    await upd.check()
    initial_count = len(seen)
    assert initial_count == 3

    class Runner:
        def __init__(self):
            self.calls = []

        async def __call__(self, *args, **kwargs):
            argv = list(args)
            self.calls.append((argv, kwargs.get("env") or {}))
            text = " ".join(argv)

            class P:
                returncode = 0

                async def communicate(_):
                    if "rev-parse HEAD" in text:
                        return OLD.encode(), b""
                    if "status --porcelain" in text:
                        return b"", b""
                    return b"", b""

            return P()

    runner = Runner()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", runner)

    job = await upd.start_update()

    paths = [str(req.url.path) for req in seen[initial_count:]]
    assert "/repos/thelorax1775/yt-dlp-ui/releases/latest" in paths, \
        f"Expected /releases/latest in fresh requests, got {paths}"
    assert "/repos/thelorax1775/yt-dlp-ui/commits/HEAD" in paths, \
        f"Expected /commits/HEAD in fresh requests, got {paths}"
    
    assert job["status"] == "running"
    assert job["target"] == NEW


@sync
async def test_cache_clear_function_clears_both_caches(upd, monkeypatch):
    routes = {**BRANCH, **CMP}
    seen = github(monkeypatch, upd, routes)

    await upd.check()
    assert len(seen) == 3

    await upd.check()
    assert len(seen) == 3

    upd._cache_clear()

    await upd.check()
    assert len(seen) == 6, f"Expected 6 requests after cache clear, got {len(seen)}"


@sync
async def test_rate_limit_on_compare_returns_rate_limit_message(upd, monkeypatch):
    routes = {
        "/repos/thelorax1775/yt-dlp-ui/releases/latest": (200, {"tag_name": "v2.0.0"}),
        "/repos/thelorax1775/yt-dlp-ui/commits/v2.0.0": (200, {"sha": NEW}),
        f"/repos/thelorax1775/yt-dlp-ui/compare/{OLD}...{NEW}": (
            403,
            {"message": "API rate limit exceeded"},
            {"x-ratelimit-remaining": "0"},
        ),
    }
    seen = github(monkeypatch, upd, routes)
    r = await upd.check()
    assert r["state"] == "unreachable"
    assert r["message"] == RATE_LIMIT_MSG
    assert "private" not in r["message"].lower()
    assert "unknown" not in r["message"].lower()
