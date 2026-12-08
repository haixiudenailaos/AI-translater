"""开发结果复审第二轮修复的回归测试（2026-12-02）。

覆盖五项问题：

1. 损坏词表后新增规则不得丢失恢复备份：普通保存被阻止，备份保留，
   显式恢复入口可用。
2. 候选建议跨目标语言不复用：建议按语言戳记保存，切语言后不再加载。
3. AI 字段类型错误（如 ``category: ["person"]``）转换为批次校验失败，
   不中止其余批次。
4. 实体归属与读音建议持久化、展示，并允许确认时选择实体绑定。
5. 同指纹、同版本、同语言重建保留已完成建议；语言/指纹变化时失效。
"""

import json
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from src.application.book_glossary_store import (
    BookGlossaryCorruptError,
    BookGlossaryStore,
)
from src.application.candidate_ai_analysis import (
    AnalysisValidationError,
    apply_analysis_suggestions,
    parse_analysis_response,
    run_candidate_analysis,
)
from src.application.candidate_store import CandidateStore
from src.application.feature_availability import FeatureAvailability, FeatureLevel
from src.application.translation_evidence import EvidenceSummary, apply_evidence_suggestions
from src.domain.book_glossary import BookGlossaryDocument
from src.domain.term_candidate import (
    CANDIDATE_STATUS_CONFIRMED,
    CandidateDocument,
    TermCandidate,
)
from src.ui.glossary_window import GlossaryWindow

# ── 问题 1：损坏词表不得丢失恢复备份 ────────────────────────


def book_document(revision: int = 3) -> BookGlossaryDocument:
    from src.domain.book_glossary import BookAliasRule, BookEntity

    rule = BookAliasRule(source="Alice", target="艾丽斯", target_language="zh")
    entity = BookEntity(id="e_1", category="person", label="Alice", rules=(rule,))
    return BookGlossaryDocument(book_id="book", revision=revision, entities=(entity,))


