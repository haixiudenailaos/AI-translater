#!/usr/bin/env python3
"""
配置管理模块
负责API密钥、术语库等配置的本地存储和管理
"""

import copy
import hashlib
import hmac
import json
import os
import threading
import uuid
from pathlib import Path
from typing import Any, Dict, cast
from unicodedata import normalize

from ..domain.glossary import (
    GlossaryRule,
    glossary_language_notice,
    normalize_glossary_payload,
    normalize_target_language,
    select_glossary_rules,
)
from ..domain.secret import ConfigSaveResult, SecretSaveResult, StorageStatus
from ..domain.translation_policy import coerce_context_window_tokens
from ..infrastructure.config_migration_backup import create_config_migration_backup
from ..utils.file_handler import write_json_atomic
from ..utils.logger import get_logger

# P1-4：移除全局 get_key/store_key/delete_key 导入，密钥读写全部走注入的 SecretStore。
# 这样测试可通过注入 FakeSecretStore 验证密钥操作，不依赖 keyring 后端。
from .image_ocr import (
    SILICONFLOW_OCR_DEFAULT_BASE_URL,
    SILICONFLOW_OCR_DEFAULT_MODEL,
)
from .long_context_config import (
    LONG_CONTEXT_CONFIG_KEY,
    LONG_CONTEXT_SCHEMA_VERSION,
    default_long_context_config,
    normalize_long_context_config,
    read_context_window_tokens,
)
from .storage_config import DEFAULT_STORAGE_CONFIG, normalize_storage_config
from .translation_profile import (
    DEFAULT_QUEUE_ADAPTIVE_CONCURRENCY,
    DEFAULT_QUEUE_CONCURRENCY_PRESET,
    DEFAULT_QUEUE_HARD_REQUEST_CAP,
    DEFAULT_QUEUE_MAX_ACTIVE_TASKS,
    DEFAULT_QUEUE_MAX_IN_FLIGHT_REQUESTS,
    DEFAULT_QUEUE_PER_TASK_SOFT_LIMIT,
    DEFAULT_QUEUE_RPM_LIMIT,
    DEFAULT_QUEUE_TPM_LIMIT,
    DEFAULT_QUEUE_TRANSLATION_BATCH_LINES,
    DEFAULT_QUEUE_TRANSLATION_CONCURRENCY,
    DEFAULT_TRANSLATION_BATCH_LINES,
    DEFAULT_TRANSLATION_CONCURRENCY,
    OPENAI_COMPATIBLE_PROVIDER,
    SILICONFLOW_DEEPSEEK_V32_MODEL,
    SMALL_MODEL_MODE_CONFIG_KEY,
    apply_text_translation_profile,
    normalize_openai_base_url,
)
from .translation_runtime_migration import (
    TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY,
    migrate_translation_runtime_config,
)
from .volcengine_image import (
    VOLCENGINE_IMAGE_DEFAULT_BASE_URL,
    VOLCENGINE_IMAGE_DEFAULT_MODEL,
)

logger = get_logger(__name__)

DEFAULT_PROMPT_SCHEMA_VERSION = 2
_LEGACY_DEFAULT_PROMPT_HASHES = {
    "de50a67353d835b344f651912300ae93015f4b2f14d2f600e4712d4c6e475f2d",
}
_ACTIVE_SECRET_REF_KEY = "active_secret_ref"
_PROVIDER_SECRET_REFS_KEY = "provider_secret_refs"


