#!/usr/bin/env python3
"""Single, idempotent compatibility migration entry (review §7.4, spec A5).

This module keeps deprecated fields readable but stops consuming their old
meaning.  It never deletes keys, never derives budgets from legacy values, and
never writes to disk: it returns a new in-memory mapping.  ``ConfigManager`` is
the only orchestrator that applies it to api/app/preset documents.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

TRANSLATION_RUNTIME_MIGRATION_VERSION = 1
TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY = "translation_runtime_migration_version"

#: Deprecated thinking switch: read for compatibility, must not bypass the
#: mandatory "disable thinking when supported" rule.
DEPRECATED_DISABLE_THINKING_KEY = "disable_thinking"
#: Deprecated budget keys: neither participates in U/M/E.
DEPRECATED_LONG_CONTEXT_BUDGET_KEYS: tuple[str, ...] = (
    "long_context_input_tokens",
    "long_context_output_tokens",
)

_SUPPORTED_KINDS = frozenset({"api", "app", "preset"})


@dataclass(frozen=True, slots=True)
class ConfigMigrationResult:
    """Result of the pure compatibility migration."""

    config: dict[str, object]
    changed: bool
    from_version: int
    to_version: int
    warnings: tuple[str, ...]


def _coerce_version(value: object) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        return 0
    return max(0, value)


def migrate_translation_runtime_config(
    config: Mapping[str, object], *, kind: str
) -> ConfigMigrationResult:
    """Return an idempotent in-memory copy with the migration marker set.

    Older/unknown fields are preserved verbatim.  A document that already
    carries a *newer* migration version is returned unchanged and is never
    downgraded.  ``kind`` must be ``api``, ``app`` or ``preset``.
    """
    if kind not in _SUPPORTED_KINDS:
        raise ValueError(f"未知的配置迁移类型: {kind!r}")

    copied: dict[str, object] = dict(config)
    current_version = _coerce_version(copied.get(TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY))
    warnings: list[str] = []

    if kind in {"api", "preset"} and DEPRECATED_DISABLE_THINKING_KEY in copied:
        warnings.append(
            "旧字段 disable_thinking 仅兼容读取；支持关闭思考的服务仍会显式关闭，"
            "该字段不能绕过关闭要求。"
        )
    if kind == "app":
        for key in DEPRECATED_LONG_CONTEXT_BUDGET_KEYS:
            if key in copied:
                warnings.append(
                    f"旧字段 {key} 已停用，不参与用户总预算或模型容量计算；"
                    "本次迁移不会删除或改写它。"
                )
        nested = copied.get("long_context")
        if isinstance(nested, Mapping):
            for key in DEPRECATED_LONG_CONTEXT_BUDGET_KEYS:
                if key in nested:
                    warnings.append(
                        f"旧字段 long_context.{key} 已停用，不参与预算计算；"
                        "本次迁移不会删除或改写它。"
                    )

    if current_version > TRANSLATION_RUNTIME_MIGRATION_VERSION:
        return ConfigMigrationResult(
            config=copied,
            changed=False,
            from_version=current_version,
            to_version=current_version,
            warnings=tuple(warnings),
        )

    if current_version == TRANSLATION_RUNTIME_MIGRATION_VERSION:
        return ConfigMigrationResult(
            config=copied,
            changed=False,
            from_version=current_version,
            to_version=current_version,
            warnings=tuple(warnings),
        )

    copied[TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY] = TRANSLATION_RUNTIME_MIGRATION_VERSION
    return ConfigMigrationResult(
        config=copied,
        changed=True,
        from_version=current_version,
        to_version=TRANSLATION_RUNTIME_MIGRATION_VERSION,
        warnings=tuple(warnings),
    )


__all__ = [
    "DEPRECATED_DISABLE_THINKING_KEY",
    "DEPRECATED_LONG_CONTEXT_BUDGET_KEYS",
    "TRANSLATION_RUNTIME_MIGRATION_VERSION",
    "TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY",
    "ConfigMigrationResult",
    "migrate_translation_runtime_config",
]
