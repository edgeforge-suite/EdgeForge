"""Filesystem operations scoped to the caller's generated package."""

from __future__ import annotations

import errno
import fnmatch
import os
import shutil
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from uuid import uuid4


class UnsafePackagePath(ValueError):
    """A generation destination or one of its parents is unsafe."""


class PackageFS:
    def __init__(self, root: Path, *, preflight: bool = False) -> None:
        self.root = root
        self.anchor = root.resolve()
        self.preflight = preflight
        self._files: dict[Path, bytes | None] = {}
        self._directories: set[Path] = set()

    @contextmanager
    def project_changes(self) -> Iterator[None]:
        """Preview writes against the same anchored root without changing it."""
        self.preflight = True
        try:
            yield
        finally:
            self._files.clear()
            self._directories.clear()
            self.preflight = False

    def _refuse(self, path: Path, reason: str) -> None:
        relative = path.relative_to(self.anchor)
        raise UnsafePackagePath(
            f"Unsafe package path {relative.as_posix()}: {reason}. "
            "Restore a trusted copy or generate into a separate empty folder."
        )

    def _mode(self, path: Path) -> int | None:
        if path in self._files:
            return stat.S_IFREG | 0o666 if self._files[path] is not None else None
        if path in self._directories:
            return stat.S_IFDIR | 0o777
        try:
            return path.lstat().st_mode
        except FileNotFoundError:
            return None

    def _relative_path(self, path: Path) -> Path:
        if path.is_relative_to(self.root):
            return path.relative_to(self.root)
        try:
            return path.relative_to(self.anchor)
        except ValueError as exc:
            raise UnsafePackagePath(
                "Unsafe package path: path leaves the package. "
                "Restore a trusted copy or generate into a separate empty folder."
            ) from exc

    def _checked(
        self, path: Path, *, directory: bool, create: bool = False
    ) -> tuple[Path, int | None]:
        relative = self._relative_path(path)
        current = self.anchor
        mode = self._mode(current)
        if mode is not None and not stat.S_ISDIR(mode):
            self._refuse(current, "expected a real package directory")
        if create and mode is None:
            if self.preflight:
                self._directories.add(current)
            else:
                current.mkdir(parents=True, exist_ok=True)
                if not stat.S_ISDIR(current.lstat().st_mode):
                    self._refuse(current, "expected a real package directory")
        for index, part in enumerate(relative.parts):
            parent = index < len(relative.parts) - 1
            if part == "..":
                if current == self.anchor:
                    self._refuse(current, "path leaves the package")
                if not parent and not directory:
                    self._refuse(current, "expected a regular file")
                current = current.parent
                mode = self._mode(current)
                continue
            current /= part
            mode = self._mode(current)
            expect_directory = parent or directory
            if mode is not None:
                if stat.S_ISLNK(mode):
                    self._refuse(current, "linked parent directory" if parent else "symbolic link")
                expected = stat.S_ISDIR if expect_directory else stat.S_ISREG
                if not expected(mode):
                    self._refuse(current, "expected a real directory" if expect_directory else "expected a regular file")
            elif create and expect_directory:
                if self.preflight:
                    self._directories.add(current)
                else:
                    current.mkdir(exist_ok=True)
                    if not stat.S_ISDIR(current.lstat().st_mode):
                        self._refuse(current, "expected a real directory")
        return current, mode

    def file_mode(self, path: Path) -> int | None:
        _, mode = self._checked(path, directory=False)
        return mode

    def mkdir(self, path: Path) -> None:
        self._checked(path, directory=True)
        self._checked(path, directory=True, create=True)

    def read_bytes(self, path: Path) -> bytes:
        target, mode = self._checked(path, directory=False)
        if mode is None:
            raise FileNotFoundError(path)
        if target in self._files:
            content = self._files[target]
            assert content is not None
            return content
        fd = os.open(target, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0))
        with os.fdopen(fd, "rb") as handle:
            return handle.read()

    def read_text(self, path: Path, *, errors: str = "strict") -> str:
        return self.read_bytes(path).decode("utf-8", errors=errors).replace("\r\n", "\n").replace("\r", "\n")

    def write_text(self, path: Path, content: str, *, encoding: str = "utf-8") -> Path:
        return self.write_bytes(path, content.replace("\n", os.linesep).encode(encoding))

    def write_bytes(self, path: Path, content: bytes, *, mode: int | None = None) -> Path:
        target, previous = self._checked(path, directory=False)
        if (
            previous is not None
            and target not in self._files
            and not os.access(target, os.W_OK)
        ):
            raise PermissionError(errno.EACCES, "Cannot overwrite a read-only generated file", path)
        self.mkdir(path.parent)
        if self.preflight:
            self._files[target] = content
            return path
        if mode is None and previous is not None:
            mode = stat.S_IMODE(previous)
        staging = target.with_name(f".edgeforge-{uuid4().hex}.tmp")
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
        flags |= getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
        fd = os.open(staging, flags, 0o666)
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(content)
                if mode is not None and hasattr(os, "fchmod"):
                    os.fchmod(handle.fileno(), mode)
            if mode is not None and not hasattr(os, "fchmod"):
                staging.chmod(mode)
            self.file_mode(path)
            os.replace(staging, target)
        finally:
            staging.unlink(missing_ok=True)
        return path

    def copy_file(self, source: Path, destination: Path) -> None:
        self.file_mode(destination)
        self.write_bytes(destination, source.read_bytes())

    def unlink(self, path: Path) -> None:
        target, mode = self._checked(path, directory=False)
        if mode is None:
            return
        if self.preflight:
            self._files[target] = None
        else:
            target.unlink()

    def glob(self, path: Path, pattern: str) -> list[Path]:
        target, mode = self._checked(path, directory=True)
        found = set(path.glob(pattern)) if mode is not None else set()
        for entry, content in self._files.items():
            if entry.parent == target and fnmatch.fnmatchcase(entry.name, pattern):
                candidate = path / entry.name
                if content is None:
                    found.discard(candidate)
                else:
                    found.add(candidate)
        return sorted(found)

    def sql_inventory(self, directory: Path) -> dict[Path, str]:
        """Read retained and projected migrations as Flyway sees them."""
        target = self.anchor / self._relative_path(directory)
        projected = {
            directory / entry.relative_to(target): content
            for entry, content in self._files.items()
            if entry.is_relative_to(target) and entry.suffix == ".sql"
        }
        inventory: dict[Path, str] = {}
        for path in sorted(set(directory.rglob("*.sql")) | projected.keys()):
            if path in projected:
                content = projected[path]
                if content is not None:
                    inventory[path] = content.decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")
            elif path.is_file():
                inventory[path] = path.read_text(encoding="utf-8")
        return inventory

    def remove_tree(self, path: Path) -> None:
        target, mode = self._checked(path, directory=True)
        if mode is None:
            return
        for entry in sorted(path.rglob("*")):
            entry_mode = entry.lstat().st_mode
            self._checked(entry, directory=stat.S_ISDIR(entry_mode))
        if not self.preflight:
            shutil.rmtree(target)


_active_fs: ContextVar[PackageFS | None] = ContextVar("_active_fs", default=None)


def package_fs(path: Path, *, root: Path | None = None) -> PackageFS:
    """Use the active scope or a standalone emitter's explicit root.

    Single-file callers without either use the file's parent as their boundary.
    Package-wide generation and Apply always bind a scope.
    """
    active = _active_fs.get()
    if active is not None:
        return active
    return PackageFS(root if root is not None else path.parent)


@contextmanager
def package_scope(root: Path) -> Iterator[PackageFS]:
    """Bind the selected root for generation and any nested emitters."""
    active = _active_fs.get()
    if active is not None:
        yield active
        return
    filesystem = PackageFS(root)
    token = _active_fs.set(filesystem)
    try:
        yield filesystem
    finally:
        _active_fs.reset(token)
