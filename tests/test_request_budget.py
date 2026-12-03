"""Single request-budget decision interface (review §8.2 / §8.6, spec A3)."""

import pytest

from src.application.batch_planner import plan_batches
from src.application.context_budget import resolve_long_budget, resolve_standard_budget
from src.application.request_budget import (
    ROLLOUT_LEGACY,
    ROLLOUT_TEMPORARY_OUTPUT,
    build_request_budget_inputs_from_estimates,
    resolve_request_budget,
)
from src.domain.translation_runtime import (
    BudgetDisposition,
    RequestBudgetBranch,
    ThinkingSnapshot,
    ThinkingState,
)


def snapshot(state: ThinkingState) -> ThinkingSnapshot:
    return ThinkingSnapshot.initial(run_id="run", attempt_id="attempt", state=state)


def long_budget(*, cap=393216):
    return resolve_long_budget(
        requested_context_tokens=300_000,
        model_context_tokens=1_000_000,
        model_max_output_tokens=cap,
    )


def resolve(*, input_estimate, output_basis, state, policy_version=3, cap=393216):
    budget = long_budget(cap=cap)
    inputs = build_request_budget_inputs_from_estimates(
        input_estimate=input_estimate,
        output_basis=output_basis,
        budget=budget,
        policy_version=policy_version,
    )
    return resolve_request_budget(
        inputs,
        thinking=snapshot(state),
        policy_version=policy_version,
        rollout_stage=ROLLOUT_TEMPORARY_OUTPUT,
    )


def test_documented_example_unknown_thinking_opens_remaining_space():
    decision = resolve(
        input_estimate=102_000,
        output_basis=100_000,
        state=ThinkingState.UNKNOWN,
    )
    assert decision.disposition is BudgetDisposition.READY
    assert decision.estimated_output_tokens == 150_000  # E
    assert decision.available_output_tokens == 192_000  # L
    assert decision.output_token_limit == 192_000  # Oreq = L
    assert decision.temporary_extra_tokens == 42_000
    assert decision.branch is RequestBudgetBranch.THINKING_TEMPORARY


def test_documented_example_verified_off_keeps_need_as_limit():
    decision = resolve(
        input_estimate=102_000,
        output_basis=100_000,
        state=ThinkingState.OFF_VERIFIED,
    )
    assert decision.estimated_output_tokens == 150_000
    assert decision.output_token_limit == 150_000
    assert decision.temporary_extra_tokens == 0
    assert decision.branch is RequestBudgetBranch.NONTHINKING


def test_off_requested_is_treated_as_not_off():
    decision = resolve(
        input_estimate=102_000,
        output_basis=100_000,
        state=ThinkingState.OFF_REQUESTED,
    )
    assert decision.branch is RequestBudgetBranch.THINKING_TEMPORARY
    assert decision.output_token_limit == decision.available_output_tokens


@pytest.mark.parametrize(
    "state",
    [ThinkingState.UNSUPPORTED, ThinkingState.INEFFECTIVE],
)
def test_unsupported_and_ineffective_use_temporary_branch(state):
    decision = resolve(input_estimate=102_000, output_basis=100_000, state=state)
    assert decision.branch is RequestBudgetBranch.THINKING_TEMPORARY


def test_output_need_above_available_requires_split_not_truncated_limit():
    decision = resolve(
        input_estimate=122_000,
        output_basis=120_000,
        state=ThinkingState.UNKNOWN,
    )
    assert decision.disposition is BudgetDisposition.SPLIT_REQUIRED
    assert decision.estimated_output_tokens == 180_000
    assert decision.available_output_tokens == 172_000
    assert decision.output_token_limit is None


def test_e_equal_l_is_allowed_and_has_zero_temporary_extra():
    decision = resolve(
        input_estimate=144_000,
        output_basis=100_000,
        state=ThinkingState.UNKNOWN,
    )
    assert decision.estimated_output_tokens == 150_000
    assert decision.available_output_tokens == 150_000
    assert decision.output_token_limit == 150_000
    assert decision.temporary_extra_tokens == 0


def test_policy_two_keeps_legacy_limit_even_when_unknown():
    decision = resolve(
        input_estimate=102_000,
        output_basis=100_000,
        state=ThinkingState.UNKNOWN,
        policy_version=2,
    )
    assert decision.output_token_limit == 150_000
    assert decision.branch is RequestBudgetBranch.LEGACY


def test_legacy_rollout_stage_never_uses_temporary_branch():
    budget = long_budget()
    inputs = build_request_budget_inputs_from_estimates(
        input_estimate=102_000,
        output_basis=100_000,
        budget=budget,
        policy_version=3,
    )
    decision = resolve_request_budget(
        inputs,
        thinking=snapshot(ThinkingState.UNKNOWN),
        policy_version=3,
        rollout_stage=ROLLOUT_LEGACY,
    )
    assert decision.output_token_limit == 150_000