class TestCorruptionProtection:
    def _prepared_store(self, tmp_path: Path) -> BookGlossaryStore:
        """Store with two valid revisions on disk (current + previous backup)."""
        store = BookGlossaryStore.for_project(tmp_path, "a" * 16)
        store.save(book_document(revision=3))
        store.save(book_document(revision=4))
        return store

    def test_save_refused_when_current_file_corrupt(self, tmp_path: Path):
        store = self._prepared_store(tmp_path)
        corrupt_content = "{broken json"
        store.path.write_text(corrupt_content, encoding="utf-8")
        with pytest.raises(BookGlossaryCorruptError):
            store.save(book_document(revision=5))
        # 损坏文件与上一有效备份都原样保留
        assert store.path.read_text(encoding="utf-8") == corrupt_content
        backup = json.loads(store.previous_path.read_text(encoding="utf-8"))
        assert backup["revision"] == 3

    def test_corrupt_load_does_not_block_readonly_fallbacks(self, tmp_path: Path):
        store = self._prepared_store(tmp_path)
        store.path.write_text("not json", encoding="utf-8")
        assert store.load() is None
        recovered = store.load_or_previous()
        assert recovered is not None and recovered.revision == 3

    def test_recover_from_backup_restores_previous_version(self, tmp_path: Path):
        store = self._prepared_store(tmp_path)
        store.path.write_text("{broken", encoding="utf-8")
        document = store.recover_from_backup()
        assert document is not None and document.revision == 3
        assert store.corrupt_error == ""
        # 损坏内容被隔离保留，供人工检查
        quarantine = store._quarantine_path()
        assert quarantine.exists() and quarantine.read_text(encoding="utf-8") == "{broken"
        # 恢复后普通保存重新可用
        store.save(book_document(revision=5))
        assert store.load().revision == 5

    def test_recover_without_backup_quarantines_and_resets(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "b" * 16)
        store.path.write_text("garbage", encoding="utf-8")
        assert store.load() is None
        assert store.recover_from_backup() is None
        assert not store.path.exists()
        assert store._quarantine_path().read_text(encoding="utf-8") == "garbage"
        assert store.corrupt_error == ""
        # 用户已明确放弃损坏文件：从空表开始可正常保存
        store.save(BookGlossaryDocument(book_id="book"))
        assert store.load() is not None

    def test_window_blocks_rule_edit_while_corrupt_and_declined(self, tmp_path, monkeypatch):
        store = self._prepared_store(tmp_path)
        store.path.write_text("{broken", encoding="utf-8")
        window = GlossaryWindow.__new__(GlossaryWindow)
        window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        window.window = object()
        window.book_store = store
        window._book_document = None
        window._book_loaded = False
        window._dirty = True
        window._scope = SimpleNamespace(get=lambda: "book")
        askyesno = Mock(return_value=False)  # 用户拒绝恢复
        monkeypatch.setattr("src.ui.glossary_window.messagebox.askyesno", askyesno)
        showwarning = Mock()
        monkeypatch.setattr("src.ui.glossary_window.messagebox.showwarning", showwarning)

        def mutate(document):
            raise AssertionError("损坏未恢复时不应执行变更")

        assert window._apply_book_change(mutate) is False
        assert showwarning.called
        # 文件与备份均未被触碰
        assert store.path.read_text(encoding="utf-8") == "{broken"
        backup = json.loads(store.previous_path.read_text(encoding="utf-8"))
        assert backup["revision"] == 3

    def test_window_recovers_then_applies_edit(self, tmp_path, monkeypatch):
        store = self._prepared_store(tmp_path)
        store.path.write_text("{broken", encoding="utf-8")
        window = GlossaryWindow.__new__(GlossaryWindow)
        window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        window.window = object()
        window.book_store = store
        window._book_document = None
        window._book_loaded = False
        window._dirty = True
        window._scope = SimpleNamespace(get=lambda: "book")
        monkeypatch.setattr("src.ui.glossary_window.messagebox.askyesno", Mock(return_value=True))
        for name in ("showwarning", "showerror", "showinfo"):
            monkeypatch.setattr(f"src.ui.glossary_window.messagebox.{name}", Mock())
        from src.domain.book_glossary import BookAliasRule

        def mutate(document):
            rule = BookAliasRule(source="Bob", target="鲍勃", target_language="zh")
            entity = document.find_entity("e_1")
            assert entity is not None  # 建立在恢复出的文档上，而不是空表
            return window._upsert_book_rule(rule, "other", document=document)

        assert window._apply_book_change(mutate) is True
        saved = store.load()
        assert saved.revision >= 4
        assert {r.source for entity in saved.entities for r in entity.rules} == {"Alice", "Bob"}


# ── 问题 2/5：建议按目标语言保存与重建保留 ──────────────────


def stamped_document(
    *,
    language: str = "zh",
    fingerprint: str = "fp1",
    extractor_version: int = 1,
) -> CandidateDocument:
    pending = TermCandidate(
        id="c_1",
        source="Alice",
        frequency=3,
        suggested_target="艾丽斯",
        category_hint="person",
        ai_confidence="high",
        suggested_entity_id="e_1",
        suggested_reading="AL-ice",
    )
    confirmed = TermCandidate(
        id="c_2",
        source="Bob",
        frequency=2,
        status=CANDIDATE_STATUS_CONFIRMED,
        suggested_target="鲍勃",
        confirmed_languages=("zh",),
    )
    return CandidateDocument(
        source_fingerprint=fingerprint,
        extractor_version=extractor_version,
        suggestion_language=language,
        candidates=(pending, confirmed),
    )


