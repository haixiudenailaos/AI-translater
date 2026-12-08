"""Compatibility-only JSON consumption reader/writer; production uses SQLite."""

from __future__ import annotations

import json
import shutil
import uuid
from collections.abc import Sequence
from pathlib import Path
from typing import cast

from ..infrastructure.atomic_file import write_json_atomic


class LegacyGlossaryUsageStore:
    """Latest successful rule usage per row; not an unbounded audit history."""

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self, fingerprint: str) -> list[dict[str, object]]:
        if not self.path.exists():
            return []
        raw: object = json.loads(self.path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise ValueError("规则消费索引损坏")
        data = cast(dict[str, object], raw)
        if data.get("source_fingerprint") != fingerprint:
            return []
        rows = data.get("rows", [])
        if not isinstance(rows, list):
            raise ValueError("规则消费索引损坏")
        items = cast(list[object], rows)
        if not all(isinstance(row, dict) for row in items):
            raise ValueError("规则消费索引损坏")
        result = cast(list[dict[str, object]], items)
        for row in result:
            index = row.get("index")
            if (
                isinstance(index, bool)
                or not isinstance(index, int)
                or index < 0
                or any(
                    not isinstance(row.get(key), str) for key in ("language", "rules", "batch_id")
                )
            ):
                raise ValueError("规则消费条目无效")
        return result

    def record(self, fingerprint: str, rows: Sequence[dict[str, object]]) -> None:
        from .glossary_activity import book_lock

        with book_lock(self.path):
            try:
                existing = self.load(fingerprint)
            except ValueError:
                shutil.copyfile(
                    self.path,
                    self.path.with_name(self.path.stem + f".corrupt.{uuid.uuid4().hex}.json"),
                )
                existing = []
            indexed = {(row.get("index"), row.get("language")): row for row in existing}
            for row in rows:
                indexed[(row.get("index"), row.get("language"))] = row
            write_json_atomic(
                self.path, {"source_fingerprint": fingerprint, "rows": list(indexed.values())}
            )