def test_unknown_capacity_never_invents_a_global_cap():
    decision = resolve(
        input_estimate=102_000,
        output_basis=100_000,
        state=ThinkingState.UNKNOWN,
        cap=None,
    )
    assert decision.disposition is BudgetDisposition.READY
    assert decision.output_capacity is None
    assert decision.available_output_tokens is None
    assert decision.output_token_limit is None
    assert decision.branch is RequestBudgetBranch.UNKNOWN_CAP_COMPAT


def test_standard_mode_preserves_legacy_forward_behaviour():
    budget = resolve_standard_budget(
        configured_input_budget=6000,
        model_context_tokens=32768,
        model_max_output_tokens=256,
    )
    inputs = build_request_budget_inputs_from_estimates(
        input_estimate=20,
        output_basis=10,
        budget=budget,
    )
    decision = resolve_request_budget(
        inputs,
        thinking=snapshot(ThinkingState.UNKNOWN),
        policy_version=3,
        rollout_stage=ROLLOUT_TEMPORARY_OUTPUT,
    )
    assert decision.disposition is BudgetDisposition.LEGACY_FORWARD
    assert decision.output_token_limit == 256
    assert decision.branch is RequestBudgetBranch.LEGACY


def test_standard_mode_over_capacity_uses_legacy_forward():
    budget = resolve_standard_budget(
        configured_input_budget=6000,
        model_context_tokens=4096,
        model_max_output_tokens=8192,
    )
    inputs = build_request_budget_inputs_from_estimates(
        input_estimate=4000,
        output_basis=3000,
        budget=budget,
    )
    decision = resolve_request_budget(
        inputs,
        thinking=snapshot(ThinkingState.UNKNOWN),
        policy_version=3,
        rollout_stage=ROLLOUT_TEMPORARY_OUTPUT,
    )
    assert decision.disposition is BudgetDisposition.LEGACY_FORWARD
    assert decision.output_token_limit is None
    assert decision.limit_reason == "standard_legacy_forward_over_capacity"


def test_planner_preview_uses_same_need_and_marks_preview():
    budget = long_budget()
    plans = plan_batches(["x" * 400] * 40, range(40), budget=budget)
    assert plans
    for plan in plans:
        decision = plan.budget_decision
        assert decision is not None
        assert decision.preview is True
        assert decision.estimated_output_tokens == plan.output_budget_tokens
        assert plan.output_budget_tokens <= 393216


def test_engine_prepare_reads_one_latest_thinking_snapshot():
    from src.core.translation_execution_runtime import TranslationExecutionRuntime
    from src.core.translator import TranslationRunContext, TranslatorEngine
    from src.domain.translation_runtime import ThinkingEvidence

    budget = long_budget()
    context = TranslationRunContext(
        provider="deepseek",
        model_name="deepseek-flash",
        target_language="中文",
        base_prompt="",
        glossary_prompt="",
        system_prompt="",
        is_hunyuan=False,
        budget=budget,
        max_output_tokens=393216,
        model_context_tokens=1_000_000,
        thinking_disable_supported=True,
    )
    engine = TranslatorEngine.__new__(TranslatorEngine)
    runtime = TranslationExecutionRuntime(
        run_id="run",
        attempt_id="attempt",
        initial_state=ThinkingState.OFF_REQUESTED,
    )
    first = engine.prepare_request_budget(
        ["x" * 400], run_context=context, execution_runtime=runtime
    )
    assert first.preview is False
    assert first.branch is RequestBudgetBranch.THINKING_TEMPORARY
    assert first.observation_revision == 0

    runtime.record(
        ThinkingEvidence(state=ThinkingState.OFF_VERIFIED, evidence_code="reasoning_tokens_zero"),
        run_id="run",
        attempt_id="attempt",
    )
    second = engine.prepare_request_budget(
        ["x" * 400], run_context=context, execution_runtime=runtime
    )
    assert second.branch is RequestBudgetBranch.NONTHINKING
    assert second.observation_revision == 1
    assert second.output_token_limit == second.estimated_output_tokens


def test_invalid_rollout_stage_is_rejected():
    budget = long_budget()
    inputs = build_request_budget_inputs_from_estimates(
        input_estimate=10, output_basis=10, budget=budget
    )
    with pytest.raises(ValueError):
        resolve_request_budget(
            inputs,
            thinking=snapshot(ThinkingState.UNKNOWN),
            policy_version=3,
            rollout_stage="unknown",
        )
