"""S1-S3 series glossary service: membership, promotion, impact and reversion."""

from __future__ import annotations

import hashlib
import json
import uuid
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, cast
from unicodedata import normalize

from ..domain.book_glossary import BookGlossaryDocument
from ..domain.glossary import GlossaryRule, normalize_target_language
from ..domain.series import (
    SeriesBinding,
    SeriesChangeRecord,
    SeriesMember,
    SeriesRecord,
    SeriesRuleConflict,
    SeriesRuleResolution,
    resolve_series_rules,
)
from ..infrastructure.series_store import (
    SeriesConflict,
    SeriesNotFound,
    SeriesStore,
)
from .glossary_matching import GlossaryMatcher

BookDocumentProvider = Callable[[str], BookGlossaryDocument | None]
RowsProvider = Callable[[str], Iterable[Any]]


def _rule_to_binding_dict(
    rule: GlossaryRule, *, origin_book_id: str = "", entity_id: str = ""
) -> dict[str, Any]:
    return {
        "binding_id": f"bind-{uuid.uuid4().hex[:16]}",
        "entity_id": entity_id,
        "source_raw": rule.source,
        "source_key": normalize("NFC", rule.source),
        "language": normalize_target_language(rule.target_language),
        "target": rule.target,
        "target_variants": list(rule.target_variants),
        "match_mode": rule.target_match_mode.value,
        "state": "published",
        "origin_book_id": origin_book_id,
    }


def _rules_digest(rules: Sequence[GlossaryRule]) -> str:
    payload = [
        "series-rules-v1",
        sorted(
            (
                normalize("NFC", rule.source),
                rule.target,
                normalize_target_language(rule.target_language),
                rule.target_match_mode.value,
                tuple(sorted(rule.target_variants)),
            )
            for rule in rules
        ),
    ]
    return hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    ).hexdigest()[:16]


def _rules_from_bindings(bindings: Sequence[SeriesBinding]) -> tuple[GlossaryRule, ...]:
    rules: list[GlossaryRule] = []
    for binding in bindings:
        try:
            rules.append(
                GlossaryRule.from_mapping(
                    {
                        "source": binding.source_raw or binding.source_key,
                        "target": binding.target,
                        "target_language": binding.language,
                        "target_match_mode": binding.match_mode,
                        "target_variants": list(binding.target_variants),
                    }
                )
            )
        except ValueError:
            continue
    return tuple(rules)


def load_series_rules_for_book(
    books_dir: Path | str | None, book_id: str, language: str
) -> tuple[GlossaryRule, ...]:
    """Read-only series-layer lookup used by runtime/quality/history callers."""
    if books_dir is None or not book_id:
        return ()
    store = SeriesStore(books_dir)
    if not store.path.is_file():
        return ()
    member = store.get_member(book_id)
    if member is None:
        return ()
    series = store.get_series(member.series_id)
    if series is None or series.archived_utc:
        return ()
    snapshot = store.get_active_snapshot(member.series_id)
    if snapshot is None:
        return ()
    return tuple(
        item.rule for item in resolve_series_rules((), snapshot.canonical_rules, (), language)
    )


@dataclass(frozen=True, slots=True)
class MembershipPlan:
    book_id: str
    from_series_id: str
    to_series_id: str
    expected_membership_revision: int
    operation_id: str
    added_rules: int = 0
    removed_rules: int = 0
    changed_rules: int = 0
    affected_members: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class PromotionItem:
    entity_id: str
    rule: GlossaryRule
    classification: str  # add / same / conflict / book_override / other_language
    detail: str = ""


@dataclass(frozen=True, slots=True)
class PromotionProposal:
    book_id: str
    series_id: str
    language: str
    items: tuple[PromotionItem, ...] = ()
    other_languages: int = 0
    entity_ids: tuple[str, ...] = ()
    series_revision: int = 0
    membership_revision: int = 0
    document_revision: int = 0

    @property
    def addable(self) -> tuple[PromotionItem, ...]:
        return tuple(item for item in self.items if item.classification == "add")

    @property
    def conflicts(self) -> tuple[PromotionItem, ...]:
        return tuple(item for item in self.items if item.classification == "conflict")


