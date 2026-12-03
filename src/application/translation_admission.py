#!/usr/bin/env python3
"""Model admission policy (implementation review §7.2 / §7.3, spec A1).

Pure functions only: no Tk, no HTTP, no disk, no secret access.  The rule is
intentionally narrow:

* Only the exact official hostname ``api.deepseek.com`` plus the exact,
  case-sensitive model identifier ``deepseek-v4-pro`` is identified as an
  official Pro model. Substring matching, prefixes and display names are
  never used. Identified Pro models are allowed with a slow warning.
* A non-official endpoint is identified only when the configuration explicitly
  declares that *exact endpoint + exact model* maps to ``deepseek_pro`` via
  ``pro_model_declarations``.  Undeclared third-party models stay unknown and
  are allowed, because the local policy cannot prove what an opaque proxy is.
* Unknown identities are allowed with ``AdmissionSource.UNKNOWN``; thinking
  mode support is deliberately **not** part of the deny decision.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import cast
from urllib.parse import urlsplit

from ..config.translation_profile import normalize_openai_base_url
from ..domain.errors import TranslationAdmissionError
from ..domain.translation_runtime import (
    ADMISSION_POLICY_VERSION,
    AdmissionDecision,
    AdmissionSource,
    AdmissionVerdict,
)

#: Stable prefix for policy denials.  The main UI uses it to classify the
#: opaque worker message as MODEL_POLICY without parsing provider text.
ADMISSION_DENIAL_MARKER = "模型准入被拒绝："

OFFICIAL_DEEPSEEK_HOST = "api.deepseek.com"
#: Exact official Pro identifiers verified in this version of the rule set.
OFFICIAL_PRO_MODELS: frozenset[str] = frozenset({"deepseek-v4-pro"})
#: Official models whose thinking mode can be disabled with the DeepSeek body.
OFFICIAL_THINKING_DISABLE_MODELS: frozenset[str] = frozenset(
    {"deepseek-flash", "deepseek-v4-flash"}
)
#: Configuration key holding explicit endpoint+model identity declarations.
PRO_DECLARATIONS_KEY = "pro_model_declarations"
PRO_SLOW_WARNING = "当前使用 DeepSeek Pro，翻译可能会很慢；任务将继续执行。"

_ASCII_WHITESPACE = " \t\n\r\f\v"


def canonical_model_name(value: object) -> str:
    """Return the model identifier with ASCII surrounding whitespace removed.

    Matching stays case-sensitive: ``DeepSeek-V4-Pro`` is not treated as the
    verified ``deepseek-v4-pro`` identity and therefore remains unknown.
    """
    if not isinstance(value, str):
        return ""
    return value.strip(_ASCII_WHITESPACE)


def canonical_hostname(value: object) -> str:
    """Extract a lower-case hostname from a URL or return ``""``."""
    if not isinstance(value, str) or not value.strip():
        return ""
    try:
        hostname = urlsplit(value.strip()).hostname
    except ValueError:
        return ""
    if not hostname:
        return ""
    # A single trailing dot is the same DNS name (absolute FQDN form).
    return hostname.rstrip(".")


def _transport_endpoint_identity(value: object) -> tuple[str, str, int | None, str]:
    """Bind the actual API root independently of hostname-based model rules.

    Reuse the transport's normalization (including completion-suffix removal),
    then fold host case and default ports. Keep the base path case-sensitive.
    Invalid endpoints receive a sentinel identity; the transport validator
    rejects them before use. No URL credentials enter the digest material.
    """
    if not isinstance(value, str):
        return ("invalid", "", None, "")
    try:
        endpoint = normalize_openai_base_url(value)
        parsed = urlsplit(endpoint)
        port = parsed.port
        if port is None:
            port = 443 if parsed.scheme == "https" else 80
        return (parsed.scheme, canonical_hostname(endpoint), port, parsed.path)
    except ValueError:
        return ("invalid", "", None, "")


def _iter_declarations(api_config: Mapping[str, object]) -> Iterable[Mapping[str, object]]:
    raw = api_config.get(PRO_DECLARATIONS_KEY)
    if not isinstance(raw, list | tuple):
        return ()
    declarations: list[Mapping[str, object]] = []
    for item in cast("Iterable[object]", raw):
        if isinstance(item, Mapping):
            declarations.append(cast("Mapping[str, object]", item))
    return declarations


def _declared_pro_identity(
    api_config: Mapping[str, object], *, host: str, model: str
) -> Mapping[str, object] | None:
    """Return the matching explicit declaration, if any.

    The declaration must bind the exact host and exact model; a declaration
    for another endpoint is never reused just because the model name matches.
    """
    if not host or not model:
        return None
    for declaration in _iter_declarations(api_config):
        declared_host = canonical_hostname(declaration.get("host"))
        declared_model = canonical_model_name(declaration.get("model"))
        identity = declaration.get("identity")
        if identity == "deepseek_pro" and declared_host == host and declared_model == model:
            return declaration
    return None


def _identity_digest(
    *,
    endpoint: tuple[str, str, int | None, str],
    model: str,
    source: AdmissionSource,
    declaration_version: object = "",
) -> str:
    material = json.dumps(
        [
            f"admission-v{ADMISSION_POLICY_VERSION}",
            endpoint,
            model,
            source.value,
            str(declaration_version),
        ],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]


def resolve_translation_admission(api_config: Mapping[str, object]) -> AdmissionDecision:
    """Resolve the immutable admission decision for one configuration snapshot."""
    host = canonical_hostname(api_config.get("base_url"))
    endpoint = _transport_endpoint_identity(api_config.get("base_url"))
    model = canonical_model_name(api_config.get("model_name"))

    if host == OFFICIAL_DEEPSEEK_HOST:
        if model in OFFICIAL_PRO_MODELS:
            return AdmissionDecision(
                verdict=AdmissionVerdict.ALLOW,
                reason_code="official_pro_model_allowed_with_warning",
                reason=PRO_SLOW_WARNING,
                warning_message=PRO_SLOW_WARNING,
                source=AdmissionSource.OFFICIAL_EXACT,
                version=ADMISSION_POLICY_VERSION,
                identity_digest=_identity_digest(
                    endpoint=endpoint, model=model, source=AdmissionSource.OFFICIAL_EXACT
                ),
            )
        return AdmissionDecision(
            verdict=AdmissionVerdict.ALLOW,
            reason_code="official_model_allowed",
            reason="官方端点模型允许翻译。",
            source=AdmissionSource.OFFICIAL_EXACT,
            version=ADMISSION_POLICY_VERSION,
            identity_digest=_identity_digest(
                endpoint=endpoint, model=model, source=AdmissionSource.OFFICIAL_EXACT
            ),
        )

    declaration = _declared_pro_identity(api_config, host=host, model=model)
    if declaration is not None:
        return AdmissionDecision(
            verdict=AdmissionVerdict.ALLOW,
            reason_code="declared_pro_mapping_allowed_with_warning",
            reason=PRO_SLOW_WARNING,
            warning_message=PRO_SLOW_WARNING,
            source=AdmissionSource.DECLARED_MAPPING,
            version=ADMISSION_POLICY_VERSION,
            identity_digest=_identity_digest(
                endpoint=endpoint,
                model=model,
                source=AdmissionSource.DECLARED_MAPPING,
                declaration_version=declaration.get("version", ""),
            ),
        )

    return AdmissionDecision(
        verdict=AdmissionVerdict.ALLOW,
        reason_code="unknown_identity_allowed",
        reason=(
            "当前端点或模型身份未核实；本地规则无法证明其是否为 Pro。" "将按正常服务校验继续。"
        ),
        source=AdmissionSource.UNKNOWN,
        version=ADMISSION_POLICY_VERSION,
        identity_digest=_identity_digest(
            endpoint=endpoint, model=model, source=AdmissionSource.UNKNOWN
        ),
    )


def require_translation_admission(decision: AdmissionDecision) -> None:
    """Raise a typed policy error when ``decision`` denies translation."""
    if decision.allowed:
        return
    raise TranslationAdmissionError(
        decision.reason,
        reason_code=decision.reason_code,
        source=decision.source.value,
        policy_version=decision.version,
    )


def supports_thinking_disable(api_config: Mapping[str, object]) -> bool:
    """Whether the verified DeepSeek body-level thinking switch may be sent.

    Only the exact official host plus the verified flash identifiers inherit
    this capability; a third-party endpoint with the same model string does
    not.  This is capability information, not an admission decision.
    """
    host = canonical_hostname(api_config.get("base_url"))
    model = canonical_model_name(api_config.get("model_name"))
    provider = api_config.get("provider")
    return (
        host == OFFICIAL_DEEPSEEK_HOST
        and provider == "deepseek"
        and model in OFFICIAL_THINKING_DISABLE_MODELS
    )


__all__ = [
    "ADMISSION_DENIAL_MARKER",
    "OFFICIAL_DEEPSEEK_HOST",
    "OFFICIAL_PRO_MODELS",
    "OFFICIAL_THINKING_DISABLE_MODELS",
    "PRO_DECLARATIONS_KEY",
    "canonical_hostname",
    "canonical_model_name",
    "require_translation_admission",
    "resolve_translation_admission",
    "supports_thinking_disable",
]
