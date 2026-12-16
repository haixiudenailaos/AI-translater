#!/usr/bin/env python3
"""
图片文字检测与插图翻译模块

流程：
1. 视觉模型（VL模型）检测图片中是否包含非中文文字
2. 对包含非中文文字的图片，调用火山引擎插图翻译模型生成翻译后的新图片
3. 导出EPUB时优先使用翻译后的新图片，没有则保留原图
"""

import base64
import datetime
import hashlib
import json
import logging
import re
import threading
from pathlib import Path
from typing import Any, Callable, Dict

from ..application.image_workflow import (
    OCR_STRATEGY_VERSION,
    ImageWorkflow,
    image_request,
    make_ocr_key,
    source_version_for,
)
from ..config.image_ocr import SILICONFLOW_OCR_DEFAULT_MODEL
from ..config.volcengine_image import (
    VOLCENGINE_IMAGE_DEFAULT_BASE_URL,
    VOLCENGINE_IMAGE_DEFAULT_MODEL,
)
from ..domain.errors import ImageTranslationCancelled
from ..domain.pricing import endpoint_identity
from ..infrastructure.image_asset_store import load_image_bytes
from ..infrastructure.image_result_store import (
    STATUS_OCR_FAILED,
    STATUS_OCR_FOREIGN,
    STATUS_OCR_NO_TEXT,
)
from ..infrastructure.mapping_repository import resolve_mapping_file
from ..utils.file_handler import write_json_atomic

logger = logging.getLogger(__name__)

# 匹配非中文字符的正则：英文字母、日文假名、韩文等
# 排除常见标点和数字，只关注真正的外语文字
_NON_CHINESE_TEXT_RE = re.compile(r"[A-Za-z\u3040-\u309F\u30A0-\u30FF\uAC00-\uD7AF]{2,}")


# R2-BUG-017：图片文字检测状态
DETECTION_NO_TEXT = "no_text"  # 图片中确实没有外文文字
DETECTION_FOREIGN_TEXT = "foreign_text"  # 检测到非中文文字
DETECTION_FAILED = "failed"  # 检测请求失败（鉴权、超时、服务端错误等）


def _contains_non_chinese_text(text: str) -> bool:
    """判断文本中是否包含非中文的外语文字（至少2个连续字符）"""
    return bool(_NON_CHINESE_TEXT_RE.search(text))


def image_run_status(summary: dict[str, int]) -> str:
    """Only confirmed no-text images count as a clean skip."""
    if summary["failed"]:
        return "partial" if summary["translated"] else "failed"
    return "succeeded" if summary["translated"] else "empty"