@dataclass(frozen=True, slots=True)
class EffectiveRulesResult:
    book_id: str
    language: str
    series_id: str = ""
    snapshot_id: str = ""
    membership_revision: int = 0
    rules: tuple[GlossaryRule, ...] = ()
    resolutions: tuple[SeriesRuleResolution, ...] = ()
    execution_digest: str = ""
    unavailable_reason: str = ""

    @property
    def provenance(self) -> tuple[dict[str, object], ...]:
        return tuple(item.to_provenance() for item in self.resolutions)


@dataclass(frozen=True, slots=True)
class ImpactSummary:
    change_id: str
    affected_machine_rows: int = 0
    manual_rows: int = 0
    unknown_language_rows: int = 0
    unaffected_rows: int = 0
    scanned_books: int = 0
    unscanned_books: tuple[str, ...] = ()
    details: tuple[dict[str, Any], ...] = field(default_factory=tuple)


class SeriesService:
    def __init__(
        self,
        books_dir_or_store: Path | str | SeriesStore,
        *,
        book_document_provider: BookDocumentProvider | None = None,
        rows_provider: RowsProvider | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        if isinstance(books_dir_or_store, SeriesStore):
            self.store = books_dir_or_store
        else:
            self.store = SeriesStore(books_dir_or_store, clock=clock)
        self._book_document_provider = book_document_provider
        self._rows_provider = rows_provider

    def create(self, display_name: str) -> SeriesRecord:
        return self.store.create_series(display_name)

    def rename(
        self, series_id: str, display_name: str, *, expected_revision: int | None = None
    ) -> SeriesRecord:
        return self.store.rename_series(
            series_id, display_name, expected_revision=expected_revision
        )

    def archive(self, series_id: str, *, expected_revision: int | None = None) -> SeriesRecord:
        return self.store.set_archived(series_id, True, expected_revision=expected_revision)

    def restore(self, series_id: str, *, expected_revision: int | None = None) -> SeriesRecord:
        return self.store.set_archived(series_id, False, expected_revision=expected_revision)

    def _series_rules(self, series_id: str, language: str) -> tuple[GlossaryRule, ...]:
        if not series_id:
            return ()
        series = self.store.get_series(series_id)
        if series is None or series.archived_utc:
            return ()
        snapshot = self.store.get_active_snapshot(series_id)
        if snapshot is None:
            return ()
        return tuple(
            item.rule for item in resolve_series_rules((), snapshot.canonical_rules, (), language)
        )

    def preview_membership(self, book_id: str, destination_series_id: str | None) -> MembershipPlan:
        destination = str(destination_series_id or "")
        if destination and self.store.get_series(destination) is None:
            raise SeriesNotFound("目标系列不存在。")
        current = self.store.get_member(book_id)
        from_series = current.series_id if current is not None else ""
        languages: set[str] = set()
        for series_id in (from_series, destination):
            if not series_id:
                continue
            snapshot = self.store.get_active_snapshot(series_id)
            if snapshot is not None:
                languages.update(rule.target_language for rule in snapshot.canonical_rules)
        added = removed = changed = 0
        for language in sorted(languages or {"zh"}):
            before = {
                rule.key: rule
                for rule in (self._series_rules(from_series, language) if from_series else ())
            }
            after = {
                rule.key: rule
                for rule in (self._series_rules(destination, language) if destination else ())
            }
            for key in set(before) | set(after):
                old, new = before.get(key), after.get(key)
                if old is None and new is not None:
                    added += 1
                elif old is not None and new is None:
                    removed += 1
                elif old != new:
                    changed += 1
        affected: set[str] = set()
        for series_id in (from_series, destination):
            if series_id:
                affected.update(member.book_id for member in self.store.list_members(series_id))
        operation_id = f"membership:{uuid.uuid4().hex[:16]}"
        return MembershipPlan(
            book_id=book_id,
            from_series_id=from_series,
            to_series_id=destination,
            expected_membership_revision=(
                current.membership_revision if current is not None else 0
            ),
            operation_id=operation_id,
            added_rules=added,
            removed_rules=removed,
            changed_rules=changed,
            affected_members=tuple(sorted(affected)),
        )

    def apply_membership(
        self,
        plan: MembershipPlan,
        *,
        expected_membership_revision: int | None = None,
    ) -> SeriesMember | None:
        expected = (
            plan.expected_membership_revision
            if expected_membership_revision is None
            else expected_membership_revision
        )
        if plan.to_series_id:
            member = self.store.set_member(
                plan.to_series_id,
                plan.book_id,
                expected_membership_revision=expected,
            )
            self._register_membership_impacts(plan.operation_id, (plan.book_id,))
            return member
        removed = self.store.remove_member(plan.book_id, expected_membership_revision=expected)
        if removed is not None:
            self._register_membership_impacts(plan.operation_id, (plan.book_id,))
        return removed

    def _register_membership_impacts(self, operation_id: str, book_ids: Iterable[str]) -> None:
        for book_id in book_ids:
            member = self.store.get_member(book_id)
            series_id = member.series_id if member is not None else ""
            snapshot = self.store.get_active_snapshot(series_id) if series_id else None
            digest = snapshot.execution_digest if snapshot is not None else ""
            for language in ("*",):
                self.store.add_pending_impact(
                    operation_id,
                    book_id,
                    language,
                    old_digest="",
                    new_digest=digest,
                )

    def propose_promotion(
        self, book_id: str, entity_ids: Sequence[str], language: str
    ) -> PromotionProposal:
        normalized_language = normalize_target_language(language)
        member = self.store.get_member(book_id)
        if member is None:
            raise SeriesConflict("书籍尚未加入系列，不能提升到系列规则。")
        series = self.store.get_series(member.series_id)
        if series is None or series.archived_utc:
            raise SeriesConflict("目标系列不存在或已归档。")
        if self._book_document_provider is None:
            raise SeriesConflict("缺少本书术语表读取接口。")
        document = self._book_document_provider(book_id)
        if document is None:
            raise SeriesConflict("本书术语表不可读。")
        if document.book_id != book_id:
            raise SeriesConflict("本书术语表与当前书籍不一致。")
        selected_entities = set(entity_ids)
        current_bindings = {
            (normalize("NFC", item.source_raw or item.source_key), item.language): item
            for item in self.store.list_bindings(member.series_id)
        }
        items: list[PromotionItem] = []
        other_languages = 0
        for entity in document.entities:
            if entity.id not in selected_entities:
                continue
            for alias in entity.rules:
                if not alias.confirmed:
                    continue
                if normalize_target_language(alias.target_language) != normalized_language:
                    other_languages += 1
                    continue
                rule = alias.to_glossary_rule()
                key = (normalize("NFC", rule.source), normalized_language)
                existing = current_bindings.get(key)
                if existing is None:
                    items.append(PromotionItem(entity.id, rule, "add", "将新增到系列正式规则"))
                elif existing.target == rule.target and tuple(existing.target_variants) == tuple(
                    rule.target_variants
                ):
                    items.append(PromotionItem(entity.id, rule, "same", "系列已有同值规则"))
                else:
                    items.append(
                        PromotionItem(
                            entity.id,
                            rule,
                            "conflict",
                            f"系列现有译名：{existing.target}",
                        )
                    )
        return PromotionProposal(
            book_id=book_id,
            series_id=member.series_id,
            language=normalized_language,
            items=tuple(items),
            other_languages=other_languages,
            entity_ids=tuple(sorted(selected_entities)),
            series_revision=series.revision,
            membership_revision=member.membership_revision,
            document_revision=document.revision,
        )

    def publish(
        self,
        series_id: str,
        bindings_or_proposal: Sequence[SeriesBinding | dict[str, Any]] | PromotionProposal,
        *,
        expected_revision: int,
        operation_id: str,
        decisions: dict[str, str] | None = None,
        canonical_rules: Sequence[GlossaryRule] | None = None,
        actor: str = "",
        reason: str = "",
    ) -> SeriesChangeRecord:
        existing_bindings = self.store.list_bindings(series_id)
        expected_member = None
        if isinstance(bindings_or_proposal, PromotionProposal):
            proposal = bindings_or_proposal
            if proposal.series_id != series_id or proposal.series_revision != expected_revision:
                raise SeriesConflict("目标系列或版本不一致，请重新预览。")
            for change in self.store.list_changes(series_id):
                if change.operation_id == operation_id:
                    return change
            if (
                self.propose_promotion(proposal.book_id, proposal.entity_ids, proposal.language)
                != proposal
            ):
                raise SeriesConflict("成员关系或术语已变更，请重新预览。")
            expected_member = (proposal.book_id, proposal.membership_revision)
            existing = {
                (normalize("NFC", item.source_key), item.language): item
                for item in existing_bindings
            }
            seen: set[tuple[str, str]] = set()
            for item in bindings_or_proposal.items:
                choice = (decisions or {}).get(item.rule.source, "keep")
                if choice not in ("keep", "replace", "variant", "local"):
                    raise SeriesConflict("未知的冲突处理选项。")
                if item.classification == "conflict" and choice in ("replace", "variant"):
                    key = item.rule.key
                    if key in seen:
                        raise SeriesConflict("同一原词存在多个选择，请逐个提升。")
                    seen.add(key)
                    prior = existing[key]
                    if choice == "variant":
                        variants = tuple(
                            dict.fromkeys(
                                v
                                for v in (
                                    *prior.target_variants,
                                    item.rule.target,
                                    *item.rule.target_variants,
                                )
                                if v != prior.target
                            )
                        )
                        existing[key] = replace(prior, target_variants=variants)
                    else:
                        existing[key] = replace(
                            prior,
                            target=item.rule.target,
                            target_variants=tuple(item.rule.target_variants),
                            match_mode=item.rule.target_match_mode.value,
                            origin_book_id=proposal.book_id,
                        )
                if item.classification == "add":
                    key = (
                        normalize("NFC", item.rule.source),
                        normalize_target_language(item.rule.target_language),
                    )
                    if key in existing:
                        raise SeriesConflict("同一原词存在重复候选，请核对后再发布。")
                    existing[key] = SeriesBinding(
                        binding_id="",
                        series_id=series_id,
                        entity_id=item.entity_id,
                        source_raw=item.rule.source,
                        source_key=key[0],
                        language=key[1],
                        target=item.rule.target,
                        target_variants=tuple(item.rule.target_variants),
                        match_mode=item.rule.target_match_mode.value,
                        state="published",
                        origin_book_id=bindings_or_proposal.book_id,
                        revision=1,
                    )
            bindings: list[SeriesBinding | dict[str, Any]] = list(existing.values())
            generated = _rules_from_bindings(tuple(existing.values()))
            if len(generated) != len(bindings) or (
                canonical_rules is not None
                and _rules_digest(generated) != _rules_digest(canonical_rules)
            ):
                raise SeriesConflict("发布内容与已确认的规则不一致。")
            canonical_rules = generated
        else:
            bindings = list(bindings_or_proposal)
        if canonical_rules is None:
            normalized_bindings: list[SeriesBinding] = []
            for raw in bindings:
                if isinstance(raw, SeriesBinding):
                    normalized_bindings.append(raw)
                else:
                    normalized_bindings.append(
                        SeriesBinding(
                            binding_id=str(raw.get("binding_id", "")),
                            series_id=series_id,
                            entity_id=str(raw.get("entity_id", "")),
                            source_raw=str(raw.get("source_raw", raw.get("source_key", ""))),
                            source_key=str(raw.get("source_key", "")),
                            language=str(raw.get("language", "")),
                            target=str(raw.get("target", "")),
                            target_variants=tuple(raw.get("target_variants", ()) or ()),
                            match_mode=str(raw.get("match_mode", "auto")),
                            state="published",
                            origin_book_id=str(raw.get("origin_book_id", "")),
                            revision=1,
                        )
                    )
            canonical = _rules_from_bindings(normalized_bindings)
        else:
            canonical = tuple(canonical_rules)
        old_snapshot = self.store.get_active_snapshot(series_id)
        change = self.store.publish(
            series_id,
            bindings,
            expected_revision=expected_revision,
            operation_id=operation_id,
            canonical_rules=canonical,
            expected_member=expected_member,
            execution_digest=_rules_digest(canonical),
            actor=actor,
            reason=reason,
        )
        new_snapshot = self.store.get_active_snapshot(series_id)
        old_digest = old_snapshot.execution_digest if old_snapshot is not None else ""
        new_digest = new_snapshot.execution_digest if new_snapshot is not None else ""
        if old_digest != new_digest or canonical:
            languages = {rule.target_language for rule in canonical}
            if old_snapshot is not None:
                languages.update(rule.target_language for rule in old_snapshot.canonical_rules)
            if not languages:
                languages = {"*"}
            for member in self.store.list_members(series_id):
                for language in sorted(languages):
                    self.store.add_pending_impact(
                        change.change_id,
                        member.book_id,
                        language,
                        old_digest=old_digest,
                        new_digest=new_digest,
                    )
        return change

    def effective_snapshot(
        self,
        book_id: str,
        language: str,
        *,
        global_rules: Sequence[GlossaryRule] = (),
        book_rules: Sequence[GlossaryRule] = (),
    ) -> EffectiveRulesResult:
        normalized_language = normalize_target_language(language)
        member = self.store.get_member(book_id)
        if member is None:
            resolutions = resolve_series_rules(global_rules, (), book_rules, normalized_language)
            rules = tuple(item.rule for item in resolutions)
            return EffectiveRulesResult(
                book_id=book_id,
                language=normalized_language,
                rules=rules,
                resolutions=resolutions,
                execution_digest=_rules_digest(rules),
            )
        series = self.store.get_series(member.series_id)
        if series is None:
            return EffectiveRulesResult(
                book_id=book_id,
                language=normalized_language,
                unavailable_reason="系列规则不可用：系列记录不存在。",
            )
        if series.archived_utc:
            return EffectiveRulesResult(
                book_id=book_id,
                language=normalized_language,
                series_id=member.series_id,
                membership_revision=member.membership_revision,
                unavailable_reason="系列已归档，继承规则失效。",
            )
        snapshot = self.store.get_active_snapshot(member.series_id)
        if snapshot is None:
            return EffectiveRulesResult(
                book_id=book_id,
                language=normalized_language,
                series_id=member.series_id,
                membership_revision=member.membership_revision,
                unavailable_reason="系列规则不可用：缺少有效快照。",
            )
        try:
            resolutions = resolve_series_rules(
                global_rules,
                snapshot.canonical_rules,
                book_rules,
                normalized_language,
            )
        except SeriesRuleConflict as exc:
            return EffectiveRulesResult(
                book_id=book_id,
                language=normalized_language,
                series_id=member.series_id,
                snapshot_id=snapshot.snapshot_id,
                membership_revision=member.membership_revision,
                unavailable_reason=f"系列规则不可用：{exc}",
            )
        rules = tuple(item.rule for item in resolutions)
        return EffectiveRulesResult(
            book_id=book_id,
            language=normalized_language,
            series_id=member.series_id,
            snapshot_id=snapshot.snapshot_id,
            membership_revision=member.membership_revision,
            rules=rules,
            resolutions=resolutions,
            execution_digest=_rules_digest(rules),
        )

    def series_rules(self, book_id: str, language: str) -> tuple[GlossaryRule, ...]:
        member = self.store.get_member(book_id)
        if member is None:
            return ()
        return self._series_rules(member.series_id, language)

    def scan_impact(
        self,
        change_id: str,
        *,
        cancelled: Callable[[], bool] | None = None,
        resume: bool = False,
        progress: Callable[[int, int], None] | None = None,
        global_rules: Sequence[GlossaryRule] = (),
    ) -> ImpactSummary:
        change = self.store.get_change(change_id)
        if change is None:
            raise SeriesNotFound("变更记录不存在。")
        old_snapshot = self.store.snapshot_at_or_before(change.series_id, change.base_revision)
        new_snapshot = self.store.get_snapshot(
            self.store.change_snapshot_id(change_id)
        ) or self.store.get_active_snapshot(change.series_id)
        old_rules = old_snapshot.canonical_rules if old_snapshot is not None else ()
        new_rules = new_snapshot.canonical_rules if new_snapshot is not None else ()
        impacts: dict[str, list[dict[str, str]]] = {}
        for item in self.store.list_pending_impacts(change_id):
            impacts.setdefault(item["book_id"], []).append(item)
        impacted_books = set(impacts) or {
            member.book_id for member in self.store.list_members(change.series_id)
        }
        machine = manual = unknown = unaffected = 0
        scanned: list[str] = []
        unscanned: list[str] = []
        details: list[dict[str, Any]] = []
        old_keys = {rule.key: rule for rule in old_rules}
        new_keys = {rule.key: rule for rule in new_rules}
        unknown_changes = {
            key[0]
            for key in old_keys.keys() | new_keys.keys()
            if old_keys.get(key) != new_keys.get(key)
        }
        receipts = {bid: records[0]["checkpoint"] for bid, records in impacts.items()}
        for position, book_id in enumerate(sorted(impacted_books)):
            if progress:
                progress(position, len(impacted_books))
            if cancelled is not None and cancelled():
                break
            if book_id in unscanned:
                continue
            rows: list[Any] | None = None
            member = None
            overrides: tuple[GlossaryRule, ...] = ()
            if self._rows_provider is not None:
                try:
                    member = self.store.get_member(book_id)
                    if not member or member.series_id != change.series_id:
                        raise SeriesConflict("成员已移出系列")
                    rows = list(self._rows_provider(book_id))
                    document = (
                        self._book_document_provider(book_id)
                        if self._book_document_provider
                        else None
                    )
                    overrides = document.confirmed_rules() if document else ()
                except Exception:  # noqa: BLE001 - unreadable book counts as unscanned
                    rows = None
            if rows is None:
                unscanned.append(book_id)
                for impact in impacts.get(book_id, []):
                    self.store.update_pending_impact(
                        change_id,
                        book_id,
                        impact["language"],
                        state="unscanned",
                        checkpoint=impact["checkpoint"],
                    )
                continue
            # Store only matched keys, row IDs and counters. Reuse a page only
            # when the source, translation, membership and rule layers still match.
            stamp = hashlib.sha256(
                repr((change_id, member, global_rules, overrides, rows)).encode()
            ).hexdigest()
            offset = 0
            book_machine = book_manual = book_unknown = book_unaffected = 0
            matchers: dict[str, GlossaryMatcher | None] = {}
            detail_start = len(details)
            interrupted = False
            if resume and receipts.get(book_id):
                try:
                    cache: dict[str, Any] = json.loads(receipts[book_id])
                    if cache.get("stamp") == stamp and 0 <= cache["offset"] <= len(rows):
                        book_machine, book_manual, book_unknown, book_unaffected = cache["counts"]
                        details.extend(cache["details"])
                        offset = cache["offset"]
                except (TypeError, ValueError, KeyError, AttributeError):
                    del details[detail_start:]
                    book_machine = book_manual = book_unknown = book_unaffected = offset = 0
            for index in range(offset, len(rows)):
                row = rows[index]
                if cancelled is not None and cancelled():
                    interrupted = True
                    break
                offset = index + 1
                source = str(_row_attr(row, "source", ""))
                target = str(_row_attr(row, "target", ""))
                language = normalize_target_language(
                    str(_row_attr(row, "language", "") or _row_attr(row, "target_language", ""))
                )
                if not source.strip() or not target.strip():
                    continue
                if language not in matchers:
                    if language:
                        old_selected = {
                            r.rule.key[0]: r.rule
                            for r in resolve_series_rules(
                                global_rules, old_rules, overrides, language
                            )
                        }
                        new_selected = {
                            r.rule.key[0]: r.rule
                            for r in resolve_series_rules(
                                global_rules, new_rules, overrides, language
                            )
                        }
                        changed_sources = {
                            key
                            for key in old_selected.keys() | new_selected.keys()
                            if old_selected.get(key) != new_selected.get(key)
                        }
                    else:
                        changed_sources = unknown_changes
                    matchers[language] = (
                        GlossaryMatcher(changed_sources) if changed_sources else None
                    )
                matcher = matchers[language]
                if matcher is None:
                    book_unaffected += 1
                    continue
                hits = list(matcher.find(source))
                if not hits:
                    book_unaffected += 1
                    continue
                if not language:
                    book_unknown += 1
                elif bool(_row_attr(row, "manually_edited", False)):
                    book_manual += 1
                else:
                    book_machine += 1
                details.append(
                    {
                        "book_id": book_id,
                        "row_id": str(_row_attr(row, "row_id", "")),
                        "index": _row_attr(row, "index", None),
                        "language": language,
                        "hits": hits,
                        "manual": bool(_row_attr(row, "manually_edited", False)),
                    }
                )
            payload = json.dumps(
                dict(
                    stamp=stamp,
                    offset=offset,
                    counts=[book_machine, book_manual, book_unknown, book_unaffected],
                    details=details[detail_start:],
                ),
                ensure_ascii=False,
                separators=(",", ":"),
            )
            changed = self.store.get_member(book_id) != member
            for impact in impacts.get(book_id, []):
                self.store.update_pending_impact(
                    change_id,
                    book_id,
                    impact["language"],
                    state="unscanned" if interrupted or changed else "done",
                    checkpoint="" if changed else payload,
                )
            if changed:
                del details[detail_start:]
                unscanned.append(book_id)
                continue
            if interrupted:
                del details[detail_start:]
                unscanned.append(book_id)
                break
            scanned.append(book_id)
            machine += book_machine
            manual += book_manual
            unknown += book_unknown
            unaffected += book_unaffected
        for book_id in sorted(impacted_books):
            if book_id in scanned or book_id in unscanned:
                continue
            unscanned.append(book_id)
            for impact in impacts.get(book_id, []):
                self.store.update_pending_impact(
                    change_id,
                    book_id,
                    impact["language"],
                    state="unscanned",
                    checkpoint=impact["checkpoint"],
                )
        return ImpactSummary(
            change_id=change_id,
            affected_machine_rows=machine,
            manual_rows=manual,
            unknown_language_rows=unknown,
            unaffected_rows=unaffected,
            scanned_books=len(scanned),
            unscanned_books=tuple(unscanned),
            details=tuple(details),
        )

    def revert(
        self,
        change_id: str,
        *,
        expected_revision: int,
        operation_id: str = "",
        actor: str = "",
    ) -> SeriesChangeRecord:
        change = self.store.get_change(change_id)
        if change is None:
            raise SeriesNotFound("变更记录不存在。")
        series = self.store.get_series(change.series_id)
        if series is None:
            raise SeriesNotFound("系列不存在。")
        if series.revision != expected_revision:
            raise SeriesConflict("系列版本冲突，请刷新后重试。")
        active = self.store.get_active_snapshot(change.series_id)
        change_snapshot = self.store.get_snapshot(
            self.store.change_snapshot_id(change_id)
        ) or self.store.get_snapshot_for_revision(change.series_id, change.new_revision)
        if (
            active is not None
            and change_snapshot is not None
            and active.execution_digest != change_snapshot.execution_digest
        ):
            raise SeriesConflict("撤销目标变更之后已有新的规则发布，请先解决冲突。")
        target = self.store.snapshot_at_or_before(change.series_id, change.base_revision)
        if target is None:
            raise SeriesConflict("缺少被撤销变更的旧快照，无法安全撤销。")
        bindings = [_rule_to_binding_dict(rule) for rule in target.canonical_rules]
        return self.publish(
            change.series_id,
            bindings,
            expected_revision=expected_revision,
            operation_id=operation_id or f"revert:{change_id}:{uuid.uuid4().hex[:12]}",
            canonical_rules=target.canonical_rules,
            actor=actor,
            reason=f"revert {change_id}",
        )


def _row_attr(row: Any, name: str, default: Any = None) -> Any:
    if isinstance(row, dict):
        mapping = cast(dict[str, Any], row)
        return mapping.get(name, default)
    return getattr(row, name, default)


__all__ = [
    "EffectiveRulesResult",
    "ImpactSummary",
    "MembershipPlan",
    "PromotionItem",
    "PromotionProposal",
    "SeriesService",
    "load_series_rules_for_book",
]
