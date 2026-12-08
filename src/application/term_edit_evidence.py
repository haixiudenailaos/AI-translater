"""Verify saved, authorised local transformations without rewriting API consumption."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from sqlite3 import Row
from typing import Any

from ..infrastructure.book_runtime_store import BookRuntimeStore
from .term_consistency import PlanRow
from .term_sync_history import MetadataRowChange, TermSyncHistory


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class LocalEditEvidence:
    def __init__(self, runtime: BookRuntimeStore, book_id: str) -> None:
        self.runtime = runtime
        self.book_id = book_id
        self.history = TermSyncHistory(runtime.path.parent / "sync_history")
        self._changes: dict[str, list[MetadataRowChange]] | None = None
        self._pending: list[tuple[str, str, str, str]] = []

    def stamp(self) -> str:
        try:
            return hashlib.sha256(self.history.path.read_bytes()).hexdigest()
        except FileNotFoundError:
            return ""
        except OSError:
            return "unreadable-local-history"

    def matches(self, record: Mapping[str, Any] | Row, row: PlanRow) -> bool:
        source_sha, target_sha = _sha(row.source), _sha(row.target)
        if row.language != record["language"] or source_sha != record["source_sha"]:
            return False
        before = (record["target_sha"], record["metadata_revision"], record["edit_revision"])
        after = (target_sha, row.metadata_revision, row.edit_revision)
        if before == after:
            return True
        anchor = json.dumps((source_sha, row.language, *before))
        binding = json.dumps((source_sha, row.language, *after))
        cached = self.runtime.local_edit_binding(row.row_id, row.language, anchor)
        if cached == binding:
            return True
        if self._changes is None:
            try:
                self._changes = self.history.committed_propagation(self.book_id)
            except (OSError, ValueError):
                self._changes = {}
        reachable = {before}
        if cached:
            cached_source, cached_language, *cached_state = json.loads(cached)
            if cached_source == source_sha and cached_language == row.language:
                reachable.add(tuple(cached_state))
        for change in sorted(
            self._changes.get(row.row_id, ()), key=lambda c: c.before_edit_revision
        ):
            if (
                change.source_sha == source_sha
                and change.before_language == row.language == change.after_language
                and change.after_edit_revision > change.before_edit_revision
                and (
                    _sha(change.before_target),
                    change.before_revision,
                    change.before_edit_revision,
                )
                in reachable
            ):
                reachable.add(
                    (_sha(change.after_target), change.after_revision, change.after_edit_revision)
                )
        if after not in reachable:
            return False
        saved = self.runtime.rows_for_indices((row.index,)).get(row.index)
        if saved is None or (
            saved.row_id,
            saved.source_sha,
            saved.target_sha,
            saved.language,
            saved.metadata_revision,
            saved.edit_revision,
        ) != (
            row.row_id,
            source_sha,
            target_sha,
            row.language,
            row.metadata_revision,
            row.edit_revision,
        ):
            return False
        self._pending.append((row.row_id, row.language, anchor, binding))
        if len(self._pending) >= 512:
            self.flush()
        return True

    def flush(self) -> None:
        self.runtime.save_local_edit_evidence(self._pending)
        self._pending.clear()
