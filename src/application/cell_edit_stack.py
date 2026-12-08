#!/usr/bin/env python3
"""稳定单元格编辑命令（总体方案 §6.3；阶段二 §3）。

普通 Ctrl+Z/Y 只操作单元格，不学习、不扩散、不清费用凭证。为避免“行已变化
却用旧文本恢复”，命令记录的是**稳定身份**而不是只有四元组：

* ``row_id``：撤销前核对同一行；
* ``old_value/new_value``：撤销前核对当前译文仍等于本次写入值；
* ``metadata_revision``：语言元数据版本，冲突时保留现状并提示；
* ``group_id``：阶段三把一次人工改词扩散组关联到原编辑命令，组撤销只吸收
  真正被接管的命令。
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass, field, replace
from typing import TYPE_CHECKING, Literal

EditSource = Literal[
    "user_edit", "cell_undo", "cell_redo", "group_undo", "group_redo", "auto_patch"
]

if TYPE_CHECKING:
    from .translation_document import TranslationRow

COLUMN_SOURCE = 1
COLUMN_TARGET = 2


@dataclass(frozen=True, slots=True)
class CellRowState:
    source: str
    target: str
    language: str
    language_source: str
    manual: bool
    term_metadata_revision: int = -1
    term_edit_revision: int = -1

    @classmethod
    def capture(cls, row: TranslationRow) -> CellRowState:
        return cls(
            row.source,
            row.target,
            row.target_language,
            row.language_source,
            row.manually_edited,
            *row.term_authorization_revisions,
        )


@dataclass(frozen=True, slots=True)
class CellEditCommand:
    """一次人工单元格编辑的稳定凭证。"""

    row_id: str
    column: int
    old_value: str
    new_value: str
    metadata_revision: int = 0
    group_id: str = ""
    edit_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    edit_revision: int = -1
    before_state: CellRowState | None = None
    after_state: CellRowState | None = None
    before_revisions: tuple[int, int] | None = None
    after_revisions: tuple[int, int] | None = None
    source: EditSource = "user_edit"

    @property
    def is_target(self) -> bool:
        return self.column == COLUMN_TARGET

    def with_group(self, group_id: str) -> CellEditCommand:
        return replace(self, group_id=group_id)

    def matches_values(self, old_value: str, new_value: str) -> bool:
        return self.old_value == old_value and self.new_value == new_value


__all__ = [
    "COLUMN_SOURCE",
    "COLUMN_TARGET",
    "CellEditCommand",
]
