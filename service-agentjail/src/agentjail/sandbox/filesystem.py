import errno
import os
import secrets
import shutil
import stat as stat_module
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path, PurePosixPath

_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC
ROOTS = ("home", "uploads")


class PathTraversalError(Exception):
    pass


class SymlinkInPathError(Exception):
    pass


class FileTooLargeError(Exception):
    pass


def _resolve_safe(root_dir: Path, user_path: str) -> Path:
    if "\x00" in user_path:
        raise PathTraversalError(f"Null byte in path: {user_path!r}")
    resolved = (root_dir / user_path.lstrip("/")).resolve()
    if not resolved.is_relative_to(root_dir.resolve()):
        raise PathTraversalError(f"Path escapes sandbox root: {user_path}")
    return resolved


def missing_file_hint(root_dir: Path, path: str) -> str:
    name = Path(path).name
    for candidate in root_dir.rglob(name):
        if candidate.is_file():
            return f" (did you mean /{candidate.relative_to(root_dir)}?)"
    return ""


def fs_write(root_dir: Path, path: str, content: str | bytes) -> None:
    target = _resolve_safe(root_dir, path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        target.write_bytes(content)
    else:
        target.write_text(content)


# The functions below never resolve a path to a string and reopen it. They walk
# from the sandbox root one component at a time, holding a directory descriptor
# and refusing symbolic links, so sandboxed code cannot redirect an operation by
# swapping a link in while it runs.


def _components(path: str) -> list[str]:
    if "\x00" in path:
        raise PathTraversalError(f"Null byte in path: {path!r}")
    parts = list(PurePosixPath("/" + path).parts[1:])
    if ".." in parts:
        raise PathTraversalError(f"Path escapes sandbox root: {path}")
    if not parts or parts[0] not in ROOTS:
        raise PathTraversalError(f"Path must be under /home or /uploads: {path}")
    return parts


def _open_directory(name: str | Path, dir_fd: int | None = None) -> int:
    try:
        return os.open(name, _DIRECTORY, dir_fd=dir_fd)
    except OSError as error:
        if error.errno in (errno.ELOOP, errno.ENOTDIR) and _is_symlink(name, dir_fd):
            raise SymlinkInPathError(f"Path crosses a symbolic link: {name}") from error
        raise


def _is_symlink(name: str | Path, dir_fd: int | None) -> bool:
    try:
        return stat_module.S_ISLNK(
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        )
    except OSError:
        return False


@contextmanager
def _parent(
    root_dir: Path, path: str, create: bool = False
) -> Iterator[tuple[int, str | None]]:
    """Yield a descriptor for the directory holding `path` and its last name.

    The name is None when `path` is one of the roots themselves.
    """
    parts = _components(path)
    fd = _open_directory(root_dir)
    try:
        for part in parts[:1] if len(parts) == 1 else parts[:-1]:
            if create:
                try:
                    os.mkdir(part, dir_fd=fd)
                except FileExistsError:
                    pass
            child = _open_directory(part, dir_fd=fd)
            os.close(fd)
            fd = child
        yield fd, parts[-1] if len(parts) > 1 else None
    finally:
        os.close(fd)


def _entry(name: str, info: os.stat_result) -> dict:
    return {
        "name": name,
        "type": "directory" if stat_module.S_ISDIR(info.st_mode) else "file",
        "size": 0 if stat_module.S_ISDIR(info.st_mode) else info.st_size,
        "is_symlink": stat_module.S_ISLNK(info.st_mode),
        "modified_ms": info.st_mtime_ns // 1_000_000,
    }


def fs_read(
    root_dir: Path,
    path: str,
    max_bytes: int,
    offset: int = 0,
    length: int | None = None,
) -> bytes:
    with _parent(root_dir, path) as (parent, name):
        if name is None:
            raise IsADirectoryError(path)
        try:
            fd = os.open(
                name,
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC,
                dir_fd=parent,
            )
        except OSError as error:
            if error.errno == errno.ELOOP:
                raise SymlinkInPathError(f"Path is a symbolic link: {path}") from error
            raise
    with os.fdopen(fd, "rb") as file:
        info = os.fstat(file.fileno())
        if stat_module.S_ISDIR(info.st_mode):
            raise IsADirectoryError(path)
        if not stat_module.S_ISREG(info.st_mode):
            raise PermissionError(f"Not a regular file: {path}")
        wanted = max(0, info.st_size - offset)
        if length is not None:
            wanted = min(wanted, length)
        if wanted > max_bytes:
            raise FileTooLargeError(f"{path} is larger than {max_bytes} bytes")
        file.seek(offset)
        return file.read(wanted)


def fs_write_file(
    root_dir: Path, path: str, content: bytes, parents: bool, overwrite: bool
) -> None:
    with _parent(root_dir, path, create=parents) as (parent, name):
        if name is None:
            raise IsADirectoryError(path)
        if not overwrite:
            fd = os.open(
                name,
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
                0o644,
                dir_fd=parent,
            )
            with os.fdopen(fd, "wb") as file:
                file.write(content)
            return
        try:
            existing = os.stat(name, dir_fd=parent, follow_symlinks=False)
        except FileNotFoundError:
            existing = None
        if existing and stat_module.S_ISDIR(existing.st_mode):
            raise IsADirectoryError(path)
        temporary = f".{name}.{secrets.token_hex(8)}.tmp"
        fd = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW | os.O_CLOEXEC,
            stat_module.S_IMODE(existing.st_mode)
            if existing and stat_module.S_ISREG(existing.st_mode)
            else 0o644,
            dir_fd=parent,
        )
        try:
            with os.fdopen(fd, "wb") as file:
                file.write(content)
            os.rename(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
        except BaseException:
            try:
                os.unlink(temporary, dir_fd=parent)
            except FileNotFoundError:
                pass
            raise


def fs_stat(root_dir: Path, path: str) -> dict:
    with _parent(root_dir, path) as (parent, name):
        if name is None:
            return _entry(_components(path)[0], os.fstat(parent))
        return _entry(name, os.stat(name, dir_fd=parent, follow_symlinks=False))


def fs_list(root_dir: Path, path: str) -> list[dict]:
    with _parent(root_dir, path) as (parent, name):
        fd = os.dup(parent) if name is None else _open_directory(name, dir_fd=parent)
    try:
        return sorted(
            (
                _entry(entry.name, entry.stat(follow_symlinks=False))
                for entry in os.scandir(fd)
            ),
            key=lambda entry: entry["name"],
        )
    finally:
        os.close(fd)


def fs_mkdir(root_dir: Path, path: str, parents: bool) -> None:
    with _parent(root_dir, path, create=parents) as (parent, name):
        if name is None:
            return
        try:
            os.mkdir(name, dir_fd=parent)
        except FileExistsError:
            info = os.stat(name, dir_fd=parent, follow_symlinks=False)
            if not (parents and stat_module.S_ISDIR(info.st_mode)):
                raise


def fs_delete(root_dir: Path, path: str, recursive: bool) -> None:
    with _parent(root_dir, path) as (parent, name):
        if name is None:
            raise PathTraversalError(f"Cannot delete a sandbox root: {path}")
        info = os.stat(name, dir_fd=parent, follow_symlinks=False)
        if not stat_module.S_ISDIR(info.st_mode):
            os.unlink(name, dir_fd=parent)
        elif recursive:
            shutil.rmtree(name, dir_fd=parent)
        else:
            os.rmdir(name, dir_fd=parent)
