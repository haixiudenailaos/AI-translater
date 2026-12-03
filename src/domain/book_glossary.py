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

from .glossary import GlossaryRule, TargetMatchMode, normalize_target_language

BOOK_GLOSSARY_SCHEMA_VERSION = 1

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
        return cls(
            source=base.source,
            target=base.target,
            target_language=base.target_language,
            target_match_mode=base.target_match_mode,
            target_variants=base.target_variants,
            status=str(status),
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
    #: Diagnostics only; never part of the execution digest.
    migration_warnings: tuple[str, ...] = field(default=())

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": self.schema_version,
            "book_id": self.book_id,
            "revision": self.revision,
            "entities": [entity.to_dict() for entity in self.entities],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, object]) -> BookGlossaryDocument:
        version = data.get("schema_version", BOOK_GLOSSARY_SCHEMA_VERSION)
        if version != BOOK_GLOSSARY_SCHEMA_VERSION:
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
        document = cls(
            book_id=book_id,
            revision=int(revision),
            entities=entities,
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
        """Replace entities, bump the document revision and revalidate."""
        updated = replace(
            self,
            entities=tuple(entities),
            revision=self.revision + 1,
            migration_warnings=(),
        )
        updated.validate_unique_bindings()
        return updated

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
                    rule.status,
                )
                for entity in self.entities
                for rule in entity.rules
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
    effective: dict[tuple[str, str], GlossaryRule] = {}
    for rule in selected:
        if rule.key in book_keys and rule not in book_rules:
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
    "merge_effective_rules",
]
