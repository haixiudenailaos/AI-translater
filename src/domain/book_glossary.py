#!/usr/bin/env python3
"""Book-scoped entity glossary (entity glossary plan §5, iteration 1).

A book glossary document stores human-confirmed entities and their per-target
language alias rules.  Unlike the flat global glossary, entries are grouped by
entity, carry a confirmation status and an execution revision.

Invariants enforced here (§5):

* One **active** binding per (NFC source alias, normalized target language)
  across the whole document.  The same alias may keep separate translations for
  different target languages.
* ``source_language`` is optional metadata; a book may mix languages.
* Readings stay as book evidence; ``confirmed_reading`` may be ``None``.
* Unconfirmed (``pending``) rules are stored but never injected.
* Notes never participate in the execution digest.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import cast
from unicodedata import normalize

from .book_consistency import ConsistencyState
from .glossary import GlossaryRule, TargetMatchMode, normalize_target_language

#: 读 1/2，写 2（总体方案 §4.5）。
BOOK_GLOSSARY_SCHEMA_VERSION = 2
_SUPPORTED_SCHEMA_VERSIONS = frozenset({1, 2})


class UnsupportedBookGlossaryVersion(ValueError):
    """文件版本比本程序更新：只读/拒绝写入，不套用损坏恢复流程。"""

    def __init__(self, version: object) -> None:
        self.version = version
        super().__init__(f"本书术语表 schema_version 高于本程序支持范围：{version!r}")


#: Rule lifecycle.  Only ``confirmed`` rules are injected into prompts; the
#: matching side keeps the closed loop traceable to human confirmation.
RULE_STATUS_CONFIRMED = "confirmed"
RULE_STATUS_PENDING = "pending"
_VALID_RULE_STATUSES = frozenset({RULE_STATUS_CONFIRMED, RULE_STATUS_PENDING})

#: Entity categories accepted by the MVP UI.  Unknown values are preserved as
#:-is so future versions stay forward compatible.
ENTITY_CATEGORIES = ("person", "place", "organization", "term", "other")


def _strings(value: object) -> list[str] | None:
    """Narrow a JSON array of strings; None means invalid."""
    if not isinstance(value, list):
        return None
    items = cast("list[object]", value)
    if not all(isinstance(item, str) for item in items):
        return None
    return [str(item) for item in items]


def _raw_list(value: object) -> list[object] | None:
    if not isinstance(value, list):
        return None
    return cast("list[object]", value)


def _optional_str(value: object) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError("字段必须是字符串")
    return value


def _as_mapping(item: object) -> Mapping[str, object]:
    """Each list element is validated by the target ``from_mapping``."""
    return cast("Mapping[str, object]", item)


@dataclass(frozen=True)
class BookAliasRule:
    """One alias binding of an entity; ``status`` gates prompt injection."""

    source: str
    target: str
    target_language: str
    target_match_mode: TargetMatchMode = TargetMatchMode.AUTO
    target_variants: tuple[str, ...] = ()
    status: str = RULE_STATUS_CONFIRMED
    #: 规则来源/人工修订标记（不进入执行摘要，也不参与注入）。
    origin: str = "legacy"
    candidate_id: str = ""
    operation_id: str = ""
    value_digest: str = ""
    #: 本次明确被替换的旧主译法/旧变体，用于定位旧正文。
    retired_targets: tuple[str, ...] = ()
    #: Independent write receipt; provenance operation_id is intentionally retained.
    write_id: str = ""

    @property
    def key(self) -> tuple[str, str]:
        return normalize("NFC", self.source), normalize_target_language(self.target_language)

    @property
    def confirmed(self) -> bool:
        return self.status == RULE_STATUS_CONFIRMED

    def to_glossary_rule(self) -> GlossaryRule:
        """View as the shared flat rule used by matcher/prompt/quality code."""
        return GlossaryRule(
            source=self.source,
            target=self.target,
            target_language=self.target_language,
            target_match_mode=self.target_match_mode,
            target_variants=self.target_variants,
        )

    def to_dict(self) -> dict[str, object]:
        return {
            "source": self.source,
            "target": self.target,
            "target_language": self.target_language,
            "target_match_mode": self.target_match_mode.value,
            "target_variants": list(self.target_variants),
            "status": self.status,
            "origin": self.origin,
            "candidate_id": self.candidate_id,
            "operation_id": self.operation_id,
            "value_digest": self.value_digest,
            "retired_targets": list(self.retired_targets),
            "write_id": self.write_id,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> BookAliasRule:
        base = GlossaryRule.from_mapping(
            {
                "source": data.get("source"),
                "target": data.get("target"),
                "target_language": data.get("target_language", ""),
                "target_match_mode": data.get("target_match_mode", "auto"),
                "target_variants": data.get("target_variants", []),
            }
        )
        status = data.get("status", RULE_STATUS_CONFIRMED)
        if status not in _VALID_RULE_STATUSES:
            raise ValueError(f"术语规则状态无效：{status!r}")
        origin = data.get("origin", "legacy")
        if not isinstance(origin, str):
            raise ValueError("规则来源无效")
        retired = _strings(data.get("retired_targets", []))
        if retired is None:
            raise ValueError("弃用译法必须是字符串列表")
        return cls(
            source=base.source,
            target=base.target,
            target_language=base.target_language,
            target_match_mode=base.target_match_mode,
            target_variants=base.target_variants,
            status=str(status),
            origin=origin,
            candidate_id=_optional_str(data.get("candidate_id")),
            operation_id=_optional_str(data.get("operation_id")),
            value_digest=_optional_str(data.get("value_digest")),
            retired_targets=tuple(retired),
            write_id=_optional_str(data.get("write_id")),
        )


@dataclass(frozen=True)
class BookEntity:
    """An entity aggregate with independent alias rules (§5).

    Aliases keep their own translations; confirming an entity never forces one
    shared spelling onto every alias.
    """

    id: str
    category: str = "other"
    label: str = ""
    source_language: str = ""
    reading_evidence: tuple[str, ...] = ()
    confirmed_reading: str | None = None
    rules: tuple[BookAliasRule, ...] = ()
    execution_revision: int = 1
    note: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "category": self.category,
            "label": self.label,
            "source_language": self.source_language,
            "reading_evidence": list(self.reading_evidence),
            "confirmed_reading": self.confirmed_reading,
            "rules": [rule.to_dict() for rule in self.rules],
            "execution_revision": self.execution_revision,
            "note": self.note,
        }

    @classmethod
    def from_mapping(cls, data: Mapping[str, object]) -> BookEntity:
        entity_id = data.get("id")
        if not isinstance(entity_id, str) or not entity_id.strip():
            raise ValueError("实体缺少有效 id")
        category = data.get("category", "other")
        if not isinstance(category, str) or not category.strip():
            raise ValueError("实体分类无效")
        label = data.get("label", "")
        if not isinstance(label, str):
            raise ValueError("实体名称无效")
        source_language = data.get("source_language", "")
        if not isinstance(source_language, str):
            raise ValueError("实体源语言无效")
        evidence = _strings(data.get("reading_evidence", []))
        if evidence is None:
            raise ValueError("读音证据必须是字符串列表")
        reading = data.get("confirmed_reading")
        if reading is not None and not isinstance(reading, str):
            raise ValueError("确认读音必须是字符串或 null")
        note = data.get("note", "")
        if not isinstance(note, str):
            raise ValueError("实体备注无效")
        raw_rules = _raw_list(data.get("rules", []))
        if raw_rules is None:
            raise ValueError("实体规则列表无效")
        rules = tuple(BookAliasRule.from_mapping(_as_mapping(item)) for item in raw_rules)
        revision = data.get("execution_revision", 1)
        if isinstance(revision, bool) or not isinstance(revision, int | float) or revision < 1:
            raise ValueError("执行版本必须是 >=1 的整数")
        return cls(
            id=entity_id.strip(),
            category=category.strip(),
            label=label.strip(),
            source_language=source_language.strip(),
            reading_evidence=tuple(evidence),
            confirmed_reading=reading,
            rules=rules,
            execution_revision=int(revision),
            note=note,
        )

    def bump_execution_revision(self) -> BookEntity:
        return replace(self, execution_revision=self.execution_revision + 1)


@dataclass(frozen=True)
class BookGlossaryDocument:
    """Immutable book glossary document; stores mutate via ``with_entities``."""

    book_id: str = ""
    revision: int = 0
    entities: tuple[BookEntity, ...] = ()
    schema_version: int = BOOK_GLOSSARY_SCHEMA_VERSION
    #: 唯一模式/权限/待办来源（§4.3）；不是可编辑规则的一部分。
    consistency: ConsistencyState = field(default_factory=ConsistencyState)
    #: Diagnostics only; never part of the execution digest.
    migration_warnings: tuple[str, ...] = field(default=())
    #: Completed full-book AI scans, keyed by target language (including empty results).
    automatic_glossary_scans: tuple[tuple[str, str], ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "book_id": self.book_id,
            "revision": self.revision,
            "entities": [entity.to_dict() for entity in self.entities],
            "consistency": self.consistency.to_dict(),
            # 诊断信息：副本/升级提示跨保存与状态提交保留，直到用户看到为止。
            "migration_warnings": list(self.migration_warnings),
            "automatic_glossary_scans": dict(self.automatic_glossary_scans),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> BookGlossaryDocument:
        raw_version = data.get("schema_version", BOOK_GLOSSARY_SCHEMA_VERSION)
        if isinstance(raw_version, bool) or not isinstance(raw_version, int | float):
            raise ValueError(f"本书术语表 schema_version 无效：{raw_version!r}")
        version = int(raw_version)
        if version not in _SUPPORTED_SCHEMA_VERSIONS:
            if version > BOOK_GLOSSARY_SCHEMA_VERSION:
                raise UnsupportedBookGlossaryVersion(version)
            raise ValueError(f"本书术语表 schema_version 不受支持：{version!r}")
        book_id = data.get("book_id", "")
        if not isinstance(book_id, str):
            raise ValueError("book_id 无效")
        revision = data.get("revision", 0)
        if isinstance(revision, bool) or not isinstance(revision, int | float) or revision < 0:
            raise ValueError("revision 必须是 >=0 的整数")
        raw_entities = _raw_list(data.get("entities", []))
        if raw_entities is None:
            raise ValueError("实体列表无效")
        entities = tuple(BookEntity.from_mapping(_as_mapping(item)) for item in raw_entities)
        consistency_data = data.get("consistency")
        if consistency_data is not None and not isinstance(consistency_data, Mapping):
            raise ValueError("consistency 必须是对象")
        consistency = ConsistencyState.from_dict(
            cast("Mapping[str, object] | None", consistency_data)
        )
        warnings: tuple[str, ...] = ()
        if version == 1:
            warnings = ("本书术语表已从 schema 1 升级为 schema 2；增强模式默认关闭。",)
        raw_warnings = data.get("migration_warnings")
        if isinstance(raw_warnings, list):
            warnings = (
                *warnings,
                *dict.fromkeys(str(item) for item in cast(list[object], raw_warnings) if str(item)),
            )
        raw_scans = data.get("automatic_glossary_scans", {})
        if not isinstance(raw_scans, Mapping):
            raise ValueError("automatic_glossary_scans 必须是对象")
        scans: list[tuple[str, str]] = []
        for language, fingerprint in cast(Mapping[object, object], raw_scans).items():
            if not isinstance(language, str) or not isinstance(fingerprint, str):
                raise ValueError("自动术语识别记录无效")
            scans.append((language, fingerprint))
        document = cls(
            book_id=book_id,
            revision=int(revision),
            entities=entities,
            schema_version=BOOK_GLOSSARY_SCHEMA_VERSION,
            consistency=consistency,
            migration_warnings=warnings,
            automatic_glossary_scans=tuple(scans),
        )
        document.validate_unique_bindings()
        return document

    def validate_unique_bindings(self) -> None:
        """Reject duplicate bindings, including conflicts inside one entity (§5)."""
        seen: dict[tuple[str, str], str] = {}
        entity_ids: set[str] = set()
        for entity in self.entities:
            if entity.id in entity_ids:
                raise ValueError(f"实体 ID 重复：{entity.id}")
            entity_ids.add(entity.id)
            for rule in entity.rules:
                owner = seen.get(rule.key)
                if owner is not None:
                    raise ValueError(
                        f"原文“{rule.source}”在目标语言“{rule.target_language}”"
                        f"已被实体 {owner} 绑定，实体 {entity.id} 不能重复绑定"
                    )
                if owner is None:
                    seen[rule.key] = entity.id

    def confirmed_rules(self) -> tuple[GlossaryRule, ...]:
        """Confirmed bindings flattened for matcher/prompt/quality consumers."""
        return tuple(
            rule.to_glossary_rule()
            for entity in self.entities
            for rule in entity.rules
            if rule.confirmed
        )

    def entity_ids(self) -> tuple[str, ...]:
        return tuple(entity.id for entity in self.entities)

    def find_entity(self, entity_id: str) -> BookEntity | None:
        for entity in self.entities:
            if entity.id == entity_id:
                return entity
        return None

    def with_entities(self, entities: Sequence[BookEntity]) -> BookGlossaryDocument:
        """Replace entities, bump revisions and revalidate.

        ``consistency``（模式/待办/例外引用）始终保留；只有执行规则实际变化
        才提升 ``execution_revision``，纯备注/模式变化不使规则缓存失效（§4.3）。
        """
        updated = replace(
            self,
            entities=tuple(entities),
            revision=self.revision + 1,
        )
        updated.validate_unique_bindings()
        consistency = replace(self.consistency, state_revision=self.consistency.state_revision + 1)
        if updated.execution_digest() != self.execution_digest():
            consistency = replace(
                consistency, execution_revision=self.consistency.execution_revision + 1
            )
        return replace(updated, consistency=consistency)

    def with_consistency(self, consistency: ConsistencyState) -> BookGlossaryDocument:
        """发布新的模式/待办状态；实体与执行摘要保持不变。"""
        if consistency.to_dict() == self.consistency.to_dict():
            return self
        return replace(
            self,
            revision=self.revision + 1,
            consistency=replace(consistency, state_revision=self.consistency.state_revision + 1),
        )

    def execution_digest(self) -> str:
        """Execution summary digest (§9): effective rules only, notes excluded.

        Revision is deliberately excluded: a save that does not change any
        rule must not invalidate running caches.  The per-batch injection
        digest filters by language before hashing.
        """
        payload = [
            "book-glossary-execution-v1",
            sorted(
                (
                    rule.source,
                    rule.target,
                    rule.target_language,
                    rule.target_match_mode.value,
                    sorted(rule.target_variants),
                )
                for entity in self.entities
                for rule in entity.rules
                if rule.confirmed
            ),
        ]
        encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
        return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


def merge_effective_rules(
    global_rules: Sequence[GlossaryRule],
    book_rules: Sequence[GlossaryRule],
    target_language: str,
) -> tuple[GlossaryRule, ...]:
    """Book-confirmed rules override global rules at the same (source, language).

    Language inheritance and sibling isolation stay with
    :func:`select_glossary_rules`; this merge only resolves the two scopes so a
    book binding never rewrites the global file (§5).
    """
    from .glossary import select_glossary_rules

    language = normalize_target_language(target_language)
    combined = (*global_rules, *book_rules)
    selected = select_glossary_rules(combined, language)
    book_keys = {rule.key for rule in book_rules if rule.key[1] == language}
    book_members = frozenset(book_rules)
    effective: dict[tuple[str, str], GlossaryRule] = {}
    for rule in selected:
        if rule.key in book_keys and rule not in book_members:
            continue
        effective[rule.key] = rule
    return tuple(effective[key] for key in sorted(effective, key=lambda item: (item[0], item[1])))


__all__ = [
    "BOOK_GLOSSARY_SCHEMA_VERSION",
    "ENTITY_CATEGORIES",
    "RULE_STATUS_CONFIRMED",
    "RULE_STATUS_PENDING",
    "BookAliasRule",
    "BookEntity",
    "BookGlossaryDocument",
    "UnsupportedBookGlossaryVersion",
    "merge_effective_rules",
]
