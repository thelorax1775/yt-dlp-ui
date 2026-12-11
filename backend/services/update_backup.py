"""Data backup taken before an update swaps the app (STANDARD Part B4).

A backup is a gzip tar of the data folder (the folder holding DATABASE_PATH)
written to UPDATE_BACKUP_DIR (default ``<data>/update-backups``), named
``yt-dlp-ui-<from>-<id>.tar.gz`` with a ``.sha256`` checksum file and a
``.json`` manifest next to it. SQLite files are copied with SQLite's own
backup API so the copy is consistent while the app runs. The update's own
bookkeeping files are never part of a backup, so a restore cannot rewind the
history. Nothing here starts a program.
"""

import hashlib
import json
import os
import re
import shutil
import sqlite3
import tarfile
import tempfile
import time
from pathlib import Path

NAME = "yt-dlp-ui"
KEEP = 3
SUFFIX = ".tar.gz"
# Update bookkeeping that must survive a data restore.
EXCLUDE_NAMES = {"update-history.jsonl", "update-state.json", "update_job.json"}
_SAFE = re.compile(r"[^A-Za-z0-9._-]+")


class BackupError(Exception):
    pass


def data_dir() -> Path:
    return Path(os.environ.get("DATABASE_PATH", "./ytdlp_ui.db")).resolve().parent


def backup_dir() -> Path:
    raw = os.environ.get("UPDATE_BACKUP_DIR", "").strip()
    return Path(raw).resolve() if raw else data_dir() / "update-backups"


def safe(text: str) -> str:
    return _SAFE.sub("_", text).strip("._") or "unknown"


def label_for(from_version: str, update_id: str) -> str:
    return f"{NAME}-{safe(from_version)}-{safe(update_id)}"


def _skip(path: Path, root: Path, bdir: Path) -> bool:
    if path.name in EXCLUDE_NAMES:
        return True
    resolved = path.resolve()
    if resolved == bdir or bdir in resolved.parents:
        return True
    # SQLite side files are folded into the consistent copy of the database.
    return path.name.endswith(("-wal", "-shm", "-journal"))


def data_size(root: Path | None = None) -> int:
    root = root or data_dir()
    bdir = backup_dir()
    total = 0
    for dirpath, _dirs, files in os.walk(root):
        for f in files:
            p = Path(dirpath) / f
            if p.is_symlink() or _skip(p, root, bdir):
                continue
            try:
                total += p.stat().st_size
            except OSError:
                pass
    return total


def _sqlite_copy(src: Path, tmpdir: str) -> Path | None:
    """A consistent copy of a SQLite file, or None when it is not SQLite."""
    try:
        with open(src, "rb") as fh:
            if fh.read(16) != b"SQLite format 3\x00":
                return None
        dst = Path(tmpdir) / (src.name + ".copy")
        source = sqlite3.connect(f"file:{src}?mode=ro", uri=True)
        try:
            target = sqlite3.connect(dst)
            try:
                source.backup(target)
            finally:
                target.close()
        finally:
            source.close()
        return dst
    except (OSError, sqlite3.Error):
        return None


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def create_backup(label: str, meta: dict | None = None) -> dict:
    """Write, verify and checksum a backup. Raises BackupError on any problem."""
    root, bdir = data_dir(), backup_dir()
    final = bdir / (label + SUFFIX)
    part = bdir / (label + SUFFIX + ".part")
    try:
        bdir.mkdir(parents=True, exist_ok=True)
        if not root.is_dir():
            raise BackupError(f"data folder {root} does not exist")
        manifest = dict(meta or {})
        manifest.update(label=label, data_dir=str(root), created=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()), created_ns=time.time_ns())
        with tempfile.TemporaryDirectory(dir=str(bdir)) as tmp:
            with tarfile.open(part, "w:gz") as tar:
                mf = Path(tmp) / "update-manifest.json"
                mf.write_text(json.dumps(manifest, indent=2))
                tar.add(mf, arcname="update-manifest.json")
                for dirpath, dirs, files in os.walk(root):
                    dirs[:] = [d for d in dirs if not _skip(Path(dirpath) / d, root, bdir)]
                    rel_dir = Path(dirpath).relative_to(root)
                    if str(rel_dir) != ".":
                        tar.add(dirpath, arcname=f"data/{rel_dir}", recursive=False)
                    for f in files:
                        p = Path(dirpath) / f
                        if p.is_symlink() or _skip(p, root, bdir):
                            continue
                        copy = _sqlite_copy(p, tmp)
                        tar.add(copy or p, arcname=f"data/{p.relative_to(root)}", recursive=False)
        os.replace(part, final)
        digest = _sha256(final)
        size = final.stat().st_size
        (bdir / (label + SUFFIX + ".sha256")).write_text(f"{digest}  {final.name}\n")
        (bdir / (label + ".json")).write_text(json.dumps({**manifest, "sha256": digest, "size": size}, indent=2))
        verify_backup(final)
    except BackupError:
        _cleanup(part, final)
        raise
    except (OSError, tarfile.TarError) as e:
        _cleanup(part, final)
        raise BackupError(f"backup could not be written ({type(e).__name__})") from e
    return {"path": str(final), "label": label, "sha256": digest, "size": size}