class TestSuggestionLanguageScoping:
    def test_stamped_mismatch_is_not_usable_and_strips_cleanly(self):
        document = stamped_document()
        assert document.suggestions_match_language("zh")
        assert not document.suggestions_match_language("ru")
        stripped = document.without_suggestions()
        assert stripped.suggestion_language == ""
        candidate = stripped.candidates[0]
        assert candidate.suggested_target == ""
        assert candidate.suggested_entity_id == ""
        assert candidate.suggested_reading == ""
        # 状态与人工决定不受影响
        assert stripped.candidates[1].status == CANDIDATE_STATUS_CONFIRMED
        assert stripped.candidates[1].confirmed_languages == ("zh",)

    def test_legacy_documents_without_stamp_stay_usable(self):
        legacy = CandidateDocument(
            candidates=(TermCandidate(id="c_1", source="Alice", suggested_target="艾丽斯"),)
        )
        assert legacy.suggestions_match_language("ru")

    def test_roundtrip_persists_language_and_new_fields(self, tmp_path):
        store = CandidateStore(tmp_path)
        store.save(stamped_document())
        loaded = store.load()
        assert loaded.suggestion_language == "zh"
        pending = loaded.candidates[0]
        assert pending.suggested_entity_id == "e_1"
        assert pending.suggested_reading == "AL-ice"
        assert loaded.candidates[1].confirmed_languages == ("zh",)

    def test_rescan_keeps_completed_suggestions_for_same_fingerprint_and_language(self):
        stored = stamped_document()
        fresh = CandidateDocument(
            source_fingerprint="fp1",
            extractor_version=1,
            suggestion_language="zh",
            candidates=(
                TermCandidate(id="c_1_new", source="Alice", frequency=9),
                TermCandidate(id="c_2_new", source="Bob", frequency=5),
            ),
        )
        merged = stored.merge_rebuild(fresh)
        by_source = {candidate.source: candidate for candidate in merged.candidates}
        alice = by_source["Alice"]
        # 问题 5：同指纹、同版本、同语言重建保留已完成建议
        assert alice.suggested_target == "艾丽斯"
        assert alice.category_hint == "person"
        assert alice.ai_confidence == "high"
        assert alice.suggested_entity_id == "e_1"
        assert alice.suggested_reading == "AL-ice"
        # 人工状态与确认语言保留
        bob = by_source["Bob"]
        assert bob.status == CANDIDATE_STATUS_CONFIRMED
        assert bob.confirmed_languages == ("zh",)

    def test_rescan_invalidates_suggestions_on_language_switch(self):
        stored = stamped_document(language="zh")
        fresh = CandidateDocument(
            source_fingerprint="fp1",
            extractor_version=1,
            suggestion_language="ru",
            candidates=(TermCandidate(id="c_1_new", source="Alice", frequency=9),),
        )
        merged = stored.merge_rebuild(fresh)
        alice = merged.candidates[0]
        # 问题 2：跨语言建议不复用
        assert alice.suggested_target == ""
        assert alice.suggested_entity_id == ""
        assert merged.suggestion_language == "ru"

    def test_rescan_invalidates_suggestions_on_fingerprint_change(self):
        stored = stamped_document()
        fresh = CandidateDocument(
            source_fingerprint="fp2",
            extractor_version=1,
            suggestion_language="zh",
            candidates=(TermCandidate(id="c_1_new", source="Alice", frequency=9),),
        )
        merged = stored.merge_rebuild(fresh)
        assert merged.candidates[0].suggested_target == ""

    def test_store_rebuild_roundtrip_keeps_suggestions(self, tmp_path):
        store = CandidateStore(tmp_path)
        store.save(stamped_document())
        fresh = CandidateDocument(
            source_fingerprint="fp1",
            extractor_version=1,
            suggestion_language="zh",
            candidates=(TermCandidate(id="c_1_new", source="Alice", frequency=9),),
        )
        merged = store.load_preserving_human_state(fresh)
        alice = next(candidate for candidate in merged.candidates if candidate.source == "Alice")
        assert alice.suggested_target == "艾丽斯"
        bob = next(candidate for candidate in merged.candidates if candidate.source == "Bob")
        assert bob.status == CANDIDATE_STATUS_CONFIRMED

    def test_evidence_and_ai_apply_stamp_language(self):
        document = CandidateDocument(
            candidates=(TermCandidate(id="c_1", source="Alice", frequency=2),)
        )
        document = apply_evidence_suggestions(
            document,
            EvidenceSummary(suggestions={"c_1": ("艾丽斯", 2)}, evaluated=("c_1",)),
            target_language="中文",
        )
        assert document.suggestion_language == "zh"

    def test_window_load_ignores_other_language_suggestions(self, tmp_path, monkeypatch):
        store = CandidateStore(tmp_path)
        store.save(stamped_document(language="zh"))
        window = GlossaryWindow.__new__(GlossaryWindow)
        window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        window.window = object()
        window.book_store = None
        window._candidate_store = store
        window._candidate_document = None
        window._candidate_stale_note = ""
        window._default_language = "ru"  # 用户已切到俄语
        window.config_manager = SimpleNamespace(get_app_config=lambda: {"target_language": "俄语"})
        window.book_context_provider = lambda: ([], [], "fp1")
        window._render_candidates = Mock()
        status_label = Mock()
        window.candidate_status_label = status_label
        for name in ("showwarning", "showerror", "showinfo"):
            monkeypatch.setattr(f"src.ui.glossary_window.messagebox.{name}", Mock())

        window.load_candidates()
        document = window._candidate_document
        # 当前投影属于 ru；zh 通道保留，不能被误用作 ru 规则。
        assert document.suggestion_language == "ru"
        assert all(candidate.suggested_target == "" for candidate in document.candidates)
        assert document.project_suggestions_for("zh").candidates[0].suggested_target == "艾丽斯"
        # 文件未被改写（磁盘仍保留 zh 建议，切回中文可恢复）
        assert store.load().suggestion_language == "zh"
        note_text = status_label.config.call_args.kwargs.get("text", "")
        assert "当前语言（ru）" in note_text

    def test_window_confirm_with_cross_language_suggestion_requires_manual_target(
        self, tmp_path, monkeypatch
    ):
        store = CandidateStore(tmp_path)
        window = GlossaryWindow.__new__(GlossaryWindow)
        window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
        window.window = object()
        window.book_store = BookGlossaryStore.for_directory(tmp_path / "book")
        window._book_document = BookGlossaryDocument(book_id="book")
        window._book_loaded = True
        window._candidate_store = store
        window._candidate_document = stamped_document(language="zh")
        window._candidate_stale_note = ""
        window._default_language = "zh"
        window.config_manager = SimpleNamespace(
            get_app_config=lambda: {"target_language": "俄语"}  # 已切到俄语
        )
        window._selected_candidate_ids = lambda: ["c_1", "c_2"]
        window.candidate_target_var = SimpleNamespace(get=lambda: "")
        window._scope = SimpleNamespace(get=lambda: "global")
        window._render_candidates = Mock()
        showwarning = Mock()
        monkeypatch.setattr("src.ui.glossary_window.messagebox.showwarning", showwarning)
        for name in ("showerror", "showinfo"):
            monkeypatch.setattr(f"src.ui.glossary_window.messagebox.{name}", Mock())

        window.confirm_selected_candidates()
        # zh 建议不得被确认为 ru 规则：整组被拦截
        assert showwarning.called
        assert not window.book_store.exists()
        alice = next(c for c in window._candidate_document.candidates if c.id == "c_1")
        assert alice.status == "pending"
        assert alice.confirmed_languages == ()


