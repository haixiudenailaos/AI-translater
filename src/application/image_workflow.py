"""I1-I3 image workflow keys, resume bridge, manifest and review service."""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Generator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from decimal import Decimal
from pathlib import Path
from typing import Any, cast

from ..domain.glossary import normalize_target_language
from ..infrastructure.image_result_store import (
    STATUS_ADOPTED,
    STATUS_CANCELLED,
    STATUS_CORRUPT,
    STATUS_GENERATING,
    STATUS_GENERATION_FAILED,
    STATUS_PENDING,
    STATUS_PENDING_DOWNLOAD,
    STATUS_READY,
    STATUS_SENT_UNKNOWN,
    STATUS_STALE,
    ImageAttempt,
    ImageResultStore,
    ImageResultStoreError,
    is_decodable_image,
)
from ..infrastructure.mapping_repository import resolve_mapping_file
from ..utils.file_handler import write_json_atomic
from .usage_ledger import UsageAccountingContext

IMAGE_WORKFLOW_SCHEMA_VERSION = 1
OCR_STRATEGY_VERSION = "ocr-non-zh-v1"
IMAGE_PROMPT_VERSION = "image-translate-prompt-v1"
IMAGE_SPEC = "2K"
IMAGE_POLICY_VERSION = "image-policy-v1"

_DEFAULT_OCR_PROMPT_VERSION = "ocr-extract-v1"
_DEFAULT_PREPROCESS = "png-default"


def canonical_json(payload: object) -> str:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True)


def content_sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def digest_payload(version: str, payload: Mapping[str, object]) -> str:
    encoded = canonical_json([version, dict(payload)])
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def make_ocr_key(
    *,
    image_sha256: str,
    strategy_version: str = OCR_STRATEGY_VERSION,
    provider: str = "",
    model: str = "",
    target_language: str,
    prompt_version: str = _DEFAULT_OCR_PROMPT_VERSION,
    preprocess: str = _DEFAULT_PREPROCESS,
) -> str:
    """Stable OCR cache key (never contains process hash, URLs or timestamps)."""
    language = normalize_target_language(target_language)
    return digest_payload(
        "image-ocr-key-v1",
        {
            "image_sha256": image_sha256,
            "strategy_version": strategy_version,
            "provider": provider,
            "model": model,
            "target_language": language,
            "prompt_version": prompt_version,
            "preprocess": preprocess,
        },
    )


def make_image_key(
    *,
    image_sha256: str,
    target_language: str,
    provider: str,
    endpoint_id: str,
    model: str,
    prompt_digest: str = IMAGE_PROMPT_VERSION,
    ocr_digest: str = "",
    spec: str = IMAGE_SPEC,
    policy_version: str = IMAGE_POLICY_VERSION,
    glossary_digest: str = "",
) -> str:
    language = normalize_target_language(target_language)
    return digest_payload(
        "image-generation-key-v1",
        {
            "image_sha256": image_sha256,
            "target_language": language,
            "provider": provider,
            "endpoint_id": endpoint_id,
            "model": model,
            "prompt_digest": prompt_digest,
            "ocr_digest": ocr_digest,
            "spec": spec,
            "policy_version": policy_version,
            "glossary_digest": glossary_digest,
        },
    )


def source_version_for(mapping_dir: Path | str) -> str:
    mapping_path = Path(mapping_dir)
    images_file = resolve_mapping_file(mapping_path, "images.json")
    if not images_file.is_file():
        return ""
    try:
        return hashlib.sha256(images_file.read_bytes()).hexdigest()
    except OSError:
        return ""


def book_id_for_mapping(mapping_dir: Path | str) -> str:
    from .document_state_store import DocumentStateStore

    manifest = DocumentStateStore.for_directory(mapping_dir).load()
    if manifest is not None:
        return manifest.book_id
    try:
        resolved = str(Path(mapping_dir).resolve())
    except OSError:
        resolved = str(mapping_dir)
    return "mapping:" + hashlib.sha256(resolved.encode("utf-8")).hexdigest()[:24]


