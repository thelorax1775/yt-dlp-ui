"""The health endpoint reports the version from the VERSION file."""

from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
# The file the app reads: at the repository root, next to check.sh.
VERSION_FILE = ROOT / "VERSION"
# The copy inside the Docker build context (see backend/Dockerfile). It must
# never drift from the root file, or the deployed image reports another
# version than the checkout.
VERSION_COPY = ROOT / "backend" / "VERSION"


def version_file_text(path: Path) -> str:
    """Contents of a VERSION file, or "unknown" when it is not there.

    The app's own rule, repeated here so the test still fails with a clean
    assertion (rather than a crash) on a checkout that has no VERSION file.
    """
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return "unknown"


def test_health_reports_the_version_file(client):
    expected = version_file_text(VERSION_FILE)

    response = client.get("/api/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body.get("version") == expected


def test_version_is_a_date(client):
    expected = version_file_text(VERSION_FILE)
    # YYYY.MM.DD, the only format STANDARD A5 allows without a release cadence
    assert len(expected) == 10
    assert expected == f"{expected[:4]}.{expected[5:7]}.{expected[8:10]}"
    assert expected[:4].isdigit() and expected[5:7].isdigit() and expected[8:].isdigit()
    assert client.get("/api/health").json().get("version") == expected


def test_the_docker_build_context_copy_matches_the_root_file():
    assert VERSION_COPY.is_file(), (
        "backend/VERSION is missing: the Docker build context is ./backend, "
        "so the VERSION file must be copied there for the image"
    )
    assert (
        version_file_text(VERSION_COPY) == version_file_text(VERSION_FILE)
    ), "backend/VERSION and the root VERSION file disagree; copy the root one"


def test_version_is_unknown_when_no_version_file_exists(client, monkeypatch):
    from services import version

    monkeypatch.setattr(version, "version_file_candidates", lambda: [])

    assert version.read_version() == "unknown"
    assert client.get("/api/health").json().get("version") == "unknown"


def test_version_is_found_in_the_docker_image_layout(tmp_path):
    """In the image the module is /app/services/version.py, the file /app/VERSION.

    There is no /app/backend there, so the lookup must still find the file.
    The module is copied into a fake image root and imported from there.
    """
    import importlib.util

    image_root = tmp_path / "app"
    services = image_root / "services"
    services.mkdir(parents=True)
    (image_root / "VERSION").write_text("2026.01.02\n", encoding="utf-8")

    module_path = services / "version.py"
    module_path.write_text(
        (ROOT / "backend" / "services" / "version.py").read_text(encoding="utf-8"),
        encoding="utf-8",
    )

    spec = importlib.util.spec_from_file_location("image_version", module_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert module.read_version() == "2026.01.02"
