"""Book glossary domain/store/merge regressions (entity glossary plan §4/§5)."""

import json
from pathlib import Path

import pytest

from src.application.book_glossary_store import BookGlossaryStore
from src.domain.book_glossary import (
    BookAliasRule,
    BookEntity,
    BookGlossaryDocument,
    merge_effective_rules,
)
from src.domain.glossary import GlossaryRule


def sample_document() -> BookGlossaryDocument:
    entity = BookEntity(
        id="e_001",
        category="person",
        label="Alice Smith",
        source_language="en",
        rules=(
            BookAliasRule("Alice Smith", "艾丽斯·史密斯", "zh"),
            BookAliasRule("Alice", "艾丽斯", "zh"),
            BookAliasRule("Alice", "Alice", "en"),
        ),
    )
    return BookGlossaryDocument(book_id="book-a", revision=3, entities=(entity,))


class TestDocumentModel:
    def test_roundtrip_preserves_fields(self):
        document = sample_document()
        restored = BookGlossaryDocument.from_dict(document.to_dict())
        assert restored.book_id == "book-a"
        assert restored.revision == 3
        entity = restored.entities[0]
        assert entity.id == "e_001"
        assert entity.rules[0].target == "艾丽斯·史密斯"
        assert entity.rules[2].target_language == "en"

    def test_confirmed_rules_exclude_pending(self):
        entity = BookEntity(
            id="e_1",
            rules=(
                BookAliasRule("Alice", "艾丽斯", "zh", status="confirmed"),
                BookAliasRule("Bob", "鲍勃", "zh", status="pending"),
            ),
        )
        rules = BookGlossaryDocument(entities=(entity,)).confirmed_rules()
        assert [rule.source for rule in rules] == ["Alice"]

    def test_duplicate_binding_across_entities_rejected(self):
        first = BookEntity(id="e_1", rules=(BookAliasRule("Alice", "艾丽斯", "zh"),))
        second = BookEntity(id="e_2", rules=(BookAliasRule("Alice", "爱丽丝", "zh"),))
        with pytest.raises(ValueError, match="重复绑定"):
            BookGlossaryDocument(entities=(first, second)).validate_unique_bindings()

    def test_same_alias_allows_different_target_languages(self):
        first = BookEntity(id="e_1", rules=(BookAliasRule("Alice", "艾丽斯", "zh"),))
        second = BookEntity(id="e_2", rules=(BookAliasRule("Alice", "Alice", "en"),))
        BookGlossaryDocument(entities=(first, second)).validate_unique_bindings()

    def test_invalid_status_rejected(self):
        with pytest.raises(ValueError, match="状态无效"):
            BookAliasRule.from_mapping(
                {"source": "A", "target": "B", "target_language": "zh", "status": "auto"}
            )

    def test_with_entities_bumps_revision_and_validates(self):
        document = sample_document()
        updated = document.with_entities(document.entities)
        assert updated.revision == document.revision + 1
        bad = BookEntity(id="e_9", rules=(BookAliasRule("Alice", "重复", "zh"),))
        with pytest.raises(ValueError):
            document.with_entities((*document.entities, bad))

    def test_execution_digest_stable_and_note_free(self):
        document = sample_document()
        assert document.execution_digest() == sample_document().execution_digest()
        noted = document.entities[0]
        retitled = BookEntity(
            id=noted.id,
            category=noted.category,
            label=noted.label,
            source_language=noted.source_language,
            reading_evidence=noted.reading_evidence,
            confirmed_reading=noted.confirmed_reading,
            rules=noted.rules,
            execution_revision=noted.execution_revision,
            note="改备注不应改变执行摘要",
        )
        assert BookGlossaryDocument(entities=(retitled,)).execution_digest() == (
            document.execution_digest()
        )
        flipped = BookAliasRule("Alice", "爱丽丝", "zh")
        changed = BookEntity(id="e_001", rules=(flipped,))
        assert BookGlossaryDocument(entities=(changed,)).execution_digest() != (
            document.execution_digest()
        )