# ── 问题 3：字段类型错误按批次校验失败处理 ──────────────────


class TestProtocolTypeErrors:
    @pytest.mark.parametrize(
        "field,value",
        [
            ("category", ["person"]),
            ("confidence", ["high"]),
            ("entity_id", ["e_1"]),
            ("category", 3),
            ("confidence", {"level": "high"}),
            ("entity_id", 42),
            ("reading", ["a", "b"]),
        ],
    )
    def test_wrong_field_types_reject_batch_not_crash(self, field, value):
        payload = {
            "suggestions": [
                {"id": "c_1", "category": "person", "suggested_target": "甲", field: value}
            ]
        }
        with pytest.raises(AnalysisValidationError):
            parse_analysis_response(json.dumps(payload), ["c_1"], ["e_1"])

    def test_type_error_batch_fails_and_other_batches_complete(self):
        responses = iter(
            [
                json.dumps(
                    {
                        "suggestions": [
                            {"id": "c_000", "category": ["person"], "suggested_target": "译"}
                        ]
                    }
                ),
                json.dumps(
                    {
                        "suggestions": [
                            {"id": "c_001", "category": "person", "suggested_target": "译1"}
                        ]
                    }
                ),
            ]
        )
        result = run_candidate_analysis(
            (
                TermCandidate(id="c_000", source="甲", frequency=1),
                TermCandidate(id="c_001", source="乙", frequency=1),
            ),
            [],
            request_fn=lambda _prompt: next(responses),
            config=_config(batch_size=1, max_retries=0),
        )
        assert result.failed_batches == [0]
        assert result.completed_batches == 1
        assert [s.candidate_id for s in result.suggestions] == ["c_001"]

    def test_wrong_type_enters_finite_retry_then_fails(self):
        calls = {"count": 0}

        def bad_category(_prompt):
            calls["count"] += 1
            return json.dumps(
                {"suggestions": [{"id": "c_000", "category": ["person"], "suggested_target": "译"}]}
            )

        result = run_candidate_analysis(
            (TermCandidate(id="c_000", source="甲", frequency=1),),
            [],
            request_fn=bad_category,
            config=_config(batch_size=5, max_retries=1),
        )
        assert calls["count"] == 2  # 有限重试被触发（此前 TypeError 直接中止）
        assert result.failed_batches == [0]
        assert "类别" in result.errors[0]


