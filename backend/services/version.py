"""The app version, read from the repository's VERSION file.

The file is the single source of truth (STANDARD A5) and is never edited at
build time: the Dockerfile copies it into the image as-is. Nothing hard-codes
a version string, and the git SHA baked in as the APP_VERSION build argument
(used by the in-app updater) is not consulted here.

There are two copies of the file in the checkout: ``VERSION`` at the
repository root (the one to edit) and ``backend/VERSION`` (a copy kept there
because the Docker build context is ``./backend``). A test
(``tests/test_health_version.py``) fails when the two drift apart.
"""

from pathlib import Path

UNKNOWN = "unknown"


def version_file_candidates() -> list[Path]:
    """Paths that may hold the VERSION file, first one that exists wins.

    In a checkout this module lives at ``backend/services/version.py``, so the
    repository root (with its ``backend/`` directory) is two levels up and
    holds the authoritative file. In the Docker image the module is at
    ``/app/services/version.py`` and the file at ``/app/VERSION`` — there is
    no ``/app/backend``, so the lookup falls back to one level up.
    """
    here = Path(__file__).resolve()
    root = here.parents[2]
    candidates: list[Path] = []
    if (root / "backend").is_dir():
        # A checkout: the repository root is the single source of truth.
        candidates.append(root / "VERSION")
    # backend/VERSION in a checkout, /app/VERSION in the image.
    candidates.append(here.parents[1] / "VERSION")
    candidates.append(Path.cwd() / "VERSION")
    return candidates


def read_version() -> str:
    """Contents of the VERSION file, or "unknown" when there is none."""
    for path in version_file_candidates():
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            version = line.strip()
            if version:
                return version
    return UNKNOWN