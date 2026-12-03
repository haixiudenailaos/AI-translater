#!/usr/bin/env python3
"""Translation runtime value objects shared by admission, thinking and budgets.

These are frozen, dependency-free value objects.  They intentionally live in the
domain layer so that the application layer can depend on them without importing
``core`` runtime machinery (which would invert the dependency direction).

The objects describe *decisions and observations*, never secrets, request text,
prompt text, or reasoning content.
"""

from dataclasses import dataclass
from enum import Enum

#: Version of the model-identity / admission rule set implemented here.
ADMISSION_POLICY_VERSION = 3


class AdmissionVerdict(str, Enum):
    """Whether a run may translate with the configured model identity."""

    ALLOW = "allow"
    DENY = "deny"


class AdmissionSource(str, Enum):
    """Where the identity evidence came from."""

    OFFICIAL_EXACT = "official_exact"
    DECLARED_MAPPING = "declared_mapping"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class AdmissionDecision:
    """Immutable admission decision for one run / attempt / transport.

    ``identity_digest`` binds the normalized endpoint scheme, hostname,
    effective port and base path, canonical model, and declaration source
    and version. It never contains a secret.
    """

    verdict: AdmissionVerdict
    reason_code: str
    reason: str
    source: AdmissionSource
    version: int
    identity_digest: str
    warning_message: str | None = None

    @property
    def allowed(self) -> bool:
        return self.verdict is AdmissionVerdict.ALLOW


class ThinkingState(str, Enum):
    """Observed state of the model's thinking mode for one run/attempt."""

    OFF_VERIFIED = "off_verified"
    OFF_REQUESTED = "off_requested"
    UNKNOWN = "unknown"
    UNSUPPORTED = "unsupported"
    INEFFECTIVE = "ineffective"


#: States that must use the temporary output branch (treat as "not off").
TEMPORARY_THINKING_STATES: frozenset[ThinkingState] = frozenset(
    {
        ThinkingState.OFF_REQUESTED,
        ThinkingState.UNKNOWN,
        ThinkingState.UNSUPPORTED,
        ThinkingState.INEFFECTIVE,
    }
)


@dataclass(frozen=True, slots=True)
class ThinkingEvidence:
    """One safe observation about thinking mode (never reasoning text)."""

    state: ThinkingState
    evidence_code: str
    request_id: str = ""
    warning_message: str | None = None


@dataclass(frozen=True, slots=True)
class ThinkingSnapshot:
    """Immutable snapshot of the current thinking observation."""

    run_id: str
    attempt_id: str
    state: ThinkingState
    revision: int
    evidence_code: str
    request_id: str
    observed_at_monotonic: float

    @classmethod
    def initial(
        cls,
        *,
        run_id: str,
        attempt_id: str,
        state: ThinkingState = ThinkingState.UNKNOWN,
        observed_at_monotonic: float = 0.0,
    ) -> "ThinkingSnapshot":
        return cls(
            run_id=run_id,
            attempt_id=attempt_id,
            state=state,
            revision=0,
            evidence_code="initial",
            request_id="",
            observed_at_monotonic=observed_at_monotonic,
        )


class BudgetDisposition(str, Enum):
    """How a batch should be handled under the resolved request budget."""

    READY = "ready"
    SPLIT_REQUIRED = "split_required"
    UNSATISFIABLE = "unsatisfiable"
    LEGACY_FORWARD = "legacy_forward"


class RequestBudgetBranch(str, Enum):
    """Which output-quota branch produced ``output_token_limit``."""

    LEGACY = "legacy"
    NONTHINKING = "nonthinking"
    THINKING_TEMPORARY = "thinking_temporary"
    UNKNOWN_CAP_COMPAT = "unknown_cap_compat"


@dataclass(frozen=True, slots=True)
class RequestBudgetDecision:
    """Immutable, frozen budget decision for one actual request.

    ``estimated_output_tokens`` is the planned output *need* (E) and is never
    reduced to fit ``available_output_tokens``.  ``output_token_limit`` is the
    value actually sent as the provider's output parameter (Oreq), or ``None``
    when the compatibility path must not send one.
    """

    disposition: BudgetDisposition
    limit_reason: str
    estimated_input_tokens: int
    estimated_output_tokens: int
    output_capacity: int | None
    available_output_tokens: int | None
    output_token_limit: int | None
    branch: RequestBudgetBranch
    temporary_extra_tokens: int
    thinking_state: ThinkingState
    observation_revision: int
    policy_version: int
    input_digest: str
    preview: bool = False

    @property
    def ready(self) -> bool:
        return self.disposition in (
            BudgetDisposition.READY,
            BudgetDisposition.LEGACY_FORWARD,
        )


__all__ = [
    "ADMISSION_POLICY_VERSION",
    "TEMPORARY_THINKING_STATES",
    "AdmissionDecision",
    "AdmissionSource",
    "AdmissionVerdict",
    "BudgetDisposition",
    "RequestBudgetBranch",
    "RequestBudgetDecision",
    "ThinkingEvidence",
    "ThinkingSnapshot",
    "ThinkingState",
]
