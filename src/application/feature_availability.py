#!/usr/bin/env python3
"""发行能力值（术语一致性总体方案 §1、§9.1）。

``FeatureAvailability`` 是构建时/依赖注入的**不可变发行能力**，不是第二份
用户模式。本书是否启用术语一致性只由 ``book_glossary.json`` 的
``consistency.enabled`` 决定；本文件只回答“这一版程序允许暴露到哪一层能力”。

阶段门禁：

* ``off``：不显示任何增强入口，也不启动协调器/API。
* ``storage_preview``：阶段一，仅“存储测试入口，自动修复未开放”。
* ``translation_repair``：阶段二通过后，允许翻译注入与机器行补修。
* ``full``：阶段三通过后，允许人工学习、候选采用与组撤销。
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from enum import Enum


class FeatureLevel(str, Enum):
    """术语一致性发行能力级别（由低到高）。"""

    OFF = "off"
    STORAGE_PREVIEW = "storage_preview"
    TRANSLATION_REPAIR = "translation_repair"
    FULL = "full"

    @property
    def rank(self) -> int:
        return _LEVEL_ORDER.index(self)


_LEVEL_ORDER: tuple[FeatureLevel, ...] = (
    FeatureLevel.OFF,
    FeatureLevel.STORAGE_PREVIEW,
    FeatureLevel.TRANSLATION_REPAIR,
    FeatureLevel.FULL,
)


@dataclass(frozen=True, slots=True)
class FeatureAvailability:
    """不可变发行能力集合；默认全部关闭。"""

    term_consistency: FeatureLevel = FeatureLevel.OFF

    def at_least(self, level: FeatureLevel) -> bool:
        return self.term_consistency.rank >= level.rank

    @property
    def term_consistency_visible(self) -> bool:
        """控件/菜单是否可见（off 时完全不出现）。"""
        return self.at_least(FeatureLevel.STORAGE_PREVIEW)

    @property
    def allows_translation_repair(self) -> bool:
        """是否允许翻译注入、机器行补修与付费请求。"""
        return self.at_least(FeatureLevel.TRANSLATION_REPAIR)

    @property
    def allows_manual_learning(self) -> bool:
        """是否允许人工学习、候选采用与组撤销。"""
        return self.at_least(FeatureLevel.FULL)

    @property
    def preview_notice(self) -> str:
        """阶段一预览态下的固定提示文案。"""
        if self.term_consistency is FeatureLevel.STORAGE_PREVIEW:
            return "存储测试入口，自动修复未开放"
        return ""

    def with_level(self, level: FeatureLevel) -> FeatureAvailability:
        return replace(self, term_consistency=level)


#: 构建默认值：默认 ``off``，正式构建由 ``main.py`` 显式注入已验收级别；
#: 测试/开发可显式注入更低级别，不存在环境变量或用户配置入口。
DEFAULT_FEATURE_AVAILABILITY = FeatureAvailability(term_consistency=FeatureLevel.OFF)

_default_availability: FeatureAvailability = DEFAULT_FEATURE_AVAILABILITY


def get_default_feature_availability() -> FeatureAvailability:
    """返回当前进程注入的发行能力（未注入时为 off）。"""
    return _default_availability


def configure_default_feature_availability(availability: FeatureAvailability) -> None:
    """测试/构建入口显式注入发行能力；不接受环境变量或用户配置。"""
    global _default_availability
    _default_availability = availability


__all__ = [
    "DEFAULT_FEATURE_AVAILABILITY",
    "FeatureAvailability",
    "FeatureLevel",
    "configure_default_feature_availability",
    "get_default_feature_availability",
]
