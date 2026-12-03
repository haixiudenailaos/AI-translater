"""Model admission policy (review §7.2 / §7.3, spec A1)."""

import hashlib
from dataclasses import replace

import pytest

from src.application.error_handling import ErrorCategory, classify_error
from src.application.translation_admission import (
    PRO_DECLARATIONS_KEY,
    require_translation_admission,
    resolve_translation_admission,
    supports_thinking_disable,
)
from src.domain.errors import TranslationAdmissionError
from src.domain.translation_runtime import AdmissionSource, AdmissionVerdict


def official(model: str, **overrides):
    config = {
        "provider": "deepseek",
        "base_url": "https://api.deepseek.com",
        "model_name": model,
    }
    config.update(overrides)
    return config


def test_official_flash_is_allowed_with_official_source():
    decision = resolve_translation_admission(official("deepseek-flash"))
    assert decision.verdict is AdmissionVerdict.ALLOW
    assert decision.source is AdmissionSource.OFFICIAL_EXACT
    assert decision.allowed


def test_official_pro_is_allowed_with_nonblocking_warning():
    decision = resolve_translation_admission(official("deepseek-v4-pro"))
    assert decision.verdict is AdmissionVerdict.ALLOW
    assert decision.reason_code == "official_pro_model_allowed_with_warning"
    assert "可能会很慢" in decision.warning_message
    assert decision.source is AdmissionSource.OFFICIAL_EXACT


def test_pro_identifier_is_trimmed_but_case_sensitive():
    assert (
        resolve_translation_admission(official("  deepseek-v4-pro\t")).verdict
        is AdmissionVerdict.ALLOW
    )
    decision = resolve_translation_admission(official("DeepSeek-V4-Pro"))
    assert decision.verdict is AdmissionVerdict.ALLOW
    assert decision.source is AdmissionSource.OFFICIAL_EXACT
    assert decision.warning_message is None


def test_spoofed_host_and_substrings_are_not_denied():
    for host in (
        "https://api.deepseek.com.example.org",
        "https://evil.example/api.deepseek.com",
        "https://example.com",
    ):
        decision = resolve_translation_admission(
            {"provider": "deepseek", "base_url": host, "model_name": "deepseek-v4-pro"}
        )
        assert decision.verdict is AdmissionVerdict.ALLOW
        assert decision.source is AdmissionSource.UNKNOWN


def test_official_hostname_trailing_dot_is_same_dns_name():
    decision = resolve_translation_admission(
        {
            "provider": "deepseek",
            "base_url": "https://api.deepseek.com./v1",
            "model_name": "deepseek-v4-pro",
        }
    )
    assert decision.verdict is AdmissionVerdict.ALLOW
    assert decision.warning_message


def test_official_hostname_is_case_insensitive():
    decision = resolve_translation_admission(
        {
            "provider": "deepseek",
            "base_url": "https://API.DEEPSEEK.COM/v1",
            "model_name": "deepseek-v4-pro",
        }
    )
    assert decision.verdict is AdmissionVerdict.ALLOW
    assert decision.warning_message


def test_declared_mapping_warns_only_for_the_exact_endpoint_and_model():
    config = {
        "provider": "openai_compatible",
        "base_url": "https://proxy.example.com/v1",
        "model_name": "some-proxy-model",
        PRO_DECLARATIONS_KEY: [
            {
                "host": "https://proxy.example.com",
                "model": "some-proxy-model",
                "identity": "deepseek_pro",
                "source": "user",
            }
        ],
    }
    decision = resolve_translation_admission(config)
    assert decision.verdict is AdmissionVerdict.ALLOW
    assert decision.warning_message
    assert decision.source is AdmissionSource.DECLARED_MAPPING

    other_endpoint = dict(config)
    other_endpoint["base_url"] = "https://other.example.com/v1"
    assert resolve_translation_admission(other_endpoint).verdict is AdmissionVerdict.ALLOW
    assert resolve_translation_admission(other_endpoint).warning_message is None

    same_name_elsewhere = dict(config)
    same_name_elsewhere["model_name"] = "different-model"
    assert resolve_translation_admission(same_name_elsewhere).verdict is AdmissionVerdict.ALLOW
    assert resolve_translation_admission(same_name_elsewhere).warning_message is None


def test_declaration_with_other_identity_is_ignored():
    decision = resolve_translation_admission(
        {
            "base_url": "https://proxy.example.com",
            "model_name": "m",
            PRO_DECLARATIONS_KEY: [
                {"host": "proxy.example.com", "model": "m", "identity": "deepseek_flash"}
            ],
        }
    )
    assert decision.verdict is AdmissionVerdict.ALLOW


def test_require_raises_typed_policy_error_not_http_401():
    decision = replace(
        resolve_translation_admission(official("deepseek-flash")),
        verdict=AdmissionVerdict.DENY,
        reason_code="identity_changed",
    )
    with pytest.raises(TranslationAdmissionError) as excinfo:
        require_translation_admission(decision)
    error = excinfo.value
    assert error.status_code is None
    assert error.reason_code == "identity_changed"
    actionable = classify_error(error)
    assert actionable.category is ErrorCategory.MODEL_POLICY
    assert actionable.retryable is False
    assert actionable.capacity_recoverable is False


def test_require_allows_unknown_and_official_flash():
    require_translation_admission(resolve_translation_admission(official("deepseek-flash")))
    require_translation_admission(
        resolve_translation_admission({"base_url": "https://example.com", "model_name": "unknown"})
    )


def test_identity_digest_is_stable_and_contains_no_secret_material():
    config = official("deepseek-flash", api_key="sk-super-secret")
    first = resolve_translation_admission(config)
    second = resolve_translation_admission(dict(config))
    assert first.identity_digest == second.identity_digest
    assert "sk-super-secret" not in first.identity_digest
    expected = hashlib.sha256(
        b'["admission-v3",["https","api.deepseek.com",443,""],"deepseek-flash","official_exact",""]'
    ).hexdigest()[:24]
    assert first.identity_digest == expected
    assert resolve_translation_admission(official("deepseek-v4-flash")).identity_digest != (
        first.identity_digest
    )


def test_main_ui_classifies_admission_denial_as_model_policy():
    from src.ui.translation_controller import TranslationController

    actionable = TranslationController._classify_translation_error(
        "模型准入被拒绝：端点或模型身份在运行期间发生变化，请重新开始翻译任务。"
    )
    assert actionable is not None
    assert actionable.category is ErrorCategory.MODEL_POLICY
    assert actionable.retryable is False
    assert "重新开始翻译" in actionable.recommended_action


def test_thinking_disable_support_is_endpoint_scoped():
    assert supports_thinking_disable(official("deepseek-flash"))
    assert supports_thinking_disable(official("deepseek-v4-flash"))
    assert not supports_thinking_disable(official("deepseek-v4-pro"))
    assert not supports_thinking_disable(
        {
            "provider": "deepseek",
            "base_url": "https://proxy.example.com",
            "model_name": "deepseek-flash",
        }
    )
    assert not supports_thinking_disable(
        {
            "provider": "openai_compatible",
            "base_url": "https://api.deepseek.com",
            "model_name": "deepseek-flash",
        }
    )
