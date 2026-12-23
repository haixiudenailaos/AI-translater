"""Dynamic per-batch glossary injection through the engine (plan §8/§9)."""

from src.application.glossary_runtime import GlossaryRuntime, build_snapshot
from src.core.translator import TranslatorEngine, resolve_batch_glossary
from src.domain.glossary import GlossaryRule


class GlossaryConfigManager:
    """Minimal config surface: static glossary + version counter."""

    def __init__(self, rules=()):
        self._app_config = {
            "target_language": "中文",
            "translation_prompt": "只翻译，不解释。",
            "batch_lines": 20,
            "batch_max_input_tokens": 12000,
            "translation_concurrency": 1,
        }
        self._api_config = {
            "provider": "test",
            "model_name": "test-model",
            "temperature": 0.0,
            "max_tokens": 2000,
            "context_window_tokens": 16000,
        }
        self._rules = tuple(rules)
        self.version = 1

    def get_app_config(self):
        return dict(self._app_config)

    def get_api_config(self):
        return dict(self._api_config)

    def get_glossary_prompt(self):
        return ""

    def get_glossary_rules(self, target_language=None):
        return self._rules

    def get_glossary_data_version(self):
        return self.version


class RecordingApi:
    """Enhanced-path API double capturing per-batch system prompts."""

    def __init__(self):
        self.system_prompts: list[str | None] = []
        self.requests: list[str] = []

    def recommended_concurrency(self, configured):
        return configured

    def recommended_input_budget(self, configured):
        return configured

    def translate_stream_enhanced(
        self, text, callback, context, stream_id=None, system_prompt=None
    ):
        self.system_prompts.append(system_prompt)
        self.requests.append(text)
        translated = []
        for line in text.splitlines():
            marker, source = line[:10], line[10:]
            translated.append(f"{marker}译:{source}")
        result = "\n".join(translated)
        callback(result)
        return result

    def reset_cancel(self):
        pass

    def cancel_requests(self):
        pass


def make_engine(rules=()):
    api = RecordingApi()
    engine = TranslatorEngine(GlossaryConfigManager(rules))
    engine.api = api
    return engine, api


def test_resolve_batch_glossary_returns_none_without_runtime():
    engine, _ = make_engine()
    run_context = engine.build_run_context()
    assert resolve_batch_glossary(run_context, ["一"]) is None


def test_dynamic_run_context_system_prompt_has_no_static_glossary():
    engine, _ = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
    runtime = GlossaryRuntime(engine.config_manager, None)
    engine.glossary_runtime = runtime
    run_context = engine.build_run_context()
    # 基础协议与术语段分离：任务级 system prompt 不再包含术语表。
    assert "术语库" not in (run_context.system_prompt or "")
    assert run_context.glossary_runtime is runtime


def test_batch_injection_appends_hit_rules_and_cache_digest():
    engine, _ = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
    runtime = GlossaryRuntime(engine.config_manager, None)
    engine.glossary_runtime = runtime
    run_context = engine.build_run_context()

    injection = resolve_batch_glossary(run_context, ["Alice 来了。"])
    assert injection is not None
    assert "Alice → 艾丽斯" in injection.system_prompt
    assert injection.cache_version
    snapshot = build_snapshot(
        target_language="中文", rules=(GlossaryRule("Alice", "艾丽斯", "中文"),)
    )
    assert injection.cache_version == snapshot.injection_digest(["Alice 来了。"])

    # 未命中批次仍带稳定核心术语表（§8 提示词顺序），但无本批命中段。
    miss = resolve_batch_glossary(run_context, ["无人名。"])
    assert miss is not None
    assert miss.cache_version  # 核心表属于真实输出依赖
    assert "【常用术语】" in miss.system_prompt
    assert "【术语库】" not in miss.system_prompt


def test_batch_injection_supports_more_than_300_matching_glossary_rules():
    rules = tuple(GlossaryRule(f"Name{i}", f"Target{i}", "中文") for i in range(301))
    engine, _ = make_engine(rules=rules)
    engine.glossary_runtime = GlossaryRuntime(engine.config_manager, None)
    injection = resolve_batch_glossary(
        engine.build_run_context(), [" ".join(r.source for r in rules)]
    )
    assert injection is not None
    assert injection.system_prompt.count(" → ") == 301


def test_unrelated_rule_change_does_not_change_batch_cache_version():
    engine, _ = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
    runtime = GlossaryRuntime(engine.config_manager, None, core_limit=1)
    engine.glossary_runtime = runtime
    run_context = engine.build_run_context()
    baseline = resolve_batch_glossary(run_context, ["Alice 来了。"]).cache_version

    engine.config_manager._rules = (
        GlossaryRule("Alice", "艾丽斯", "中文"),
        GlossaryRule("Bob", "鲍勃", "中文"),
    )
    engine.config_manager.version += 1
    after = resolve_batch_glossary(run_context, ["Alice 来了。"]).cache_version
    assert after == baseline

    engine.config_manager._rules = (GlossaryRule("Alice", "爱丽丝", "中文"),)
    engine.config_manager.version += 1
    changed = resolve_batch_glossary(run_context, ["Alice 来了。"]).cache_version
    assert changed != baseline


