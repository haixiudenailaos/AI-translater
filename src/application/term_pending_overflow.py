"""Immutable history spill referenced by the book's authoritative pending state."""

from __future__ import annotations

import hashlib
import json
import re
import time
from collections.abc import Mapping
from pathlib import Path
from typing import cast

from ..domain.book_consistency import ConsistencyState, PendingSyncChange
from ..infrastructure.atomic_file import write_text_atomic

MAX_OVERFLOW_BYTES = 50 * 1024 * 1024


class PendingRecoveryError(RuntimeError):
    """Authoritative pending reference cannot be read; never treat it as empty."""


def encode_pending(values: Mapping[str, PendingSyncChange]) -> tuple[str, str]:
    if not values:
        return "", ""
    raw = json.dumps(
        {key: value.to_dict() for key, value in values.items()},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )
    if len(raw) > MAX_OVERFLOW_BYTES:
        raise ValueError("待办历史达到容量上限，保留原状态，请先完成现有待办。")
    return hashlib.sha256(raw.encode()).hexdigest(), raw


def _path(history_dir: Path, ref: str) -> Path:
    if re.fullmatch(r"[0-9a-f]{64}", ref) is None:
        raise ValueError("待办历史块引用无效")
    return history_dir / "pending_overflow" / (ref + ".json")


def publish_pending(history_dir: Path, ref: str, raw: str) -> None:
    path = _path(history_dir, ref)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        write_text_atomic(path, raw)
    else:
        read_pending(history_dir, ref)


def read_pending(history_dir: Path, ref: str) -> dict[str, PendingSyncChange]:
    try:
        return _read_pending(history_dir, ref)
    except (OSError, ValueError, TypeError) as exc:
        raise PendingRecoveryError(
            f"术语待办历史无法核验，已停止增强写入并保留原状态；请恢复配套备份后重试：{exc}"
        ) from exc


def _read_pending(history_dir: Path, ref: str) -> dict[str, PendingSyncChange]:
    if not ref:
        return {}
    path = _path(history_dir, ref)
    with path.open("rb") as stream:
        raw = stream.read(MAX_OVERFLOW_BYTES + 1)
    if len(raw) > MAX_OVERFLOW_BYTES or hashlib.sha256(raw).hexdigest() != ref:
        raise ValueError("待办历史块摘要或大小无效")
    decoded: object = json.loads(raw)
    if not isinstance(decoded, dict):
        raise ValueError("待办历史块格式无效")
    result: dict[str, PendingSyncChange] = {}
    for key, value in cast(dict[str, object], decoded).items():
        if not isinstance(value, dict):
            raise ValueError("待办历史块条目格式无效")
        result[key] = PendingSyncChange.from_dict(cast(Mapping[str, object], value))
    if any(key != value.rule_key for key, value in result.items()):
        raise ValueError("待办历史块规则键不符")
    return result


def all_pending(state: ConsistencyState, history_dir: Path) -> dict[str, PendingSyncChange]:
    return {**read_pending(history_dir, state.pending_overflow_ref), **state.pending_sync_changes}


def gc_pending(history_dir: Path, protected: set[str]) -> None:
    """Called under the book lock; archived backups own their own copies."""
    deadline = time.monotonic() + 0.05
    for index, path in enumerate((history_dir / "pending_overflow").glob("*.json")):
        if index >= 1000 or time.monotonic() > deadline:
            break
        if path.stem not in protected and re.fullmatch(r"[0-9a-f]{64}", path.stem):
            path.unlink(missing_ok=True)