class ConfigManager:
    def _write_runtime_config(self, path: Path, payload: Dict[str, Any], *, kind: str) -> None:
        """Persist only after backing up a file whose migration advances.

        Inspect disk versions: loaded in-memory snapshots already contain the
        migration marker and cannot tell whether a file has been committed.
        """
        if path.exists():
            try:
                previous = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, UnicodeError) as exc:
                raise OSError("原配置无法解析，未执行迁移覆盖") from exc

            def version(document: object) -> int:
                raw = (
                    document.get(TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY)
                    if isinstance(document, dict)
                    else None
                )
                return raw if isinstance(raw, int) and not isinstance(raw, bool) else 0

            if kind == "preset":
                old = previous if isinstance(previous, dict) else {}
                advances = any(
                    name in old and version(candidate) > version(old[name])
                    for name, candidate in payload.items()
                )
            else:
                advances = version(payload) > version(previous)
            if advances:
                create_config_migration_backup(path)
        write_json_atomic(path, payload)

    def __init__(self, app_paths=None, secret_store=None):
        # BUG-001：通过 AppPaths 接收统一配置目录，避免依赖当前工作目录
        if app_paths is not None:
            self.config_dir = Path(app_paths.config_dir)
        else:
            self.config_dir = Path("config")
        self.config_dir.mkdir(parents=True, exist_ok=True)

        # P1-2：注入 SecretStore 协议，未注入时延迟创建默认实现（兼容层）
        self._secret_store = secret_store

        # 配置文件路径
        self.api_config_file = self.config_dir / "api_config.json"
        self.glossary_file = self.config_dir / "glossary.json"
        self.app_config_file = self.config_dir / "app_config.json"
        self.volc_key_file = self.config_dir / "volc_ark_key.json"

        # 默认配置（BUG-009：API Key 不再写入 JSON，改用系统密钥环存储）
        self.default_api_config = {
            "provider": "siliconflow",
            "model_name": SILICONFLOW_DEEPSEEK_V32_MODEL,
            "base_url": "https://api.siliconflow.cn/v1",
            "temperature": 0.3,
            "context_window_tokens": 32768,
            "max_output_tokens": None,
            "api_max_attempts": 3,
            "http_connect_timeout": 10.0,
            "http_read_timeout": 180.0,
            "http_write_timeout": 60.0,
            "http_pool_timeout": 10.0,
            "enable_stream": True,
            "enable_cache": True,
            "cache_config": {"max_entries": 1000, "ttl_hours": 24},
        }

        self.default_app_config = {
            "glossary_injection_enabled": True,
            "target_language": "中文",
            "auto_save": True,
            "translation_prompt": self._get_default_prompt(),
            "prompt_schema_version": DEFAULT_PROMPT_SCHEMA_VERSION,
            "vision_model_name": SILICONFLOW_OCR_DEFAULT_MODEL,
            "image_text_translation_enabled": True,
            "image_gen_provider": "volcengine",
            "image_translation": {
                "default_provider": "ai_volcengine",
                "ocr": {
                    "base_url": "",
                    "model": SILICONFLOW_OCR_DEFAULT_MODEL,
                },
                "ai_volcengine": {
                    "provider": "volcengine",
                    "base_url": VOLCENGINE_IMAGE_DEFAULT_BASE_URL,
                    "model": VOLCENGINE_IMAGE_DEFAULT_MODEL,
                },
            },
            "batch_max_input_characters": 8000,
            "batch_lines": DEFAULT_TRANSLATION_BATCH_LINES,
            "translation_concurrency": DEFAULT_TRANSLATION_CONCURRENCY,
            "budget_control_mode": "off",
            SMALL_MODEL_MODE_CONFIG_KEY: False,
            "queue_batch_lines": DEFAULT_QUEUE_TRANSLATION_BATCH_LINES,
            "queue_translation_concurrency": DEFAULT_QUEUE_TRANSLATION_CONCURRENCY,
            "queue_concurrency_preset": DEFAULT_QUEUE_CONCURRENCY_PRESET,
            # 队列翻译并发优化阶段 1（QUEUE_TRANSLATION_CONCURRENCY_OPTIMIZATION_PLAN.md §3）：
            # 全局公平调度器策略参数。详细说明见 translation_profile.py。
            "queue_max_in_flight_requests": DEFAULT_QUEUE_MAX_IN_FLIGHT_REQUESTS,
            "queue_hard_request_cap": DEFAULT_QUEUE_HARD_REQUEST_CAP,
            "queue_max_active_tasks": DEFAULT_QUEUE_MAX_ACTIVE_TASKS,
            "queue_per_task_soft_limit": DEFAULT_QUEUE_PER_TASK_SOFT_LIMIT,
            "queue_adaptive_concurrency": DEFAULT_QUEUE_ADAPTIVE_CONCURRENCY,
            "queue_rpm_limit": DEFAULT_QUEUE_RPM_LIMIT,
            "queue_tpm_limit": DEFAULT_QUEUE_TPM_LIMIT,
            "ui_font_size": 10,
            "ui_font_family": "TkDefaultFont",
            "recent_files": [],
            "window_state": {},
            "onboarding": {
                "schema_version": 1,
                "status": "not_started",
                "current_step": "welcome",
                "completed_steps": [],
                "auto_show": True,
            },
            # STORAGE-1：数据目录配置段（缓存/中间记录/备份/数据根目录）。
            # 字段语义见 config/storage_config.py；路径解析由
            # infrastructure/storage_paths.py 统一完成，业务模块不得直接读取。
            "storage": copy.deepcopy(DEFAULT_STORAGE_CONFIG),
            # 超长上下文翻译的用户预算。语义见 config/long_context_config.py；
            # 与 API 配置中的模型容量字段（api_config.context_window_tokens）
            # 是两件事，不可混用。
            LONG_CONTEXT_CONFIG_KEY: default_long_context_config(),
        }

        self.default_glossary = {"terms": [], "categories": ["通用", "技术", "专业"]}

        # Load non-sensitive API metadata synchronously. Accessing the Windows
        # credential backend is deferred until a caller actually needs the key.
        # API 运行时配置、已加载密钥和 provider marker 必须作为同一快照
        # 读写。保存路径会重入读取/规范化逻辑，因此使用 RLock。
        self._api_key_lock = threading.RLock()
        self._app_config_lock = threading.RLock()
        self._glossary_lock = threading.RLock()
        # 术语库数据版本：每次成功保存/加载后递增（批次规则快照的缓存键）。
        self._glossary_data_version = 0
        self._api_key_provider = None
        self._api_key_reference = None
        self.api_config = self.load_api_config(load_secret=False)
        self.app_config: Dict[str, Any] = self.load_app_config()
        self.glossary: Dict[str, Any] = self.load_glossary()

    def _get_default_prompt(self):
        """获取默认翻译提示词"""
        return """你是文学翻译助手，请遵守以下规则：
1. 翻译为用户指定的目标语言，忠实保留原文含义、语气和人名术语。
2. 保留每行的行号标记、换行、标点和特殊格式，不增删或合并行。
3. 优先使用术语表指定译法；无术语时使用自然、通顺的文学表达。
4. 只输出带行号标记的译文，不要添加解释、标题或免责声明。"""

    def _get_secret_store(self):
        """取得 SecretStore 实例（P1-2）。

        优先使用注入的实例；未注入时延迟创建 KeyringSecretStore（兼容层）。
        bootstrap 完成后所有调用方应注入，移除此处对 infrastructure 的依赖。
        """
        if self._secret_store is not None:
            return self._secret_store
        from ..infrastructure.keyring_secret_store import KeyringSecretStore

        self._secret_store = KeyringSecretStore()
        return self._secret_store

    @staticmethod
    def _legacy_secret_reference(provider: str) -> str:
        """Return the pre-versioning key name used by existing installations."""
        return f"provider:{provider}"

    @classmethod
    def _secret_reference_for_config(cls, config: Dict[str, Any]) -> str:
        """Return the active opaque secret reference or the legacy fallback."""
        reference = config.get(_ACTIVE_SECRET_REF_KEY)
        if isinstance(reference, str) and reference:
            return reference

        provider = str(config.get("provider", "siliconflow"))
        references = config.get(_PROVIDER_SECRET_REFS_KEY)
        if isinstance(references, dict):
            provider_reference = references.get(provider)
            if isinstance(provider_reference, str) and provider_reference:
                return provider_reference
        return cls._legacy_secret_reference(provider)

    @classmethod
    def _secret_reference_for_provider(cls, config: Dict[str, Any], provider: str) -> str:
        """Return a saved provider reference without exposing the secret itself."""
        if config.get("provider") == provider:
            return cls._secret_reference_for_config(config)

        references = config.get(_PROVIDER_SECRET_REFS_KEY)
        if isinstance(references, dict):
            reference = references.get(provider)
            if isinstance(reference, str) and reference:
                return reference
        return cls._legacy_secret_reference(provider)

    @staticmethod
    def _new_secret_reference(provider: str) -> str:
        """Create a write-once secret key for a metadata generation."""
        return f"provider:{provider}:v{uuid.uuid4().hex}"

    def load_api_config(self, *, load_secret: bool = True) -> Dict[str, Any]:
        """加载API配置（BUG-009：API Key 从密钥环读取，不持久化到 JSON）"""
        try:
            if self.api_config_file.exists():
                with open(self.api_config_file, encoding="utf-8") as f:
                    config = json.load(f)

                # BUG-009：迁移旧明文密钥到密钥环
                config = self._migrate_plaintext_keys(config)
                # Legacy global max_tokens is replaced by model capability and per-batch options.
                config.pop("max_tokens", None)

                # 合并默认配置
                merged_config = self.default_api_config.copy()
                merged_config.update(config)
                merged_config["max_output_tokens"] = coerce_context_window_tokens(
                    merged_config.get("max_output_tokens")
                )

                # 从密钥环读取当前提供商的密钥，注入到运行时配置（不写回 JSON）
                secret_reference = self._secret_reference_for_config(merged_config)
                # P1-4：通过注入的 SecretStore 读取，不调用全局 get_key
                merged_config["api_key"] = (
                    self._get_secret_store().retrieve(secret_reference) if load_secret else ""
                )

                merged_config = apply_text_translation_profile(merged_config)
                if merged_config.get("provider") == OPENAI_COMPATIBLE_PROVIDER:
                    try:
                        merged_config["base_url"] = normalize_openai_base_url(
                            merged_config.get("base_url", "")
                        )
                    except ValueError as exc:
                        logger.error("API 配置中的自定义 endpoint 无效: %s", exc)
                        merged_config["base_url"] = ""
                # A5: single in-memory compatibility migration.  Loading never
                # writes to disk; deprecated keys stay readable but unused.
                merged_config = migrate_translation_runtime_config(merged_config, kind="api").config
                return merged_config
        except (OSError, json.JSONDecodeError) as e:
            logger.error("加载API配置失败: %s", e)

        # 即使配置文件不存在，也尝试从密钥环读取默认提供商的密钥
        result = self.default_api_config.copy()
        secret_reference = self._secret_reference_for_config(result)
        # P1-4：通过注入的 SecretStore 读取
        result["api_key"] = (
            self._get_secret_store().retrieve(secret_reference) if load_secret else ""
        )
        result = migrate_translation_runtime_config(
            apply_text_translation_profile(result), kind="api"
        ).config
        return result

    def _ensure_api_key_loaded(self) -> None:
        """Lazily load a key without holding the state lock during keyring I/O."""
        while True:
            with self._api_key_lock:
                config = self.api_config
                provider = str(config.get("provider", "siliconflow"))
                reference = self._secret_reference_for_config(config)
                if self._api_key_reference == reference:
                    return
                # Compatibility for tests and callers that injected a complete
                # legacy in-memory snapshot before versioned refs existed.
                if self._api_key_provider == provider and config.get("api_key"):
                    self._api_key_reference = reference
                    return

            key = self._get_secret_store().retrieve(reference)

            with self._api_key_lock:
                if self._secret_reference_for_config(self.api_config) != reference:
                    # A writer published a newer generation while keyring I/O
                    # was in flight; retry against the new immutable snapshot.
                    continue
                updated = copy.deepcopy(self.api_config)
                updated["api_key"] = key
                self.api_config = updated
                self._api_key_provider = provider
                self._api_key_reference = reference
                return

    def _migrate_plaintext_keys(self, config: Dict[str, Any]) -> Dict[str, Any]:
        """BUG-009 / R2-BUG-002：将旧版本 JSON 中的明文密钥迁移到密钥环，并从配置中删除密钥字段。

        R2-BUG-002 修复要点：
        - 只有持久化写入成功（PERSISTED）后才删除 JSON 中的明文密钥
        - 会话级降级（SESSION_ONLY）保留旧明文 Key，下次启动再次尝试迁移
        - 不在日志中写入 Key 明文
        - 返回清理后的 config（不含 api_key / provider_keys）

        返回：清理后的 config（不含密钥字段）。
        注意：即使持久化失败，返回的 config 也不含明文密钥；
        调用方应通过 SecretStore.retrieve() 重新读取（失败时会返回空字符串）。
        磁盘上的 JSON 在持久化失败时保持原样，下次启动会再次尝试迁移。
        """
        # P1-4：统一通过注入的 SecretStore 操作密钥
        secret_store = self._get_secret_store()
        # 收集待迁移的密钥（不立即 pop，先尝试迁移）
        provider_keys = config.get("provider_keys")
        api_key = config.get("api_key")

        pending_migrations: list[tuple[str, str]] = []  # [(identifier, key), ...]
        if provider_keys and isinstance(provider_keys, dict):
            for prov, key in provider_keys.items():
                key = (key or "").strip()
                if key:
                    pending_migrations.append((f"provider:{prov}", key))

        if api_key and api_key.strip():
            provider = config.get("provider", "siliconflow")
            # 仅在密钥环中尚无该提供商密钥时迁移（避免覆盖已从 provider_keys 迁移的值）
            if not secret_store.retrieve(f"provider:{provider}"):
                pending_migrations.append((f"provider:{provider}", api_key.strip()))

        if not pending_migrations:
            # 没有待迁移的密钥，但仍要清理 config 中的密钥字段
            config.pop("provider_keys", None)
            config.pop("api_key", None)
            return config

        # 逐个迁移，统计持久化成功数量
        all_persisted = True
        for identifier, key in pending_migrations:
            status = secret_store.store(identifier, key)
            if status == StorageStatus.PERSISTED:
                logger.info(
                    "已迁移 %s 的密钥到密钥环（已持久化）",
                    identifier,
                )
            elif status == StorageStatus.SESSION_ONLY:
                # 仅会话级：保留旧明文，下次启动再次尝试
                all_persisted = False
                logger.warning(
                    "密钥 %s 仅写入环境变量（重启后失效），保留旧明文以便下次启动再次迁移",
                    identifier,
                )
            else:
                all_persisted = False
                logger.error(
                    "密钥 %s 迁移失败，保留旧明文以便下次启动再次迁移",
                    identifier,
                )

        # R2-BUG-002：只有所有密钥都持久化成功后才回写清理后的配置
        if all_persisted:
            # 从 config 中移除密钥字段
            config.pop("provider_keys", None)
            config.pop("api_key", None)
            try:
                write_json_atomic(self.api_config_file, config)
                logger.info("旧明文密钥已从配置文件中删除")
            except OSError as e:
                logger.warning(
                    "回写清理后的配置失败（密钥已迁移，下次启动会再次清理）: %s",
                    e,
                )
        else:
            # 持久化失败：磁盘保持原样，但内存中仍移除密钥字段
            # 调用方会通过 SecretStore.retrieve() 读取（SESSION_ONLY 时能从环境变量读到）
            config.pop("provider_keys", None)
            config.pop("api_key", None)
            logger.warning("部分密钥未持久化成功，磁盘保留明文，下次启动再次尝试迁移")

        return config

    def save_api_config(self, config: Dict[str, Any]) -> SecretSaveResult:
        """事务式保存并原子发布 API 运行时快照。"""
        with self._api_key_lock:
            return self._save_api_config_locked(config)

    def _save_api_config_locked(self, config: Dict[str, Any]) -> SecretSaveResult:
        """Persist a versioned key, metadata reference, then runtime snapshot.

        A key is never overwritten in place. If metadata persistence fails, the
        new key has no reference and is discarded best-effort; the old metadata
        and its key therefore remain a valid pair after a restart.
        """
        config = copy.deepcopy(config)
        config.pop("max_tokens", None)
        provider = str(config.get("provider", "siliconflow"))
        api_key = str(config.get("api_key", "") or "").strip()
        old_provider = str(self.api_config.get("provider", "siliconflow"))
        old_secret_reference = self._secret_reference_for_config(self.api_config)
        if provider == OPENAI_COMPATIBLE_PROVIDER:
            try:
                config["base_url"] = normalize_openai_base_url(
                    config.get("base_url") or self.api_config.get("base_url", "")
                )
            except ValueError as exc:
                return SecretSaveResult(
                    secret_status=StorageStatus.FAILED,
                    config_saved=False,
                    error_message=str(exc),
                    provider=provider,
                )

        # Build a candidate before mutating any durable state. The reference is
        # opaque metadata, never the secret value itself.
        identity_fields = ("provider", "model_name", "base_url")
        if (
            any(
                config.get(k, self.api_config.get(k)) != self.api_config.get(k)
                for k in identity_fields
            )
            and "max_output_tokens" not in config
        ):
            config["max_output_tokens"] = None
        if "max_output_tokens" in config:
            raw_cap = config["max_output_tokens"]
            cap = coerce_context_window_tokens(raw_cap)
            if raw_cap is not None and cap is None:
                return SecretSaveResult(
                    secret_status=StorageStatus.FAILED,
                    config_saved=False,
                    error_message="模型最大输出必须是正整数或留空",
                    provider=provider,
                )
            config["max_output_tokens"] = cap
        config = apply_text_translation_profile(config)
        merged_config = copy.deepcopy(self.default_api_config)
        merged_config.update(copy.deepcopy(self.api_config))
        merged_config.update(config)
        merged_config.pop("max_tokens", None)

        if provider == OPENAI_COMPATIBLE_PROVIDER:
            provider_configs = copy.deepcopy(merged_config.get("provider_configs") or {})
            provider_configs[provider] = {
                "base_url": merged_config.get("base_url", ""),
                "model_name": merged_config.get("model_name", ""),
            }
            merged_config["provider_configs"] = provider_configs

        secret_reference = self._new_secret_reference(provider)
        provider_references = copy.deepcopy(merged_config.get(_PROVIDER_SECRET_REFS_KEY) or {})
        provider_references[provider] = secret_reference
        merged_config[_PROVIDER_SECRET_REFS_KEY] = provider_references
        merged_config[_ACTIVE_SECRET_REF_KEY] = secret_reference

        secret_store = self._get_secret_store()
        try:
            secret_status = secret_store.store(secret_reference, api_key)
        except Exception as e:
            logger.error("存储密钥失败 [%s]: %s", provider, e)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message=f"密钥存储异常: {e}",
                provider=provider,
            )

        if secret_status == StorageStatus.FAILED:
            logger.error("密钥存储失败 [%s]，配置保存中止", provider)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message="密钥存储失败（环境变量写入失败）",
                provider=provider,
            )

        safe_config = {
            key: value
            for key, value in merged_config.items()
            if key not in ("api_key", "provider_keys")
        }
        safe_config = migrate_translation_runtime_config(safe_config, kind="api").config
        try:
            self._write_runtime_config(self.api_config_file, safe_config, kind="api")
        except OSError as e:
            logger.error("保存API配置失败: %s", e)
            try:
                secret_store.delete(secret_reference)
            except Exception as cleanup_error:  # noqa: BLE001
                logger.warning("清理未发布密钥版本失败 [%s]: %s", provider, cleanup_error)
            return SecretSaveResult(
                secret_status=secret_status,
                config_saved=False,
                error_message=f"配置文件写入失败: {e}",
                provider=provider,
            )

        published_config = copy.deepcopy(merged_config)
        published_config["api_key"] = api_key
        self.api_config = published_config
        self._api_key_provider = provider
        self._api_key_reference = secret_reference

        # Replacing or clearing a key for the active provider leaves the old
        # version unreachable. Delete it only after the new metadata has been
        # atomically published; a cleanup failure cannot invalidate the pair.
        if old_provider == provider and old_secret_reference != secret_reference:
            try:
                secret_store.delete(old_secret_reference)
            except Exception as cleanup_error:  # noqa: BLE001
                logger.warning("清理旧密钥版本失败 [%s]: %s", provider, cleanup_error)

        if secret_status == StorageStatus.SESSION_ONLY:
            logger.warning("密钥 [%s] 仅会话级保存，重启后需重新输入", provider)
        return SecretSaveResult(
            secret_status=secret_status,
            config_saved=True,
            provider=provider,
        )

    def load_app_config(self) -> Dict[str, Any]:
        """加载应用配置"""
        try:
            if self.app_config_file.exists():
                with open(self.app_config_file, encoding="utf-8") as f:
                    config = json.load(f)
                    merged_config = self.default_app_config.copy()
                    merged_config.update(config)
                    # token 预算改为内部自动策略，不再保留用户侧上限字段。
                    merged_config.pop("batch_max_input_tokens", None)
                    merged_config.pop("queue_batch_max_input_tokens", None)
                    # 图片翻译配置迁移：移除旧本地引擎字段并补齐 AI 配置。
                    raw_image_translation = config.get("image_translation")
                    merged_image_translation = self._migrate_image_translation_config(
                        raw_image_translation
                    )
                    has_explicit_ocr = isinstance(raw_image_translation, dict) and isinstance(
                        raw_image_translation.get("ocr"), dict
                    )
                    legacy_vision_model = config.get("vision_model_name")
                    if (
                        not has_explicit_ocr
                        and isinstance(legacy_vision_model, str)
                        and legacy_vision_model.strip()
                    ):
                        merged_image_translation["ocr"]["model"] = legacy_vision_model.strip()
                    merged_config["image_translation"] = merged_image_translation
                    # 新手指导配置归一化：顶层浅合并不会处理子字段，
                    # 这里对 onboarding 段再做一次默认值合并。
                    merged_config["onboarding"] = self._normalize_onboarding_config(
                        merged_config.get("onboarding")
                    )
                    # STORAGE-1：storage 段归一化（与 onboarding 同一模式，
                    # 顶层浅合并不会处理嵌套字段）。
                    merged_config["storage"] = normalize_storage_config(
                        merged_config.get("storage")
                    )
                    # 超长上下文配置段归一化：共享默认值来自同一入口，保证
                    # 加载/保存/预览使用同一套校验（LC-02）。
                    merged_config[LONG_CONTEXT_CONFIG_KEY] = normalize_long_context_config(
                        merged_config.get(LONG_CONTEXT_CONFIG_KEY)
                    )
                    self._migrate_translation_prompt(config, merged_config)
                    merged_config = migrate_translation_runtime_config(
                        merged_config, kind="app"
                    ).config
                    return merged_config
        except (OSError, json.JSONDecodeError) as e:
            logger.error("加载应用配置失败: %s", e)

        result = self.default_app_config.copy()
        result["image_translation"] = self._migrate_image_translation_config(None)
        result["onboarding"] = self._normalize_onboarding_config(None)
        result["storage"] = normalize_storage_config(None)
        result[LONG_CONTEXT_CONFIG_KEY] = default_long_context_config()
        result["prompt_schema_version"] = DEFAULT_PROMPT_SCHEMA_VERSION
        return migrate_translation_runtime_config(result, kind="app").config

    def _migrate_translation_prompt(
        self,
        raw_config: Dict[str, Any],
        merged_config: Dict[str, Any],
    ) -> None:
        """Replace only the exact historical default prompt with the current one."""
        prompt = raw_config.get("translation_prompt")
        schema_version = raw_config.get("prompt_schema_version")
        if isinstance(prompt, str) and self._is_known_legacy_prompt(prompt):
            merged_config["translation_prompt"] = self._get_default_prompt()
            merged_config["prompt_schema_version"] = DEFAULT_PROMPT_SCHEMA_VERSION
            return
        if not isinstance(schema_version, int):
            merged_config["prompt_schema_version"] = DEFAULT_PROMPT_SCHEMA_VERSION

    @staticmethod
    def _is_known_legacy_prompt(prompt: str) -> bool:
        digest = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
        return digest in _LEGACY_DEFAULT_PROMPT_HASHES

    def _normalize_onboarding_config(self, existing: Dict[str, Any] | None) -> Dict[str, Any]:
        """归一化新手指导配置段。

        顶层 ``load_app_config`` 只对顶层做浅合并，因此引导代码必须对
        ``onboarding`` 子字段再做一次默认值合并，避免缺失字段或类型异常
        导致主窗口启动失败。
        """
        default = self.default_app_config["onboarding"]
        if not existing or not isinstance(existing, dict):
            return default.copy()

        merged = default.copy()
        merged.update(existing)
        # 类型校正：保证关键字段类型合法，配置损坏时回退到默认值
        if not isinstance(merged.get("schema_version"), int):
            merged["schema_version"] = default["schema_version"]
        if merged.get("status") not in (
            "not_started",
            "in_progress",
            "completed",
            "dismissed",
        ):
            merged["status"] = default["status"]
        if not isinstance(merged.get("current_step"), str) or not merged["current_step"]:
            merged["current_step"] = default["current_step"]
        if not isinstance(merged.get("completed_steps"), list):
            merged["completed_steps"] = []
        else:
            # 去重，保留顺序
            seen = set()
            deduped = []
            for step_id in merged["completed_steps"]:
                if isinstance(step_id, str) and step_id not in seen:
                    seen.add(step_id)
                    deduped.append(step_id)
            merged["completed_steps"] = deduped
        if not isinstance(merged.get("auto_show"), bool):
            merged["auto_show"] = default["auto_show"]
        return merged

    def _migrate_image_translation_config(self, existing: Dict[str, Any] | None) -> Dict[str, Any]:
        """迁移图片翻译配置。

        规则：
        1. 配置缺少 image_translation 时自动补齐，默认使用在线 AI 流程。
        2. 保留旧 image_gen_provider 和密钥环中的 volc:ark_api_key。
        3. 丢弃 V1.6 曾引入的本地图片引擎配置。
        4. 保留自定义 OCR 地址和模型，密钥单独存入 SecretStore。
        """
        default = self.default_app_config["image_translation"]
        if not existing or not isinstance(existing, dict):
            return copy.deepcopy(default)

        merged = copy.deepcopy(default)
        if "ocr" in existing:
            ocr_existing = existing["ocr"]
            if isinstance(ocr_existing, dict):
                ocr_merged = merged.get("ocr", {})
                ocr_merged.update(ocr_existing)
                merged["ocr"] = ocr_merged
        if "ai_volcengine" in existing:
            ai_existing = existing["ai_volcengine"]
            if isinstance(ai_existing, dict):
                ai_merged = merged.get("ai_volcengine", {})
                ai_merged.update(ai_existing)
                merged["ai_volcengine"] = ai_merged
        merged["default_provider"] = "ai_volcengine"
        return merged

    def get_image_translation_config(self) -> Dict[str, Any]:
        """获取图片翻译配置段。"""
        with self._app_config_lock:
            return copy.deepcopy(self.app_config.get("image_translation", {}))

    def get_storage_config(self) -> Dict[str, Any]:
        """获取数据目录（storage）配置段（STORAGE-1）。

        返回归一化后的深拷贝；调用方修改返回值不会影响内存配置。
        业务模块不应直接消费该 dict，应通过
        ``infrastructure.storage_paths.StoragePathResolver`` 取得最终路径。
        """
        with self._app_config_lock:
            return normalize_storage_config(self.app_config.get("storage"))

    def update_storage_config(self, storage: Dict[str, Any], *, persist: bool = True) -> bool:
        """更新 storage 配置段（STORAGE-1）。

        先归一化候选值，再作为 app_config 的一部分原子写回；写入失败时
        内存配置保持不变（不发布半新半旧状态），返回 False 由调用方提示。

        Args:
            storage: 新的 storage 配置段（允许含未知键，归一化时丢弃）。
            persist: False 时只更新内存快照（测试用），不写盘。

        Returns:
            是否成功。persist=True 时以磁盘写入结果为准。
        """
        candidate_section = normalize_storage_config(storage)
        with self._app_config_lock:
            candidate = copy.deepcopy(self.app_config)
            candidate["storage"] = candidate_section
            if not persist:
                self.app_config = candidate
                return True
            try:
                # BUG-006：原子写入，失败时旧文件与内存都保持不变
                self._write_runtime_config(self.app_config_file, candidate, kind="app")
                self.app_config = candidate
                return True
            except OSError as exc:
                logger.error("保存 storage 配置失败: %s", exc)
                return False

    def get_image_ocr_runtime_config(self) -> Dict[str, Any]:
        """Resolve the OCR endpoint without exposing one provider's key to another.

        A custom URL always uses the dedicated OCR key. When the custom URL is
        empty, a saved SiliconFlow key activates the built-in PaddleOCR-VL
        endpoint automatically.
        """
        image_config = self.get_image_translation_config()
        ocr_config = image_config.get("ocr", {})
        if not isinstance(ocr_config, dict):
            ocr_config = {}

        model = str(ocr_config.get("model") or SILICONFLOW_OCR_DEFAULT_MODEL).strip()
        custom_base_url = str(ocr_config.get("base_url") or "").strip()
        if custom_base_url:
            try:
                normalized_url = normalize_openai_base_url(custom_base_url)
            except ValueError as exc:
                return {
                    "configured": False,
                    "source": "custom",
                    "base_url": custom_base_url,
                    "model_name": model,
                    "api_key": "",
                    "error": str(exc),
                }
            custom_key = self.get_ocr_key()
            return {
                "configured": bool(custom_key and model),
                "source": "custom",
                "base_url": normalized_url,
                "model_name": model,
                "api_key": custom_key,
                "error": "" if custom_key else "自定义 OCR API Key 未配置",
            }

        siliconflow_key = self.get_provider_key("siliconflow")
        return {
            "configured": bool(siliconflow_key and model),
            "source": "siliconflow" if siliconflow_key else "none",
            "base_url": SILICONFLOW_OCR_DEFAULT_BASE_URL if siliconflow_key else "",
            "model_name": model,
            "api_key": siliconflow_key,
            "error": "" if siliconflow_key else "未配置 OCR 或硅基流动 API Key",
        }

    def is_image_ocr_configured(self) -> bool:
        """返回当前是否有可用的 OCR 预筛选服务。"""
        if not self.get_app_config().get("image_text_translation_enabled", True):
            return False
        return bool(self.get_image_ocr_runtime_config().get("configured"))

    def get_default_image_translation_provider(self) -> str:
        """获取默认图片翻译 Provider id。"""
        return "ai_volcengine"

    def get_long_context_config(self) -> Dict[str, Any]:
        """读取超长上下文配置段（规范化后的副本）。"""
        with self._app_config_lock:
            return normalize_long_context_config(self.app_config.get(LONG_CONTEXT_CONFIG_KEY))

    def get_long_context_window_tokens(self) -> int:
        """读取用户设置的单次上下文大小（token）；损坏时回退默认值。"""
        return read_context_window_tokens(self.get_app_config())

    def set_long_context_window_tokens(
        self, context_window_tokens: object, *, persist: bool = True
    ) -> bool:
        """设置超长上下文预算。

        单个字段的更新必须作为一个整体与 ``save_app_config`` 共用同一把锁，
        否则设置窗口的批量保存会用它读到的旧快照覆盖该字段。返回 ``False``
        表示未通过校验或保存失败（此时不发布新值）。
        """
        tokens = coerce_context_window_tokens(context_window_tokens)
        if tokens is None:
            logger.error("超长上下文预算无效: %r", context_window_tokens)
            return False
        normalized = {
            "schema_version": LONG_CONTEXT_SCHEMA_VERSION,
            "context_window_tokens": tokens,
        }
        with self._app_config_lock:
            if not persist:
                self.app_config[LONG_CONTEXT_CONFIG_KEY] = normalized
                return True
            candidate = copy.deepcopy(self.app_config)
            candidate[LONG_CONTEXT_CONFIG_KEY] = normalized
            try:
                self._write_runtime_config(self.app_config_file, candidate, kind="app")
            except OSError as e:
                logger.error("保存超长上下文配置失败: %s", e)
                return False
            self.app_config = candidate
            return True

    def save_app_config(self, config: Dict[str, Any]) -> bool:
        """保存应用配置"""
        candidate = copy.deepcopy(config)
        candidate.pop("batch_max_input_tokens", None)
        candidate.pop("queue_batch_max_input_tokens", None)
        # 保存与加载共用同一规范化入口，保证深层默认合并与幂等性（LC-02）。
        candidate[LONG_CONTEXT_CONFIG_KEY] = normalize_long_context_config(
            candidate.get(LONG_CONTEXT_CONFIG_KEY)
        )
        candidate = cast(
            Dict[str, Any],
            migrate_translation_runtime_config(candidate, kind="app").config,
        )
        try:
            with self._app_config_lock:
                # BUG-006：使用原子写入，失败时旧文件保持不变
                self._write_runtime_config(self.app_config_file, candidate, kind="app")
                self.app_config = candidate
            return True
        except OSError as e:
            logger.error("保存应用配置失败: %s", e)
            return False

    def load_glossary(self) -> Dict[str, Any]:
        """加载术语库"""
        self.glossary_load_error = ""
        self.glossary_load_warning = ""
        try:
            if self.glossary_file.exists():
                glossary = json.loads(self.glossary_file.read_text(encoding="utf-8"))
                merged_glossary = self.default_glossary.copy()
                merged_glossary.update(glossary)
                warnings: list[str] = []
                migrated = normalize_glossary_payload(
                    merged_glossary,
                    default_target_language=str(self.app_config.get("target_language", "")),
                    deduplicate_legacy=True,
                    migration_warnings=warnings,
                )
                if migrated != merged_glossary:
                    # Bind once before a later language switch; close the source
                    # file before replacing it (Windows sharing semantics).
                    backup = self.glossary_file.with_name("glossary.before-language-scoping.json")
                    if warnings and backup.exists():
                        # A previously migrated backup may describe a different
                        # file. Preserve the current pre-deduplication payload too.
                        backup = backup.with_name(
                            f"glossary.before-language-scoping.{uuid.uuid4().hex}.json"
                        )
                    if not backup.exists():
                        write_json_atomic(backup, glossary)
                    write_json_atomic(self.glossary_file, migrated)
                self.glossary_load_warning = "\n".join(warnings)
                if self.glossary_load_warning:
                    logger.warning("%s", self.glossary_load_warning)
                with self._glossary_lock:
                    self._glossary_data_version += 1
                return migrated
        except (OSError, ValueError, TypeError) as e:
            self.glossary_load_error = str(e)
            logger.error("加载术语库失败: %s", e)

        return self.default_glossary.copy()

    def save_glossary(self, glossary: Dict[str, Any]) -> bool:
        """保存术语库"""
        try:
            candidate = normalize_glossary_payload(
                copy.deepcopy(glossary),
                default_target_language=str(self.get_app_config().get("target_language", "")),
            )
            with self._glossary_lock:
                # BUG-006：使用原子写入，失败时旧文件保持不变
                write_json_atomic(self.glossary_file, candidate)
                self.glossary = candidate
                self.glossary_load_error = ""
                # 单调版本号：批次规则快照用它做廉价缓存键，避免每批
                # deepcopy 整个词表来探测变化（实体术语方案 §8）。
                self._glossary_data_version += 1
            return True
        except (OSError, ValueError, TypeError) as e:
            logger.error("保存术语库失败: %s", e)
            return False

    @property
    def glossary_data_version(self) -> int:
        """Monotonic counter bumped on every successful glossary mutation."""
        with self._glossary_lock:
            return self._glossary_data_version

    def save_config(self) -> ConfigSaveResult:
        """保存所有配置（ENG-1：聚合各部分结果）

        分别调用 API 配置、应用配置和术语表的保存方法，聚合各自的
        状态和错误，返回 ``ConfigSaveResult``。关闭流程据此决定是否
        阻断退出、提示重试或继续不保存退出。

        为捕获写入失败的具体 OSError 消息（供 UI 显示可操作摘要），
        本方法直接调用 ``write_json_atomic`` 而非依赖 ``save_app_config``
        / ``save_glossary`` 的布尔返回值。各阶段独立 try/except，避免
        一个宽捕获覆盖全部阶段。
        """
        api_result = self.save_api_config(self.get_api_config(load_secret=True))

        # 应用配置：直接写入以捕获具体错误消息
        app_saved = True
        app_error = ""
        try:
            with self._app_config_lock:
                self._write_runtime_config(
                    self.app_config_file, copy.deepcopy(self.app_config), kind="app"
                )
        except OSError as e:
            app_saved = False
            app_error = str(e)
            logger.error("保存应用配置失败: %s", e)

        # 术语表：直接写入以捕获具体错误消息
        glossary_saved = True
        glossary_error = ""
        try:
            with self._glossary_lock:
                if self.glossary_load_error:
                    raise OSError("旧术语库未载入，保留原文件：" + self.glossary_load_error)
                write_json_atomic(self.glossary_file, copy.deepcopy(self.glossary))
        except OSError as e:
            glossary_saved = False
            glossary_error = str(e)
            logger.error("保存术语库失败: %s", e)

        return ConfigSaveResult(
            api=api_result,
            app_config_saved=app_saved,
            glossary_saved=glossary_saved,
            app_config_error=app_error,
            glossary_error=glossary_error,
        )

    def is_api_configured(self) -> bool:
        """检查API是否已配置"""
        return bool(self.get_api_config(load_secret=True).get("api_key", "").strip())

    def get_api_config(self, *, load_secret: bool = True) -> Dict[str, Any]:
        """获取API配置"""
        if load_secret:
            self._ensure_api_key_loaded()
        with self._api_key_lock:
            snapshot = copy.deepcopy(self.api_config)
            # 无密钥读取用于预检、日志和 UI 元数据；即使之前已在内存加载过
            # 密钥，也绝不能把它带入该公共快照。
            if not load_secret:
                snapshot["api_key"] = ""
            return snapshot

    def get_app_config(self) -> Dict[str, Any]:
        """获取应用配置"""
        with self._app_config_lock:
            return copy.deepcopy(self.app_config)

    def get_window_state(self, window_name: str) -> Dict[str, Any]:
        """读取已保存的窗口尺寸；无效或损坏的状态按未保存处理。"""
        with self._app_config_lock:
            all_states = self.app_config.get("window_state", {})
            state = all_states.get(window_name, {}) if isinstance(all_states, dict) else {}
            if not isinstance(state, dict):
                return {}

            width = state.get("width")
            height = state.get("height")
            if (
                isinstance(width, bool)
                or not isinstance(width, int)
                or width <= 0
                or isinstance(height, bool)
                or not isinstance(height, int)
                or height <= 0
            ):
                return {}
            return {
                "width": width,
                "height": height,
                "maximized": state.get("maximized") is True,
            }

    def update_window_state(
        self,
        window_name: str,
        state: Dict[str, Any],
        *,
        persist: bool = False,
    ) -> bool:
        """更新窗口尺寸；设置窗口可选择立即持久化。"""
        if not isinstance(window_name, str) or not window_name:
            return False
        width = state.get("width") if isinstance(state, dict) else None
        height = state.get("height") if isinstance(state, dict) else None
        if (
            isinstance(width, bool)
            or not isinstance(width, int)
            or width <= 0
            or isinstance(height, bool)
            or not isinstance(height, int)
            or height <= 0
        ):
            return False

        with self._app_config_lock:
            candidate = copy.deepcopy(self.app_config)
            all_states = candidate.get("window_state", {})
            all_states = {} if not isinstance(all_states, dict) else copy.deepcopy(all_states)
            all_states[window_name] = {
                "width": width,
                "height": height,
                "maximized": state.get("maximized") is True,
            }
            candidate["window_state"] = all_states
            self.app_config = candidate

            if not persist:
                return True
            try:
                self._write_runtime_config(
                    self.app_config_file, copy.deepcopy(candidate), kind="app"
                )
                return True
            except OSError as exc:
                logger.error("保存窗口尺寸失败 [%s]: %s", window_name, exc)
                return False

    def get_glossary(self) -> Dict[str, Any]:
        """获取术语库"""
        with self._glossary_lock:
            return copy.deepcopy(self.glossary)

    def add_glossary_term(
        self,
        source_term: str,
        target_term: str,
        category: str = "通用",
        *,
        target_language: str | None = None,
        target_match_mode: str = "auto",
        target_variants: list[str] | None = None,
    ) -> bool:
        """添加术语"""
        language = normalize_target_language(
            str(self.get_app_config().get("target_language", ""))
            if target_language is None
            else target_language
        )
        try:
            term = {
                "source": source_term.strip(),
                "target": target_term.strip(),
                "category": category,
                "target_language": language,
                "target_match_mode": target_match_mode,
                "target_variants": target_variants or [],
            }
            key = GlossaryRule.from_mapping(term).key

            with self._glossary_lock:
                glossary = copy.deepcopy(self.glossary)
                # 检查是否已存在
                for existing_term in glossary["terms"]:
                    if GlossaryRule.from_mapping(existing_term).key == key:
                        existing_term.update(term)
                        return self.save_glossary(glossary)

                # 添加新术语
                glossary["terms"].append(term)
                return self.save_glossary(glossary)

        except (OSError, ValueError, TypeError) as e:
            logger.error("添加术语失败: %s", e)
            return False

    def remove_glossary_term(self, source_term: str, *, target_language: str | None = None) -> bool:
        """删除术语"""
        language = normalize_target_language(
            str(self.get_app_config().get("target_language", ""))
            if target_language is None
            else target_language
        )
        try:
            with self._glossary_lock:
                glossary = copy.deepcopy(self.glossary)
                glossary["terms"] = [
                    term
                    for term in glossary["terms"]
                    if GlossaryRule.from_mapping(term).key
                    != (normalize("NFC", source_term.strip()), language)
                ]
                return self.save_glossary(glossary)
        except OSError as e:
            logger.error("删除术语失败: %s", e)
            return False

    def get_glossary_prompt(self) -> str:
        """获取术语库提示词"""
        return self.get_glossary_prompt_for_language(
            str(self.get_app_config().get("target_language", ""))
        )

    def get_glossary_rules(self, target_language: str | None = None) -> tuple[GlossaryRule, ...]:
        language = normalize_target_language(
            str(self.get_app_config().get("target_language", ""))
            if target_language is None
            else target_language
        )
        snapshot = self.get_glossary()
        rules = (
            GlossaryRule.from_mapping(
                term, default_target_language=str(snapshot.get("legacy_target_language", language))
            )
            for term in snapshot["terms"]
        )
        return select_glossary_rules(rules, language)

    def get_glossary_language_notice(self, target_language: str | None = None) -> str:
        language = (
            str(self.get_app_config().get("target_language", ""))
            if target_language is None
            else target_language
        )
        return glossary_language_notice(self.get_glossary_rules(language), language)

    def get_glossary_prompt_for_language(self, target_language: str) -> str:
        terms = self.get_glossary_rules(target_language)
        if not terms:
            return ""

        prompt = (
            "\n\n【术语库】请以以下译法为基准，允许目标语言语法所需的词形变化；"
            "优先采用列出的允许译法：\n"
        )
        for term in terms:
            prompt += f"- {term.source} → {term.target}\n"
            if term.target_variants:
                prompt += "  允许译法：" + " / ".join(term.target_variants) + "\n"

        return prompt

    def update_api_provider_config(self, provider: str, config: Dict[str, Any]):
        """Update a provider through the same snapshot transaction as the UI."""
        candidate = self.get_api_config(load_secret=True)
        candidate["provider"] = provider
        candidate.update(copy.deepcopy(config))
        if "api_key" not in config:
            candidate["api_key"] = self.get_provider_key(provider)
        return self.save_api_config(candidate)

    def get_provider_key(self, provider: str) -> str:
        """BUG-009：从密钥环读取指定提供商的 API Key

        P1-4：通过注入的 SecretStore 读取，不调用全局 get_key。
        """
        with self._api_key_lock:
            snapshot = copy.deepcopy(self.api_config)
            reference = self._secret_reference_for_provider(snapshot, provider)
            if snapshot.get("provider") == provider and snapshot.get("api_key"):
                return str(snapshot["api_key"])
        return self._get_secret_store().retrieve(reference)

    def get_provider_config(self, provider: str) -> Dict[str, Any]:
        """Return a provider's saved endpoint fields plus its runtime API key."""
        with self._api_key_lock:
            api_config = copy.deepcopy(self.api_config)
        provider_configs = api_config.get("provider_configs") or {}
        saved_config = provider_configs.get(provider, {})
        result = dict(saved_config) if isinstance(saved_config, dict) else {}
        if api_config.get("provider") == provider:
            for field in ("base_url", "model_name"):
                result.setdefault(field, api_config.get(field, ""))
        result["api_key"] = self.get_provider_key(provider)
        return result

    def save_api_and_model_preset(
        self,
        preset_name: str,
        api_key: str,
        model_name: str,
        *,
        context_window_tokens: int | None = None,
        max_output_tokens: int | None = None,
        base_url: str | None = None,
    ) -> SecretSaveResult:
        """保存API和模型预设（ENG-2：返回 SecretSaveResult 区分三态）

        BUG-009：密钥存入密钥环，JSON 只保存非敏感字段。
        ENG-2：与 ``save_api_config`` 复用 ``SecretSaveResult`` 结果类型，
        - FAILED：密钥存储失败，不写入 JSON
        - SESSION_ONLY：允许会话使用，但 UI 必须提示"重启后需重新输入"
        - PERSISTED：正常成功

        ``context_window_tokens`` 是用户声明的模型容量，随预设保存/加载/切换；
        非正整数时忽略该项，不影响已有预设的兼容读取。

        向后兼容：``SecretSaveResult.__bool__`` 使旧调用方
        ``if save_api_and_model_preset(...)`` 继续工作
        （PERSISTED / SESSION_ONLY → True，FAILED → False）。
        """
        provider_tag = f"preset:{preset_name}"
        output_cap = coerce_context_window_tokens(max_output_tokens)
        if max_output_tokens is not None and output_cap is None:
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message="模型最大输出必须是正整数或留空",
                provider=provider_tag,
            )
        presets_file = self.config_dir / "api_presets.json"

        # 加载现有预设
        presets: Dict[str, Any] = {}
        if presets_file.exists():
            try:
                with open(presets_file, encoding="utf-8") as f:
                    presets = json.load(f)
            except (OSError, json.JSONDecodeError) as e:
                # 旧预设损坏不阻断新预设保存，但需记录
                logger.warning("读取现有预设失败，将覆盖: %s", e)
                presets = {}

        # ENG-2：通过注入的 SecretStore 存储密钥
        secret_store = self._get_secret_store()
        old_reference = self._preset_secret_reference(preset_name, presets.get(preset_name))
        secret_reference = f"{provider_tag}:v{uuid.uuid4().hex}"
        try:
            secret_status = secret_store.store(secret_reference, api_key)
        except Exception as e:
            logger.error("存储预设密钥失败 [%s]: %s", preset_name, e)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message=f"密钥存储异常: {e}",
                provider=provider_tag,
            )

        # ENG-2：FAILED 时不写入 JSON，返回失败结果
        if secret_status == StorageStatus.FAILED:
            logger.error("预设密钥存储失败 [%s]，配置保存中止", preset_name)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message="密钥存储失败（环境变量写入失败）",
                provider=provider_tag,
            )

        # JSON 中只保存非敏感信息
        preset_payload: Dict[str, Any] = {
            "model_name": model_name,
            _ACTIVE_SECRET_REF_KEY: secret_reference,
        }
        capacity = coerce_context_window_tokens(context_window_tokens)
        if capacity is not None:
            preset_payload["context_window_tokens"] = capacity
        if output_cap is not None:
            preset_payload["max_output_tokens"] = output_cap
        if base_url:
            preset_payload["base_url"] = base_url
        preset_payload = migrate_translation_runtime_config(preset_payload, kind="preset").config
        presets[preset_name] = preset_payload

        # BUG-006：使用原子写入
        try:
            self._write_runtime_config(presets_file, presets, kind="preset")
        except OSError as e:
            logger.error("保存API预设JSON失败: %s", e)
            # Keep the published model/endpoint/key pair intact on backup or
            # JSON failure. Only the unpublished generation may be removed.
            try:
                secret_store.delete(secret_reference)
            except Exception as cleanup_error:  # noqa: BLE001
                logger.warning("清理未发布预设密钥失败 [%s]: %s", preset_name, cleanup_error)
            return SecretSaveResult(
                secret_status=secret_status,
                config_saved=False,
                error_message=f"配置文件写入失败: {e}",
                provider=provider_tag,
            )

        try:
            secret_store.delete(old_reference)
        except Exception as cleanup_error:  # noqa: BLE001
            logger.warning("清理旧预设密钥失败 [%s]: %s", preset_name, cleanup_error)

        # ENG-2：SESSION_ONLY 时仍返回成功（允许会话），但标记状态供 UI 提示
        if secret_status == StorageStatus.SESSION_ONLY:
            logger.warning(
                "预设密钥 [%s] 仅会话级保存，重启后需重新输入",
                preset_name,
            )
        return SecretSaveResult(
            secret_status=secret_status,
            config_saved=True,
            provider=provider_tag,
        )

    @staticmethod
    def _preset_secret_reference(preset_name: str, payload: object) -> str:
        """Read a published preset generation; retain legacy key compatibility."""
        reference = payload.get(_ACTIVE_SECRET_REF_KEY) if isinstance(payload, dict) else None
        return reference if isinstance(reference, str) and reference else f"preset:{preset_name}"

    def load_api_presets(self) -> Dict[str, Dict[str, Any]]:
        """加载API预设（BUG-009：从密钥环注入密钥；R2-BUG-003：不写回明文）

        返回值包含非敏感字段与运行时注入的 ``api_key``。``context_window_tokens``
        是用户声明的模型容量，随预设往返；旧预设缺该字段时按默认容量处理，
        不因缺少字段而丢弃整个预设。

        R2-BUG-003 修复要点：
        - 持久化对象（写回磁盘）和返回给 UI 的运行时对象必须分离
        - 写回磁盘前重新构造只包含非敏感字段的对象
        - 密钥迁移持久化成功后才能移除旧字段
        """
        try:
            presets_file = self.config_dir / "api_presets.json"
            if not presets_file.exists():
                return {}

            with open(presets_file, encoding="utf-8") as f:
                disk_presets = json.load(f)

            # 运行时预设（注入密钥，仅用于 UI 显示）
            runtime_presets: Dict[str, Dict[str, Any]] = {}
            # 需要写回磁盘的干净预设（不含 api_key）
            clean_presets: Dict[str, Dict[str, Any]] = {}
            needs_rewrite = False
            all_legacy_keys_persisted = True

            for name, data in disk_presets.items():
                data_copy = dict(data) if isinstance(data, dict) else {}
                legacy_key = data_copy.pop("api_key", None)
                secret_reference = self._preset_secret_reference(name, data_copy)

                if legacy_key and legacy_key.strip():
                    # R2-BUG-003：迁移旧明文密钥
                    # P1-4：通过注入的 SecretStore 存储
                    status = self._get_secret_store().store(secret_reference, legacy_key.strip())
                    if status == StorageStatus.PERSISTED:
                        needs_rewrite = True
                        logger.info(
                            "已迁移预设 %s 的密钥到密钥环（已持久化）",
                            name,
                        )
                    else:
                        # 任一密钥未持久化时，禁止整体清理原文件。其他
                        # 预设的迁移成功不能删掉这一项唯一的持久化副本。
                        all_legacy_keys_persisted = False
                        logger.warning(
                            "预设 %s 密钥迁移未持久化成功，磁盘保留明文",
                            name,
                        )

                # 构造运行时对象（包含 api_key 供 UI 临时使用）
                runtime_data = {k: v for k, v in data_copy.items()}
                runtime_data["max_output_tokens"] = coerce_context_window_tokens(
                    data_copy.get("max_output_tokens")
                )
                # 模型容量规范化：旧预设缺字段或值损坏时回退默认值，
                # 而不是丢弃整个预设或让 UI 拿到不可解释的类型。
                capacity = coerce_context_window_tokens(data_copy.get("context_window_tokens"))
                if capacity is not None:
                    runtime_data["context_window_tokens"] = capacity
                if legacy_key and legacy_key.strip():
                    # 迁移失败时仍使用 legacy_key，迁移成功时从密钥环读取
                    # P1-4：通过注入的 SecretStore 读取
                    runtime_data["api_key"] = (
                        self._get_secret_store().retrieve(secret_reference) or legacy_key.strip()
                    )
                else:
                    runtime_data["api_key"] = self._get_secret_store().retrieve(secret_reference)
                runtime_presets[name] = migrate_translation_runtime_config(
                    runtime_data, kind="preset"
                ).config

                # 构造持久化对象（不含 api_key）
                clean_presets[name] = migrate_translation_runtime_config(
                    data_copy, kind="preset"
                ).config

            # R2-BUG-003：只有所有迁移都持久化成功后才写回干净预设
            if needs_rewrite and all_legacy_keys_persisted:
                try:
                    self._write_runtime_config(presets_file, clean_presets, kind="preset")
                    logger.info("旧预设明文密钥已从 JSON 中删除")
                except OSError as e:
                    logger.warning(
                        "回写清理后的预设失败（密钥已迁移，下次启动会再次清理）: %s",
                        e,
                    )

            return runtime_presets
        except (OSError, json.JSONDecodeError) as e:
            logger.error("加载API预设失败: %s", e)

        return {}

    def delete_api_preset(self, preset_name: str) -> bool:
        """删除API预设（BUG-009：同时删除密钥环中的密钥）"""
        try:
            presets_file = self.config_dir / "api_presets.json"
            if not presets_file.exists():
                return False

            with open(presets_file, encoding="utf-8") as f:
                presets = json.load(f)

            if preset_name in presets:
                secret_reference = self._preset_secret_reference(preset_name, presets[preset_name])
                del presets[preset_name]

                # Publish removal before deleting the secret. A failed write
                # must leave the old preset usable.
                write_json_atomic(presets_file, presets)
                # BUG-009：删除密钥环中的密钥
                # P1-4：通过注入的 SecretStore 删除
                if not self._get_secret_store().delete(secret_reference):
                    logger.error("删除 API 预设密钥失败: %s", preset_name)
                    return False

                return True

        except Exception as e:
            logger.error("删除API预设失败: %s", e)

        return False

    def save_ocr_key(self, api_key: str) -> SecretSaveResult:
        """保存自定义 OCR API Key，不将密钥写入应用配置。"""
        api_key = (api_key or "").strip()
        secret_store = self._get_secret_store()
        try:
            secret_status = secret_store.store("ocr:api_key", api_key)
        except Exception as exc:
            logger.error("存储 OCR API Key 失败: %s", exc)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message=f"OCR API Key 存储异常: {exc}",
                provider="ocr",
            )

        if secret_status == StorageStatus.FAILED:
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message="OCR API Key 存储失败",
                provider="ocr",
            )

        try:
            read_back = (secret_store.retrieve("ocr:api_key") or "").strip()
        except Exception as exc:
            logger.error("回读 OCR API Key 失败: %s", exc)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message="OCR API Key 保存后无法回读",
                provider="ocr",
            )
        if not hmac.compare_digest(read_back, api_key):
            logger.error("OCR API Key 保存后回读不一致")
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message="OCR API Key 保存后校验失败",
                provider="ocr",
            )

        return SecretSaveResult(
            secret_status=secret_status,
            config_saved=True,
            provider="ocr",
        )

    def get_ocr_key(self) -> str:
        """读取自定义 OCR API Key。"""
        try:
            return (self._get_secret_store().retrieve("ocr:api_key") or "").strip()
        except Exception as exc:
            logger.warning("读取 OCR API Key 失败: %s", exc)
            return ""

    def save_volc_key(self, api_key: str) -> SecretSaveResult:
        """保存火山引擎API密钥（BUG-009：存入密钥环，不再写入 JSON 文件）

        P1-2：返回 ``SecretSaveResult`` 区分三态，UI 据此精确提示。
        - PERSISTED：已写入密钥环
        - SESSION_ONLY：仅写入环境变量（重启后失效）
        - FAILED：写入失败
        向后兼容：``SecretSaveResult.__bool__`` 使旧 ``if save_volc_key(...)`` 继续工作。

        P1-2：统一使用注入的 ``SecretStore``，移除全局 ``store_key`` 混用，
        使测试可通过注入 FakeSecretStore 验证三态。
        """
        try:
            api_key = (api_key or "").strip()
            # P1-2：通过注入的 SecretStore 存储密钥（与 save_api_config 一致）
            secret_store = self._get_secret_store()
            try:
                secret_status = secret_store.store("volc:ark_api_key", api_key)
            except Exception as e:
                logger.error("存储火山引擎密钥失败: %s", e)
                return SecretSaveResult(
                    secret_status=StorageStatus.FAILED,
                    config_saved=False,
                    error_message=f"火山引擎密钥存储异常: {e}",
                    provider="volc",
                )

            if secret_status != StorageStatus.FAILED:
                try:
                    read_back = (secret_store.retrieve("volc:ark_api_key") or "").strip()
                except Exception as e:
                    logger.error("回读火山引擎密钥失败: %s", e)
                    return SecretSaveResult(
                        secret_status=StorageStatus.FAILED,
                        config_saved=False,
                        error_message="火山引擎密钥保存后无法回读",
                        provider="volc",
                    )
                if not hmac.compare_digest(read_back, api_key):
                    logger.error("火山引擎密钥保存后回读不一致")
                    return SecretSaveResult(
                        secret_status=StorageStatus.FAILED,
                        config_saved=False,
                        error_message="火山引擎密钥保存后校验失败",
                        provider="volc",
                    )

            # 兼容旧版：如果存在旧明文文件，删除它
            if self.volc_key_file.exists():
                try:
                    self.volc_key_file.unlink()
                except OSError:  # 最佳努力：旧密钥文件删除失败不影响新密钥设置
                    pass

            # 设置环境变量（部分模块可能直接读取）
            if api_key:
                os.environ["ARK_API_KEY"] = api_key
            else:
                os.environ.pop("ARK_API_KEY", None)

            if secret_status == StorageStatus.FAILED:
                logger.error("火山引擎密钥存储失败")
                return SecretSaveResult(
                    secret_status=StorageStatus.FAILED,
                    config_saved=False,
                    error_message="火山引擎密钥存储失败（环境变量写入失败）",
                    provider="volc",
                )

            if secret_status == StorageStatus.SESSION_ONLY:
                logger.warning("火山引擎密钥仅会话级保存，重启后需重新输入")

            return SecretSaveResult(
                secret_status=secret_status,
                config_saved=True,
                provider="volc",
            )
        except OSError as e:
            logger.error("保存火山引擎Key失败: %s", e)
            return SecretSaveResult(
                secret_status=StorageStatus.FAILED,
                config_saved=False,
                error_message=f"火山引擎密钥存储异常: {e}",
                provider="volc",
            )

    def get_volc_key(self) -> str:
        """获取火山引擎API密钥（BUG-009：密钥环 > 旧明文文件 > 环境变量）"""
        # 1. 通过与保存路径相同的 SecretStore 读取，避免注入存储与全局
        #    keyring 分裂后读到旧值。
        try:
            key = self._get_secret_store().retrieve("volc:ark_api_key")
        except Exception as e:
            logger.warning("读取火山引擎密钥失败: %s", e)
            key = ""
        if key:
            return key.strip()

        # 2. 兼容旧版：从旧明文文件读取并迁移
        if self.volc_key_file.exists():
            try:
                with open(self.volc_key_file, encoding="utf-8") as f:
                    data = json.load(f)
                    legacy_key = data.get("ark_api_key", "").strip()
                    if legacy_key:
                        # 迁移到密钥环并删除旧文件
                        migration_status = self._get_secret_store().store(
                            "volc:ark_api_key", legacy_key
                        )
                        if migration_status != StorageStatus.PERSISTED:
                            logger.warning("火山引擎旧密钥未持久化，保留明文迁移文件以便下次重试")
                            return legacy_key
                        try:
                            self.volc_key_file.unlink()
                        except OSError:  # 最佳努力：读取后删除旧密钥文件
                            pass
                        return legacy_key
            except Exception:
                pass

        # 3. 降级读取环境变量
        return os.environ.get("ARK_API_KEY", "").strip()