def _config(**kwargs):
    from src.application.candidate_ai_analysis import AnalysisConfig

    return AnalysisConfig(**kwargs)


# ── 问题 4：实体归属与读音建议持久化并在确认时可选 ──────────


class TestEntityAndReadingSuggestions:
    def test_apply_persists_entity_and_reading_with_language_stamp(self):
        from src.application.candidate_ai_analysis import AnalysisSuggestion

        document = CandidateDocument(
            suggestion_language="zh",
            candidates=(TermCandidate(id="c_1", source="Alice", frequency=2),),
        )
        updated = apply_analysis_suggestions(
            document,
            [AnalysisSuggestion("c_1", "person", "艾丽斯", "e_1", "AL-ice", "high")],
            target_language="zh",
        )
        candidate = updated.candidates[0]
        assert candidate.suggested_target == "艾丽斯"
        assert candidate.suggested_entity_id == "e_1"
        assert candidate.suggested_reading == "AL-ice"
        assert updated.suggestion_language == "zh"

    def test_apply_clears_other_language_suggestions_first(self):
        from src.application.candidate_ai_analysis import AnalysisSuggestion

        document = CandidateDocument(
            suggestion_language="zh",
            candidates=(
                TermCandidate(id="c_1", source="Alice", frequency=2, suggested_target="艾丽斯"),
                TermCandidate(id="c_2", source="Bob", frequency=2, suggested_target="鲍勃"),
            ),
        )
        updated = apply_analysis_suggestions(
            document,
            [AnalysisSuggestion("c_1", "person", "Алиса", "NEW", "", "high")],
            target_language="ru",
        )
        by_id = {candidate.id: candidate for candidate in updated.candidates}
        assert by_id["c_1"].suggested_target == "Алиса"
        assert by_id["c_2"].suggested_target == ""  # 旧语言建议被清除，不混合
        assert updated.suggestion_language == "ru"


@pytest.fixture(autouse=True)
def _close_candidate_runtime_handles(monkeypatch):
    monkeypatch._term_test_runtimes = []
    yield
    for runtime in monkeypatch._term_test_runtimes:
        runtime.close()