def test_runtime_snapshot_refreshes_between_batches():
    """规则修改只影响随后派发的批次：快照按需刷新。"""
    engine, _ = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
    runtime = GlossaryRuntime(engine.config_manager, None)
    engine.glossary_runtime = runtime
    run_context = engine.build_run_context()

    first = resolve_batch_glossary(run_context, ["Alice 来了。"])
    assert "艾丽斯" in first.system_prompt

    engine.config_manager._rules = (GlossaryRule("Alice", "爱丽丝", "中文"),)
    engine.config_manager.version += 1
    second = resolve_batch_glossary(run_context, ["Alice 来了。"])
    assert "爱丽丝" in second.system_prompt
    # 在途批次持有的旧对象不受影响。
    assert "艾丽斯" in first.system_prompt


def test_legacy_run_context_keeps_frozen_glossary_prompt():
    """无运行时时保持任务级冻结语义（队列/旧路径不回归）。"""
    engine, _ = make_engine()
    engine.config_manager.get_glossary_prompt = lambda: "- 旧词 → 旧译\n"
    run_context = engine.build_run_context()
    assert run_context.glossary_runtime is None
    assert resolve_batch_glossary(run_context, ["一"]) is None
    assert "旧词" in (run_context.glossary_prompt or "")


def test_editor_run_injects_batch_glossary_into_system_prompt():
    engine, api = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
    runtime = GlossaryRuntime(engine.config_manager, None)
    engine.glossary_runtime = runtime

    captured = []
    original = engine._translate_batch

    def spy(batch_lines, *args, **kwargs):
        captured.append(kwargs.get("batch_glossary"))
        return original(batch_lines, *args, **kwargs)

    engine._translate_batch = spy

    content = "Alice 在这里。\n今天天气好。"
    completed = []
    engine.translate_fast_mode(
        content,
        lambda *_a: None,
        lambda r: completed.append(r),
    )
    assert completed and completed[0].status.value == "succeeded"
    assert len(captured) == 1
    injection = captured[0]
    assert injection is not None
    # 第一批命中 Alice：系统提示词含术语段；第二批未命中：术语段为空。
    assert "Alice → 艾丽斯" in api.system_prompts[0]
    assert injection.system_prompt and "Alice" in injection.system_prompt


def test_editor_run_without_runtime_keeps_static_prompt():
    """无动态运行时：旧行为完全不变（兼容回归）。"""
    engine, api = make_engine()
    engine.config_manager.get_glossary_prompt = lambda: "- 旧词 → 旧译\n"
    completed = []
    engine.translate_fast_mode(
        "一行原文。",
        lambda *_a: None,
        lambda r: completed.append(r),
    )
    assert completed and completed[0].status.value == "succeeded"
    assert api.system_prompts and "旧词" in api.system_prompts[0]


class ExplodingRuntime:
    """snapshot() 必抛的替身：验证术语故障不阻断翻译（审核发现 3）。"""

    def snapshot(self, _target_language):
        raise OSError("术语库读取失败")


def test_resolve_batch_glossary_swallows_runtime_failures():
    engine, _ = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
    run_context = engine.build_run_context()
    object.__setattr__(run_context, "glossary_runtime", ExplodingRuntime())
    assert resolve_batch_glossary(run_context, ["Alice 来了。"]) is None


class TestQueueJobCarriesSnapshot:
    def test_batch_job_carries_and_replaces_snapshot(self):
        """恢复子批次经 replace 继承同一快照对象（§8/审核发现 4）。"""
        from dataclasses import replace as _replace

        from src.core.queue_scheduler import BatchJob

        engine, _ = make_engine(rules=(GlossaryRule("Alice", "艾丽斯", "中文"),))
        runtime = GlossaryRuntime(engine.config_manager, None)
        engine.glossary_runtime = runtime
        run_context = engine.build_run_context()
        injection = resolve_batch_glossary(run_context, ["Alice 来了。"])
        assert injection is not None
        job = BatchJob(
            task_id="t",
            attempt_id="a",
            batch_id=0,
            source_indices=(0,),
            source_lines=("Alice 来了。",),
            estimated_input_tokens=10,
            run_context=run_context,
            batch_glossary=injection,
        )
        child = _replace(job, batch_id=1, source_indices=(0,), source_lines=("Alice 来了。",))
        assert child.batch_glossary is injection  # 重试沿用原批快照
