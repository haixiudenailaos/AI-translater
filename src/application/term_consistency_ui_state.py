"""术语状态与待处理分页：纯数据，界面只负责显示及显式操作。"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import islice

from ..domain.book_consistency import ConsistencyState
from .term_consistency import TermConsistencyPlan

LABELS = {
    "disabled": "已关闭",
    "ready": "已启用，待翻译",
    "no_rules": "已启用，暂无可用规则",
    "translating": "翻译中保持一致",
    "checking": "译后检查中",
    "patching": "本地修补中",
    "retranslating": "重译中",
    "synced": "已同步",
    "partial": "部分待处理",
    "stopped": "已停止，待处理项保留",
}


@dataclass(frozen=True, slots=True)
class TermConsistencyUiState:
    phase: str = "disabled"
    detail: str = ""

    @property
    def text(self) -> str:
        return LABELS.get(self.phase, LABELS["partial"]) + (
            f"：{self.detail}" if self.detail else ""
        )


def pause_detail(state: ConsistencyState) -> str:
    detail = state.pause_reason
    if state.capacity_paused:
        notice = "只作免费检查，自动修复已暂停；容量降到256 MiB以下后需显式继续"
        detail = f"{notice}。{detail}" if detail else notice
    return detail


def pending_page(plan: TermConsistencyPlan, *, offset: int = 0, limit: int = 200):
    """分类逐项分页；不把十万行待办一次性插入 Tk。"""
    return tuple(islice(iter_pending_items(plan), max(0, offset), max(0, offset) + max(0, limit)))


def iter_pending_items(plan: TermConsistencyPlan):
    for patch in plan.patches:
        yield patch.index, "本地待修补", f"{patch.old_fragment} → {patch.new_fragment}"
    for patch in plan.manual_patch_proposals:
        yield patch.index, "待应用", f"{patch.old_fragment} → {patch.new_fragment}"
    for index in plan.retranslation_indices:
        yield index, "需重译", "机器译文明确违规；显式确认后调用 API"
    for item in plan.review_items:
        yield item.index, "待核", item.reason
    detailed = {item.index for item in plan.review_items}
    for index in plan.manual_pending_indices:
        if index not in detailed:
            yield index, "人工待确认", "人工行需要确认后才可修补"
    for index in plan.review_pending_indices:
        if index not in detailed:
            yield index, "待核/失败", "历史证据不足或已尝试；可选中后显式重试"
    for index in plan.language_unknown_indices:
        yield index, "语言未知", "先显式标注语言，再检查或确认术语"
    for index in plan.exception_indices:
        yield index, "用户例外", "保留此处译法"
    for index in plan.protected_indices:
        yield index, "仅向后生效", "历史译文受保护"
    for index in plan.history_unknown_indices:
        if index not in detailed:
            yield index, "历史待核", "历史检查未完成；免费刷新可继续检查"