class ImageTextTranslator:
    def __init__(self, config_manager):
        self.config_manager = config_manager
        self.usage_ledger: Any = None
        self.usage_origin = "editor"
        self.usage_book_id = ""
        self._api_client = None
        self._active_image_translator = None
        self.last_summary: dict[str, int] = {
            "total": 0,
            "detected": 0,
            "translated": 0,
            "skipped": 0,
            "failed": 0,
        }

    def _get_api_client(self):
        """获取独立 OCR 客户端，自定义地址不复用其他提供商密钥。"""
        if self._api_client is None:
            api_config = self._get_ocr_runtime_config()
            if not api_config.get("configured"):
                return None
            if api_config.get("source") == "siliconflow":
                from ..api.siliconflow_api import SiliconFlowAPI

                self._api_client = SiliconFlowAPI(api_config)
            else:
                from ..api.openai_compatible_api import OpenAICompatibleAPI

                self._api_client = OpenAICompatibleAPI(api_config)
        return self._api_client

    def _get_ocr_runtime_config(self) -> Dict[str, Any]:
        resolver = getattr(type(self.config_manager), "get_image_ocr_runtime_config", None)
        if callable(resolver):
            return self.config_manager.get_image_ocr_runtime_config()

        # 兼容旧的 config_manager stub 和第三方调用方。
        api_config = dict(self.config_manager.get_api_config())
        api_config.setdefault("source", api_config.get("provider", "siliconflow"))
        api_config["configured"] = bool(api_config.get("api_key"))
        return api_config

    def _is_ocr_configured(self) -> bool:
        checker = getattr(type(self.config_manager), "is_image_ocr_configured", None)
        if callable(checker):
            return bool(self.config_manager.is_image_ocr_configured())
        return bool(self._get_ocr_runtime_config().get("configured"))

    def _reset_api_client(self):
        """重置API客户端，下次调用时重新创建。

        BUG-005：重置前先关闭旧实例，避免连接和心跳线程累积。
        """
        if self._api_client is not None:
            try:
                self._api_client.close()
            except Exception as exc:
                logger.warning("关闭 API 客户端失败: %s", exc)
            self._api_client = None

    def close(self):
        """BUG-005：关闭持有的 API 客户端，幂等可安全多次调用。"""
        if self._active_image_translator is not None:
            try:
                self._active_image_translator.close()
            except Exception as exc:
                logger.warning("关闭图片生成客户端失败: %s", exc)
            self._active_image_translator = None
        self._reset_api_client()

    def _get_vision_model(self) -> str:
        """获取 OCR 模型名称，并兼容旧版顶层配置字段。"""
        resolver = getattr(type(self.config_manager), "get_image_ocr_runtime_config", None)
        if callable(resolver):
            configured = self.config_manager.get_image_ocr_runtime_config().get("model_name", "")
            if configured:
                return str(configured)
        app_config = self.config_manager.get_app_config()
        configured = app_config.get("vision_model_name", "")
        if configured:
            return configured
        return SILICONFLOW_OCR_DEFAULT_MODEL

    def detect_text_in_image(self, image_base64: str, mime_type: str) -> Dict[str, Any]:
        """使用视觉模型提取图片中的文字，然后程序判断是否包含非中文文字

        策略：让视觉模型提取图片中所有文字，再用正则判断是否含外语文字。
        这比让模型直接判断"是否有外文"更可靠。

        R2-BUG-017：区分"无外文"和"检测失败"，返回 status 字段：
        - DETECTION_NO_TEXT: 图片中确实没有外文文字
        - DETECTION_FOREIGN_TEXT: 检测到非中文文字
        - DETECTION_FAILED: 检测请求失败（鉴权、超时、服务端错误等）

        Returns:
            {"status": str, "has_foreign_text": bool, "text_content": str}
        """
        prompt = (
            "请识别并提取这张图片中的所有文字内容，包括英文、日文、韩文、中文等所有语言的文字。\n"
            "直接输出识别到的文字内容，不要添加任何说明或格式。\n"
            "如果图片中没有任何文字，请回复：无文字"
        )

        api = self._get_api_client()
        if api is None:
            return {
                "status": DETECTION_FAILED,
                "has_foreign_text": False,
                "text_content": "",
            }
        vision_model = self._get_vision_model()
        response = api.vision_query(image_base64, mime_type, prompt, model_override=vision_model)

        # R2-BUG-017：空响应代表检测失败，不是"无文字"
        if not response:
            return {
                "status": DETECTION_FAILED,
                "has_foreign_text": False,
                "text_content": "",
            }

        text = response.strip()

        # 如果模型回复"无文字"或类似内容，认为没有文字
        if text in ("无文字", "无", "没有文字", "图片中没有文字", "None", ""):
            return {
                "status": DETECTION_NO_TEXT,
                "has_foreign_text": False,
                "text_content": "",
            }

        # 用正则判断提取到的文字中是否包含非中文外语文字
        has_foreign = _contains_non_chinese_text(text)
        return {
            "status": DETECTION_FOREIGN_TEXT if has_foreign else DETECTION_NO_TEXT,
            "has_foreign_text": has_foreign,
            "text_content": text,
        }

    def process_all_images(
        self,
        mapping_dir: str,
        target_lang: str,
        progress_callback: Callable | None = None,
        cancel_event: threading.Event | None = None,
        *,
        skip_ocr: bool = False,
        only_paths: Any = None,
        force_ocr_paths: Any = None,
        force_regenerate_paths: Any = None,
        detection_only: bool = False,
        require_ocr: bool = False,
    ) -> Dict[str, Any]:
        from ..application.book_write_lease import BookWriteLeaseService

        with BookWriteLeaseService().acquire(
            Path(mapping_dir) / "image_translation_result.json", "图片翻译任务"
        ):
            return self._process_images(
                mapping_dir,
                target_lang,
                progress_callback,
                cancel_event,
                skip_ocr=skip_ocr,
                only_paths=only_paths,
                force_ocr_paths=force_ocr_paths,
                force_regenerate_paths=force_regenerate_paths,
                detection_only=detection_only,
                require_ocr=require_ocr,
            )

    def _process_images(
        self,
        mapping_dir,
        target_lang,
        progress_callback,
        cancel_event,
        *,
        skip_ocr,
        only_paths,
        force_ocr_paths,
        force_regenerate_paths,
        detection_only,
        require_ocr,
    ):
        """处理mapping目录中所有图片：视觉检测 + 插图翻译

        流程：
        1. 遍历所有图片，用视觉模型检测是否含非中文文字
        2. 对含非中文文字的图片，调用火山引擎插图翻译模型生成翻译后的新图片
        3. 保存结果供EPUB导出使用

        R2-BUG-017：区分检测失败和无需翻译，全部失败时不显示成功。
        R2-BUG-018：始终写入 image_translation_result.json，即使结果为空，
                    避免旧文件被误用。
        """
        self.last_summary = dict.fromkeys(self.last_summary, 0)
        mapping_path = Path(mapping_dir)
        images_file = resolve_mapping_file(mapping_path, "images.json")

        if not images_file.exists():
            raise FileNotFoundError("找不到图片清单 images.json，请重新导入 EPUB。")

        manifest_bytes = images_file.read_bytes()
        images_data = json.loads(manifest_bytes.decode("utf-8"))
        image_mappings = images_data.get("image_mappings", {})

        if not isinstance(image_mappings, dict):
            raise ValueError("图片清单中的 image_mappings 格式无效。")
        if only_paths is not None:
            wanted = set(only_paths)
            image_mappings = {name: info for name, info in image_mappings.items() if name in wanted}
            if not image_mappings:
                return {}
        if not image_mappings:
            self.write_image_translation_result(mapping_path, {}, summary=self.last_summary)
            return {}

        if cancel_event is not None and cancel_event.is_set():
            raise ImageTranslationCancelled("图片文字检测在开始前被取消")

        workflow = self._create_workflow(mapping_path, target_lang)
        if workflow.source_version != hashlib.sha256(manifest_bytes).hexdigest():
            raise ValueError("源图片清单已变化，请刷新后重试。")

        def publish(result, summary=None):
            if source_version_for(mapping_path) != workflow.source_version:
                raise ValueError("源图片清单已变化，已停止发布。")
            self.write_image_translation_result(
                mapping_path,
                result,
                summary=summary,
                source_version=workflow.source_version,
                target_language=workflow.target_language,
            )

        workflow.force_paths = set(force_regenerate_paths or ())
        force_ocr = set(force_ocr_paths or ())
        ocr_configured = not skip_ocr and self._is_ocr_configured()
        if (detection_only or require_ocr) and not ocr_configured:
            raise ValueError("OCR 配置不可用，未扩大到全部插图。")
        workflow.begin_job(mode="all" if not ocr_configured else "smart")

        # === 第一阶段：视觉模型检测所有图片 ===
        foreign_text_images = {}  # {image_path: image_info} 含非中文文字的图片
        total = len(image_mappings)
        skipped_count = 0
        error_count = 0
        self.last_summary["total"] = total
        ocr_provider, ocr_model, ocr_endpoint = self._ocr_cache_identity()
        store = workflow.store
        outcomes: dict[str, tuple[str, str, str]] = {}

        for idx, (image_path, image_info) in enumerate(image_mappings.items()):
            if cancel_event is not None and cancel_event.is_set():
                workflow.finish_job(status="cancelled")
                raise ImageTranslationCancelled(f"图片文字检测在第 {idx}/{total} 张时被取消")
            if progress_callback and ocr_configured:
                progress_callback(idx, total, f"[检测] {image_path}")

            if not isinstance(image_info, dict):
                error_count += 1
                continue
            selection = store.get_reference_state(
                workflow.source_version, image_path, workflow.target_language
            )
            if (
                selection
                and selection[0] == "original"
                and image_path not in workflow.force_paths
                and not detection_only
            ):
                skipped_count += 1
                continue
            if not ocr_configured:
                foreign_text_images[image_path] = image_info
                continue

            # PERF-6d：内部管道统一传 bytes，避免冗余 base64 编解码循环。
            raw_bytes = load_image_bytes(mapping_path, image_info)
            mime_type = image_info.get("mime_type", "image/png")

            if not raw_bytes:
                error_count += 1
                store.set_reference_state(
                    workflow.source_version,
                    image_path,
                    workflow.target_language,
                    "detection_failed",
                    "读取原图失败或校验不符",
                )
                continue

            content_sha = hashlib.sha256(raw_bytes).hexdigest()
            ocr_key = make_ocr_key(
                image_sha256=content_sha,
                strategy_version=OCR_STRATEGY_VERSION,
                provider=f"{ocr_provider}:{ocr_endpoint}",
                model=ocr_model,
                target_language=target_lang,
            )
            outcome = outcomes.get(content_sha)
            if outcome is None:
                cached = None if image_path in force_ocr else store.get_ocr(ocr_key)
                if cached is not None and cached.status in {
                    STATUS_OCR_NO_TEXT,
                    STATUS_OCR_FOREIGN,
                }:
                    outcome = (cached.status, "", cached.text_digest)
                else:
                    from .image_utils import convert_to_png_bytes

                    converted_bytes, converted_mime = convert_to_png_bytes(raw_bytes, mime_type)
                    if converted_bytes is None:
                        error_count += 1
                        print(f"[图片检测] 跳过不支持的格式: {image_path} ({mime_type})")
                        store.set_reference_state(
                            workflow.source_version,
                            image_path,
                            workflow.target_language,
                            "detection_failed",
                            "不支持的图片格式",
                        )
                        continue
                    converted_b64 = base64.b64encode(converted_bytes).decode("ascii")
                    try:
                        from ..application.usage_ledger import FEATURE_IMAGE_OCR

                        context = workflow.accounting(
                            FEATURE_IMAGE_OCR, ocr_provider, ocr_model, ocr_endpoint
                        )
                        with image_request(context, cancel_event=cancel_event):
                            detection = self.detect_text_in_image(converted_b64, converted_mime)
                            if detection.get("status") == DETECTION_FAILED:
                                raise ValueError("OCR 未能确认结果")
                        status = detection.get("status", DETECTION_FAILED)
                        text_content = str(detection.get("text_content", "") or "")
                        digest = (
                            hashlib.sha256(text_content.encode("utf-8")).hexdigest()
                            if text_content
                            else ""
                        )
                        if status == DETECTION_FOREIGN_TEXT:
                            stored_status = STATUS_OCR_FOREIGN
                        elif status == DETECTION_NO_TEXT:
                            stored_status = STATUS_OCR_NO_TEXT
                        else:
                            stored_status = STATUS_OCR_FAILED
                        try:
                            store.put_ocr(
                                ocr_key,
                                status=stored_status,
                                strategy_version=OCR_STRATEGY_VERSION,
                                model=ocr_model,
                                text_digest=digest,
                            )
                        except Exception as exc:  # noqa: BLE001 - cache failure not fatal
                            logger.warning("记录 OCR 结果失败: %s", exc)
                        outcome = (stored_status, text_content, digest)
                    except ImageTranslationCancelled:
                        workflow.finish_job(status="cancelled")
                        raise
                    except Exception as e:
                        error_count += 1
                        print(f"  ✗ 检测失败: {image_path} - {e}")
                        self._reset_api_client()
                        try:
                            store.put_ocr(
                                ocr_key,
                                status=STATUS_OCR_FAILED,
                                strategy_version=OCR_STRATEGY_VERSION,
                                model=ocr_model,
                            )
                            store.set_reference_state(
                                workflow.source_version,
                                image_path,
                                workflow.target_language,
                                "detection_failed",
                                str(e)[:240],
                            )
                        except Exception:
                            pass
                        continue
                outcomes[content_sha] = outcome

            stored_status, _text_content, ocr_digest = outcome
            if stored_status == STATUS_OCR_FOREIGN:
                foreign_text_images[image_path] = image_info
                workflow.set_ocr_info(image_path, ocr_digest)
                print(f"  ✓ 检测到非中文文字: {image_path}")
            elif stored_status == STATUS_OCR_NO_TEXT:
                skipped_count += 1
                store.set_reference_state(
                    workflow.source_version,
                    image_path,
                    workflow.target_language,
                    "no_text",
                )
                print(f"  - 跳过（无非中文文字）: {image_path}")
            else:
                # R2-BUG-017：检测失败不计入"无需翻译"
                error_count += 1
                store.set_reference_state(
                    workflow.source_version,
                    image_path,
                    workflow.target_language,
                    "detection_failed",
                )
                print(f"  ✗ 检测失败: {image_path}")

        detected_count = len(foreign_text_images)
        self.last_summary.update(
            detected=detected_count,
            skipped=skipped_count,
            failed=error_count,
        )
        if ocr_configured:
            print(
                f"\n📊 检测完成: 总计 {total} 张图片，"
                f"含非中文文字 {detected_count} 张，"
                f"跳过 {skipped_count} 张" + (f"，失败 {error_count} 张" if error_count else "")
            )
        else:
            print(f"\n⚠ 未启用 OCR，{detected_count} 张图片将进入 AI 图生图")

        if detection_only:
            for path in foreign_text_images:
                if not store.adoption_for(workflow.source_version, path, workflow.target_language):
                    store.set_reference_state(
                        workflow.source_version, path, workflow.target_language, "foreign_text"
                    )
            workflow.finish_job(status="failed" if error_count else "succeeded")
            return workflow.adopted_manifest()

        # R2-BUG-017：全部检测失败时不显示"无需翻译"的成功提示
        if not foreign_text_images:
            msg = f"完成（{error_count} 张检测失败）" if error_count else "完成（无需翻译）"
            if progress_callback:
                progress_callback(total, total, msg)
            final_map = workflow.adopted_manifest()
            workflow.finish_job(status=image_run_status(self.last_summary))
            # R2-BUG-018：即使没有需要翻译的图片，也写入空结果文件
            # 避免旧翻译结果被误用
            publish(final_map, self.last_summary)
            return final_map

        # === 第二阶段：对含非中文文字的图片调用插图翻译 ===
        volc_key = self.config_manager.get_volc_key()
        if not volc_key:
            print("⚠ 未配置火山引擎API Key，无法进行插图翻译")
            if progress_callback:
                progress_callback(total, total, "完成（缺少火山引擎Key）")
            final_map = workflow.adopted_manifest()
            self.last_summary["failed"] += detected_count
            workflow.finish_job(status="failed")
            # R2-BUG-018：写入已确认采用的结果（无则空结果）
            publish(final_map, self.last_summary)
            return final_map

        from .image_translator import ImageTranslator

        img_translator = ImageTranslator(self.config_manager)
        img_translator.image_workflow = workflow
        self._active_image_translator = img_translator

        # 直接传入筛选后的图片映射，无需操作文件

        try:
            img2img_progress_base = total - detected_count

            def img2img_progress_cb(success, img_total, current):
                if progress_callback:
                    progress_callback(
                        img2img_progress_base + success, total, f"[插图翻译] {current}"
                    )

            result_map = img_translator.translate_images(
                mapping_dir,
                target_lang,
                img2img_progress_cb,
                image_mappings_override=foreign_text_images,
                cancel_event=cancel_event,
            )

        except ImageTranslationCancelled:
            workflow.finish_job(status="cancelled")
            preserved = workflow.adopted_manifest()
            if preserved:
                publish(preserved)
            raise
        except Exception as e:
            print(f"插图翻译出错: {e}")
            result_map = {}
        finally:
            img_translator.close()
            self._active_image_translator = None

        final_map = workflow.adopted_manifest() or result_map
        translated_count = len(set(foreign_text_images).intersection(result_map))
        self.last_summary["translated"] = translated_count
        # 生成器仅返回成功映射。下载失败、解码失败及生成失败都需要在终态可见。
        self.last_summary["failed"] += detected_count - translated_count
        print(f"\n📊 插图翻译完成: {translated_count}/{detected_count} 张图片翻译成功")

        if progress_callback:
            progress_callback(total, total, "存在失败项" if self.last_summary["failed"] else "完成")

        workflow.finish_job(status=image_run_status(self.last_summary))
        # R2-BUG-018：始终写入结果文件，包含运行元数据
        publish(final_map, self.last_summary)

        return final_map

    def _ocr_cache_identity(self) -> tuple[str, str, str]:
        try:
            raw = self._get_ocr_runtime_config()
        except Exception:  # noqa: BLE001
            raw = {}
        cfg = raw if isinstance(raw, dict) else {}
        provider = str(cfg.get("source") or cfg.get("provider") or "ocr")
        model = str(cfg.get("model_name") or "")
        if not model:
            try:
                model = str(self._get_vision_model() or "")
            except Exception:  # noqa: BLE001
                model = ""
        return provider, model, endpoint_identity(str(cfg.get("base_url", "")))

    def _create_workflow(self, mapping_path: Path, target_lang: str) -> ImageWorkflow:
        try:
            raw_app = self.config_manager.get_app_config()
        except Exception:  # noqa: BLE001
            raw_app = {}
        app_config = raw_app if isinstance(raw_app, dict) else {}
        raw_image_cfg = app_config.get("image_translation", {})
        image_cfg = raw_image_cfg if isinstance(raw_image_cfg, dict) else {}
        raw_ai = image_cfg.get("ai_volcengine", {})
        ai_cfg = raw_ai if isinstance(raw_ai, dict) else {}
        base_url = str(ai_cfg.get("base_url") or VOLCENGINE_IMAGE_DEFAULT_BASE_URL)
        model = str(ai_cfg.get("model") or VOLCENGINE_IMAGE_DEFAULT_MODEL)
        workflow = ImageWorkflow(
            mapping_path,
            book_id=self.usage_book_id,
            target_language=target_lang,
            provider="ai_volcengine",
            endpoint_id=endpoint_identity(base_url),
            model=model,
        )
        workflow.usage_ledger = self.usage_ledger
        workflow.usage_origin = self.usage_origin
        workflow.budget_mode = str(app_config.get("budget_control_mode", "off"))
        getter = getattr(self.config_manager, "get_api_config", None)
        if callable(getter):
            try:
                pricing = getter(load_secret=False)
            except TypeError:
                pricing = getter()
            if isinstance(pricing, dict):
                workflow.price_config = {
                    k: pricing.get(k)
                    for k in ("image_generation_price", "image_ocr_price", "price_currency")
                }
        return workflow

    @staticmethod
    def write_image_translation_result(
        mapping_path: Path,
        result_map: Dict[str, str],
        *,
        summary: dict[str, int] | None = None,
        source_version: str = "",
        target_language: str = "",
    ) -> None:
        """写入图片翻译结果文件，包含运行元数据。

        R2-BUG-018：始终写入，即使 result_map 为空。
        旧文件会被覆盖，避免导出时使用过期的翻译结果。
        """
        output_file = mapping_path / "image_translation_result.json"
        payload = {
            "schema_version": 2,
            "provider": "ai_volcengine",
            "status": "succeeded" if result_map else "empty",
            "result_map": result_map,
            "run_at": datetime.datetime.now().isoformat(),
            "result_count": len(result_map),
        }
        if source_version:
            payload.update(source_version=source_version, target_language=target_language)
        if summary is not None:
            payload["status"] = image_run_status(summary)
            payload["summary"] = summary
        # BUG-006：使用原子写入，失败时旧文件保持不变
        write_json_atomic(output_file, payload)

    def _write_image_translation_result(self, mapping_path: Path, result_map: Dict[str, str]):
        """Backward-compatible wrapper retained for existing callers and tests."""
        ImageTextTranslator.write_image_translation_result(mapping_path, result_map)
