from pathlib import Path

UNKNOWN = "unknown"


def version_file_candidates() -> list[Path]:
    here = Path(__file__).resolve()
    root = here.parents[2]
    candidates: list[Path] = []
    if (root / "backend").is_dir():
        candidates.append(root / "VERSION")
    candidates.append(here.parents[1] / "VERSION")
    candidates.append(Path.cwd() / "VERSION")
    return candidates


def read_version() -> str:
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