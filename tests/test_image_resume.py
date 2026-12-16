"""I2 image resume tests: dedup, per-image persistence, pending download recovery."""

from __future__ import annotations

import base64
import hashlib
import io
import json
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

from src.application.image_workflow import ImageWorkflowService
from src.core.image_text_translator import ImageTextTranslator
from src.core.image_translator import ImageDownloadError, ImageTranslator


def _png(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (12, 12), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _write_images(mapping_dir: Path, mappings: dict[str, bytes]) -> None:
    payload = {
        "image_mappings": {
            name: {
                "original_path": name,
                "base64_data": "data:image/png;base64," + base64.b64encode(data).decode(),
                "mime_type": "image/png",
            }
            for name, data in mappings.items()
        }
    }
    (mapping_dir / "images.json").write_text(json.dumps(payload), encoding="utf-8")


class _Config:
    def __init__(self, target_language: str = "中文") -> None:
        self.target_language = target_language

    def is_image_ocr_configured(self) -> bool:
        return True

    def get_image_ocr_runtime_config(self) -> dict[str, object]:
        return {
            "configured": True,
            "source": "test-ocr",
            "model_name": "ocr-model",
            "api_key": "test",
        }

    def get_vision_model(self) -> str:
        return "ocr-model"

    def get_volc_key(self) -> str:
        return "volc-key"

    def get_app_config(self) -> dict[str, object]:
        return {
            "target_language": self.target_language,
            "image_translation": {
                "ai_volcengine": {
                    "base_url": "https://ark.example.com/api/v3",
                    "model": "demo-image-model",
                }
            },
        }

    def get_api_config(self) -> dict[str, object]:
        return {}


def test_dedup_detection_generation_and_pending_download_recovery(tmp_path, monkeypatch):
    content_a = _png((255, 0, 0))
    content_b = _png((0, 255, 0))
    content_no_text = _png((0, 0, 255))
    content_c = _png((255, 255, 0))
    _write_images(
        tmp_path,
        {
            "images/a.png": content_a,
            "images/b.png": content_a,
            "images/no_text.png": content_no_text,
            "images/pending.png": content_b,
            "images/normal.png": content_c,
        },
    )
    translated_png = _png((10, 20, 30))
    sha_to_status = {
        hashlib.sha256(content_a).hexdigest(): "foreign_text",
        hashlib.sha256(content_b).hexdigest(): "foreign_text",
        hashlib.sha256(content_no_text).hexdigest(): "no_text",
        hashlib.sha256(content_c).hexdigest(): "foreign_text",
    }
    detection_calls: list[str] = []
    generation_calls: list[object] = []
    download_calls: list[str] = []
    fail_state = {"fail_second": True}

    def detect(_self, image_base64, _mime_type):
        raw = base64.b64decode(image_base64)
        sha = hashlib.sha256(raw).hexdigest()
        detection_calls.append(sha)
        status = sha_to_status[sha]
        return {
            "status": status,
            "has_foreign_text": status == "foreign_text",
            "text_content": "Foreign text" if status == "foreign_text" else "",
        }

    class FakeImages:
        def generate(self, **_kwargs):
            generation_calls.append(_kwargs)
            n = len(generation_calls)
            return SimpleNamespace(
                data=[SimpleNamespace(url=f"https://cdn.volces.com/img/{n}.png")]
            )

    fake_ark = SimpleNamespace(images=FakeImages())

    def fake_download(url: str, *, timeout: int = 60):
        download_calls.append(url)
        if fail_state["fail_second"] and url.endswith("/2.png"):
            raise ImageDownloadError("simulated download failure")
        return translated_png

    monkeypatch.setattr(ImageTextTranslator, "detect_text_in_image", detect)
    monkeypatch.setattr(
        "src.core.image_utils.convert_to_png_bytes", lambda data, mime: (data, mime)
    )
    monkeypatch.setattr(
        "src.core.image_utils.canonicalize_for_ark_image_generation",
        lambda data, mime: (data, mime),
    )
    monkeypatch.setattr(ImageTranslator, "_get_client", lambda _self: fake_ark)
    monkeypatch.setattr("src.core.image_translator._safe_download_image", fake_download)

    translator = ImageTextTranslator(_Config())
    result = translator.process_all_images(str(tmp_path), "中文", skip_ocr=False)
    summary = translator.last_summary
    assert summary == {
        "total": 5,
        "detected": 4,
        "translated": 3,
        "skipped": 1,
        "failed": 1,
    }
    assert len(detection_calls) == 4  # unique contents only
    assert len(generation_calls) == 3  # shared content generated once
    assert len(download_calls) == 3
    assert set(result) == {"images/a.png", "images/b.png", "images/normal.png"}
    assert all(value.startswith("translated_images/") for value in result.values())
    manifest = json.loads((tmp_path / "image_translation_result.json").read_text("utf-8"))
    assert manifest["result_map"] == result
    assert manifest["status"] == "partial"
    for relative in result.values():
        assert (tmp_path / relative).is_file()

    service = ImageWorkflowService(tmp_path)
    items = {item.image_path: item for item in service.list_items("zh")}
    assert items["images/a.png"].state == "adopted"
    assert items["images/b.png"].state == "adopted"
    assert items["images/normal.png"].state == "adopted"
    assert items["images/no_text.png"].state == "no_text"
    assert items["images/pending.png"].state == "pending_recovery"
    assert items["images/pending.png"].pending_url_present is True

    # Reopen and recover only the pending download: no new detections/generations.
    fail_state["fail_second"] = False
    reopened = ImageTextTranslator(_Config())
    result2 = reopened.process_all_images(str(tmp_path), "中文", skip_ocr=False)
    assert len(detection_calls) == 4
    assert len(generation_calls) == 3
    assert len(download_calls) == 4  # only the pending download was retried
    assert set(result2) == {
        "images/a.png",
        "images/b.png",
        "images/pending.png",
        "images/normal.png",
    }
    assert reopened.last_summary == {
        "total": 5,
        "detected": 4,
        "translated": 4,
        "skipped": 1,
        "failed": 0,
    }
    manifest2 = json.loads((tmp_path / "image_translation_result.json").read_text("utf-8"))
    assert manifest2["result_map"] == result2
    assert manifest2["status"] == "succeeded"
    items2 = {item.image_path: item for item in service.list_items("zh")}
    assert items2["images/pending.png"].state == "adopted"

    # Switching target language invalidates both OCR conclusion and image cache.
    english = ImageTextTranslator(_Config("英文"))
    english.process_all_images(str(tmp_path), "英文", skip_ocr=False)
    assert len(detection_calls) == 8
    assert len(generation_calls) == 6


def test_same_filename_in_different_dirs_are_distinct_and_source_change_invalidates(
    tmp_path, monkeypatch
):
    first = _png((1, 2, 3))
    second = _png((4, 5, 6))
    _write_images(
        tmp_path,
        {"ch1/pic.png": first, "ch2/pic.png": second},
    )
    detection_calls: list[str] = []
    translated = _png((7, 8, 9))

    def detect(_self, image_base64, _mime_type):
        raw = base64.b64decode(image_base64)
        detection_calls.append(hashlib.sha256(raw).hexdigest())
        return {"status": "foreign_text", "text_content": "text"}

    generation_calls: list[int] = []

    class FakeImages:
        def generate(self, **_kwargs):
            generation_calls.append(1)
            n = len(generation_calls)
            return SimpleNamespace(
                data=[SimpleNamespace(url=f"https://cdn.volces.com/img/{n}.png")]
            )

    monkeypatch.setattr(ImageTextTranslator, "detect_text_in_image", detect)
    monkeypatch.setattr(
        "src.core.image_utils.convert_to_png_bytes", lambda data, mime: (data, mime)
    )
    monkeypatch.setattr(
        "src.core.image_utils.canonicalize_for_ark_image_generation",
        lambda data, mime: (data, mime),
    )
    monkeypatch.setattr(
        ImageTranslator,
        "_get_client",
        lambda _self: SimpleNamespace(images=FakeImages()),
    )
    monkeypatch.setattr(
        "src.core.image_translator._safe_download_image",
        lambda url, timeout=60: translated,
    )
    translator = ImageTextTranslator(_Config())
    result = translator.process_all_images(str(tmp_path), "中文", skip_ocr=False)
    assert set(result) == {"ch1/pic.png", "ch2/pic.png"}
    assert len(generation_calls) == 2  # same filename does not merge products
    assert len(set(result.values())) == 2

    # Changing the manifest/source version invalidates previous adoption scope.
    _write_images(
        tmp_path,
        {"ch1/pic.png": first, "ch2/pic.png": second, "ch3/new.png": _png((9, 9, 9))},
    )
    service = ImageWorkflowService(tmp_path)
    assert service.manifest_map("zh") == {}  # new source version has no adoptions
