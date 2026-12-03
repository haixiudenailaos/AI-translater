#!/usr/bin/env python3
"""Single pure request-budget decision entry (review §8.6, spec A3).

Both planning preview and every actual request use this module.  Callers must
not re-implement the ``E`` / ``L`` / ``Oreq`` arithmetic:

* ``E`` (estimated output need) never shrinks to fit the available space.
* ``L`` (available output upper bound) is
  ``min(K, C - S - I_safe)`` for LONG mode with a known output capacity.
* ``Oreq`` is the value actually sent as the provider output parameter.
  Without policy 3 it equals ``E`` (legacy behaviour).  Under policy 3 and an
  unknown/unverified thinking state it equals ``L`` (temporary branch).
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from dataclasses import replace as dataclass_replace

from ..domain.translation_policy import (
    ContextMode,
    ResolvedContextBudget,
)
from ..domain.translation_runtime import (
    TEMPORARY_THINKING_STATES,
    BudgetDisposition,
    RequestBudgetBranch,
    RequestBudgetDecision,
    ThinkingSnapshot,
    ThinkingState,
)
from ..utils.token_estimator import estimate_tokens
from .context_budget import output_budget_for_batch

#: Rollout stages for the decision interface.
ROLLOUT_LEGACY = "legacy"
ROLLOUT_TEMPORARY_OUTPUT = "temporary_output"
_VALID_ROLLOUT_STAGES = frozenset({ROLLOUT_LEGACY, ROLLOUT_TEMPORARY_OUTPUT})


def estimate_rendered_request_tokens(
    *,
    system_prompt: str,
    user_prompt: str,
    output_reserve_tokens: int = 0,
    safety_margin_tokens: int = 64,
    message_overhead_tokens: int = 16,
) -> int:
    """Budget a rendered auxiliary chat request without translation line markers.

    This is an estimate, including both messages, output reservation and a
    safety margin; it does not promise a provider-specific tokenizer count.
    """
    return (
        estimate_tokens(system_prompt + "\n" + user_prompt)
        + max(0, message_overhead_tokens)
        + max(0, output_reserve_tokens)
        + max(0, safety_margin_tokens)
    )


#: Policy version at which the temporary output branch becomes active.
TEMPORARY_OUTPUT_POLICY_VERSION = 3


@dataclass(frozen=True, slots=True)
class RequestBudgetProfile:
    """Fixed adapter information; never re-guessed from provider names here."""

    mode: ContextMode = ContextMode.STANDARD
    #: Whether the adapter knows how to send an output-token parameter.
    output_parameter_known: bool = True
    #: Known extra per-request message overhead (stage 1 keeps this at 0).
    message_overhead_tokens: int = 0
    #: ``generic`` (line markers) or ``hunyuan``.  Stage 1 keeps the existing
    #: measurement algorithm unchanged for both paths.
    protocol_kind: str = "generic"


@dataclass(frozen=True, slots=True)
class RequestBudgetInputs:
    """Incrementally constructible inputs for one batch/group."""

    input_estimate: int
    output_basis: int
    effective_context_tokens: int
    safety_margin_tokens: int
    batch_budget_tokens: int
    model_output_capacity: int | None
    max_input_tokens: int | None
    model_context_tokens: int | None
    mode: ContextMode
    policy_version: int
    input_digest: str


def _input_digest(inputs: RequestBudgetInputs) -> str:
    """Stable, cheap input fingerprint; not a security boundary."""
    return (
        f"rb{inputs.policy_version}:{inputs.mode.value}:"
        f"{inputs.input_estimate}:{inputs.output_basis}:"
        f"{inputs.effective_context_tokens}:{inputs.safety_margin_tokens}:"
        f"{inputs.model_output_capacity}:{inputs.max_input_tokens}"
    )


def build_request_budget_inputs(
    source_lines: Sequence[str],
    *,
    system_prompt: str,
    budget: ResolvedContextBudget,
    request_profile: RequestBudgetProfile | None = None,
) -> RequestBudgetInputs:
    """Estimate input/output basis using the existing measurement algorithm.

    Stage 1 must stay behaviour-equivalent: the same marked-line estimate and
    the same protocol text as the planner are used.  A different tokenizer or
    newline billing rule is a separate, versioned change.
    """
    profile = request_profile or RequestBudgetProfile(mode=budget.mode)
    fixed_tokens = estimate_tokens(system_prompt or "") + max(
        0, int(profile.message_overhead_tokens)
    )
    basis = 0
    # Deferred import: batch_planner depends on this module for previews.
    from .batch_planner import line_marker

    for position, source_line in enumerate(source_lines, start=1):
        basis += estimate_tokens(line_marker(position) + source_line + "\n")

    return build_request_budget_inputs_from_estimates(
        input_estimate=fixed_tokens + basis,
        output_basis=basis,
        budget=budget,
        policy_version=budget.policy_version,
    )


def build_request_budget_inputs_from_estimates(
    *,
    input_estimate: int,
    output_basis: int,
    budget: ResolvedContextBudget,
    policy_version: int | None = None,
) -> RequestBudgetInputs:
    """Incrementally construct inputs for the planner's candidate trial."""
    inputs = RequestBudgetInputs(
        input_estimate=max(0, int(input_estimate)),
        output_basis=max(0, int(output_basis)),
        effective_context_tokens=budget.effective_context_tokens,
        safety_margin_tokens=budget.safety_margin_tokens,
        batch_budget_tokens=budget.batch_budget_tokens,
        model_output_capacity=budget.model_max_output_tokens,
        max_input_tokens=budget.max_input_tokens,
        model_context_tokens=budget.model_context_tokens,
        mode=budget.mode,
        policy_version=budget.policy_version if policy_version is None else int(policy_version),
        input_digest="",
    )
    return dataclass_replace(inputs, input_digest=_input_digest(inputs))


