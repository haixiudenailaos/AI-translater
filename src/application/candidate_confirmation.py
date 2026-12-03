"""Publish a confirmed rule and its candidate status with failure rollback."""

from collections.abc import Mapping
from pathlib import Path

from ..domain.book_glossary import BookGlossaryDocument
from ..domain.term_candidate import CandidateDocument
from ..infrastructure.atomic_file import write_bytes_atomic
from .book_glossary_store import BookGlossaryStore
from .candidate_store import CandidateStore
from .glossary_activity import book_lock


def _restore(path: Path, original: bytes | None) -> None:
    current = path.read_bytes() if path.exists() else None
    if current == original:
        return
    if original is None:
        path.unlink(missing_ok=True)
    else:
        write_bytes_atomic(path, original)


def confirm_candidate_rules(
    candidates: CandidateStore,
    expected: CandidateDocument,
    books: BookGlossaryStore,
    updated_rules: BookGlossaryDocument,
    statuses: Mapping[str, str],
    language: str,
) -> CandidateDocument:
    """Reject stale candidates before any rule write; undo rules if status fails.

    The book lock also keeps runtime readers from seeing an uncommitted rule.
    Each file is atomic; this is exception rollback, not a cross-file power-loss
    transaction. The previous valid book remains available for explicit recovery.
    """
    with book_lock(candidates.candidates_path), book_lock(books.path):
        latest = candidates.checked_latest(expected)
        updated = latest.with_candidate_statuses(statuses, confirmed_language=language)
        original_book = books.path.read_bytes() if books.path.exists() else None
        original_candidates = (
            candidates.candidates_path.read_bytes() if candidates.candidates_path.exists() else None
        )
        try:
            books.save(updated_rules)
            candidates.save(updated)
        except (OSError, ValueError) as exc:
            # A durability failure can be raised after replacement. Restore both
            # files, not just the primary glossary, before reporting a failure.
            try:
                _restore(books.path, original_book)
                _restore(candidates.candidates_path, original_candidates)
            except OSError as rollback_error:
                raise OSError(
                    "候选确认未完整保存且回滚失败；请重新加载并从上一有效词表备份核对恢复。"
                ) from rollback_error
            raise OSError("候选状态保存失败，正式规则已回滚，请重试。") from exc
        return updated
