import os
import shutil
import stat as stat_module
from datetime import datetime, timezone
from pathlib import Path

from models.database import AsyncSessionLocal, SettingsModel
from models.schemas import FileEntry, FileListResponse

_OUTSIDE = "Path is outside the download directory"


async def get_root() -> str:
    async with AsyncSessionLocal() as session:
        settings = await session.get(SettingsModel, 1)
        return settings.download_folder if settings else "/downloads"


def _safe_join(root: str, rel: str) -> str:
    root_real = Path(os.path.realpath(root))
    rel = (rel or "").lstrip("/\\")
    target = Path(os.path.realpath(root_real / rel))
    if not target.is_relative_to(root_real):
        raise ValueError(_OUTSIDE)
    return str(target)


def _safe_entry(root: str, rel: str) -> str:
    rel = (rel or "").lstrip("/\\").rstrip("/")
    parent_rel, name = os.path.split(rel)
    if name in ("", ".", ".."):
        return _safe_join(root, rel)
    return os.path.join(_safe_join(root, parent_rel), name)


def _rel_path(root: str, target: str) -> str:
    rel = os.path.relpath(target, os.path.realpath(root))
    return "" if rel == "." else rel.replace(os.sep, "/")


def _entry(root: str, full: str) -> FileEntry:
    try:
        info = os.stat(full)
    except OSError:
        info = os.lstat(full)
    is_dir = stat_module.S_ISDIR(info.st_mode)
    return FileEntry(
        name=os.path.basename(full),
        path=_rel_path(root, full),
        is_dir=is_dir,
        size=None if is_dir else info.st_size,
        modified=datetime.fromtimestamp(info.st_mtime, tz=timezone.utc),
    )


async def list_dir(rel: str = "") -> FileListResponse:
    root = await get_root()
    root_real = os.path.realpath(root)
    target = _safe_join(root, rel)

    if target != root_real and not os.path.isdir(target):
        raise FileNotFoundError("Folder not found")

    entries: list[FileEntry] = []
    if os.path.isdir(target):
        for name in sorted(os.listdir(target), key=str.lower):
            try:
                entries.append(_entry(root, os.path.join(target, name)))
            except OSError:
                continue

    entries.sort(key=lambda e: (not e.is_dir, e.name.lower()))
    return FileListResponse(
        root=root_real,
        path=_rel_path(root, target),
        entries=entries,
    )


async def delete_path(rel: str) -> None:
    root = await get_root()
    target = _safe_entry(root, rel)
    if target == os.path.realpath(root):
        raise ValueError("Cannot delete the download root")
    if not os.path.lexists(target):
        raise FileNotFoundError("File not found")
    if os.path.isdir(target) and not os.path.islink(target):
        shutil.rmtree(target)
    else:
        os.remove(target)


async def rename_path(rel: str, new_name: str) -> FileEntry:
    root = await get_root()
    target = _safe_entry(root, rel)
    if target == os.path.realpath(root):
        raise ValueError("Cannot rename the download root")
    if not os.path.lexists(target):
        raise FileNotFoundError("File not found")
    separators = {os.sep, os.altsep or os.sep, "/", "\\"}
    if not new_name or new_name in (".", "..") or any(s in new_name for s in separators):
        raise ValueError("Invalid file name")
    dest = os.path.join(os.path.dirname(target), new_name)
    if os.path.lexists(dest):
        raise ValueError("A file with that name already exists")
    os.rename(target, dest)
    return _entry(root, dest)


async def make_dir(rel: str, name: str) -> FileEntry:
    root = await get_root()
    parent = _safe_join(root, rel)
    if not os.path.exists(parent):
        raise FileNotFoundError("Folder not found")
    if not os.path.isdir(parent):
        raise ValueError("Not a folder")
    target = os.path.join(parent, name)
    os.mkdir(target)
    return _entry(root, target)


async def resolve_for_download(rel: str) -> str:
    root = await get_root()
    target = _safe_join(root, rel)
    if not os.path.isfile(target):
        raise FileNotFoundError("File not found")
    return target
