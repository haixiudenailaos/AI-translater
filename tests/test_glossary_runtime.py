"""Per-batch glossary snapshot regressions (entity glossary plan §8/§9)."""

from pathlib import Path

from src.application.book_glossary_store import BookGlossaryStore
from src.application.glossary_runtime import (
    GlossaryRuntime,
    build_snapshot,
)
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.glossary import GlossaryRule


class FakeConfigManager:
    """Minimal config-manager surface with a version counter."""

    def __init__(self, rules=()):
        self._rules = tuple(rules)
        self.version = 1

    def get_glossary_rules(self, target_language=None):
        return self._rules

    def get_glossary_data_version(self):
        return self.version


def global_manager(*rules):
    return FakeConfigManager(rules)


class TestSnapshot:
    def test_rules_for_lines_hits_only_matching_rules(self):
        snapshot = build_snapshot(
            target_language="zh",
            rules=(
                GlossaryRule("Alice", "艾丽斯", "zh"),
                GlossaryRule("Bob", "鲍勃", "zh"),
            ),
        )
        hits = snapshot.rules_for_lines(["Alice 来了。"])
        assert [rule.source for rule in hits] == ["Alice"]
        assert snapshot.rules_for_lines(["无人名。"]) == ()
        assert snapshot.rules_for_lines([]) == ()

    def test_longest_match_suppresses_inner_alias_but_keeps_later_occurrence(self):
        snapshot = build_snapshot(
            target_language="zh",
            rules=(
                GlossaryRule("Alice", "艾丽斯", "zh"),
                GlossaryRule("Alice Smith", "艾丽斯·史密斯", "zh"),
            ),
        )
        assert [rule.source for rule in snapshot.rules_for_lines(["Alice Smith 来了"])] == [
            "Alice Smith"
        ]
        # 同一行的独立短名出现仍命中。
        assert [
            rule.source for rule in snapshot.rules_for_lines(["Alice Smith 和 Alice 都来了"])
        ] == [
            "Alice",
            "Alice Smith",
        ]

    def test_render_batch_prompt_fixed_order_core_then_hits(self):
        snapshot = build_snapshot(
            target_language="zh",
            rules=(
                GlossaryRule("Bob", "鲍勃", "zh"),
                GlossaryRule("Alice", "艾丽斯", "zh"),
            ),
            core_limit=10,
        )
        prompt = snapshot.render_batch_prompt(["Alice 来了。"])
        assert "Alice → 艾丽斯" in prompt
        # 命中规则排序稳定
        assert prompt.index("Alice") < prompt.index("艾丽斯")

    def test_budget_fallback_drops_core_but_keeps_hits(self):
        rules = tuple(GlossaryRule(f"Term{i:03d}", f"术语{i:03d}", "zh") for i in range(50))
        snapshot = build_snapshot(target_language="zh", rules=rules, core_limit=10)
        full = snapshot.render_batch_prompt(["Term007 出现了。"])
        trimmed = snapshot.render_batch_prompt(["Term007 出现了。"], include_core=False)
        assert "Term007 → 术语007" in full
        assert "Term007 → 术语007" in trimmed
        assert "Term000" not in trimmed
        assert len(trimmed) < len(full)

    def test_injection_digest_changes_only_when_injected_rules_change(self):
        alice = GlossaryRule("Alice", "艾丽斯", "zh")
        bob = GlossaryRule("Bob", "鲍勃", "zh")
        # core_limit=1：Alice 进入核心表，Bob 不在任何请求里（§9 无关规则）。
        snapshot = build_snapshot(target_language="zh", rules=(alice, bob), core_limit=1)
        baseline = snapshot.injection_digest(["Alice 来了。"])
        assert baseline  # 命中行有注入
        assert snapshot.injection_digest(["Alice 来了。"]) == baseline
        # Bob 不进核心也不命中：修改 Bob 不改变本批 key。
        other = build_snapshot(
            target_language="zh",
            rules=(alice, GlossaryRule("Bob", "波比", "zh")),
            core_limit=1,
        )
        assert other.injection_digest(["Alice 来了。"]) == baseline
        # Alice 变化必须改变 key。
        changed = build_snapshot(
            target_language="zh",
            rules=(GlossaryRule("Alice", "爱丽丝", "zh"), bob),
            core_limit=1,
        )
        assert changed.injection_digest(["Alice 来了。"]) != baseline

    def test_core_rule_change_is_a_real_dependency_for_cache(self):
        alice = GlossaryRule("Alice", "艾丽斯", "zh")
        bob = GlossaryRule("Bob", "鲍勃", "zh")
        # 核心表中的规则会进入每个请求：其变化必须使本批 key 失效，
        # 不能为命中率删除真实输出依赖（§9）。
        snapshot = build_snapshot(target_language="zh", rules=(alice, bob))
        baseline = snapshot.injection_digest(["Alice 来了。"])
        other = build_snapshot(
            target_language="zh",
            rules=(alice, GlossaryRule("Bob", "波比", "zh")),
        )
        assert other.injection_digest(["Alice 来了。"]) != baseline

    def test_injection_digest_ignores_core_change_when_trimmed(self):
        rules = tuple(GlossaryRule(f"T{i:03d}", f"词{i:03d}", "zh") for i in range(5))
        snapshot = build_snapshot(target_language="zh", rules=rules, core_limit=3)
        hit = snapshot.injection_digest(["T004 来了。"], include_core=True)
        trimmed = snapshot.injection_digest(["T004 来了。"], include_core=False)
        assert hit != trimmed
        # 核心（未命中）规则变化不影响修剪后的 key。
        other = build_snapshot(
            target_language="zh",
            rules=(GlossaryRule("T000", "改词", "zh"),) + rules[1:],
            core_limit=3,
        )
        assert other.injection_digest(["T004 来了。"], include_core=False) == trimmed

    def test_core_cap_prefers_frequency_then_stable_order(self):
        rules = tuple(GlossaryRule(f"T{i:03d}", f"词{i:03d}", "zh") for i in range(10))
        snapshot = build_snapshot(
            target_language="zh",
            rules=rules,
            core_limit=3,
            source_frequency={"T007": 9, "T003": 5},
        )
        sources = [rule.source for rule in snapshot.core_rules]
        assert sources == ["T007", "T003", "T000"]

    def test_execution_digest_covers_all_rules(self):
        snapshot = build_snapshot(target_language="zh", rules=(GlossaryRule("A", "甲", "zh"),))
        assert snapshot.execution_digest()
        assert build_snapshot(target_language="zh", rules=()).execution_digest() == ""