def _cleanup(*paths: Path) -> None:
    for p in paths:
        try:
            p.unlink()
        except OSError:
            pass


def verify_backup(path: Path | str) -> None:
    """Size > 0, checksum matches the .sha256 file, and the archive reads."""
    path = Path(path)
    try:
        if path.stat().st_size <= 0:
            raise BackupError("backup is empty")
        want = (Path(str(path) + ".sha256")).read_text().split()[0]
        if _sha256(path) != want:
            raise BackupError("backup checksum does not match")
        with tarfile.open(path, "r:gz") as tar:
            if not tar.getnames():
                raise BackupError("backup archive has no entries")
    except (OSError, tarfile.TarError, IndexError) as e:
        raise BackupError(f"backup failed verification ({type(e).__name__})") from e


def list_backups(bdir: Path | None = None) -> list[Path]:
    """Backup archives, newest first."""
    bdir = bdir or backup_dir()
    if not bdir.is_dir():
        return []

    def key(p: Path):
        try:
            ns = json.loads((bdir / (p.name[: -len(SUFFIX)] + ".json")).read_text()).get("created_ns")
        except (OSError, ValueError):
            ns = None
        return (ns if isinstance(ns, int) else p.stat().st_mtime_ns, p.name)

    return sorted((p for p in bdir.glob(f"{NAME}-*{SUFFIX}") if p.is_file()), key=key, reverse=True)


def prune(keep: int = KEEP, bdir: Path | None = None) -> list[str]:
    """Delete all but the newest ``keep`` backups (with their side files)."""
    removed = []
    for p in list_backups(bdir)[keep:]:
        stem = p.name[: -len(SUFFIX)]
        for side in (p, p.with_name(p.name + ".sha256"), p.with_name(stem + ".json")):
            _cleanup(side)
        removed.append(p.name)
    return removed


def last_ok(bdir: Path | None = None) -> str | None:
    """RFC 3339 time of the newest backup that still verifies, else None."""
    for p in list_backups(bdir):
        try:
            verify_backup(p)
        except BackupError:
            continue
        return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(p.stat().st_mtime))
    return None


def check_writable(bdir: Path | None = None) -> None:
    """Raise BackupError unless a file can be created in the backup folder.

    Creates nothing permanent and no folder: if the folder is missing the
    nearest existing parent must be writable.
    """
    bdir = bdir or backup_dir()
    probe = bdir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    if not probe.is_dir() or not os.access(probe, os.W_OK | os.X_OK):
        raise BackupError(f"backup folder {bdir} is not writable")


def check_space(extra: int = 0) -> None:
    need = data_size() + extra + int(os.environ.get("UPDATE_MIN_FREE_MB", "500") or 0) * 1024 * 1024
    bdir = backup_dir()
    probe = bdir
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    free = shutil.disk_usage(probe).free
    if free < need:
        raise BackupError(f"not enough free disk space ({free // 1048576} MB free, {need // 1048576} MB needed)")


def restore_backup(path: Path | str, dest: Path | None = None) -> int:
    """Put the data folder back as it was in the backup. Returns files written."""
    dest = (dest or data_dir()).resolve()
    path = Path(path)
    verify_backup(path)
    written = 0
    try:
        with tarfile.open(path, "r:gz") as tar:
            for m in tar.getmembers():
                if not m.name.startswith("data/") and m.name != "data":
                    continue
                rel = Path(m.name[len("data/"):]) if m.name != "data" else Path(".")
                target = (dest / rel).resolve()
                if target != dest and dest not in target.parents:
                    raise BackupError("backup contains a path outside the data folder")
                if m.isdir():
                    target.mkdir(parents=True, exist_ok=True)
                elif m.isfile():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    for side in ("-wal", "-shm", "-journal"):
                        _cleanup(target.with_name(target.name + side))
                    src = tar.extractfile(m)
                    assert src is not None
                    tmp = target.with_name(target.name + ".restoring")
                    with open(tmp, "wb") as out:
                        shutil.copyfileobj(src, out)
                    os.replace(tmp, target)
                    written += 1
    except (OSError, tarfile.TarError) as e:
        raise BackupError(f"restore failed ({type(e).__name__})") from e
    return written
