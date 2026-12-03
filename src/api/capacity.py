#!/usr/bin/env python3
"""Provider-boundary recognition of explicit context-capacity failures (R1).

Only an exact, known provider template qualifies.  A generic 400, auth error,
quota error, content refusal or a body containing "token"/"context" by itself
must keep its original classification and must never trigger content splitting.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass

from ..application.translation_admission import canonical_hostname, canonical_model_name


@dataclass(frozen=True, slots=True)
class CapacityEvidence:
    """Bounded, safe evidence code; never carries request/response text."""

    code: str


def classify_context_capacity_failure(
    status_code: int,
    error_payload: str,
    *,
    request_profile: Mapping[str, object] | None = None,
) -> CapacityEvidence | None:
    """Accept only a machine-readable code on an explicitly scoped adapter.

    This adapter understands the explicit ``context_length_exceeded`` code;
    it does not assume a provider always supplies one. Text templates and
    additional endpoints need separate reviewed rules. Unknown stays unknown.
    """
    if status_code != 400 or not error_payload or request_profile is None:
        return None
    host = canonical_hostname(request_profile.get("base_url"))
    model = canonical_model_name(request_profile.get("model_name"))
    if not (
        host == "api.deepseek.com"
        and model in {"deepseek-flash", "deepseek-v4-flash", "deepseek-v4-pro"}
    ):
        return None
    try:
        payload = json.loads(error_payload)
    except (ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    error = payload.get("error")
    if not isinstance(error, dict):
        return None
    if error.get("code") == "context_length_exceeded":
        return CapacityEvidence("context_length_exceeded")
    return None


__all__ = ["CapacityEvidence", "classify_context_capacity_failure"]