_PREVIEW_THINKING = ThinkingSnapshot.initial(
    run_id="preview",
    attempt_id="preview",
    state=ThinkingState.UNKNOWN,
)


def preview_thinking_snapshot() -> ThinkingSnapshot:
    """Snapshot used by planning previews: no request has observed anything."""
    return _PREVIEW_THINKING


def resolve_preview_budget(
    *,
    input_estimate: int,
    output_basis: int,
    budget: ResolvedContextBudget,
    rollout_stage: str = ROLLOUT_TEMPORARY_OUTPUT,
) -> RequestBudgetDecision:
    """Planner preview decision; distinct from the final request decision."""
    inputs = build_request_budget_inputs_from_estimates(
        input_estimate=input_estimate,
        output_basis=output_basis,
        budget=budget,
    )
    return resolve_request_budget(
        inputs,
        thinking=preview_thinking_snapshot(),
        policy_version=inputs.policy_version,
        rollout_stage=rollout_stage,
        preview=True,
    )


def _standard_output_need(inputs: RequestBudgetInputs) -> int:
    return output_budget_for_batch(
        _synthetic_budget(inputs),
        inputs.output_basis,
    )


def _synthetic_budget(inputs: RequestBudgetInputs) -> ResolvedContextBudget:
    """Reconstruct the minimal budget view needed for the shared output formula."""
    return ResolvedContextBudget(
        mode=inputs.mode,
        requested_context_tokens=inputs.effective_context_tokens,
        effective_context_tokens=inputs.effective_context_tokens,
        safety_margin_tokens=inputs.safety_margin_tokens,
        batch_budget_tokens=inputs.batch_budget_tokens,
        max_batch_lines=None,
        max_input_tokens=inputs.max_input_tokens,
        model_max_output_tokens=inputs.model_output_capacity,
        model_context_tokens=inputs.model_context_tokens,
        policy_version=inputs.policy_version,
    )


def _decision(
    *,
    inputs: RequestBudgetInputs,
    thinking: ThinkingSnapshot,
    disposition: BudgetDisposition,
    limit_reason: str,
    estimated_output_tokens: int,
    available_output_tokens: int | None,
    output_token_limit: int | None,
    branch: RequestBudgetBranch,
    temporary_extra_tokens: int,
    preview: bool,
) -> RequestBudgetDecision:
    return RequestBudgetDecision(
        disposition=disposition,
        limit_reason=limit_reason,
        estimated_input_tokens=inputs.input_estimate,
        estimated_output_tokens=estimated_output_tokens,
        output_capacity=inputs.model_output_capacity,
        available_output_tokens=available_output_tokens,
        output_token_limit=output_token_limit,
        branch=branch,
        temporary_extra_tokens=temporary_extra_tokens,
        thinking_state=thinking.state,
        observation_revision=thinking.revision,
        policy_version=inputs.policy_version,
        input_digest=inputs.input_digest,
        preview=preview,
    )


def resolve_request_budget(
    inputs: RequestBudgetInputs,
    *,
    thinking: ThinkingSnapshot,
    policy_version: int,
    rollout_stage: str,
    preview: bool = False,
) -> RequestBudgetDecision:
    """Resolve the immutable request-budget decision for one batch/group."""
    if rollout_stage not in _VALID_ROLLOUT_STAGES:
        raise ValueError(f"未知的预算启用阶段: {rollout_stage!r}")

    if inputs.mode is ContextMode.STANDARD:
        return _resolve_standard(inputs, thinking=thinking, preview=preview)

    return _resolve_long(
        inputs,
        thinking=thinking,
        policy_version=policy_version,
        rollout_stage=rollout_stage,
        preview=preview,
    )