def confirm_window(tmp_path, monkeypatch, candidate, *, dialog="yes"):
    window = GlossaryWindow.__new__(GlossaryWindow)
    window.feature_availability = FeatureAvailability(FeatureLevel.FULL)
    window.window = object()
    window.book_store = BookGlossaryStore.for_directory(tmp_path / "book")
    window._book_document = BookGlossaryDocument(book_id="book")
    window._book_loaded = True
    window._candidate_store = CandidateStore(tmp_path / "book")
    window._candidate_document = CandidateDocument(
        suggestion_language="zh",
        candidates=(candidate,),
    )
    window._candidate_stale_note = ""
    window._default_language = "zh"
    window.config_manager = SimpleNamespace(get_app_config=lambda: {"target_language": "中文"})
    window._selected_candidate_ids = lambda: [candidate.id]
    # 单选确认使用手工输入框；界面会先用建议译法预填。
    window.candidate_target_var = SimpleNamespace(get=lambda: candidate.suggested_target)
    window._scope = SimpleNamespace(get=lambda: "global")
    window._render_candidates = Mock()
    window.load_candidates = Mock()
    monkeypatch.setattr(
        "src.ui.glossary_window.messagebox.askyesnocancel", Mock(return_value=dialog)
    )
    for name in ("showwarning", "showerror", "showinfo"):
        monkeypatch.setattr(f"src.ui.glossary_window.messagebox.{name}", Mock())
    from dataclasses import replace

    from src.domain.term_candidate import SuggestionState
    from src.infrastructure.book_runtime_store import BookRuntimeStore

    window._candidate_document = replace(
        window._candidate_document,
        candidates=tuple(
            item.with_ai_suggestion(
                "zh",
                SuggestionState(
                    target=item.suggested_target,
                    category=item.category_hint,
                    entity_id=item.suggested_entity_id,
                    reading=item.suggested_reading,
                ),
            )
            for item in window._candidate_document.candidates
        ),
    )
    window._candidate_store.save(window._candidate_document)
    window._candidate_document = window._candidate_store.load()
    runtime = BookRuntimeStore(tmp_path / "book" / "book_runtime.sqlite3")
    monkeypatch._term_test_runtimes.append(runtime)

    def runtime_provider():
        if not window.book_store.exists():
            window.book_store.save(window._book_document)
        return runtime

    window.book_runtime_provider = runtime_provider
    window._all_global_rules = lambda: ()
    return window


