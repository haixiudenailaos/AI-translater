#!/usr/bin/env python3
"""PERF：翻译表格适配器。

将 ``Treeview`` 的细节收敛到一处，翻译热路径不再调用
``get_children()`` 或逐行 ``item()`` 读取。

详见 ``TEXT_TRANSLATION_STARTUP_PERFORMANCE_REPAIR_PLAN.md`` §7.3。

设计要点：
- 行号到 item ID 使用已维护的稳定列表（``_item_ids``）。
- ``apply_target_updates`` 批量更新，只对变化的行调用 ``Treeview.item()``。
- 搜索/过滤重建 item 顺序时，由调用方同步更新映射。
- 删除或重载文档时增加 generation，旧分块加载回调不得插入新文档。
"""

from __future__ import annotations

from tkinter import ttk
from typing import Callable, Dict, List

# Pass values as Tcl arguments, never interpolate translated text into a script.
# A single Python/Tcl crossing avoids repeatedly yielding to busy background
# workers while applying each row of a concurrently returned batch.
_APPLY_TARGETS = """
set last_item {}
set changed {}
foreach update $updates {
    lassign $update item target
    if {$skip_empty && $target eq ""} {continue}
    set values [$tree item $item -values]
    if {[llength $values] > 2 && [lindex $values 2] ne $target} {
        lset values 2 $target
        $tree item $item -values $values
        lappend changed [list $item [lindex $values 1] $target]
    }
    set last_item $item
}
list $last_item $changed
"""


class TranslationTableAdapter:
    """Treeview 与 TranslationDocument 之间的桥梁。"""

    def __init__(self, treeview) -> None:
        self._treeview = treeview
        self._item_ids: List[str] = []
        self._item_indices: dict[str, int] = {}
        # P2-4：可选的行值缓存引用（由 MainWindow 注入）。
        # 翻译热路径更新译文时同步写入缓存，避免 apply_review_filter
        # 对 5000+ 行逐行调用 ``Treeview.item()``。
        self._row_values_cache: Dict[str, tuple] | None = None
        # 译文实际发生变化时回调（例如字数统计），由调用方自行 debounce。
        self._change_callback: Callable[[], None] | None = None

    def set_row_values_cache(self, cache: Dict[str, tuple] | None) -> None:
        """P2-4：注入行值缓存。``None`` 表示禁用缓存同步。"""
        self._row_values_cache = cache

    def set_change_callback(self, callback: Callable[[], None] | None) -> None:
        """注入值变更回调。``None`` 表示不通知。"""
        self._change_callback = callback

    @property
    def row_count(self) -> int:
        """当前管理的行数。"""
        return len(self._item_ids)

    def reset(self) -> None:
        """清空所有 item ID（重载文档前调用）。"""
        self._item_ids.clear()
        self._item_indices.clear()

    def append_item(self, item_id: str) -> None:
        """追加一个 item ID（分块加载时逐行调用）。"""
        self._item_indices.setdefault(item_id, len(self._item_ids))
        self._item_ids.append(item_id)

    def set_items(self, item_ids: List[str]) -> None:
        """整体替换 item ID 列表。"""
        self.reset()
        for item_id in item_ids:
            self.append_item(item_id)

    def item_id(self, row_index: int) -> str | None:
        """根据行号获取 item ID。越界返回 None。"""
        if 0 <= row_index < len(self._item_ids):
            return self._item_ids[row_index]
        return None

    def find_row_index(self, item_id: str) -> int:
        """根据 item ID 查找文档行号，未找到时返回 -1。"""
        return self._item_indices.get(item_id, -1)

    def apply_target_updates(
        self,
        updates: Dict[int, str],
        *,
        skip_empty: bool = True,
    ) -> str | None:
        """批量更新译文。

        - 只对变化的行调用 ``Treeview.item()`` 写入。
        - ``skip_empty=True`` 时空译文不覆盖已有译文（R2-BUG-009）。
        - 返回最后更新的 item ID（用于滚动定位）。
        - P2-4：同步更新行值缓存（若已注入），保持 apply_review_filter 一致性。
        """
        if isinstance(self._treeview, ttk.Treeview):
            return self._apply_native_updates(updates, skip_empty=skip_empty)
        last_item: str | None = None
        changed = False
        cache = self._row_values_cache
        for row_index, target in updates.items():
            item = self.item_id(row_index)
            if item is None:
                continue
            new_val = target.strip() if target else ""
            if skip_empty and not new_val:
                continue
            values = list(self._treeview.item(item, "values"))
            # values[2] 是译文列
            if len(values) > 2 and values[2] != new_val:
                values[2] = new_val
                self._treeview.item(item, values=values)
                changed = True
                if cache is not None:
                    source = str(values[1]) if len(values) > 1 else ""
                    cache[item] = (source, str(new_val))
            last_item = item
        if changed and self._change_callback is not None:
            self._change_callback()
        return last_item

    def apply_streaming_preview(
        self,
        updates: Dict[int, str],
    ) -> str | None:
        """流式预览更新：空值也写入（实时显示中间状态）。

        与 ``apply_target_updates`` 的区别：流式预览允许空字符串
        覆盖（显示"正在生成"的中间状态），不跳过空值。
        P2-4：同步更新行值缓存（若已注入）。
        """
        if isinstance(self._treeview, ttk.Treeview):
            return self._apply_native_updates(updates, skip_empty=False)
        last_item: str | None = None
        changed = False
        cache = self._row_values_cache
        for row_index, target in updates.items():
            item = self.item_id(row_index)
            if item is None:
                continue
            new_val = target.strip() if target else ""
            values = list(self._treeview.item(item, "values"))
            if len(values) > 2 and values[2] != new_val:
                values[2] = new_val
                self._treeview.item(item, values=values)
                changed = True
                if cache is not None:
                    source = str(values[1]) if len(values) > 1 else ""
                    cache[item] = (source, str(new_val))
            last_item = item
        if changed and self._change_callback is not None:
            self._change_callback()
        return last_item

    def _apply_native_updates(self, updates: Dict[int, str], *, skip_empty: bool) -> str | None:
        prepared = tuple(
            (item, target.strip() if target else "")
            for index, target in updates.items()
            if (item := self.item_id(index)) is not None
        )
        if not prepared:
            return None
        tk = self._treeview.tk
        last_item, changed = tk.splitlist(
            tk.call(
                "apply",
                (("tree", "updates", "skip_empty"), _APPLY_TARGETS),
                self._treeview,
                prepared,
                skip_empty,
            )
        )
        rows = tk.splitlist(changed)
        if self._row_values_cache is not None:
            for row in rows:
                item, source, target = tk.splitlist(row)
                self._row_values_cache[str(item)] = (str(source), str(target))
        if rows and self._change_callback is not None:
            self._change_callback()
        return str(last_item) if last_item else None

    def see(self, row_index: int) -> None:
        """滚动到指定行。"""
        item = self.item_id(row_index)
        if item is not None:
            self._treeview.see(item)

    def see_item(self, item_id: str) -> None:
        """滚动到指定 item ID（兼容旧 API）。"""
        self._treeview.see(item_id)

    def get_target(self, row_index: int) -> str:
        """读取指定行的当前译文。"""
        item = self.item_id(row_index)
        if item is None:
            return ""
        values = self._treeview.item(item, "values")
        return values[2] if len(values) > 2 else ""

    def consistency_check(self, expected_count: int) -> bool:
        """开发期一致性断言：item ID 数量等于模型行数。

        只在测试或诊断模式启用，不在每个流式事件中调用。
        """
        return len(self._item_ids) == expected_count