class TestRuntime:
    def test_frequency_scan_reused_for_metadata_and_target_changes(self):
        from unittest.mock import patch

        from src.application.glossary_matching import GlossaryMatcher

        manager = global_manager(*(GlossaryRule(f"Term{i}", f"词{i}", "zh") for i in range(4)))
        runtime = GlossaryRuntime(manager, None, core_limit=2, source_lines=("Term0 Term1",))
        with patch.object(GlossaryMatcher, "find", autospec=True, wraps=None) as find:
            find.return_value = ("Term0", "Term1")
            runtime.snapshot("zh")
            manager.version += 1  # state-only invalidation
            runtime.snapshot("zh")
            manager._rules = tuple(
                GlossaryRule(rule.source, "新" + rule.target, "zh") for rule in manager._rules
            )
            manager.version += 1
            changed = runtime.snapshot("zh")
            assert changed.rules[0].target.startswith("新")
            assert find.call_count == 1
            manager._rules += (GlossaryRule("Extra", "额外", "zh"),)
            manager.version += 1
            runtime.snapshot("zh")
            assert find.call_count == 2

    def test_merges_global_and_book_rules(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "a" * 16)
        store.save(
            BookGlossaryDocument(
                book_id="book",
                revision=1,
                entities=(
                    BookEntity(
                        id="e1",
                        rules=(BookAliasRule("Alice", "艾丽斯", "zh"),),
                    ),
                ),
            )
        )
        manager = global_manager(GlossaryRule("Alice", "爱丽丝", "zh"))
        runtime = GlossaryRuntime(manager, store)
        snapshot = runtime.snapshot("zh")
        alice = [rule for rule in snapshot.rules if rule.source == "Alice"]
        assert len(alice) == 1
        assert alice[0].target == "艾丽斯"
        assert snapshot.revision >= 1

    def test_snapshot_cache_respects_book_revision_change(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "b" * 16)
        store.save(
            BookGlossaryDocument(
                entities=(BookEntity(id="e1", rules=(BookAliasRule("A", "甲", "zh"),)),)
            )
        )
        manager = global_manager()
        runtime = GlossaryRuntime(manager, store)
        first = runtime.snapshot("zh")
        assert first.rules[0].target == "甲"
        store.save(
            BookGlossaryDocument(
                entities=(BookEntity(id="e1", rules=(BookAliasRule("A", "乙", "zh"),)),)
            )
        )
        second = runtime.snapshot("zh")
        assert second.rules[0].target == "乙"

    def test_snapshot_cache_respects_global_version_change(self, tmp_path: Path):
        manager = global_manager(GlossaryRule("A", "甲", "zh"))
        runtime = GlossaryRuntime(manager, None)
        assert runtime.snapshot("zh").rules[0].target == "甲"
        manager._rules = (GlossaryRule("A", "乙", "zh"),)
        manager.version += 1
        assert runtime.snapshot("zh").rules[0].target == "乙"

    def test_corrupt_book_store_degrades_to_global(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "c" * 16)
        store.save(
            BookGlossaryDocument(
                entities=(BookEntity(id="e1", rules=(BookAliasRule("A", "甲", "zh"),)),)
            )
        )
        store.path.write_text("broken", encoding="utf-8")
        manager = global_manager(GlossaryRule("B", "乙", "zh"))
        runtime = GlossaryRuntime(manager, store)
        snapshot = runtime.snapshot("zh")
        assert [rule.source for rule in snapshot.rules] == ["B"]
        assert runtime.book_corrupt_error

    def test_language_specific_snapshots_are_independent(self, tmp_path: Path):
        store = BookGlossaryStore.for_project(tmp_path, "d" * 16)
        store.save(
            BookGlossaryDocument(
                entities=(
                    BookEntity(
                        id="e1",
                        rules=(
                            BookAliasRule("Alice", "艾丽斯", "zh"),
                            BookAliasRule("Alice", "Alice", "en"),
                        ),
                    ),
                )
            )
        )
        runtime = GlossaryRuntime(global_manager(), store)
        zh = runtime.snapshot("zh")
        en = runtime.snapshot("en")
        assert zh.rules[0].target == "艾丽斯"
        assert en.rules[0].target == "Alice"
        assert en.rules[0].target_language == "en"


