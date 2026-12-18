#!/usr/bin/env python3
"""PERF：翻译文档状态模型。

业务状态的唯一真相来源，取代从 ``Treeview`` 反向构造全量数据。
详见 ``TEXT_TRANSLATION_STARTUP_PERFORMANCE_REPAIR_PLAN.md`` §7。

设计要点：
- 不导入 Tkinter，纯 Python 数据结构。
- 只在 Tk 主线程修改，因此行操作不加锁。
- 后台保存只接收不可变 tuple 快照，不持有模型引用。
- 翻译工作线程不直接修改模型，而是发布事件。
- 人工译文默认优先（``manually_edited=True``），不被空响应或旧任务覆盖。
- ``version`` 单调递增，每次修改 +1，用于保存 generation 校验。
- ``snapshot_targets()`` 返回不可变 tuple，后续编辑不改变旧快照。
"""

from __future__ import annotations

import hashlib
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import List, Tuple

from ..domain.glossary import normalize_target_language
from .cell_edit_stack import CellRowState

#: 语言来源：机器翻译 / 人工编辑 / 用户显式标注 / 导入未知。
LANGUAGE_SOURCE_MACHINE = "machine"
LANGUAGE_SOURCE_USER_EDIT = "user_edit"
LANGUAGE_SOURCE_USER_ANNOTATION = "user_annotation"

LegacyRowSnapshot = tuple[str, int, str, str, str, str, bool, int, int]
RowSnapshot = LegacyRowSnapshot | tuple[str, int, str, str, str, str, bool, int, int, int, int]


class MetadataRevisionConflict(RuntimeError):
    """行元数据版本已变化：迟到标注/撤销必须跳过而不是覆盖新值。"""


def derive_row_id(index: int, source: str, chapter_id: str = "") -> str:
    """稳定行身份：同书同索引同原文重开时保持不变（不依赖运行时随机数）。"""
    payload = f"{chapter_id}\x1f{index}\x1f{source}".encode()
    return hashlib.sha256(payload).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class RowSeed:
    """导入/重建时携带的逐行元数据（缺失项保持未知，不猜测）。"""

    row_id: str = ""
    language: str = ""
    language_source: str = ""
    manually_edited: bool = False
    metadata_revision: int = 0
    edit_revision: int = 0
    term_metadata_revision: int = -1
    term_edit_revision: int = -1


@dataclass(slots=True)
class TranslationRow:
    """单行翻译数据。

    - ``source``：原文（导入后不再修改）。
    - ``target``：译文（翻译/编辑时更新）。
    - ``manually_edited``：是否被人工编辑过。人工译文不被空响应覆盖。
    - ``target_language``：该行译文的规范语言；空字符串表示未知。
    - ``row_id``：稳定行身份，用于跨保存/重开的元数据绑定。
    - ``metadata_revision``：元数据（语言/人工标记绑定）版本，阻止迟到写回。
    """

    source: str
    target: str = ""
    manually_edited: bool = False
    # Empty for imported translations; never infer their language from settings.
    target_language: str = ""
    # Source/manual edit generation, including edit → undo (ABA) changes.
    edit_revision: int = 0
    row_id: str = ""
    language_source: str = ""
    metadata_revision: int = 0
    # Program writes invalidate edit receipts without granting another paid attempt.
    # -1 preserves the pre-upgrade slot based on the ordinary revision.
    term_metadata_revision: int = -1
    term_edit_revision: int = -1

    @property
    def term_authorization_revisions(self) -> tuple[int, int]:
        return (
            self.metadata_revision
            if self.term_metadata_revision < 0
            else self.term_metadata_revision,
            self.edit_revision if self.term_edit_revision < 0 else self.term_edit_revision,
        )


