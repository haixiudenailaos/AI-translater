#!/usr/bin/env python3
"""Per-batch glossary rule snapshots (entity glossary plan §8, iteration 1).

Every batch dispatch fetches one immutable snapshot; all actual request
parameters derive from it.  Rule edits only affect subsequently dispatched
batches — in-flight batches keep their version, and a retry reuses the
original batch snapshot.

Prompt order is fixed (§8): base translation protocol → stable core terms →
rules actually hit by this batch → line-number protocol.  The line-number
protocol lives in the user message; this module renders the two glossary
sections injected into the system prompt.

Two digests are kept apart (§9):

* ``execution_digest`` — run-level summary of every effective rule.
* ``injection_digest`` — digest of the rules actually injected for one batch;
  this is the cache dependency.  Notes are never part of rule identity, and
  unrelated rules do not invalidate a batch's cache.
"""

from __future__ import annotations

import hashlib
import json
import logging
import sys
import threading
import time
import unicodedata
from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path

from ..domain.glossary import GlossaryRule, normalize_target_language
from .glossary_matching import GlossaryMatcher

logger = logging.getLogger(__name__)

#: Core-table cap.  §13 calls 50–100 a tuning starting point; 100 keeps the
#: stable prompt prefix useful for provider prefix caching.
DEFAULT_CORE_RULE_LIMIT = 100

_RULES_SECTION_HEADER = (
    "\n\n【术语库】请以以下译法为基准，允许目标语言语法所需的词形变化；优先采用列出的允许译法：\n"
)
_CORE_SECTION_HEADER = "\n\n【常用术语】以下为全书常用译法基准，如与本批术语冲突以后者为准：\n"

#: Sentinel for "the config manager exposes no version counter".
_NO_VERSION = -1


def render_rules_section(
    rules: Sequence[GlossaryRule], *, header: str = _RULES_SECTION_HEADER
) -> str:
    """Render glossary rules; variants listed under each entry."""
    if not rules:
        return ""
    parts = [header]
    for rule in rules:
        parts.append(f"- {rule.source} → {rule.target}\n")
        if rule.target_variants:
            parts.append("  允许译法：" + " / ".join(rule.target_variants) + "\n")
    return "".join(parts)


def _rule_identity(rule: GlossaryRule) -> tuple[str, str, str, str, tuple[str, ...]]:
    """Execution identity: notes and storage order are deliberately excluded."""
    return (
        rule.source,
        rule.target,
        rule.target_language,
        rule.target_match_mode.value,
        tuple(sorted(rule.target_variants)),
    )


def _rules_digest(rules: Sequence[GlossaryRule], *, version: str) -> str:
    payload = [version, sorted(_rule_identity(rule) for rule in rules)]
    encoded = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()[:16]


@dataclass(frozen=True, slots=True)
class BatchGlossaryPayload:
    prompt: str
    rules_json: str
    digest: str