class PropertyConfigManager(FakeConfigManager):
    """真实 ConfigManager 的形态：版本号是属性而非方法（审核发现 6）。"""

    @property
    def glossary_data_version(self):  # noqa: D102 - 与生产属性同名
        return self.version


class NoVersionConfigManager(FakeConfigManager):
    def get_glossary_data_version(self):  # pragma: no cover - 刻意缺失
        raise AssertionError("不应被调用")


class TestGlobalVersionCompatibility:
    def test_property_style_counter_refreshes_snapshot(self):
        manager = PropertyConfigManager((GlossaryRule("A", "甲", "zh"),))
        runtime = GlossaryRuntime(manager, None)
        assert runtime.snapshot("zh").rules[0].target == "甲"
        manager._rules = (GlossaryRule("A", "乙", "zh"),)
        manager.version += 1
        assert runtime.snapshot("zh").rules[0].target == "乙"

    def test_missing_counter_falls_back_to_sentinel(self):
        manager = NoVersionConfigManager((GlossaryRule("A", "甲", "zh"),))
        runtime = GlossaryRuntime(manager, None)
        assert runtime._global_version() == -1
        assert runtime.snapshot("zh").rules[0].target == "甲"


class TestSnapshotPublication:
    def test_concurrent_cold_requests_build_and_scan_once(self, monkeypatch):
        import threading
        from concurrent.futures import ThreadPoolExecutor
        from unittest.mock import Mock

        from src.application import glossary_runtime

        manager = global_manager(*(GlossaryRule(f"T{i}", str(i), "zh") for i in range(4)))
        runtime = GlossaryRuntime(manager, None, core_limit=1, source_lines=("T1 T2",))
        build = Mock(wraps=glossary_runtime.build_snapshot)
        monkeypatch.setattr(glossary_runtime, "build_snapshot", build)
        barrier = threading.Barrier(4)

        def fetch():
            barrier.wait()
            return runtime.snapshot("zh")

        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = [executor.submit(fetch) for _ in range(4)]
            snapshots = [future.result(timeout=5) for future in futures]
        assert build.call_count == 1
        assert all(snapshot is snapshots[0] for snapshot in snapshots)

    def test_snapshot_publishes_cache_atomically_after_build(self):
        """规则变化后并发调用不允许返回旧快照（审核发现 2）。"""
        import threading

        manager = FakeConfigManager((GlossaryRule("A", "甲", "zh"),))
        runtime = GlossaryRuntime(manager, None)
        assert runtime.snapshot("zh").rules[0].target == "甲"
        manager._rules = (GlossaryRule("A", "乙", "zh"),)
        manager.version += 1

        barrier = threading.Barrier(4)
        results: list[str] = []
        lock = threading.Lock()

        def probe():
            barrier.wait()
            snapshot = runtime.snapshot("zh")
            with lock:
                results.append(snapshot.rules[0].target)

        threads = [threading.Thread(target=probe) for _ in range(4)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        # 键与值必须原子发布：任何线程都不应拿到变化前的旧译名。
        assert set(results) == {"乙"}
