"""Read-only review reproductions; all mutations use temporary book directories."""

from contextlib import closing
from dataclasses import replace
import json
from pathlib import Path
import sqlite3
import sys
from tempfile import TemporaryDirectory
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.book_format_migration import BookFormatMigration
from src.application.book_registry import BookRegistry
from src.application.book_save_coordinator import BookSaveCoordinator
from src.application.cell_edit_stack import CellEditCommand
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.glossary_matching import match_target
from src.application.translation_document import RowSeed, TranslationDocument
from src.domain.glossary import GlossaryRule, TargetMatchMode
from src.infrastructure.book_runtime_store import (
    BatchRecord, BookRuntimeStore, RowMetadata, UsageRecord,
)
from src.infrastructure.term_snapshot_codec import CanonicalRuleEncoder, build_snapshot_node
from src.ui.main_window import MainWindow


def restore_attempts(root: Path) -> dict:
    context = BookRegistry(root / 'books').resolve_or_create(
        'clipboard', clipboard_source='Alice'
    )
    migration = BookFormatMigration(context)
    backup = migration.create_upgrade_backup()
    entries = (('same-revision-slot', 'row-1', 'same-attempt-key'),)
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        assert runtime.reserve_term_attempts(entries, 'already-dispatched-run')
        before = runtime.available_term_attempts(entries)
    result = migration.restore_backup(backup)
    assert result.restored, result.reason
    with BookRuntimeStore(context.runtime_db_path) as runtime:
        after = runtime.available_term_attempts(entries)
        reserved_again = runtime.reserve_term_attempts(entries, 'new-automatic-run')
    assert before == (False,) and after == (True,) and reserved_again
    return dict(issue=1, before=before, after=after, reserved_again=reserved_again)


def unreferenced_batches(root: Path) -> dict:
    root.mkdir()
    path = root / 'book_runtime.sqlite3'
    with BookRuntimeStore(path) as runtime:
        for i in range(2):
            encoded = CanonicalRuleEncoder().encode((GlossaryRule('Alice', str(i), 'en'),))
            node = build_snapshot_node(encoded)
            batch = f'b{i}'
            runtime.save_commit(
                save_token=f's{i}', generation=i, output_digest=f'o{i}',
                rows=(RowMetadata('r', 0, source_sha='src', target_sha='target', language='en'),),
                usage=(UsageRecord('r', 'en', batch, node.digest, 0, i, hits=('Alice',)),),
                batches=(BatchRecord(batch, 'run', i, 0, node.digest, 'en'),),
                snapshot_nodes=(node,),
            )
        before = runtime.stats()
        removed = sum(runtime.gc() for _ in range(10))
        after = runtime.stats()
        with closing(sqlite3.connect(path)) as db:
            refs = db.execute(
                'SELECT b.batch_id,COUNT(u.row_id) FROM translation_batches b '
                'LEFT JOIN row_rule_usage u ON u.batch_id=b.batch_id '
                'GROUP BY b.batch_id ORDER BY b.batch_id'
            ).fetchall()
    assert removed == 0 and refs == [('b0', 0), ('b1', 1)]
    return dict(issue=2, before=before, after=after, removed=removed, batch_usage_refs=refs)


def inherited_match_mode(root: Path) -> dict:
    old, new = '\u65e7', '\u65b0'
    context = BookRegistry(root / 'books').resolve_or_create(
        'clipboard', clipboard_source='Alice'
    )
    saver = BookSaveCoordinator(context)
    try:
        store = context.glossary_store()
        document = store.load()
        store.save(replace(document, consistency=replace(document.consistency, enabled=True)))
        window = MainWindow.__new__(MainWindow)
        window._book_context = context
        window._book_save_coordinator = saver
        window._document = TranslationDocument()
        window._document.replace(['Alice'], [new], seeds=(
            RowSeed('r', language='zh', manually_edited=True, edit_revision=1),
        ))
        window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        window._book_glossary_store_for_state = lambda: store
        window._ensure_term_storage_writable = lambda: None
        inherited = (GlossaryRule('Alice', old, 'zh',
                     target_match_mode=TargetMatchMode.WORD),)
        window._effective_glossary_rules = lambda language=None: inherited
        window._undo_stack = [CellEditCommand('r', 2, old, new)]
        window._queue_term_group_completion = Mock()
        window._on_book_rules_changed = Mock()
        window.update_status = Mock()
        window.root = Mock()
        window._on_manual_target_edit(0, old, new)
        current = store.load()
        learned = next(rule for entity in current.entities for rule in entity.rules
                       if rule.source == 'Alice' and rule.target_language == 'zh')
        assert learned.target == new
        assert learned.target_match_mode is TargetMatchMode.AUTO
        sample = '\u5c0f' + new
        original_result = match_target(sample, new, target_language='zh',
                                       mode=inherited[0].target_match_mode).state.value
        learned_result = match_target(sample, new, target_language='zh',
                                      mode=learned.target_match_mode).state.value
        assert original_result == 'missing' and learned_result == 'exact'
        return dict(issue=3, inherited_mode=inherited[0].target_match_mode.value,
                    learned_mode=learned.target_match_mode.value, learned_target=learned.target,
                    sample=sample, original_result=original_result, learned_result=learned_result)
    finally:
        saver.close()


if __name__ == '__main__':
    with TemporaryDirectory(prefix='term-review-') as directory:
        root = Path(directory)
        for function, name in ((restore_attempts, 'restore'),
                               (unreferenced_batches, 'gc'),
                               (inherited_match_mode, 'learning')):
            print(json.dumps(function(root / name), ensure_ascii=False), flush=True)