def load_image_mappings(mapping_dir: Path | str) -> dict[str, dict[str, Any]]:
    mapping_path = Path(mapping_dir)
    images_file = resolve_mapping_file(mapping_path, "images.json")
    if not images_file.exists():
        raise FileNotFoundError("找不到图片清单 images.json，请重新导入 EPUB。")
    raw: object = json.loads(images_file.read_text(encoding="utf-8"))
    if isinstance(raw, dict):
        raw_map = cast(dict[str, Any], raw)
        mappings_raw: object = raw_map.get("image_mappings", {})
    else:
        mappings_raw = {}
    if not isinstance(mappings_raw, dict):
        raise ValueError("图片清单中的 image_mappings 格式无效。")
    mappings = cast(dict[object, object], mappings_raw)
    return {
        str(name): dict(cast(Mapping[str, Any], info))
        for name, info in mappings.items()
        if isinstance(info, dict)
    }


@dataclass(frozen=True, slots=True)
class PrecheckResult:
    state: str
    image_key: str
    source_sha256: str
    relative_path: str | None = None
    attempt: ImageAttempt | None = None
    pending_url: str | None = None
    reason_code: str = ""


@contextmanager
def image_request(
    context: UsageAccountingContext | None, *, cancel_event: threading.Event | None = None
) -> Generator[None]:
    """Reserve once per physical call. Network ambiguity keeps the reservation."""
    from ..domain.errors import ImageTranslationCancelled

    if context is None:
        yield
        return
    attempt = context.begin_physical_attempt(1, input_tokens=0, max_output_tokens=0, image_units=1)
    try:
        if cancel_event is not None and cancel_event.is_set():
            raise ImageTranslationCancelled("图片请求已取消")
        context.mark_sent(attempt)
    except Exception:
        context.release(attempt)
        raise
    try:
        yield
    except Exception:
        context.complete_unknown(attempt, meter_source="image_request_failure")
        raise
    else:
        context.complete_image_unit(attempt)


class ImageGenerationHandle:
    """Structured outcome adapter for one generation attempt."""

    def __init__(
        self,
        workflow: ImageWorkflow,
        *,
        attempt: ImageAttempt,
        source_sha256: str,
    ) -> None:
        self.workflow = workflow
        self.attempt = attempt
        self.source_sha256 = source_sha256
        self.relative_path: str | None = None
        self.failed_reason = ""
        self.pending_url: str | None = None
        self._sent = False

    def mark_sent(self) -> None:
        if self._sent:
            return
        self._sent = True
        try:
            self.attempt = self.workflow.store.update_attempt(
                self.attempt.attempt_id,
                status=STATUS_SENT_UNKNOWN,
                possibly_billed=True,
            )
        except ImageResultStoreError:
            pass

    def mark_generated_pending_download(self, url: str) -> None:
        # Signed URLs are valid only for this immediate transfer. Retain the
        # billed attempt without copying temporary parameters into the catalog.
        from urllib.parse import urlsplit

        self.pending_url = url
        parts = urlsplit(url)
        stable = (
            parts.scheme == "https"
            and parts.hostname
            and not (parts.query or parts.fragment or parts.username or parts.password)
        )
        self.attempt = self.workflow.store.update_attempt(
            self.attempt.attempt_id,
            status=STATUS_PENDING_DOWNLOAD,
            pending_url=url if stable else None,
            possibly_billed=True,
            reason_code="",
        )
        self.workflow.store.set_reference_state(
            self.workflow.source_version,
            self.attempt.image_path,
            self.workflow.target_language,
            "pending_download",
        )

    def mark_download_failed(self, reason: str) -> None:
        reason = (
            "已生成，下载或保存失败，请恢复下载。"
            if self.attempt.pending_url
            else "已生成但无可复用的下载地址，请核对费用后决定是否重新生成。"
        )
        self.failed_reason = reason
        try:
            self.attempt = self.workflow.store.update_attempt(
                self.attempt.attempt_id,
                status=STATUS_PENDING_DOWNLOAD,
                possibly_billed=True,
                reason_code=reason[:240],
            )
            self.workflow.store.set_reference_state(
                self.workflow.source_version,
                self.attempt.image_path,
                self.workflow.target_language,
                "pending_recovery",
                reason[:240],
            )
        except ImageResultStoreError:
            pass

    def mark_ready(self, data: bytes, real_format: str) -> str:
        extension = {
            "jpeg": ".jpg",
            "jpg": ".jpg",
            "png": ".png",
            "webp": ".webp",
            "gif": ".gif",
            "svg+xml": ".svg",
        }.get(real_format.lower(), ".png")
        relative, digest = self.workflow.store.stage_product(self.attempt, data, extension)
        self.attempt = self.workflow.store.update_attempt(
            self.attempt.attempt_id,
            status=STATUS_READY,
            output_sha256=digest,
            relative_path=relative,
            clear_pending_url=True,
            reason_code="",
            possibly_billed=True,
        )
        self.workflow.store.adopt(
            source_version=self.workflow.source_version,
            image_path=self.attempt.image_path,
            target_language=self.workflow.target_language,
            image_key=self.attempt.image_key,
            attempt_id=self.attempt.attempt_id,
            source_sha256=self.source_sha256,
        )
        self.workflow.store.set_reference_state(
            self.workflow.source_version,
            self.attempt.image_path,
            self.workflow.target_language,
            "adopted",
        )
        self.relative_path = relative
        return relative

    def mark_generation_failed(
        self,
        reason: str,
        *,
        possibly_billed: bool = True,
        status: str = STATUS_GENERATION_FAILED,
    ) -> None:
        self.failed_reason = reason
        try:
            self.attempt = self.workflow.store.update_attempt(
                self.attempt.attempt_id,
                status=status,
                clear_pending_url=True,
                reason_code=reason[:240],
                possibly_billed=possibly_billed,
            )
            self.workflow.store.set_reference_state(
                self.workflow.source_version,
                self.attempt.image_path,
                self.workflow.target_language,
                status,
                reason[:240],
            )
        except ImageResultStoreError:
            pass

    def mark_cancelled(self) -> None:
        if self._sent:
            self.mark_generation_failed(
                "cancelled", possibly_billed=True, status=STATUS_SENT_UNKNOWN
            )
            return
        self.attempt = self.workflow.store.update_attempt(
            self.attempt.attempt_id,
            status=STATUS_CANCELLED,
            reason_code="cancelled",
            possibly_billed=False,
        )
        self.workflow.store.set_reference_state(
            self.workflow.source_version,
            self.attempt.image_path,
            self.workflow.target_language,
            STATUS_CANCELLED,
        )