def _resolve_standard(
    inputs: RequestBudgetInputs,
    *,
    thinking: ThinkingSnapshot,
    preview: bool,
) -> RequestBudgetDecision:
    """Preserve the historical STANDARD input-budget + fixed-reserve semantics."""
    output_need = _standard_output_need(inputs)
    cap = inputs.model_output_capacity
    if cap is None:
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.LEGACY_FORWARD,
            limit_reason="output_capacity_unknown",
            estimated_output_tokens=output_need,
            available_output_tokens=None,
            output_token_limit=None,
            branch=RequestBudgetBranch.LEGACY,
            temporary_extra_tokens=0,
            preview=preview,
        )

    context_room = (inputs.model_context_tokens or 32768) - inputs.input_estimate - 1024
    available = min(cap, context_room)
    if available <= 0 or output_need > available:
        # STANDARD keeps the historical "至少推进一行，由 provider 判定"
        # behaviour: never apply the LONG split/unsatisfiable rejection and
        # never shrink the need into a fake request quota.  No output parameter
        # is sent, so the provider decides what it can generate.
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.LEGACY_FORWARD,
            limit_reason="standard_legacy_forward_over_capacity",
            estimated_output_tokens=output_need,
            available_output_tokens=max(0, available),
            output_token_limit=None,
            branch=RequestBudgetBranch.LEGACY,
            temporary_extra_tokens=0,
            preview=preview,
        )
    return _decision(
        inputs=inputs,
        thinking=thinking,
        disposition=BudgetDisposition.LEGACY_FORWARD,
        limit_reason="legacy_forward",
        estimated_output_tokens=output_need,
        available_output_tokens=available,
        output_token_limit=output_need,
        branch=RequestBudgetBranch.LEGACY,
        temporary_extra_tokens=0,
        preview=preview,
    )


def _resolve_long(
    inputs: RequestBudgetInputs,
    *,
    thinking: ThinkingSnapshot,
    policy_version: int,
    rollout_stage: str,
    preview: bool,
) -> RequestBudgetDecision:
    output_need = output_budget_for_batch(_synthetic_budget(inputs), inputs.output_basis)
    cap = inputs.model_output_capacity

    if inputs.max_input_tokens is not None and inputs.input_estimate > inputs.max_input_tokens:
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.SPLIT_REQUIRED,
            limit_reason="input_advice_exceeded",
            estimated_output_tokens=output_need,
            available_output_tokens=None,
            output_token_limit=None,
            branch=RequestBudgetBranch.LEGACY,
            temporary_extra_tokens=0,
            preview=preview,
        )

    if cap is None:
        # Unknown output capacity: never guess a global cap, never send Oreq.
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.READY,
            limit_reason="output_capacity_unknown",
            estimated_output_tokens=output_need,
            available_output_tokens=None,
            output_token_limit=None,
            branch=RequestBudgetBranch.UNKNOWN_CAP_COMPAT,
            temporary_extra_tokens=0,
            preview=preview,
        )

    available = min(cap, inputs.batch_budget_tokens - inputs.input_estimate)
    if available <= 0:
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.UNSATISFIABLE,
            limit_reason="input_exceeds_budget",
            estimated_output_tokens=output_need,
            available_output_tokens=0,
            output_token_limit=None,
            branch=RequestBudgetBranch.LEGACY,
            temporary_extra_tokens=0,
            preview=preview,
        )
    if output_need > available:
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.SPLIT_REQUIRED,
            limit_reason="output_demand_exceeds_available",
            estimated_output_tokens=output_need,
            available_output_tokens=available,
            output_token_limit=None,
            branch=RequestBudgetBranch.LEGACY,
            temporary_extra_tokens=0,
            preview=preview,
        )

    temporary = (
        policy_version >= TEMPORARY_OUTPUT_POLICY_VERSION
        and rollout_stage == ROLLOUT_TEMPORARY_OUTPUT
        and thinking.state in TEMPORARY_THINKING_STATES
    )
    if temporary:
        # Open only the remaining space to completion.  This is a bounded
        # convenience, not an estimate of the model's reasoning demand.
        return _decision(
            inputs=inputs,
            thinking=thinking,
            disposition=BudgetDisposition.READY,
            limit_reason="thinking_temporary_output",
            estimated_output_tokens=output_need,
            available_output_tokens=available,
            output_token_limit=available,
            branch=RequestBudgetBranch.THINKING_TEMPORARY,
            temporary_extra_tokens=available - output_need,
            preview=preview,
        )

    branch = (
        RequestBudgetBranch.NONTHINKING
        if thinking.state is ThinkingState.OFF_VERIFIED
        and policy_version >= TEMPORARY_OUTPUT_POLICY_VERSION
        else RequestBudgetBranch.LEGACY
    )
    return _decision(
        inputs=inputs,
        thinking=thinking,
        disposition=BudgetDisposition.READY,
        limit_reason="ready",
        estimated_output_tokens=output_need,
        available_output_tokens=available,
        output_token_limit=output_need,
        branch=branch,
        temporary_extra_tokens=0,
        preview=preview,
    )


__all__ = [
    "ROLLOUT_LEGACY",
    "ROLLOUT_TEMPORARY_OUTPUT",
    "TEMPORARY_OUTPUT_POLICY_VERSION",
    "RequestBudgetInputs",
    "RequestBudgetProfile",
    "build_request_budget_inputs",
    "build_request_budget_inputs_from_estimates",
    "preview_thinking_snapshot",
    "resolve_preview_budget",
    "resolve_request_budget",
]