class TestConfirmEntityBinding:
    def _entity_document(self) -> BookGlossaryDocument:
        from src.domain.book_glossary import BookAliasRule, BookEntity

        rule = BookAliasRule(source="Alice", target="艾丽斯", target_language="zh")
        return BookGlossaryDocument(
            book_id="book",
            entities=(BookEntity(id="e_1", category="place", label="北境", rules=(rule,)),),
        )

    def test_confirm_binds_to_suggested_entity_with_reading_evidence(self, tmp_path, monkeypatch):
        from src.domain.book_glossary import BookEntity

        existing = BookEntity(
            id="e_9",
            category="person",
            label="艾丽",
            reading_evidence=("旧读音",),
        )
        window = confirm_window(
            tmp_path,
            monkeypatch,
            TermCandidate(
                id="c_1",
                source="Alice",
                frequency=2,
                suggested_target="艾丽",
                suggested_entity_id="e_9",
                suggested_reading="AL-ice",
                category_hint="person",
            ),
            dialog="yes",
        )
        window._book_document = BookGlossaryDocument(book_id="book", entities=(existing,))
        window.confirm_selected_candidates()
        saved = window.book_store.load()
        assert len(saved.entities) == 1
        entity = saved.entities[0]
        # 绑定到建议实体：不新建、不改分类
        assert entity.id == "e_9" and entity.category == "person"
        assert [rule.target for rule in entity.rules] == ["艾丽"]
        # 读音建议进入证据，不写确认读音
        assert "AL-ice" in entity.reading_evidence and "旧读音" in entity.reading_evidence
        assert entity.confirmed_reading is None
        # 候选记录确认语言
        stored = window._candidate_store.load()
        assert stored.candidates[0].confirmed_languages == ("zh",)

    def test_confirm_can_decline_binding_and_group_by_source(self, tmp_path, monkeypatch):
        window = confirm_window(
            tmp_path,
            monkeypatch,
            TermCandidate(
                id="c_1",
                source="Alice",
                frequency=2,
                suggested_target="艾丽",
                suggested_entity_id="NEW",
                suggested_reading="AL-ice",
            ),
            dialog=False,
        )
        window.confirm_selected_candidates()
        saved = window.book_store.load()
        # 否 = 按原文自动归并：不采用 AI 的 NEW/读音建议
        entity = saved.entities[0]
        assert entity.label == "Alice"
        assert entity.reading_evidence == ()
        assert [rule.target for rule in entity.rules] == ["艾丽"]

    def test_confirm_new_entity_marker_creates_entity_with_hint_and_reading(
        self, tmp_path, monkeypatch
    ):
        window = confirm_window(
            tmp_path,
            monkeypatch,
            TermCandidate(
                id="c_1",
                source="Alice",
                frequency=2,
                suggested_target="艾丽",
                suggested_entity_id="NEW",
                suggested_reading="AL-ice",
                category_hint="place",
            ),
            dialog=True,
        )
        window.confirm_selected_candidates()
        saved = window.book_store.load()
        entity = saved.entities[0]
        assert entity.label == "Alice"
        assert entity.category == "place"
        assert entity.reading_evidence == ("AL-ice",)

    def test_confirm_cancel_aborts_before_any_rule(self, tmp_path, monkeypatch):
        window = confirm_window(
            tmp_path,
            monkeypatch,
            TermCandidate(
                id="c_1",
                source="Alice",
                frequency=2,
                suggested_target="艾丽",
                suggested_entity_id="NEW",
            ),
            dialog=None,
        )
        window.confirm_selected_candidates()
        assert not window.book_store.load().confirmed_rules()
        assert all(
            candidate.status == "pending" for candidate in window._candidate_document.candidates
        )

    def test_stale_entity_reference_falls_back_to_source_grouping(self, tmp_path, monkeypatch):
        window = confirm_window(
            tmp_path,
            monkeypatch,
            TermCandidate(
                id="c_1",
                source="Alice",
                frequency=2,
                suggested_target="艾丽",
                suggested_entity_id="e_deleted",
            ),
            dialog="yes",  # 即使误按“是”，引用失效也应安全回退
        )
        window.confirm_selected_candidates()
        saved = window.book_store.load()
        assert saved.entities[0].label == "Alice"


def test_cancel_event_still_typed_ok():
    cancel = threading.Event()
    assert not cancel.is_set()


def test_repeated_recovery_preserves_earlier_quarantined_file(tmp_path):
    store = BookGlossaryStore.for_directory(tmp_path)
    store.path.write_text("first corruption", encoding="utf-8")
    store.recover_from_backup()
    store.path.write_text("second corruption", encoding="utf-8")
    store.recover_from_backup()
    assert store.quarantine_path.read_text(encoding="utf-8") == "first corruption"
    assert any(
        path.read_text(encoding="utf-8") == "second corruption" for path in tmp_path.glob("*.json")
    )


def test_manual_other_language_confirmation_does_not_adopt_stale_entity(tmp_path, monkeypatch):
    from src.domain.book_glossary import BookEntity

    window = confirm_window(
        tmp_path,
        monkeypatch,
        TermCandidate(
            id="c_1", source="Alice", suggested_target="艾丽斯", suggested_entity_id="e_9"
        ),
    )
    window._book_document = BookGlossaryDocument(
        book_id="book", entities=(BookEntity(id="e_9", label="其他实体"),)
    )
    window.config_manager = SimpleNamespace(get_app_config=lambda: {"target_language": "俄语"})
    window.candidate_target_var = SimpleNamespace(get=lambda: "Алиса")
    window.confirm_selected_candidates()
    saved = window.book_store.load()
    assert saved.find_entity("e_9").rules == ()
    assert any(entity.label == "Alice" for entity in saved.entities)