class ImageWorkflow:
    """Bridge between the existing image pipeline and the persistent store."""

    def __init__(
        self,
        mapping_dir: Path | str,
        *,
        target_language: str,
        provider: str = "ai_volcengine",
        endpoint_id: str = "unconfigured",
        model: str = "",
        store: ImageResultStore | None = None,
        clock: Callable[[], str] | None = None,
        prompt_version: str = IMAGE_PROMPT_VERSION,
        spec: str = IMAGE_SPEC,
        policy_version: str = IMAGE_POLICY_VERSION,
        glossary_digest: str = "",
        book_id: str = "",
    ) -> None:
        self.mapping_dir = Path(mapping_dir)
        self.target_language = normalize_target_language(target_language)
        self.provider = provider
        self.endpoint_id = endpoint_id
        self.model = model
        self.clock = clock
        self.store = store or ImageResultStore(self.mapping_dir, clock=clock)
        self.source_version = source_version_for(self.mapping_dir)
        self.book_id = book_id or book_id_for_mapping(self.mapping_dir)
        self.prompt_version = prompt_version
        self.spec = spec
        self.policy_version = policy_version
        self.glossary_digest = glossary_digest
        self._ocr_digest_by_path: dict[str, str] = {}
        self._current_job_id = ""
        #: Explicit user-confirmed regeneration paths bypass reuse/pending checks.
        self.force_paths: set[str] = set()
        self.usage_ledger: Any = None
        self.usage_origin = "editor"
        self.budget_mode = "off"
        self.price_config: dict[str, Any] = {}

    def accounting(
        self, feature: str, provider: str, model: str, endpoint: str
    ) -> UsageAccountingContext:
        from ..domain.pricing import PriceScheme, normalize_currency, parse_price
        from .usage_ledger import FEATURE_IMAGE_GEN, new_logical_request_id

        key = "image_generation_price" if feature == FEATURE_IMAGE_GEN else "image_ocr_price"
        scheme = None
        try:
            amount = parse_price(self.price_config.get(key), field=key)
            currency = normalize_currency(str(self.price_config.get("price_currency") or ""))
            identity = canonical_json([feature, provider, model, endpoint, currency, str(amount)])
            scheme = PriceScheme(
                "image-" + content_sha256(identity.encode())[:20],
                provider,
                endpoint,
                model,
                currency,
                Decimal(0),
                None,
                Decimal(0),
                image_per_unit=amount,
            )
        except ValueError:
            pass
        return UsageAccountingContext(
            ledger=self.usage_ledger,
            book_id=self.book_id,
            run_id=self._current_job_id,
            logical_request_id=new_logical_request_id(feature),
            feature=feature,
            origin=self.usage_origin,
            model_id=model,
            price_scheme=scheme,
            budget_mode=self.budget_mode,
        )

    def set_ocr_info(self, image_path: str, ocr_digest: str) -> None:
        self._ocr_digest_by_path[image_path] = ocr_digest

    def image_key_for(self, image_path: str, raw_bytes: bytes) -> tuple[str, str]:
        source_sha = content_sha256(raw_bytes)
        key = make_image_key(
            image_sha256=source_sha,
            target_language=self.target_language,
            provider=self.provider,
            endpoint_id=self.endpoint_id,
            model=self.model,
            prompt_digest=self.prompt_version,
            ocr_digest=self._ocr_digest_by_path.get(image_path, ""),
            spec=self.spec,
            policy_version=self.policy_version,
            glossary_digest=self.glossary_digest,
        )
        return key, source_sha

    def begin_job(self, *, mode: str) -> str:
        self._current_job_id = self.store.create_job(
            book_id=self.book_id,
            source_version=self.source_version,
            target_language=self.target_language,
            mode=mode,
        )
        return self._current_job_id

    def finish_job(self, *, status: str) -> None:
        if self._current_job_id:
            try:
                self.store.finish_job(self._current_job_id, status=status)
            finally:
                self._current_job_id = ""

    def _verified_attempt(self, attempt: ImageAttempt, *, source_sha: str, name: str) -> bool:
        data = ImageResultStore.verify_product(
            self.mapping_dir, attempt.relative_path, attempt.output_sha256
        )
        if data is None:
            try:
                self.store.update_attempt(
                    attempt.attempt_id,
                    status=STATUS_CORRUPT,
                    reason_code="product_missing_or_corrupt",
                )
                self.store.set_reference_state(
                    self.source_version,
                    name,
                    self.target_language,
                    "corrupt",
                    "译图产物缺失、摘要不符或无法解码",
                )
            except ImageResultStoreError:
                pass
            return False
        return True

    def precheck(self, image_path: str, raw_bytes: bytes) -> PrecheckResult:
        key, source_sha = self.image_key_for(image_path, raw_bytes)
        if not self.source_version:
            return PrecheckResult(STATUS_STALE, key, source_sha, reason_code="源映射版本不可用")
        if image_path in self.force_paths:
            return PrecheckResult("proceed", key, source_sha)
        adoption = self.store.adoption_for(self.source_version, image_path, self.target_language)
        selection = self.store.get_reference_state(
            self.source_version, image_path, self.target_language
        )
        if selection and selection[0] == "original":
            return PrecheckResult("original", key, source_sha)
        if (
            adoption is not None
            and adoption.image_key == key
            and adoption.source_sha256 == source_sha
        ):
            attempt = self.store.get_attempt(adoption.attempt_id)
            if attempt is not None and self._verified_attempt(
                attempt, source_sha=source_sha, name=image_path
            ):
                return PrecheckResult(
                    "reuse",
                    key,
                    source_sha,
                    relative_path=attempt.relative_path,
                    attempt=attempt,
                )
        ready = self.store.ready_attempt(key)
        if ready is not None and self._verified_attempt(
            ready, source_sha=source_sha, name=image_path
        ):
            self.store.adopt(
                source_version=self.source_version,
                image_path=image_path,
                target_language=self.target_language,
                image_key=key,
                attempt_id=ready.attempt_id,
                source_sha256=source_sha,
            )
            self.store.set_reference_state(
                self.source_version,
                image_path,
                self.target_language,
                "adopted",
            )
            return PrecheckResult(
                "reuse", key, source_sha, relative_path=ready.relative_path, attempt=ready
            )
        latest = self.store.latest_attempt(key)
        pending = (
            latest if latest and self.store.staged_data(latest) else self.store.pending_attempt(key)
        )
        if pending is not None:
            return PrecheckResult(
                "pending_download",
                key,
                source_sha,
                attempt=pending,
                pending_url=pending.pending_url,
                reason_code=pending.reason_code,
            )
        if latest is not None and latest.status in {
            STATUS_SENT_UNKNOWN,
            STATUS_PENDING_DOWNLOAD,
            STATUS_GENERATING,
        }:
            return PrecheckResult(
                "needs_reconcile",
                key,
                source_sha,
                attempt=latest,
                reason_code=latest.reason_code or "上次请求结果未知，需核对费用",
            )
        return PrecheckResult("proceed", key, source_sha)

    def begin_attempt(
        self,
        image_path: str,
        raw_bytes: bytes,
        precheck: PrecheckResult | None = None,
    ) -> ImageGenerationHandle:
        checked = precheck or self.precheck(image_path, raw_bytes)
        attempt = self.store.create_attempt(
            image_key=checked.image_key,
            source_version=self.source_version,
            image_path=image_path,
            source_sha256=checked.source_sha256,
            target_language=self.target_language,
            status=STATUS_GENERATING,
        )
        self.store.set_reference_state(
            self.source_version,
            image_path,
            self.target_language,
            "generating",
        )
        return ImageGenerationHandle(
            self,
            attempt=attempt,
            source_sha256=checked.source_sha256,
        )

    def recover_pending(
        self,
        attempt: ImageAttempt,
        *,
        downloader: Callable[[str], bytes],
        image_path: str,
        source_sha256: str,
    ) -> str | None:
        url = attempt.pending_url
        data = self.store.staged_data(attempt)
        try:
            if not data:
                if not url:
                    return None
                data = downloader(url)
            if not data or not is_decodable_image(data):
                raise ValueError("下载的译图为空或无法解码")
        except Exception as exc:  # noqa: BLE001
            self.store.update_attempt(
                attempt.attempt_id,
                status=STATUS_PENDING_DOWNLOAD,
                possibly_billed=True,
                reason_code=type(exc).__name__,
            )
            self.store.set_reference_state(
                self.source_version,
                image_path,
                self.target_language,
                "pending_recovery",
                type(exc).__name__,
            )
            return None
        extension = _extension_for_bytes(data)
        relative, digest = self.store.stage_product(attempt, data, extension)
        self.store.update_attempt(
            attempt.attempt_id,
            status=STATUS_READY,
            output_sha256=digest,
            relative_path=relative,
            clear_pending_url=True,
            reason_code="",
            possibly_billed=True,
        )
        self.store.adopt(
            source_version=self.source_version,
            image_path=image_path,
            target_language=self.target_language,
            image_key=attempt.image_key,
            attempt_id=attempt.attempt_id,
            source_sha256=source_sha256,
        )
        self.store.set_reference_state(
            self.source_version,
            image_path,
            self.target_language,
            "adopted",
        )
        return relative

    def adopted_manifest(self) -> dict[str, str]:
        manifest: dict[str, str] = {}
        mappings = load_image_mappings(self.mapping_dir)
        for adoption in self.store.list_adoptions(self.source_version, self.target_language):
            if not _source_matches(
                self.mapping_dir, mappings, adoption.image_path, adoption.source_sha256
            ):
                continue
            attempt = self.store.get_attempt(adoption.attempt_id)
            if attempt is None:
                continue
            data = ImageResultStore.verify_product(
                self.mapping_dir, attempt.relative_path, attempt.output_sha256
            )
            if data is None:
                try:
                    self.store.update_attempt(
                        attempt.attempt_id,
                        status=STATUS_CORRUPT,
                        reason_code="adopted_product_corrupt",
                    )
                    self.store.set_reference_state(
                        self.source_version,
                        adoption.image_path,
                        self.target_language,
                        "corrupt",
                        "已采用产物缺失或摘要不符",
                    )
                except ImageResultStoreError:
                    pass
                continue
            manifest[adoption.image_path] = str(attempt.relative_path)
        return manifest


