"""Per-run thinking observation state machine (review §8.5, spec A2)."""

from src.core.translation_execution_runtime import (
    ThinkingObservation,
    TranslationExecutionRuntime,
)
from src.domain.translation_runtime import (
    ThinkingEvidence,
    ThinkingSnapshot,
    ThinkingState,
)


def evidence(state, code="test"):
    return ThinkingEvidence(state=state, evidence_code=code)


def test_initial_state_and_revision_bump():
    observation = ThinkingObservation(
        run_id="run",
        attempt_id="attempt",
        initial_state=ThinkingState.OFF_REQUESTED,
    )
    initial = observation.snapshot()
    assert initial.state is ThinkingState.OFF_REQUESTED
    assert initial.revision == 0

    verified = observation.record(evidence(ThinkingState.OFF_VERIFIED, "zero_reasoning"))
    assert verified.state is ThinkingState.OFF_VERIFIED
    assert verified.revision == 1

    unchanged = observation.record(evidence(ThinkingState.OFF_VERIFIED, "zero_reasoning"))
    assert unchanged.revision == 1


def test_ineffective_is_absorbing_and_not_reset_by_late_normal_result():
    observation = ThinkingObservation(run_id="run", attempt_id="attempt")
    observed = observation.record(evidence(ThinkingState.INEFFECTIVE, "reasoning_content_nonempty"))
    assert observed.state is ThinkingState.INEFFECTIVE
    revision = observed.revision

    # A parallel request that saw no reasoning must not reset the state.
    observation.record(evidence(ThinkingState.OFF_VERIFIED, "reasoning_tokens_zero"))
    observation.record(evidence(ThinkingState.UNKNOWN, "missing_details"))
    snapshot = observation.snapshot()
    assert snapshot.state is ThinkingState.INEFFECTIVE
    assert snapshot.revision == revision


def test_unknown_evidence_never_downgrades_requested_or_verified():
    observation = ThinkingObservation(run_id="run", attempt_id="attempt")
    observation.record(evidence(ThinkingState.OFF_REQUESTED, "request_sent"))
    assert observation.snapshot().state is ThinkingState.OFF_REQUESTED
    observation.record(evidence(ThinkingState.UNKNOWN, "no_reasoning_field"))
    assert observation.snapshot().state is ThinkingState.OFF_REQUESTED


def test_unsupported_is_not_overwritten_by_late_zero_reasoning():
    observation = ThinkingObservation(run_id="run", attempt_id="attempt")
    observation.record(evidence(ThinkingState.UNSUPPORTED, "unknown_service"))
    assert observation.snapshot().state is ThinkingState.UNSUPPORTED
    observation.record(evidence(ThinkingState.OFF_VERIFIED, "reasoning_tokens_zero"))
    assert observation.snapshot().state is ThinkingState.UNSUPPORTED


def test_warning_claimed_once_per_run_attempt():
    observation = ThinkingObservation(run_id="run", attempt_id="attempt")
    assert observation.claim_warning(run_id="run", attempt_id="attempt") is True
    assert observation.claim_warning(run_id="run", attempt_id="attempt") is False
    assert observation.claim_warning(run_id="other", attempt_id="attempt") is False
    assert observation.claim_warning(run_id="run", attempt_id="other") is False


def test_runtime_drops_evidence_from_another_attempt():
    runtime = TranslationExecutionRuntime(run_id="run", attempt_id="a1")
    runtime.record(
        evidence(ThinkingState.INEFFECTIVE),
        run_id="run",
        attempt_id="old-attempt",
    )
    assert runtime.snapshot().state is ThinkingState.UNKNOWN

    runtime.record(
        evidence(ThinkingState.INEFFECTIVE),
        run_id="run",
        attempt_id="a1",
    )
    assert runtime.snapshot().state is ThinkingState.INEFFECTIVE


def test_snapshot_value_object_has_no_reasoning_text_field():
    snapshot = ThinkingSnapshot.initial(run_id="run", attempt_id="attempt")
    assert set(snapshot.__slots__) == {
        "run_id",
        "attempt_id",
        "state",
        "revision",
        "evidence_code",
        "request_id",
        "observed_at_monotonic",
    }
