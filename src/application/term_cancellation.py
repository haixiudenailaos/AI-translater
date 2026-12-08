"""Cooperative cancellation shared by history replay and current-rule classification."""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable, Iterator
from typing import Protocol, TypeVar

T = TypeVar("T")
Cancelled = Callable[[], bool] | None


def check_cancelled(cancelled: Cancelled) -> None:
    if cancelled is not None and cancelled():
        raise RuntimeError("术语检查已停止")


def checked_items(items: Iterable[T], cancelled: Cancelled) -> Iterator[T]:
    for index, item in enumerate(items):
        if index % 256 == 0:
            check_cancelled(cancelled)
        yield item
    check_cancelled(cancelled)


class TextHasher(Protocol):
    def update(self, data: bytes, /) -> None: ...


def update_text_digest(hasher: TextHasher, text: str, cancelled: Cancelled) -> None:
    for offset in range(0, len(text), 65536):
        check_cancelled(cancelled)
        hasher.update(text[offset : offset + 65536].encode("utf-8"))


def text_digest(text: str, cancelled: Cancelled) -> str:
    hasher = hashlib.sha256()
    update_text_digest(hasher, text, cancelled)
    return hasher.hexdigest()
