#!/usr/bin/env python3
"""书籍写占用服务（总体方案 §4.1.1）。

占用按**实际写资源**生效，不以术语一致性模式是否开启为条件：

* 原文可写路径、目标 TXT、EPUB 映射输出、本书可变数据库分别登记；
* 只读查看/只读规则不冲突；两个不同目标 TXT 可以并行；
* 同一实际输出由书籍文件锁串行，冲突方得到可见的占用原因，且不占 API
  并发槽；
* SQLite 自己的写锁**不能**代替正文输出文件的占用检查。
"""

from __future__ import annotations

import errno
import logging
import os
import sys
import threading
from collections.abc import Sequence
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

logger = logging.getLogger(__name__)


class WriteIntent(str, Enum):
    READ = "read"
    WRITE = "write"


class WriteLeaseConflict(RuntimeError):
    """资源已被其他写入者占用。"""

    def __init__(self, resource: str, holder: str) -> None:
        self.resource = resource
        self.holder = holder or "未知任务"
        super().__init__(f"本书写入资源正在由{self.holder}写入：{resource}")


@dataclass(slots=True)
class BookWriteLease:
    """一个已获取的写/读占位；``release`` 幂等。"""

    resource: str
    owner: str
    intent: WriteIntent
    lock_path: Path | None = None
    _handle: int | None = None
    _released: bool = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        if self._handle is not None:
            _release_file_lock(self._handle)
            self._handle = None
        _ACTIVE.forget(self.resource, self.owner, self.intent)

    def __enter__(self) -> BookWriteLease:
        return self

    def __exit__(self, *exc_info: object) -> None:
        self.release()


def normalize_resource(resource: Path | str) -> str:
    """规范化资源键：绝对路径 + Windows 大小写不敏感。"""
    return os.path.normcase(str(Path(resource).expanduser().resolve()))


class _ActiveRegistry:
    """进程内可见的占用表；跨进程由文件锁补充。"""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._owners: dict[str, str] = {}
        self._readers: dict[str, int] = {}

    def register(self, resource: str, owner: str, intent: WriteIntent) -> None:
        with self._lock:
            holder = self._owners.get(resource)
            if intent is WriteIntent.WRITE:
                if holder is not None:
                    raise WriteLeaseConflict(resource, holder)
                if self._readers.get(resource, 0) > 0:
                    raise WriteLeaseConflict(resource, "只读查看会话")
                self._owners[resource] = owner
            else:
                # 只读查看允许与现有写会话并存（读取已提交正文），但会阻止
                # 新的写入者获取排他占用。
                self._readers[resource] = self._readers.get(resource, 0) + 1

    def forget(self, resource: str, owner: str, intent: WriteIntent) -> None:
        with self._lock:
            if intent is WriteIntent.WRITE:
                if self._owners.get(resource) == owner:
                    self._owners.pop(resource, None)
                return
            count = self._readers.get(resource, 0)
            if count:
                if count <= 1:
                    self._readers.pop(resource, None)
                else:
                    self._readers[resource] = count - 1

    def holder(self, resource: str) -> str | None:
        with self._lock:
            owner = self._owners.get(resource)
            if owner is not None:
                return owner
            if self._readers.get(resource):
                return "只读查看会话"
            return None


_ACTIVE = _ActiveRegistry()


def _lock_file_for(resource: str) -> Path:
    path = Path(resource)
    return path.with_name(f".{path.name}.writelock")


def _acquire_file_lock(lock_path: Path, owner: str) -> int:
    """获取跨进程排他锁；返回文件描述符，失败抛 ``WriteLeaseConflict``。"""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    handle = os.open(str(lock_path), os.O_RDWR | os.O_CREAT, 0o600)
    try:
        if sys.platform == "win32":
            import msvcrt

            os.lseek(handle, 0, os.SEEK_SET)
            try:
                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN, errno.EDEADLK):
                    raise
                raise WriteLeaseConflict(str(lock_path), _read_owner(lock_path)) from exc
        else:
            import fcntl

            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise WriteLeaseConflict(str(lock_path), _read_owner(lock_path)) from exc
        os.lseek(handle, 0, os.SEEK_SET)
        os.ftruncate(handle, 0)
        os.write(handle, owner.encode("utf-8"))
        return handle
    except BaseException:
        os.close(handle)
        raise


def _read_owner(lock_path: Path) -> str:
    try:
        text = lock_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    return text


def _release_file_lock(handle: int) -> None:
    try:
        os.lseek(handle, 0, os.SEEK_SET)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(handle, msvcrt.LK_UNLCK, 1)
        else:
            import fcntl

            fcntl.flock(handle, fcntl.LOCK_UN)
    except OSError:
        logger.debug("释放写占用文件锁失败", exc_info=True)
    finally:
        try:
            os.close(handle)
        except OSError:
            pass


class BookWriteLeaseService:
    """进程内 + 文件锁的写占用入口。"""

    def acquire(
        self,
        resource: Path | str,
        owner: str,
        *,
        intent: WriteIntent = WriteIntent.WRITE,
    ) -> BookWriteLease:
        normalized = normalize_resource(resource)
        _ACTIVE.register(normalized, owner, intent)
        if intent is WriteIntent.READ:
            return BookWriteLease(resource=normalized, owner=owner, intent=intent, lock_path=None)
        try:
            handle = _acquire_file_lock(_lock_file_for(normalized), owner)
        except BaseException:
            _ACTIVE.forget(normalized, owner, intent)
            raise
        return BookWriteLease(
            resource=normalized,
            owner=owner,
            intent=intent,
            lock_path=_lock_file_for(normalized),
            _handle=handle,
        )

    def acquire_many(
        self,
        resources: Sequence[Path | str],
        owner: str,
        *,
        intent: WriteIntent = WriteIntent.WRITE,
    ) -> list[BookWriteLease]:
        """按固定顺序获取多个资源；任一冲突时释放已获取的占位。"""
        leases: list[BookWriteLease] = []
        try:
            for resource in sorted({normalize_resource(item) for item in resources}):
                leases.append(self.acquire(resource, owner, intent=intent))
        except BaseException:
            for lease in reversed(leases):
                lease.release()
            raise
        return leases

    def holder(self, resource: Path | str) -> str | None:
        return _ACTIVE.holder(normalize_resource(resource))

    def describe(self, resource: Path | str) -> dict[str, str]:
        """结构化占用信息，供“等待书籍写入权限”提示使用。"""
        normalized = normalize_resource(resource)
        holder = _ACTIVE.holder(normalized)
        return {"resource": normalized, "holder": holder or ""}

    @staticmethod
    def wait_message(conflict: WriteLeaseConflict) -> str:
        return (
            f"本书译文正在由{conflict.holder}写入，暂时无法编辑/保存。\n"
            "可以等待该任务释放，或另存为独立输出后再继续。"
        )


def book_write_resources(context: object, *, write_source: bool = False) -> list[Path]:
    """Lock the source when it is a write target; shared read-only sources may run in parallel."""
    resources: list[Path] = []
    names = ("runtime_db_path", "target_path", "mapping_dir")
    for name in (*names, "source_path") if write_source else names:
        value = getattr(context, name, None)
        if value:
            resources.append(Path(value))
    location = getattr(context, "directory", None)
    if location is not None and getattr(context, "kind", None) == "clipboard":
        directory = Path(location)
        resources.extend((directory / "clipboard_source.txt", directory / "clipboard_target.txt"))
    return resources


__all__ = [
    "BookWriteLease",
    "BookWriteLeaseService",
    "WriteIntent",
    "WriteLeaseConflict",
    "book_write_resources",
    "normalize_resource",
]