class TranslationDocument:
    """翻译文档状态模型。

    所有修改只在 Tk 主线程进行，因此无需为行操作加锁。
    后台保存通过 ``snapshot_targets()`` 获取不可变快照。
    """

    def __init__(self, rows: List[TranslationRow] | None = None) -> None:
        self._rows: List[TranslationRow] = list(rows) if rows else []
        self._row_indices: dict[str, int] = {}
        self._index_rows()
        self._version: int = 0
        self._dirty_indices: set[int] = set()
        self._structure_pending = False
        self._source_snapshot_cache: tuple[str, ...] | None = None

    @property
    def version(self) -> int:
        """文档版本，每次修改 +1。用于保存 generation 校验。"""
        return self._version

    @property
    def row_count(self) -> int:
        """行数。"""
        return len(self._rows)

    @property
    def dirty_indices(self) -> frozenset[int]:
        """自上次保存以来被修改的行索引（只读视图）。"""
        return frozenset(self._dirty_indices)

    @property
    def has_dirty_rows(self) -> bool:
        """是否存在未保存的行。热路径判空，不拷贝 dirty 集合。"""
        return self._structure_pending or bool(self._dirty_indices)

    def row(self, index: int) -> TranslationRow:
        """获取指定行（只读访问）。"""
        return self._rows[index]

    def _index_rows(self) -> None:
        self._row_indices.clear()
        for index, row in enumerate(self._rows):
            self._row_indices.setdefault(row.row_id, index)

    def find_row_index(self, row_id: str) -> int:
        return self._row_indices.get(row_id, -1)

    def mark_metadata_pending(self, indices: Iterable[int]) -> None:
        """外部修改/首次导入只安排变化行，不把正常重开退化为全量保存。"""
        self._dirty_indices.update(index for index in indices if 0 <= index < self.row_count)

    def mark_structure_pending(self) -> None:
        """Freeze a row-count/deletion change even when no surviving row is dirty."""
        self._structure_pending = True

    def source_lines(self) -> List[str]:
        """返回所有原文的列表副本。"""
        return [row.source for row in self._rows]

    def source_snapshot(self) -> tuple[str, ...]:
        """Return a cached immutable source snapshot for translation workers.

        Source text changes far less often than target text. Reusing this tuple
        avoids rescanning and reallocating the whole book for each sparse
        retranslation run while keeping worker input immutable.
        """
        if self._source_snapshot_cache is None:
            self._source_snapshot_cache = tuple(row.source for row in self._rows)
        return self._source_snapshot_cache

    def target_lines(self) -> List[str]:
        """返回所有译文的列表副本。"""
        return [row.target for row in self._rows]

    def replace(
        self,
        source_lines: List[str],
        target_lines: List[str],
        *,
        seeds: Sequence[RowSeed] | None = None,
        chapter_ids: Sequence[str] | None = None,
    ) -> None:
        """整体替换文档内容（导入/重载时调用）。

        - 原文和译文按索引严格对齐，不足的译文补空字符串。
        - ``seeds`` 只恢复能核验的元数据；缺失字段保持未知，不猜语言。
        - 重置 version 为 1（新文档），清空 dirty_indices。
        """
        seed_list = list(seeds or ())
        chapter_list = list(chapter_ids or ())
        rows: list[TranslationRow] = []
        for index, source in enumerate(source_lines):
            seed = seed_list[index] if index < len(seed_list) else RowSeed()
            chapter = chapter_list[index] if index < len(chapter_list) else ""
            rows.append(
                TranslationRow(
                    source=source,
                    target=target_lines[index] if index < len(target_lines) else "",
                    manually_edited=seed.manually_edited,
                    target_language=seed.language,
                    edit_revision=seed.edit_revision,
                    row_id=seed.row_id or derive_row_id(index, source, chapter),
                    language_source=seed.language_source,
                    metadata_revision=seed.metadata_revision,
                    term_metadata_revision=seed.term_metadata_revision,
                    term_edit_revision=seed.term_edit_revision,
                )
            )
        self._rows = rows
        self._source_snapshot_cache = None
        self._index_rows()
        self._version += 1
        self._dirty_indices.clear()
        self._structure_pending = False

    def update_target(
        self,
        index: int,
        value: str,
        *,
        manually_edited: bool = False,
        target_language: str | None = None,
        language_source: str | None = None,
    ) -> bool:
        """更新指定行的译文。

        - 相同值不增加 version（避免无意义 dirty）。
        - ``manually_edited=True`` 标记为人工编辑，不被空响应覆盖。
        - PERF §7.2 D1：人工编辑过的行（``manually_edited=True``）不被
          非人工来源（``manually_edited=False``）的空响应覆盖，避免翻译
          批次返回空字符串时清空用户已确认的译文。
        - P0-4：人工编辑过的行不被任何非人工来源的结果覆盖（包括非空机器结果）。
        - ``target_language=None`` 表示保留该行现有语言；未知仍未知。
        - 返回是否实际发生了修改。
        """
        row = self._rows[index]
        # P0-4：保护人工编辑过的行不被任何非人工来源的结果覆盖
        if row.manually_edited and not manually_edited:
            return False
        authorization = row.term_authorization_revisions
        # §4.4：清空译文同时清语言——空译文不能继续声称属于某个语言。
        clearing = not value.strip()
        new_language = (
            ""
            if clearing
            else (
                row.target_language
                if target_language is None
                else normalize_target_language(target_language)
            )
        )
        new_source = (
            ""
            if clearing
            else (
                language_source
                or (LANGUAGE_SOURCE_USER_EDIT if manually_edited else LANGUAGE_SOURCE_MACHINE)
            )
        )
        language_changed = bool(clearing and row.target_language) or (
            not clearing
            and target_language is not None
            and (
                row.target_language != new_language
                or (bool(new_source) and row.language_source != new_source)
            )
        )
        if row.target == value:
            if language_changed:
                if manually_edited:
                    row.edit_revision += 1
                row.target_language = new_language
                row.language_source = new_source
                row.metadata_revision += 1
                row.manually_edited = row.manually_edited or manually_edited
                row.term_metadata_revision, row.term_edit_revision = (
                    (-1, -1) if manually_edited else authorization
                )
                self._dirty_indices.add(index)
                self._version += 1
                return True
            # 值未变化，但仍可能需要提升人工编辑标记
            if manually_edited and not row.manually_edited:
                row.edit_revision += 1
                row.manually_edited = True
                row.term_metadata_revision = row.term_edit_revision = -1
                self._dirty_indices.add(index)
                self._version += 1
                return True
            return False
        if manually_edited:
            row.edit_revision += 1
        row.target = value
        source_changed = (clearing and bool(row.language_source)) or (
            not clearing
            and target_language is not None
            and bool(new_source)
            and row.language_source != new_source
        )
        metadata_changed = row.target_language != new_language or source_changed
        row.target_language = new_language
        if target_language is not None and new_source:
            row.language_source = new_source
        elif clearing:
            row.language_source = ""
        if metadata_changed:
            # §4.4：语言/来源随文本一起变化也要提升元数据版本，迟到结果才能
            # 被拒绝，不能只在“文本相同、仅语言变化”时递增。
            row.metadata_revision += 1
        row.manually_edited = row.manually_edited or manually_edited
        row.term_metadata_revision, row.term_edit_revision = (
            (-1, -1) if manually_edited else authorization
        )
        self._dirty_indices.add(index)
        self._version += 1
        return True

    def update_term_translation(self, index: int, value: str, *, target_language: str) -> bool:
        """Commit an API term repair with a fresh edit receipt for conditional undo."""
        changed = self.update_target(index, value, target_language=target_language)
        if changed:
            self._rows[index].edit_revision += 1
        return changed

    def apply_term_target(self, index: int, value: str) -> bool:
        """Authorised term/group writes invalidate older edit receipts, retaining protection."""
        row = self._rows[index]
        if row.target == value:
            return False
        manual = row.manually_edited
        authorization = row.term_authorization_revisions
        changed = self.update_target(index, value, manually_edited=manual)
        if changed and not manual:
            row.edit_revision += 1
        if changed:
            row.term_metadata_revision, row.term_edit_revision = authorization
        return changed

    def annotate_target_language(
        self,
        index: int,
        language: str,
        *,
        source: str = LANGUAGE_SOURCE_USER_ANNOTATION,
        expected_metadata_revision: int | None = None,
        overwrite: bool = False,
    ) -> bool:
        """显式标注译文语言（§5.6）。

        只改元数据：不调用 API、不学习词条、不修改正文与人工保护。空译文
        跳过；默认只标注未知行，覆盖已知语言须显式 ``overwrite=True``。
        返回是否实际写入。
        """
        row = self._rows[index]
        if (
            expected_metadata_revision is not None
            and row.metadata_revision != expected_metadata_revision
        ):
            raise MetadataRevisionConflict(f"第 {index + 1} 行元数据版本已变化，已跳过标注。")
        if not row.target.strip():
            return False
        if row.target_language and not overwrite:
            return False
        normalized = normalize_target_language(language)
        if not normalized:
            return False
        if row.target_language == normalized and row.language_source == source:
            return False
        authorization = row.term_authorization_revisions
        row.target_language = normalized
        row.language_source = source
        row.metadata_revision += 1
        row.term_metadata_revision, row.term_edit_revision = authorization
        self._dirty_indices.add(index)
        self._version += 1
        return True

    def restore_language(
        self,
        index: int,
        language: str,
        language_source: str,
        *,
        expected_metadata_revision: int,
    ) -> bool:
        """撤销/重做标注：仅当元数据版本仍匹配时写回，版本继续递增。"""
        row = self._rows[index]
        if row.metadata_revision != expected_metadata_revision:
            return False
        authorization = row.term_authorization_revisions
        row.target_language = normalize_target_language(language) if language else ""
        row.language_source = language_source
        row.metadata_revision += 1
        row.term_metadata_revision, row.term_edit_revision = authorization
        self._dirty_indices.add(index)
        self._version += 1
        return True

    def restore_cell_state(
        self, index: int, state: CellRowState, *, edit_revision: int, metadata_revision: int
    ) -> bool:
        """条件恢复单元格编辑的完整行语义，版本始终递增以防止 ABA。"""
        row = self._rows[index]
        if row.edit_revision != edit_revision or row.metadata_revision != metadata_revision:
            return False
        authorization = row.term_authorization_revisions
        source_changed = row.source != state.source
        row.source, row.target = state.source, state.target
        if source_changed:
            self._source_snapshot_cache = None
        row.target_language, row.language_source = state.language, state.language_source
        row.manually_edited = state.manual
        row.edit_revision += 1
        row.metadata_revision += 1
        row.term_metadata_revision, row.term_edit_revision = (
            state.term_metadata_revision if state.term_metadata_revision >= 0 else authorization[0],
            state.term_edit_revision if state.term_edit_revision >= 0 else authorization[1],
        )
        self._dirty_indices.add(index)
        self._version += 1
        return True

    def update_source(self, index: int, value: str) -> bool:
        """更新指定行的原文（人工编辑原文列时调用）。

        计划约定原文导入后不再修改，但 UI 允许编辑原文列，
        此方法保持模型与视图一致。相同值不增加 version。
        原文变化主动使语言/对齐元数据失效（§4.4），撤销只能按摘要条件恢复。
        """
        row = self._rows[index]
        if row.source == value:
            return False
        row.source = value
        self._source_snapshot_cache = None
        row.edit_revision += 1
        row.target_language = ""
        row.language_source = ""
        row.metadata_revision += 1
        row.term_metadata_revision = row.term_edit_revision = -1
        self._dirty_indices.add(index)
        self._version += 1
        return True

    def metadata_snapshot(self, indices: Iterable[int] | None = None) -> tuple[RowSnapshot, ...]:
        """不可变逐行元数据快照：(row_id, index, source, target, language, ...)."""
        selected = range(len(self._rows)) if indices is None else sorted(set(indices))
        result: list[RowSnapshot] = []
        for index in selected:
            if 0 <= index < len(self._rows):
                row = self._rows[index]
                result.append(
                    (
                        row.row_id,
                        index,
                        row.source,
                        row.target,
                        row.target_language,
                        row.language_source,
                        row.manually_edited,
                        row.metadata_revision,
                        row.edit_revision,
                        row.term_metadata_revision,
                        row.term_edit_revision,
                    )
                )
        return tuple(result)

    def row_id(self, index: int) -> str:
        return self._rows[index].row_id

    def row_seed(self, index: int) -> RowSeed:
        row = self._rows[index]
        return RowSeed(
            row_id=row.row_id,
            language=row.target_language,
            language_source=row.language_source,
            manually_edited=row.manually_edited,
            metadata_revision=row.metadata_revision,
            edit_revision=row.edit_revision,
            term_metadata_revision=row.term_metadata_revision,
            term_edit_revision=row.term_edit_revision,
        )

    def clear_dirty(self) -> None:
        """保存成功后清除 dirty 标记。不增加 version。"""
        self._dirty_indices.clear()
        self._structure_pending = False

    def mark_dirty(self, index: int) -> None:
        """显式标记某行为脏（例如撤销/重做后）。不增加 version。"""
        self._dirty_indices.add(index)

    def snapshot_targets(self) -> Tuple[int, Tuple[str, ...]]:
        """返回 ``(version, targets_tuple)`` 不可变快照。

        后台保存线程持有此快照，后续编辑不改变快照内容。
        """
        return self._version, tuple(row.target for row in self._rows)

    def is_manually_edited(self, index: int) -> bool:
        """指定行是否被人工编辑过。"""
        return self._rows[index].manually_edited

    def clear_manual_flag(self, index: int) -> None:
        """P0-4：清除指定行的人工编辑标记。

        重译场景必须显式调用此方法，否则旧 generation 的机器结果
        （包括非空结果）会被 ``update_target`` 拒绝写入人工编辑过的行。
        清除标记后，后续 ``update_target`` 可正常覆盖该行译文。

        注意：此方法不修改 ``target`` 值，也不增加 ``version``，
        仅重置 ``manually_edited`` 标记。
        """
        self._rows[index].manually_edited = False

    def find_missing_indices(self) -> List[int]:
        """查找原文非空但译文为空的行索引（用于查漏/续翻）。"""
        return [
            index
            for index, row in enumerate(self._rows)
            if row.source.strip() and not row.target.strip()
        ]

    def find_pending_indices(self) -> List[int]:
        """查找需要翻译的行（原文非空且译文为空）。"""
        return self.find_missing_indices()