class TestStore:
    def test_save_and_load_roundtrip(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "a" * 16)
        document = sample_document()
        store.save(document)
        loaded = store.load()
        assert loaded is not None
        assert loaded.revision == 3
        assert loaded.entities[0].rules[1].target == "艾丽斯"

    def test_save_keeps_previous_version(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "b" * 16)
        store.save(sample_document())
        bumped = sample_document().with_entities(())
        store.save(bumped)
        previous = store.previous_path
        assert previous.exists()
        data = json.loads(previous.read_text(encoding="utf-8"))
        assert data["revision"] == 3
        # 当前文件是新版本
        assert store.load().revision == 4

    def test_corrupt_file_reported_and_preserved(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "c" * 16)
        store.save(sample_document())
        store.path.write_text("{broken json", encoding="utf-8")
        assert store.load() is None
        assert store.corrupt_error
        # 原文件未被清空或改写
        assert store.path.read_text(encoding="utf-8") == "{broken json"

    def test_load_or_previous_falls_back(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "d" * 16)
        store.save(sample_document())
        store.save(sample_document().with_entities(()))  # 制造一个上一有效版本
        store.path.write_text("not json", encoding="utf-8")
        recovered = store.load_or_previous()
        assert recovered is not None
        assert recovered.revision == 3

    def test_invalid_project_id_rejected(self, tmp_path: Path):
        with pytest.raises(ValueError):
            BookGlossaryStore.for_project(tmp_path, "../evil")
        with pytest.raises(ValueError):
            BookGlossaryStore.for_project(tmp_path, "xyz")

    def test_directory_store_uses_book_glossary_json(self, tmp_path: Path):
        store = BookGlossaryStore.for_directory(tmp_path / "mapping")
        store.save(sample_document())
        assert (tmp_path / "mapping" / "book_glossary.json").exists()


class TestMerge:
    def test_book_rule_overrides_global_same_key(self):
        global_rules = (GlossaryRule("Alice", "爱丽丝", "zh"),)
        book_rules = (GlossaryRule("Alice", "艾丽斯", "zh"),)
        merged = merge_effective_rules(global_rules, book_rules, "zh")
        assert [rule.target for rule in merged] == ["艾丽斯"]

    def test_different_languages_do_not_shadow_each_other(self):
        global_rules = (GlossaryRule("Alice", "Alice", "en"),)
        book_rules = (GlossaryRule("Alice", "艾丽斯", "zh"),)
        zh_merged = merge_effective_rules(global_rules, book_rules, "zh")
        en_merged = merge_effective_rules(global_rules, book_rules, "en")
        assert zh_merged[0].target == "艾丽斯"
        assert en_merged[0].target == "Alice"

    def test_language_inheritance_applies(self):
        book_rules = (GlossaryRule("Alice", "艾丽斯", "zh"),)
        merged = merge_effective_rules((), book_rules, "zh-hans")
        assert [rule.target for rule in merged] == ["艾丽斯"]
        # 兄弟标签不继承：zh-hans 的绑定对 zh-hant 不可见。
        sibling = (GlossaryRule("Alice", "艾麗絲", "zh-hans"),)
        assert merge_effective_rules((), sibling, "zh-hant") == ()
        # 父语言绑定对子语言可见（zh-hant 可以使用 zh 规则）。
        assert merge_effective_rules((), book_rules, "zh-hant")[0].target == "艾丽斯"

    def test_global_rule_fills_gap_when_book_has_no_binding(self):
        global_rules = (GlossaryRule("Bob", "鲍勃", "zh"),)
        book_rules = (GlossaryRule("Alice", "艾丽斯", "zh"),)
        merged = merge_effective_rules(global_rules, book_rules, "zh")
        assert [rule.source for rule in merged] == ["Alice", "Bob"]

    def test_pending_book_rules_do_not_shadow_global(self):
        global_rules = (GlossaryRule("Alice", "爱丽丝", "zh"),)
        pending = BookAliasRule("Alice", "草稿", "zh", status="pending")
        merged = merge_effective_rules(global_rules, (), "zh")
        assert merged[0].target == "爱丽丝"
        assert pending.status == "pending"