class _BatchPayloadCache:
    """One runtime's checked injection payloads; bounded across snapshot revisions."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.entries: OrderedDict[tuple[object, ...], tuple[BatchGlossaryPayload, int]] = (
            OrderedDict()
        )
        self.size_bytes = 0

    def resolve(
        self,
        language: str,
        core: tuple[GlossaryRule, ...],
        extra: tuple[GlossaryRule, ...],
        include_core: bool,
    ) -> BatchGlossaryPayload:
        from .glossary_activity import encode_rules

        def identity(rule: GlossaryRule) -> tuple[object, ...]:
            # Keep wire order too: semantic-equivalent variant reordering must
            # not return bytes belonging to a different actual injection.
            return (*_rule_identity(rule)[:4], rule.target_variants)

        key = (
            "injection-payload-v1",
            language,
            include_core,
            tuple(identity(rule) for rule in core),
            tuple(identity(rule) for rule in extra),
        )
        with self.lock:
            cached = self.entries.get(key)
            if cached is not None:
                self.entries.move_to_end(key)
                return cached[0]
            rules = (*core, *extra)
            payload = BatchGlossaryPayload(
                (render_rules_section(core, header=_CORE_SECTION_HEADER) if core else "")
                + (render_rules_section(extra) if extra else ""),
                encode_rules(rules),
                _rules_digest(rules, version="glossary-injection-v1") if rules else "",
            )
            # Conservatively account for retained key/rule strings as well as
            # both complete byte representations. Oversize entries are not cached.
            size = (
                sum(
                    len(value.encode("utf-8"))
                    for value in (payload.prompt, payload.rules_json, payload.digest)
                )
                * 4
            )
            size += sys.getsizeof(key)
            for group in key[3:]:
                size += sys.getsizeof(group)
            for rule in rules:
                size += sys.getsizeof(rule) + sum(
                    sys.getsizeof(value)
                    for value in (
                        rule.source,
                        rule.target,
                        rule.target_language,
                        *rule.target_variants,
                    )
                )
                size += sys.getsizeof(rule.target_variants) + 256
            if size <= 8 * 1024 * 1024:
                self.entries[key] = (payload, size)
                self.size_bytes += size
                while len(self.entries) > 8 or self.size_bytes > 8 * 1024 * 1024:
                    _, (_, removed) = self.entries.popitem(last=False)
                    self.size_bytes -= removed
            return payload


@dataclass(frozen=True, slots=True)
class GlossaryRuleSnapshot:
    """Immutable rules for one batch dispatch (§8).

    ``rules`` are the effective confirmed bindings for ``target_language``
    after book-over-global merge and language inheritance.  ``core_rules``
    picks the stable core subset; hit rules are appended after the core so the
    stable prefix stays cacheable.
    """

    target_language: str
    rules: tuple[GlossaryRule, ...]
    core_rules: tuple[GlossaryRule, ...] = ()
    #: Book document revision backing this snapshot; 0 = global-only.
    revision: int = 0
    _matcher: GlossaryMatcher | None = field(default=None, repr=False, compare=False)
    _by_source: Mapping[str, tuple[GlossaryRule, ...]] = field(
        default_factory=lambda: dict[str, tuple[GlossaryRule, ...]](),
        repr=False,
        compare=False,
    )
    _payload_cache: _BatchPayloadCache = field(
        default_factory=_BatchPayloadCache, repr=False, compare=False
    )

    @property
    def empty(self) -> bool:
        return not self.rules

    def rules_for_lines(self, lines: Sequence[str]) -> tuple[GlossaryRule, ...]:
        """Rules whose source alias occurs in these lines.

        Uses the shared Unicode matcher (longest match, script-aware short-name
        protection).  A rule counts as hit when its source appears at least
        once in the batch.
        """
        if not self.rules or not lines:
            return ()
        assert self._matcher is not None
        hit_sources: set[str] = set()
        for line in lines:
            if line:
                hits_in_line = tuple(self._matcher.find(line))
                from ..domain.book_consistency import MAX_ROW_ALIAS_REFERENCES

                if len(hits_in_line) > MAX_ROW_ALIAS_REFERENCES:
                    raise ValueError(
                        f"单行相关别名超过{MAX_ROW_ALIAS_REFERENCES}项，无法安全注入术语"
                    )
                hit_sources.update(hits_in_line)
        hits: list[GlossaryRule] = []
        for source in sorted(hit_sources):
            hits.extend(self._by_source.get(source, ()))
        return tuple(hits)

    def _injected_rules(self, lines: Sequence[str], *, include_core: bool) -> list[GlossaryRule]:
        core = self.core_rules if include_core else ()
        injected = list(core)
        seen = {_rule_identity(rule) for rule in core}
        for rule in self.rules_for_lines(lines):
            if _rule_identity(rule) not in seen:
                injected.append(rule)
        return injected

    def render_batch_prompt(self, lines: Sequence[str], *, include_core: bool = True) -> str:
        """Core section followed by this batch's hit rules (fixed order §8).

        ``include_core=False`` implements the budget fallback "先删除不命中的
        核心规则": hit rules are mandatory and never dropped here.
        """
        return self.batch_payload(lines, include_core=include_core).prompt

    def batch_payload(
        self, lines: Sequence[str], *, include_core: bool = True
    ) -> BatchGlossaryPayload:
        core = self.core_rules if include_core else ()
        core_ids = {id(rule) for rule in core}
        extra = tuple(rule for rule in self.rules_for_lines(lines) if id(rule) not in core_ids)
        return self._payload_cache.resolve(self.target_language, core, extra, include_core)

    def injection_digest(self, lines: Sequence[str], *, include_core: bool = True) -> str:
        """Digest of the rules injected for these lines — the cache dependency."""
        return self.batch_payload(lines, include_core=include_core).digest

    def execution_digest(self) -> str:
        """Run-level digest of every effective rule for this language."""
        if not self.rules:
            return ""
        return _rules_digest(self.rules, version="glossary-execution-v1")


def build_snapshot(
    *,
    target_language: str,
    rules: Sequence[GlossaryRule],
    revision: int = 0,
    core_limit: int = DEFAULT_CORE_RULE_LIMIT,
    source_frequency: Mapping[str, int] | None = None,
) -> GlossaryRuleSnapshot:
    """Create a snapshot with precomputed matcher, index and core subset.

    ``source_frequency`` (source alias → occurrence count) feeds core selection
    once the occurrence index exists (iteration 2); before that every rule is
    equally ranked and the fixed order keeps the prompt prefix stable.
    """
    rule_tuple = tuple(rules)
    matcher = GlossaryMatcher(rule.source for rule in rule_tuple) if rule_tuple else None
    by_source: dict[str, list[GlossaryRule]] = {}
    for rule in rule_tuple:
        by_source.setdefault(rule.source, []).append(rule)
    frozen_index = {source: tuple(items) for source, items in by_source.items()}
    core = _select_core(rule_tuple, core_limit, source_frequency or {})
    return GlossaryRuleSnapshot(
        target_language=normalize_target_language(target_language),
        rules=rule_tuple,
        core_rules=core,
        revision=revision,
        _matcher=matcher,
        _by_source=frozen_index,
    )


def _select_core(
    rules: tuple[GlossaryRule, ...],
    core_limit: int,
    frequency: Mapping[str, int],
) -> tuple[GlossaryRule, ...]:
    if core_limit <= 0 or len(rules) <= core_limit:
        return rules
    ordered = sorted(
        rules,
        key=lambda rule: (
            -frequency.get(rule.source, 0),
            unicodedata.normalize("NFC", rule.source),
            rule.target,
        ),
    )
    return tuple(ordered[:core_limit])


class GlossaryRuntime:
    """Thread-safe snapshot source shared by dispatch points (§8).

    Merges the global glossary (via ``ConfigManager``) with an optional book
    glossary provider.  Snapshots are cached until the global data version,
    book document or requested language changes, so per-batch fetching stays
    cheap while still observing edits made between batches.
    """

    def __init__(
        self,
        config_manager: object,
        book_provider: object | None = None,
        *,
        core_limit: int = DEFAULT_CORE_RULE_LIMIT,
        source_lines: Sequence[str] = (),
        chapter_ids: Sequence[str] = (),
        usage_sink: object | None = None,
        series_rules_provider: Callable[[str, str], Sequence[GlossaryRule]] | None = None,
        book_id: str = "",
        previous: GlossaryRuntime | None = None,
    ) -> None:
        self._config_manager = config_manager
        # ``book_provider`` is a BookGlossaryStore; typed loosely so unit tests
        # can pass lightweight fakes without importing infrastructure.
        self._book_provider = book_provider
        self._series_rules_provider = series_rules_provider
        self.book_id = book_id
        self.series_error: str = ""
        self._core_limit = max(0, int(core_limit))
        self._lock = threading.Lock()
        self._snapshot_lock = threading.Lock()
        self._frequency_sources: frozenset[str] | None = None
        self._source_frequency: Counter[str] = Counter()
        self._payload_cache = _BatchPayloadCache()
        self._cache_key: tuple[object, ...] | None = None
        self._cached: GlossaryRuleSnapshot | None = None
        self._book_stat: tuple[int, int] | None = None
        self._book_document: object | None = None
        self.book_corrupt_error: str = ""
        self._source_lines = tuple(source_lines)
        self._activity = None
        path = getattr(book_provider, "path", None)
        if path is not None and self._source_lines:
            from .glossary_activity import BookActivity

            # Automatic repairs immediately follow the full run. Keep its
            # incremental evidence index, but always start with fresh rule caches.
            if (
                previous is not None
                and previous._book_provider is book_provider
                and previous.book_id == book_id
                and previous._activity is not None
                and previous._activity.can_reuse(self._source_lines, chapter_ids, usage_sink)
            ):
                self._activity = previous._activity
                # Frequencies depend only on the identical text and source spellings.
                # The new snapshot verifies the latter before using this counter.
                if previous._snapshot_lock.acquire(blocking=False):
                    try:
                        self._frequency_sources = previous._frequency_sources
                        self._source_frequency = previous._source_frequency
                    finally:
                        previous._snapshot_lock.release()
            else:
                self._activity = BookActivity(
                    Path(path), self._source_lines, chapter_ids, usage_sink=usage_sink
                )

    # ── 快照获取 ──────────────────────────────────

    def snapshot(self, target_language: str) -> GlossaryRuleSnapshot:
        """Fetch the current effective snapshot for ``target_language``."""
        # Build once per revision even when several request workers arrive
        # together. The short publication lock remains independent.
        with self._snapshot_lock:
            return self._snapshot(target_language)

    def _snapshot(self, target_language: str) -> GlossaryRuleSnapshot:
        language = normalize_target_language(target_language)
        revision, stat_key = self._book_state()
        global_version = self._global_version()
        series_rules = self._series_rules(language)
        series_digest = (
            _rules_digest(series_rules, version="series-runtime-cache-v1")
            if self._series_rules_provider is not None
            else ""
        )
        cache_key = (global_version, revision, language, series_digest)
        with self._lock:
            if (
                self._cached is not None
                and self._cache_key == cache_key
                and self._book_stat == stat_key
            ):
                return self._cached
        # 规则读取与快照构建在锁外进行（幂等）；缓存键与快照对象必须
        # 在同一临界区原子发布——先写键后写值会让并发批次线程在规则
        # 变化后命中"新键 + 旧快照"窗口返回过期规则（审核发现 2）。
        rules = self._effective_rules(language, series_rules=series_rules)
        frequency: Counter[str] = Counter()
        if self._source_lines and 0 < self._core_limit < len(rules):
            sources = frozenset(rule.source for rule in rules)
            if sources != self._frequency_sources:
                matcher = GlossaryMatcher(sources)
                background = threading.current_thread() is not threading.main_thread()
                for index, line in enumerate(self._source_lines):
                    if background and index and index % 128 == 0:
                        time.sleep(0.001)
                    frequency.update(matcher.find(line, unique=False))
                self._frequency_sources = sources
                self._source_frequency = frequency
            frequency = self._source_frequency
        snapshot = build_snapshot(
            target_language=language,
            rules=rules,
            revision=max(0, revision),
            core_limit=self._core_limit,
            source_frequency=frequency,
        )
        # Metadata/progress/notes may rebuild a snapshot without changing its
        # execution values; retain the same bounded content cache across them.
        object.__setattr__(snapshot, "_payload_cache", self._payload_cache)
        with self._lock:
            self._cache_key = cache_key
            self._book_stat = stat_key
            self._cached = snapshot
        return snapshot

    def record_committed(
        self,
        updates: Mapping[int, str],
        language: str,
        rules_json: str = "",
        batch_id: str = "",
        *,
        rule_objects: tuple[GlossaryRule, ...] = (),
        bindings: Mapping[int, Mapping[str, object]] | None = None,
    ) -> None:
        if self._activity is not None:
            self._activity.submit(
                updates,
                language,
                rules_json,
                batch_id,
                rule_objects=rule_objects,
                bindings=bindings,
            )

    def defer_candidate_refresh(self, defer: bool) -> None:
        if self._activity is not None:
            self._activity.defer_candidate_refresh(defer)

    def flush_activity(self) -> None:
        if self._activity is not None:
            self._activity.flush()

    # ── 内部工具 ──────────────────────────────────

    def _global_version(self) -> int:
        # ConfigManager 把计数器暴露为属性 glossary_data_version；旧式/测试
        # 替身可能提供 get_glossary_data_version 方法。两者都接受，找不到
        # 才回退"永不失效"哨兵（审核发现 6）。
        for name in ("get_glossary_data_version", "glossary_data_version"):
            source = getattr(self._config_manager, name, None)
            if source is None:
                continue
            try:
                value: object = source() if callable(source) else source
                return int(value)  # type: ignore[arg-type]
            except Exception:  # noqa: BLE001
                return _NO_VERSION
        return _NO_VERSION

    def _book_state(self) -> tuple[int, tuple[int, int] | None]:
        """Book revision plus file stat signature; -1 revision marks corruption."""
        provider = self._book_provider
        if provider is None:
            return 0, None
        loader = getattr(provider, "load", None)
        if not callable(loader):
            return 0, None
        path = getattr(provider, "path", None)
        stat_key: tuple[int, int] | None = None
        if path is not None:
            try:
                info = Path(path).stat()
                stat_key = (info.st_mtime_ns, info.st_size)
            except OSError:
                stat_key = None
        if stat_key is not None and stat_key == self._book_stat and self._book_document is not None:
            # Unchanged file: reuse the cached document revision.
            document = self._book_document
        else:
            document = loader()
            with self._lock:
                self._book_document = document
            if document is None:
                corrupt = getattr(provider, "corrupt_error", "")
                self.book_corrupt_error = str(corrupt) if corrupt else ""
                return -1, stat_key
            self.book_corrupt_error = ""
        raw_revision: object = getattr(document, "revision", 0)
        try:
            return int(raw_revision), stat_key  # type: ignore[arg-type]
        except (TypeError, ValueError):
            return 0, stat_key

    def _global_rules(self, language: str) -> tuple[GlossaryRule, ...]:
        getter = getattr(self._config_manager, "get_glossary_rules", None)
        if callable(getter):
            try:
                raw: object = getter(language)
                return tuple(raw)  # type: ignore[arg-type]
            except Exception as exc:  # noqa: BLE001 - 术语库损坏时不阻断翻译
                logger.warning("读取全局术语库失败，本次运行不注入全局规则: %s", exc)
        return ()

    def _book_rules(self) -> tuple[GlossaryRule, ...]:
        provider = self._book_provider
        if provider is None:
            return ()
        document = self._book_document
        confirmed = getattr(document, "confirmed_rules", None) if document is not None else None
        if not callable(confirmed):
            return ()
        try:
            raw: object = confirmed()
            return tuple(raw)  # type: ignore[arg-type]
        except Exception as exc:  # noqa: BLE001
            logger.warning("读取本书术语规则失败: %s", exc)
            return ()

    def _series_rules(self, language: str) -> tuple[GlossaryRule, ...]:
        provider = self._series_rules_provider
        if provider is None or not callable(provider):
            return ()
        document = self._book_document
        book_id = self.book_id or str(getattr(document, "book_id", "") or "")
        if not book_id:
            return ()
        try:
            raw = provider(book_id, language)
            self.series_error = ""
            return tuple(raw)
        except Exception as exc:  # noqa: BLE001 - series unreadable must not apply as empty silently
            self.series_error = str(exc)
            raise ValueError(f"读取系列规则失败，请核对后重试：{exc}") from exc

    def _effective_rules(
        self,
        language: str,
        *,
        series_rules: Sequence[GlossaryRule] | None = None,
    ) -> tuple[GlossaryRule, ...]:
        global_rules = self._global_rules(language)
        book_rules = self._book_rules()
        if self._series_rules_provider is not None:
            from ..domain.series import resolve_series_effective_rules

            resolved_series = (
                tuple(series_rules) if series_rules is not None else self._series_rules(language)
            )
            return resolve_series_effective_rules(
                global_rules, resolved_series, book_rules, language
            )
        from ..domain.book_glossary import merge_effective_rules

        return merge_effective_rules(global_rules, book_rules, language)


def runtime_for_project(
    config_manager: object,
    projects_dir: Path | str | None,
    project_id: str | None,
    *,
    books_dir: Path | None = None,
    core_limit: int = DEFAULT_CORE_RULE_LIMIT,
    source_lines: Sequence[str] = (),
    chapter_ids: Sequence[str] = (),
    usage_sink: object | None = None,
    series_rules_provider: Callable[[str, str], Sequence[GlossaryRule]] | None = None,
) -> GlossaryRuntime | None:
    """Build a runtime bound to one book project; ``None`` uses global-only."""
    if not project_id or projects_dir is None:
        return None
    from .book_glossary_store import BookGlossaryStore

    store = BookGlossaryStore.for_project(Path(projects_dir), str(project_id), books_dir=books_dir)
    from .document_state_store import DocumentStateStore

    manifest = (
        DocumentStateStore.for_directory(store.path.parent).load()
        if store.path.parent != Path(projects_dir)
        else None
    )
    return GlossaryRuntime(
        config_manager,
        store,
        core_limit=core_limit,
        source_lines=source_lines,
        chapter_ids=chapter_ids,
        usage_sink=usage_sink,
        series_rules_provider=series_rules_provider,
        book_id=manifest.book_id if manifest else "",
    )


def runtime_for_mapping_dir(
    config_manager: object,
    mapping_dir: str | Path | None,
    *,
    core_limit: int = DEFAULT_CORE_RULE_LIMIT,
    source_lines: Sequence[str] = (),
    chapter_ids: Sequence[str] = (),
    usage_sink: object | None = None,
    series_rules_provider: Callable[[str, str], Sequence[GlossaryRule]] | None = None,
) -> GlossaryRuntime | None:
    """Runtime bound to an EPUB book identity (its mapping directory)."""
    if not mapping_dir:
        return None
    from .book_glossary_store import BookGlossaryStore
    from .document_state_store import DocumentStateStore

    store = BookGlossaryStore.for_directory(mapping_dir)
    manifest = DocumentStateStore.for_directory(mapping_dir).load()
    return GlossaryRuntime(
        config_manager,
        store,
        core_limit=core_limit,
        source_lines=source_lines,
        chapter_ids=chapter_ids,
        usage_sink=usage_sink,
        series_rules_provider=series_rules_provider,
        book_id=manifest.book_id if manifest else "",
    )


__all__ = [
    "DEFAULT_CORE_RULE_LIMIT",
    "GlossaryRuleSnapshot",
    "GlossaryRuntime",
    "build_snapshot",
    "render_rules_section",
    "runtime_for_mapping_dir",
    "runtime_for_project",
]
