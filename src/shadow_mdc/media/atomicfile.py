"""Same-directory temp → rename replace for Emby sidecars.

Ideas from peer media exporters (GPL miyabi: ideas only, no code copy): never
unlink the destination first; write a sibling temp, then replace; on failure
leave the previous file intact; follow symlinks to the real target; preserve
existing permission bits when replacing.
"""

from __future__ import annotations

import ctypes
import errno
import os
import shutil
import stat
import sys
import tempfile
from collections.abc import Callable
from pathlib import Path


def _rename_new(source: Path, destination: Path) -> None:
    """Use exclusive rename so a late file or directory is never replaced."""
    if os.name == "nt":
        source.rename(destination)
        return
    libc = ctypes.CDLL(None, use_errno=True)
    src, dst = os.fsencode(source), os.fsencode(destination)
    try:
        if sys.platform == "linux":
            at_fdcwd, rename_noreplace = -100, 1
            result = libc.renameat2(at_fdcwd, src, at_fdcwd, dst, rename_noreplace)
        elif sys.platform == "darwin":
            rename_excl = 4
            result = libc.renamex_np(src, dst, rename_excl)
        else:
            raise OSError(errno.ENOSYS, "exclusive rename unavailable")
    except AttributeError as exc:
        raise OSError(errno.ENOSYS, "exclusive rename unavailable") from exc
    if result != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), destination)


def publish_new(temporary: Path, destination: Path) -> None:
    """Publish a finished sibling. The caller cleans up any temporary name."""
    if os.name == "nt":
        _rename_new(temporary, destination)
        return
    try:
        os.link(temporary, destination)
    except OSError as exc:
        if exc.errno not in {errno.EPERM, errno.EOPNOTSUPP, errno.ENOSYS, errno.EXDEV}:
            raise
        _rename_new(temporary, destination)


def _revision(path: Path) -> tuple[int, int, int, int, int]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"expected a regular file: {path}")
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns


def copy_new(source: Path, destination: Path, *, artwork: bool = False) -> None:
    """Copy a stable file into an unoccupied destination, including across volumes."""
    before = _revision(source)
    descriptor, name = tempfile.mkstemp(prefix=".mdc-", suffix=".part", dir=destination.parent)
    os.close(descriptor)
    temporary = Path(name)
    try:
        if artwork:
            shutil.copyfile(source, temporary)
        else:
            shutil.copy2(source, temporary)
        if _revision(source) != before or temporary.stat().st_size != before[2]:
            raise OSError(f"file changed during copy: {source}")
        publish_new(temporary, destination)
    finally:
        temporary.unlink(missing_ok=True)


def move_new(source: Path, destination: Path) -> None:
    """Move to a free name, keeping the source until cross-volume publication succeeds."""
    before = _revision(source)
    try:
        _rename_new(source, destination)
        return
    except OSError as exc:
        if exc.errno in {errno.ENOSYS, errno.EOPNOTSUPP, errno.EINVAL}:
            try:
                os.link(source, destination)
            except OSError as link_error:
                if link_error.errno != errno.EXDEV:
                    raise
            else:
                source.unlink()
                return
        elif exc.errno != errno.EXDEV:
            raise
    copy_new(source, destination)
    if _revision(source) != before:
        raise OSError(f"source changed after copy, keeping both files: {source}")
    source.unlink()


def resolve_write_target(destination: Path) -> Path:
    """Return the real file path to replace (follow a final symlink once)."""

    path = Path(destination)
    if path.is_symlink():
        try:
            return path.resolve(strict=False)
        except OSError:
            return path
    return path


def write_bytes(destination: Path, payload: bytes, *, fsync: bool = True) -> Path:
    """Atomically publish ``payload`` at ``destination`` (same-dir temp + replace)."""

    target = resolve_write_target(Path(destination))
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = _existing_mode(target)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    temp_path = Path(temporary)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(payload)
            stream.flush()
            if fsync:
                os.fsync(stream.fileno())
        if existing_mode is not None:
            os.chmod(temp_path, existing_mode)
        os.replace(temp_path, target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def write_text(destination: Path, text: str, *, encoding: str = "utf-8", newline: str = "\n") -> Path:
    """UTF-8 text variant of :func:`write_bytes`."""

    if newline and newline != "\n":
        text = text.replace("\n", newline)
    return write_bytes(destination, text.encode(encoding))


def copy_file(source: Path, destination: Path) -> Path:
    """Copy ``source`` onto ``destination`` via same-dir temp + replace."""

    target = resolve_write_target(Path(destination))
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = _existing_mode(target)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    os.close(descriptor)
    temp_path = Path(temporary)
    try:
        with Path(source).open("rb") as src, temp_path.open("wb") as dst:
            while True:
                chunk = src.read(1 << 16)
                if not chunk:
                    break
                dst.write(chunk)
            dst.flush()
            os.fsync(dst.fileno())
        mode = existing_mode
        if mode is None:
            try:
                mode = stat.S_IMODE(Path(source).stat().st_mode)
            except OSError:
                mode = None
        if mode is not None:
            os.chmod(temp_path, mode)
        os.replace(temp_path, target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def write_via(
    destination: Path,
    writer: Callable[[Path], None],
) -> Path:
    """Run ``writer(temp_path)`` then rename over ``destination``."""

    target = resolve_write_target(Path(destination))
    target.parent.mkdir(parents=True, exist_ok=True)
    existing_mode = _existing_mode(target)
    descriptor, temporary = tempfile.mkstemp(
        prefix=f".{target.name}.",
        suffix=".tmp",
        dir=target.parent,
    )
    os.close(descriptor)
    temp_path = Path(temporary)
    try:
        writer(temp_path)
        if existing_mode is not None:
            os.chmod(temp_path, existing_mode)
        os.replace(temp_path, target)
    except Exception:
        temp_path.unlink(missing_ok=True)
        raise
    return target


def _existing_mode(path: Path) -> int | None:
    try:
        if path.is_file() or path.is_symlink():
            return stat.S_IMODE(path.stat().st_mode)
    except OSError:
        return None
    return None