def _extension_for_bytes(data: bytes) -> str:
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:2] == b"\xff\xd8":
        return ".jpg"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    stripped = data[:512].lstrip().lower()
    if stripped.startswith(b"<?xml") or b"<svg" in stripped:
        return ".svg"
    return ".png"


@dataclass(frozen=True, slots=True)
class ImagePreviewItem:
    image_path: str
    source_version: str
    target_language: str
    state: str
    reason_code: str = ""
    image_key: str = ""
    attempt_id: str = ""
    relative_path: str = ""
    pending_url_present: bool = False
    output_sha256: str = ""

    @property
    def translated_abs_path(self) -> str:
        return self.relative_path


def _source_matches(
    mapping_dir: Path, mappings: dict[str, dict[str, Any]], path: str, digest: str
) -> bool:
    from ..infrastructure import image_asset_store

    info = mappings.get(path)
    if not info:
        return False
    data = image_asset_store.load_image_bytes(mapping_dir, info)
    return bool(data and content_sha256(data) == digest)


class ImageWorkflowService:
    """Review/adoption/restore operations shared by UI and export checks."""

    def __init__(
        self,
        mapping_dir: Path | str,
        *,
        store: ImageResultStore | None = None,
        clock: Callable[[], str] | None = None,
    ) -> None:
        self.mapping_dir = Path(mapping_dir)
        self.store = store or ImageResultStore(self.mapping_dir, clock=clock)
        self.clock = clock

    def source_version(self) -> str:
        return source_version_for(self.mapping_dir)

    def list_items(self, target_language: str, *, verify: bool = True) -> list[ImagePreviewItem]:
        language = normalize_target_language(target_language)
        version = self.source_version()
        try:
            mappings = load_image_mappings(self.mapping_dir)
        except (OSError, ValueError, FileNotFoundError):
            mappings = {}
        items: list[ImagePreviewItem] = []
        for image_path in mappings:
            digest = ""
            state = STATUS_PENDING
            reason = ""
            image_key = ""
            attempt_id = ""
            relative = ""
            pending = False
            adoption = self.store.adoption_for(version, image_path, language)
            if adoption is not None:
                attempt = self.store.get_attempt(adoption.attempt_id)
                if (
                    attempt is not None
                    and attempt.relative_path
                    and (
                        not verify
                        or ImageResultStore.verify_product(
                            self.mapping_dir, attempt.relative_path, attempt.output_sha256
                        )
                    )
                ):
                    digest = attempt.output_sha256 or ""
                    state = STATUS_ADOPTED
                    image_key = attempt.image_key
                    attempt_id = attempt.attempt_id
                    relative = str(attempt.relative_path or "")
                else:
                    state = STATUS_CORRUPT
                    reason = "已采用产物缺失或摘要不符"
                    if attempt is not None:
                        image_key = attempt.image_key
                        attempt_id = attempt.attempt_id
            else:
                ref_state = self.store.get_reference_state(version, image_path, language)
                if ref_state is not None:
                    state, reason = ref_state
                attempts = self.store.list_attempts_for_reference(version, image_path, language)
                latest = attempts[-1] if attempts else None
                if latest is not None:
                    if not image_key:
                        image_key = latest.image_key
                        attempt_id = latest.attempt_id
                    if state == STATUS_PENDING:
                        state = {
                            STATUS_PENDING_DOWNLOAD: "pending_recovery",
                            STATUS_READY: STATUS_READY,
                            STATUS_GENERATION_FAILED: STATUS_GENERATION_FAILED,
                            STATUS_SENT_UNKNOWN: STATUS_SENT_UNKNOWN,
                            STATUS_GENERATING: STATUS_GENERATING,
                            STATUS_CORRUPT: STATUS_CORRUPT,
                            STATUS_CANCELLED: STATUS_CANCELLED,
                        }.get(latest.status, latest.status)
                    if state in ("pending_recovery", "pending_download"):
                        pending = bool(
                            latest.status == STATUS_PENDING_DOWNLOAD and latest.pending_url
                        )
                        staged = bool(
                            latest.status == STATUS_PENDING_DOWNLOAD
                            and latest.relative_path
                            and latest.output_sha256
                            and (self.mapping_dir / latest.relative_path).is_file()
                            and (not verify or self.store.staged_data(latest))
                        )
                        state = "pending_recovery" if pending or staged else STATUS_SENT_UNKNOWN
                        reason = (
                            latest.reason_code
                            or reason
                            or ("待恢复下载" if pending else "无可复用的下载地址，请先核对费用。")
                        )
                    elif latest.relative_path:
                        relative = latest.relative_path
                        digest = latest.output_sha256 or ""
                    if state == "pending_recovery" and not pending:
                        reason = "已发现落盘文件，恢复时将校验摘要。"
            items.append(
                ImagePreviewItem(
                    image_path=image_path,
                    source_version=version,
                    target_language=language,
                    state=state,
                    reason_code=reason,
                    image_key=image_key,
                    attempt_id=attempt_id,
                    relative_path=relative,
                    pending_url_present=pending,
                    output_sha256=digest,
                )
            )
        return items

    def _write_lease(self):
        from .book_write_lease import BookWriteLeaseService

        return BookWriteLeaseService().acquire(
            self.mapping_dir / "image_translation_result.json", "图片结果操作"
        )

    def adopt_attempt(self, image_path: str, target_language: str, attempt_id: str) -> bool:
        with self._write_lease():
            return self._adopt_attempt(image_path, target_language, attempt_id)

    def _adopt_attempt(self, image_path: str, target_language: str, attempt_id: str) -> bool:
        language = normalize_target_language(target_language)
        version = self.source_version()
        attempt = self.store.get_attempt(attempt_id)
        if attempt is None:
            return False
        if not _source_matches(
            self.mapping_dir,
            load_image_mappings(self.mapping_dir),
            image_path,
            attempt.source_sha256,
        ):
            return False
        if (
            attempt.source_version != version
            or attempt.image_path != image_path
            or attempt.target_language != language
        ):
            return False
        if (
            ImageResultStore.verify_product(
                self.mapping_dir, attempt.relative_path, attempt.output_sha256
            )
            is None
        ):
            self.store.update_attempt(
                attempt.attempt_id,
                status=STATUS_CORRUPT,
                reason_code="product_missing_or_corrupt",
            )
            return False
        self.store.adopt(
            source_version=version,
            image_path=image_path,
            target_language=language,
            image_key=attempt.image_key,
            attempt_id=attempt.attempt_id,
            source_sha256=attempt.source_sha256,
        )
        self.store.set_reference_state(version, image_path, language, "adopted")
        self.publish_manifest(language)
        return True

    def restore_original(self, image_path: str, target_language: str) -> None:
        with self._write_lease():
            self._restore_original(image_path, target_language)

    def _restore_original(self, image_path: str, target_language: str) -> None:
        language = normalize_target_language(target_language)
        version = self.source_version()
        self.store.restore_original(version, image_path, language)
        self.store.set_reference_state(version, image_path, language, "original")
        self.publish_manifest(language)

    def recover_pending(
        self,
        image_path: str,
        target_language: str,
        *,
        downloader: Callable[[str], bytes] | None = None,
    ) -> bool:
        with self._write_lease():
            return self._recover_pending(image_path, target_language, downloader)

    def _recover_pending(
        self, image_path: str, target_language: str, downloader: Callable[[str], bytes] | None
    ) -> bool:
        language = normalize_target_language(target_language)
        version = self.source_version()
        attempts = self.store.list_attempts_for_reference(version, image_path, language)
        selection = self.store.get_reference_state(version, image_path, language)
        if selection and selection[0] == "original":
            return False
        pending = (
            attempts[-1] if attempts and attempts[-1].status == STATUS_PENDING_DOWNLOAD else None
        )
        if pending is None or not _source_matches(
            self.mapping_dir,
            load_image_mappings(self.mapping_dir),
            image_path,
            pending.source_sha256,
        ):
            return False
        if downloader is None:
            from ..core.image_translator import safe_download_image

            downloader = safe_download_image
        try:
            data = self.store.staged_data(pending)
            if not data:
                if not pending.pending_url:
                    return False
                data = downloader(pending.pending_url)
            if not data or not is_decodable_image(data):
                raise ValueError("下载的译图为空或无法解码")
        except Exception as exc:  # noqa: BLE001
            self.store.update_attempt(
                pending.attempt_id,
                status=STATUS_PENDING_DOWNLOAD,
                possibly_billed=True,
                reason_code=type(exc).__name__,
            )
            self.store.set_reference_state(
                version, image_path, language, "pending_recovery", type(exc).__name__
            )
            return False
        relative, digest = self.store.stage_product(pending, data, _extension_for_bytes(data))
        self.store.update_attempt(
            pending.attempt_id,
            status=STATUS_READY,
            output_sha256=digest,
            relative_path=relative,
            clear_pending_url=True,
            reason_code="",
            possibly_billed=True,
        )
        self.store.adopt(
            source_version=version,
            image_path=image_path,
            target_language=language,
            image_key=pending.image_key,
            attempt_id=pending.attempt_id,
            source_sha256=pending.source_sha256,
        )
        self.store.set_reference_state(version, image_path, language, "adopted")
        self.publish_manifest(language)
        return True

    def manifest_map(self, target_language: str) -> dict[str, str]:
        language = normalize_target_language(target_language)
        version = self.source_version()
        result: dict[str, str] = {}
        adoptions = self.store.list_adoptions(version, language)
        mappings = load_image_mappings(self.mapping_dir) if adoptions else {}
        for adoption in adoptions:
            if not _source_matches(
                self.mapping_dir, mappings, adoption.image_path, adoption.source_sha256
            ):
                continue
            attempt = self.store.get_attempt(adoption.attempt_id)
            if attempt is None:
                continue
            if (
                ImageResultStore.verify_product(
                    self.mapping_dir, attempt.relative_path, attempt.output_sha256
                )
                is None
            ):
                self.store.update_attempt(
                    attempt.attempt_id,
                    status=STATUS_CORRUPT,
                    reason_code="adopted_product_corrupt",
                )
                self.store.set_reference_state(
                    version, adoption.image_path, language, "corrupt", "已采用产物缺失或摘要不符"
                )
                continue
            result[adoption.image_path] = str(attempt.relative_path)
        return result

    def publish_manifest(
        self, target_language: str, *, summary: dict[str, int] | None = None
    ) -> dict[str, str]:
        version = self.source_version()
        result_map = self.manifest_map(target_language)
        write_image_manifest(
            self.mapping_dir,
            result_map,
            summary=summary,
            target_language=target_language,
            source_version=version,
        )
        return result_map


