# pyright: reportUnusedCallResult=false
"""Locked, append-only session storage implementations and protocols.

对齐 Tau (tau_agent.session.storage) 架构设计：
集中放置 SessionStorage 协议、InMemorySessionStorage 以及 JsonlSessionStorage。
文件锁底层调用以内聚辅助函数 _lock_file / _unlock_file 放置于文件末尾，
彻底杜绝模块顶层的条件分支定义，具备工业级跨进程防踩踏与超时保护能力。
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import os
import re
import sys
import tempfile
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, runtime_checkable

from .entries import SessionEntry
from .jsonl import (
    SessionJsonlError,
    entry_from_json_line,
    entry_to_json_line,
)


_LOCK_TIMEOUT = 10.0
_READ_ONLY_ERRORS = {errno.EACCES, errno.EPERM, errno.EROFS}


@runtime_checkable
class SessionStorage(Protocol):
    """纯异步只追加会话存储协议。

    彻底废除全量重写 rewrite_history，保证历史记录发生即不可变。
    """

    async def append(self, entry: SessionEntry) -> None:
        """追加单个条目到存储末尾。"""
        ...

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        """原子追加一批条目到存储末尾。"""
        ...

    async def read_all(self) -> list[SessionEntry]:
        """读取存储中所有按追加时序排列的历史条目。"""
        ...


class InMemorySessionStorage:
    """纯内存只追加会话存储实现。

    用于极速单元测试和无持久化需求的会话场景，协程安全。
    """

    def __init__(self, initial_entries: Sequence[SessionEntry] | None = None) -> None:
        self._entries: list[SessionEntry] = list(initial_entries) if initial_entries else []
        self._lock = asyncio.Lock()

    async def append(self, entry: SessionEntry) -> None:
        async with self._lock:
            self._entries.append(entry)

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        async with self._lock:
            self._entries.extend(entries)

    async def read_all(self) -> list[SessionEntry]:
        async with self._lock:
            return list(self._entries)


def _file_revision(stat: os.stat_result) -> tuple[int, int, int, int]:
    return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


@dataclass(frozen=True)
class _LogPosition:
    revision: tuple[int, int, int, int] | None = None
    valid_end: int = 0


class JsonlSessionStorage:
    """基于单文件行级追加的 SessionStorage 实现。

    支持 `.{name}.lock` 跨进程文件锁，以及异常退出遗留 `.tmp` 碎片的自愈清理。
    """

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).resolve()
        self.lock_path = self.path.parent / f".{self.path.name}.lock"
        self._async_lock = asyncio.Lock()
        self._position = _LogPosition()
        if any(self._temp_files()):
            with self._process_lock(allow_read_only=True) as locked:
                if locked:
                    self._remove_incomplete_temp()

    def _temp_files(self) -> Iterator[Path]:
        # A hidden session's temp file must have two leading dots. A single dot
        # can belong to a temp file for the corresponding non-hidden session.
        prefix = r"\." if self.path.name.startswith(".") else r"\.?"
        pattern = re.compile(rf"{prefix}{re.escape(self.path.name)}\.[a-z0-9_]+\.tmp")
        for candidate in self.path.parent.glob("*.tmp"):
            if pattern.fullmatch(candidate.name):
                yield candidate

    def _remove_incomplete_temp(self) -> None:
        """持锁清理该会话上次写入遗留的临时文件。"""
        for tmp_file in self._temp_files():
            if tmp_file.is_file():
                with contextlib.suppress(OSError):
                    tmp_file.unlink(missing_ok=True)

    def _open_lock(self) -> int:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        return os.open(self.lock_path, os.O_RDWR | os.O_CREAT, 0o600)

    def _lock_retry_delays(self, fd: int, timeout: float) -> Iterator[float]:
        start_time = time.monotonic()
        while True:
            try:
                _lock_file(fd)
            except OSError:
                if time.monotonic() - start_time > timeout:
                    raise SessionJsonlError(f"Timeout ({timeout}s) waiting for lock on {self.lock_path}") from None
                yield 0.01
            else:
                return

    @contextlib.contextmanager
    def _process_lock(self, timeout: float = _LOCK_TIMEOUT, *, allow_read_only: bool = False) -> Iterator[bool]:
        """基于 `.{name}.lock` 的跨进程文件锁。"""
        try:
            fd = self._open_lock()
        except OSError as exc:
            if not allow_read_only or exc.errno not in _READ_ONLY_ERRORS:
                raise
            yield False
            return
        try:
            for delay in self._lock_retry_delays(fd, timeout):
                time.sleep(delay)
            try:
                yield True
            finally:
                _unlock_file(fd)
        finally:
            os.close(fd)

    def _revision(self) -> tuple[int, int, int, int] | None:
        try:
            return _file_revision(self.path.stat())
        except FileNotFoundError:
            return None

    def read_snapshot(self) -> tuple[list[SessionEntry], _LogPosition]:
        """读取已提交的记录，并记录下次追加时用于校验的文件位置。"""
        with self._process_lock(allow_read_only=True) as locked:
            if locked:
                self._remove_incomplete_temp()
            return self._read_snapshot()

    def _read_snapshot(self) -> tuple[list[SessionEntry], _LogPosition]:
        entries: list[SessionEntry] = []
        valid_end = 0
        bad_line: SessionJsonlError | None = None
        try:
            with self.path.open("rb") as file:
                revision = _file_revision(os.fstat(file.fileno()))
                for line_no, raw_line in enumerate(file, 1):
                    if raw_line.strip():
                        if bad_line is not None:
                            raise bad_line
                        try:
                            entries.append(entry_from_json_line(raw_line.decode("utf-8")))
                        except (UnicodeDecodeError, SessionJsonlError) as exc:
                            bad_line = SessionJsonlError(f"Corrupted entry at line {line_no}: {exc}")
                    if bad_line is None:
                        valid_end += len(raw_line)
        except FileNotFoundError:
            self._position = _LogPosition()
            return [], self._position
        except OSError as exc:
            raise SessionJsonlError(f"Failed to read {self.path}: {exc}") from exc
        if bad_line is not None and not entries:
            raise bad_line
        self._position = _LogPosition(revision, valid_end)
        return entries, self._position

    def _check_position(self, position: _LogPosition) -> None:
        if self._revision() != position.revision:
            raise SessionJsonlError(f"Session file {self.path} changed on disk; reload before saving")

    @staticmethod
    def _serialize(entries: Sequence[SessionEntry], assets_dir: Path | None) -> bytes:
        return "".join(entry_to_json_line(entry, assets_dir=assets_dir) + "\n" for entry in entries).encode("utf-8")

    def append_sync(
        self,
        entries: Sequence[SessionEntry],
        *,
        position: _LogPosition | None = None,
        assets_dir: Path | None = None,
    ) -> _LogPosition:
        """追加已验证的记录，必要时先截去上一轮遗留的损坏尾行。"""
        with self._process_lock():
            return self._append_locked(entries, position=position, assets_dir=assets_dir)

    def _append_locked(
        self,
        entries: Sequence[SessionEntry],
        *,
        position: _LogPosition | None = None,
        assets_dir: Path | None = None,
    ) -> _LogPosition:
        if position is not None:
            self._check_position(position)
        else:
            self._remove_incomplete_temp()
            if self._position.revision != self._revision():
                self._read_snapshot()
            position = self._position

        payload = self._serialize(entries, assets_dir)
        end = position.valid_end
        mode = "w+b" if position.revision is None else "r+b"
        try:
            with self.path.open(mode, buffering=0) as file:
                if end:
                    file.seek(end - 1)
                    if file.read(1) != b"\n":
                        payload = b"\n" + payload
                file.seek(end)
                try:
                    if position.revision is not None and end < position.revision[2]:
                        file.truncate(end)
                    if file.write(payload) != len(payload):
                        raise OSError("Incomplete session append")
                    os.fsync(file.fileno())
                    revision = _file_revision(os.fstat(file.fileno()))
                except OSError:
                    with contextlib.suppress(OSError):
                        file.truncate(end)
                        os.fsync(file.fileno())
                    raise
        except OSError as exc:
            raise SessionJsonlError(f"Failed to append to {self.path}: {exc}") from exc
        self._position = _LogPosition(revision, end + len(payload))
        return self._position

    def replace_snapshot(
        self,
        entries: Sequence[SessionEntry],
        *,
        position: _LogPosition,
        assets_dir: Path,
    ) -> _LogPosition:
        """原子创建或替换显式会话快照。"""
        with self._process_lock():
            self._remove_incomplete_temp()
            self._check_position(position)
            temp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb", dir=self.path.parent, prefix=f".{self.path.name}.", suffix=".tmp", delete=False
                ) as file:
                    temp_path = Path(file.name)
                    for entry in entries:
                        file.write((entry_to_json_line(entry, assets_dir=assets_dir) + "\n").encode("utf-8"))
                    file.flush()
                    os.fsync(file.fileno())
                revision = _file_revision(temp_path.stat())
                os.replace(temp_path, self.path)
            finally:
                if temp_path is not None:
                    with contextlib.suppress(OSError):
                        temp_path.unlink(missing_ok=True)
            self._position = _LogPosition(revision, revision[2])
            return self._position

    async def append(self, entry: SessionEntry) -> None:
        await self.append_batch([entry])

    async def append_batch(self, entries: Sequence[SessionEntry]) -> None:
        if not entries:
            return
        async with self._async_lock:
            fd = self._open_lock()
            try:
                for delay in self._lock_retry_delays(fd, _LOCK_TIMEOUT):
                    await asyncio.sleep(delay)
                try:
                    self._append_locked(entries)
                finally:
                    _unlock_file(fd)
            finally:
                os.close(fd)

    async def read_all(self) -> list[SessionEntry]:
        async with self._async_lock:
            entries, _ = await asyncio.to_thread(self.read_snapshot)
            return entries


def _lock_file(fd: int) -> None:
    """底层文件锁适配（非阻塞排他锁），内部按需判断操作系统。"""
    if sys.platform == "win32":
        import msvcrt

        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
        return

    import fcntl

    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _unlock_file(fd: int) -> None:
    """底层文件解锁适配。"""
    if sys.platform == "win32":
        import msvcrt

        with contextlib.suppress(OSError):
            msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
        return

    import fcntl

    with contextlib.suppress(OSError):
        fcntl.flock(fd, fcntl.LOCK_UN)


__all__ = [
    "SessionStorage",
    "InMemorySessionStorage",
    "JsonlSessionStorage",
]
