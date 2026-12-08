#!/usr/bin/env python3
"""翻译请求适配器能力值（总体方案 §5.2、S2-1）。

先落最小的**实际请求适配器能力属性**：``BaseAPI.translation_capabilities``
返回不可变值，预检、提示构造、预算、缓存身份与最终请求都只读同一份能力，
不再按模型名称猜测是否支持 system prompt / 术语注入。

完整协议插件注册表属于后续独立工作，本模块只定义值类型与保守默认。
"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from typing import cast

CAPABILITY_VERSION = 1

INJECTION_SYSTEM = "system"
INJECTION_USER = "user"
INJECTION_NONE = "none"


class ProtocolId(str, Enum):
    OPENAI_CHAT = "openai_chat"
    DEEPSEEK_CHAT = "deepseek_chat"
    SILICONFLOW_CHAT = "siliconflow_chat"
    HUNYUAN_MT = "hunyuan_mt"
    UNKNOWN = "unknown"


@dataclass(frozen=True, slots=True)
class TranslationProtocolCapabilities:
    """一次运行冻结的能力值；未知时保守取值，不推断。"""

    protocol_id: str = ProtocolId.UNKNOWN.value
    supports_system_prompt: bool = False
    supports_glossary_injection: bool = False
    injection_location: str = INJECTION_NONE
    capability_version: int = CAPABILITY_VERSION

    @property
    def known(self) -> bool:
        return self.protocol_id != ProtocolId.UNKNOWN.value

    @property
    def allows_glossary(self) -> bool:
        return self.supports_glossary_injection and self.injection_location != INJECTION_NONE

    @property
    def cache_identity(self) -> tuple[str, int]:
        return (self.protocol_id, self.capability_version)


#: 通用聊天协议：支持 system prompt，可按 system 段注入术语。
CHAT_CAPABILITIES = TranslationProtocolCapabilities(
    protocol_id=ProtocolId.OPENAI_CHAT.value,
    supports_system_prompt=True,
    supports_glossary_injection=True,
    injection_location=INJECTION_SYSTEM,
)
DEEPSEEK_CAPABILITIES = TranslationProtocolCapabilities(
    protocol_id=ProtocolId.DEEPSEEK_CHAT.value,
    supports_system_prompt=True,
    supports_glossary_injection=True,
    injection_location=INJECTION_SYSTEM,
)
SILICONFLOW_CAPABILITIES = TranslationProtocolCapabilities(
    protocol_id=ProtocolId.SILICONFLOW_CHAT.value,
    supports_system_prompt=True,
    supports_glossary_injection=True,
    injection_location=INJECTION_SYSTEM,
)
#: Hunyuan-MT 专用路径：即使底层传输兼容聊天接口，也不假设支持规则注入。
HUNYUAN_MT_CAPABILITIES = TranslationProtocolCapabilities(
    protocol_id=ProtocolId.HUNYUAN_MT.value,
    supports_system_prompt=False,
    supports_glossary_injection=False,
    injection_location=INJECTION_NONE,
)
UNKNOWN_CAPABILITIES = TranslationProtocolCapabilities()


_PROTOCOL_BY_ID = {
    ProtocolId.OPENAI_CHAT.value: CHAT_CAPABILITIES,
    ProtocolId.DEEPSEEK_CHAT.value: DEEPSEEK_CAPABILITIES,
    ProtocolId.SILICONFLOW_CHAT.value: SILICONFLOW_CAPABILITIES,
    ProtocolId.HUNYUAN_MT.value: HUNYUAN_MT_CAPABILITIES,
    ProtocolId.UNKNOWN.value: UNKNOWN_CAPABILITIES,
}

_LEGACY_PROVIDER_CAPABILITIES = {
    "deepseek": DEEPSEEK_CAPABILITIES,
    "siliconflow": SILICONFLOW_CAPABILITIES,
    "openai": CHAT_CAPABILITIES,
    "openai_compatible": CHAT_CAPABILITIES,
    "custom": CHAT_CAPABILITIES,
}


def capabilities_for_protocol(protocol_id: str | None) -> TranslationProtocolCapabilities:
    if not protocol_id:
        return UNKNOWN_CAPABILITIES
    return _PROTOCOL_BY_ID.get(str(protocol_id), UNKNOWN_CAPABILITIES)


def default_protocol_for_selection(provider: str | None, model_name: str | None) -> str:
    """设置页为新配置给出的**默认请求格式**（S2-2）。

    这里只做一次"保存前建议"，保存后 ``translation_protocol`` 就是用户的显式
    声明；运行期不再按模型名推断协议。未知组合返回 ``unknown``，能力值保守。
    """
    normalized_provider = (provider or "").strip().lower()
    model = (model_name or "").strip().casefold()
    if normalized_provider == "deepseek":
        return ProtocolId.DEEPSEEK_CHAT.value
    if normalized_provider == "siliconflow":
        if "hunyuan-mt" in model or "hunyuan_mt" in model:
            return ProtocolId.HUNYUAN_MT.value
        return ProtocolId.SILICONFLOW_CHAT.value
    if normalized_provider in ("openai", "openai_compatible", "custom"):
        return ProtocolId.OPENAI_CHAT.value
    return ProtocolId.UNKNOWN.value


def _looks_like_legacy_hunyuan_model(api_config: object | None) -> bool:
    """旧配置兼容：未显式声明协议且模型名命中 Hunyuan-MT 时保守按专用协议。

    这只是升级迁移的兜底；新配置必须显式写 ``translation_protocol``，运行期
    的提示/预算/发送仍只读冻结后的能力值，不再各自判断模型名。
    """
    if not isinstance(api_config, dict):
        return False
    config = cast(dict[str, object], api_config)
    if config.get("translation_protocol"):
        return False
    model = str(config.get("model_name", "")).casefold()
    return "hunyuan-mt" in model


def resolve_translation_capabilities(
    api_config: object | None,
) -> TranslationProtocolCapabilities:
    """按显式协议字段解析；旧 Hunyuan 配置保守回退专用协议。"""
    if not isinstance(api_config, dict):
        return UNKNOWN_CAPABILITIES
    config = cast(dict[str, object], api_config)
    explicit = config.get("translation_protocol")
    if isinstance(explicit, str) and explicit.strip():
        return capabilities_for_protocol(explicit.strip())
    if _looks_like_legacy_hunyuan_model(config):
        return HUNYUAN_MT_CAPABILITIES
    provider = str(config.get("provider", "")).strip().lower()
    return _LEGACY_PROVIDER_CAPABILITIES.get(provider, UNKNOWN_CAPABILITIES)


def capabilities_from_api(
    api: object | None, api_config: object | None = None
) -> TranslationProtocolCapabilities:
    """优先采用配置里显式声明的格式；其次读实际请求适配器声明；仍未知则保守。

    ``translation_protocol`` 是设置页（S2-2）保存的用户声明，必须优先于
    ``BaseAPI`` 子类的默认声明：例如 SiliconFlow 上的 Hunyuan-MT 走同一传输
    类，但请求格式是专用格式，只有显式声明才能表达这一差异。

    ``BaseAPI`` 子类必须显式声明能力；测试替身/旧式适配器若实现了带
    ``system_prompt`` 的流式请求面，则按通用聊天协议处理（结构判断，不按
    模型名称推断）。
    """
    if isinstance(api_config, dict):
        config = cast(dict[str, object], api_config)
        explicit = config.get("translation_protocol")
        if isinstance(explicit, str) and explicit.strip():
            return capabilities_for_protocol(explicit.strip())
        if _looks_like_legacy_hunyuan_model(config):
            # 旧配置未声明格式：保持升级前的专用协议，不能因为 SiliconFlow
            # 适配器默认声明就静默改成聊天协议并注入术语（§5.2）。
            return HUNYUAN_MT_CAPABILITIES
    value = getattr(api, "translation_capabilities", None)
    if isinstance(value, TranslationProtocolCapabilities):
        return value
    if (
        api is not None
        and not hasattr(api, "base_url")
        and callable(getattr(api, "translate_stream_enhanced", None))
    ):
        return CHAT_CAPABILITIES
    return resolve_translation_capabilities(api_config)  # type: ignore[arg-type]


__all__ = [
    "CAPABILITY_VERSION",
    "CHAT_CAPABILITIES",
    "DEEPSEEK_CAPABILITIES",
    "HUNYUAN_MT_CAPABILITIES",
    "INJECTION_NONE",
    "INJECTION_SYSTEM",
    "INJECTION_USER",
    "SILICONFLOW_CAPABILITIES",
    "UNKNOWN_CAPABILITIES",
    "ProtocolId",
    "TranslationProtocolCapabilities",
    "capabilities_for_protocol",
    "capabilities_from_api",
    "default_protocol_for_selection",
    "resolve_translation_capabilities",
]