def write_image_manifest(
    mapping_dir: Path | str,
    result_map: Mapping[str, str],
    *,
    summary: Mapping[str, int] | None = None,
    target_language: str = "",
    source_version: str = "",
) -> None:
    from datetime import datetime

    from ..core.image_text_translator import image_run_status

    payload: dict[str, Any] = {
        "schema_version": 2,
        "provider": "ai_volcengine",
        "status": "succeeded" if result_map else "empty",
        "result_map": dict(result_map),
        "run_at": datetime.now().isoformat(),
        "result_count": len(result_map),
    }
    if source_version:
        if source_version_for(mapping_dir) != source_version:
            raise ImageResultStoreError("源图片已变化，已停止发布旧清单。")
        payload.update(
            source_version=source_version,
            target_language=normalize_target_language(target_language),
        )
    if summary is not None:
        summary_dict = dict(summary)
        payload["status"] = image_run_status(summary_dict)  # type: ignore[arg-type]
        payload["summary"] = summary_dict
    write_json_atomic(Path(mapping_dir) / "image_translation_result.json", payload)


__all__ = [
    "IMAGE_POLICY_VERSION",
    "IMAGE_PROMPT_VERSION",
    "IMAGE_SPEC",
    "IMAGE_WORKFLOW_SCHEMA_VERSION",
    "OCR_STRATEGY_VERSION",
    "ImageGenerationHandle",
    "ImagePreviewItem",
    "ImageWorkflow",
    "ImageWorkflowService",
    "PrecheckResult",
    "book_id_for_mapping",
    "canonical_json",
    "content_sha256",
    "digest_payload",
    "load_image_mappings",
    "make_image_key",
    "make_ocr_key",
    "source_version_for",
    "write_image_manifest",
]
