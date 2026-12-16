"""I1/I2 image job result store and cache identity tests."""

from __future__ import annotations

import base64
import io
import json
import sqlite3
from pathlib import Path

import pytest
from PIL import Image

from src.application.image_workflow import (
    ImageWorkflowService,
    content_sha256,
    make_image_key,
    make_ocr_key,
    source_version_for,
)
from src.infrastructure.image_result_store import (
    STATUS_CORRUPT,
    STATUS_PENDING_DOWNLOAD,
    STATUS_READY,
    ImageResultStore,
    ImageResultStoreError,
    ImageResultStoreVersionError,
    is_decodable_image,
)


def _png(color=(255, 0, 0), size=(16, 16)) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", size, color).save(buffer, format="PNG")
    return buffer.getvalue()


def _write_images(mapping_dir: Path, mappings: dict[str, bytes]) -> None:
    mapping_dir.mkdir(parents=True, exist_ok=True)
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


def test_keys_are_stable_canonical_and_scope_sensitive():
    data = _png()
    sha = content_sha256(data)
    first = make_ocr_key(
        image_sha256=sha,
        provider="p",
        model="m",
        target_language="中文",
    )
    second = make_ocr_key(
        image_sha256=sha,
        provider="p",
        model="m",
        target_language="zh",
    )
    assert first == second  # normalized language
    assert first == make_ocr_key(
        image_sha256=sha,
        provider="p",
        model="m",
        target_language="zh",
    )
    assert first != make_ocr_key(
        image_sha256=sha,
        provider="p",
        model="m",
        target_language="en",
    )
    assert first != make_ocr_key(
        image_sha256=sha,
        provider="p",
        model="other",
        target_language="zh",
    )

    key = make_image_key(
        image_sha256=sha,
        target_language="zh",
        provider="ai_volcengine",
        endpoint_id="ep_1",
        model="m",
        ocr_digest="ocr-a",
    )
    assert key == make_image_key(
        image_sha256=sha,
        target_language="zh",
        provider="ai_volcengine",
        endpoint_id="ep_1",
        model="m",
        ocr_digest="ocr-a",
    )
    assert key != make_image_key(
        image_sha256=sha,
        target_language="en",
        provider="ai_volcengine",
        endpoint_id="ep_1",
        model="m",
        ocr_digest="ocr-a",
    )
    assert key != make_image_key(
        image_sha256=sha,
        target_language="zh",
        provider="ai_volcengine",
        endpoint_id="ep_1",
        model="m",
        ocr_digest="ocr-b",
    )


def test_store_attempts_adoption_adjustment_and_restore(tmp_path):
    _write_images(tmp_path, {"images/a.png": _png()})
    store = ImageResultStore(tmp_path, clock=lambda: "2026-12-15T00:00:00Z")
    version = source_version_for(tmp_path)
    job_id = store.create_job(
        book_id="book-1", source_version=version, target_language="zh", mode="smart"
    )
    assert job_id
    store.put_ocr(
        "ocr-key",
        status="foreign_text",
        strategy_version="ocr-non-zh-v1",
        model="ocr-model",
        text_digest="abc",
    )
    cached = store.get_ocr("ocr-key")
    assert cached is not None and cached.status == "foreign_text"

    attempt = store.create_attempt(
        image_key="key-1",
        source_version=version,
        image_path="images/a.png",
        source_sha256="srcsha",
        target_language="zh",
        status=STATUS_PENDING_DOWNLOAD,
        reason_code="download failed",
        possibly_billed=True,
    )
    assert attempt.attempt_no == 1
    output = _png((0, 255, 0))
    relative, digest = ImageResultStore.store_product(tmp_path, "key-1", output, ".png")
    assert relative.startswith("translated_images/key-1/")
    assert ImageResultStore.verify_product(tmp_path, relative, digest) == output
    assert ImageResultStore.verify_product(tmp_path, relative, "bad-digest") is None
    assert is_decodable_image(output) is True
    assert is_decodable_image(b"not an image") is False

    ready = store.update_attempt(
        attempt.attempt_id,
        status=STATUS_READY,
        output_sha256=digest,
        relative_path=relative,
        clear_pending_url=True,
    )
    assert ready.status == STATUS_READY
    adoption = store.adopt(
        source_version=version,
        image_path="images/a.png",
        target_language="zh",
        image_key="key-1",
        attempt_id=attempt.attempt_id,
        source_sha256="srcsha",
    )
    assert adoption.attempt_id == attempt.attempt_id
    assert store.adoption_for(version, "images/a.png", "zh") == adoption

    # Reopening a second store sees the same state.
    reopened = ImageResultStore(tmp_path)
    assert reopened.adoption_for(version, "images/a.png", "zh") == adoption
    assert reopened.ready_attempt("key-1") is not None

    # Same image key new attempt gets attempt_no 2; previous product file remains.
    second = reopened.create_attempt(
        image_key="key-1",
        source_version=version,
        image_path="images/a.png",
        source_sha256="srcsha",
        target_language="zh",
        status=STATUS_READY,
    )
    assert second.attempt_no == 2
    assert (tmp_path / relative).is_file()

    reopened.restore_original(version, "images/a.png", "zh")
    assert reopened.adoption_for(version, "images/a.png", "zh") is None
    assert (tmp_path / relative).is_file()  # immutable product is kept as history
    reopened.finish_job(job_id, status="succeeded")


def test_state_store_rejects_future_version_and_corrupt_db(tmp_path):
    store = ImageResultStore(tmp_path)
    connection = sqlite3.connect(store.path)
    connection.execute("CREATE TABLE future_table (id INTEGER PRIMARY KEY)")
    connection.execute("PRAGMA user_version = 99")
    connection.commit()
    connection.close()
    before = store.path.read_bytes()
    with pytest.raises(ImageResultStoreVersionError):
        store.list_adoptions("v", "zh")
    with pytest.raises(ImageResultStoreVersionError):
        store.create_job(book_id="b", source_version="v", target_language="zh", mode="smart")
    assert store.path.read_bytes() == before

    corrupt_dir = tmp_path / "corrupt"
    corrupt_dir.mkdir()
    (corrupt_dir / "image_jobs.sqlite3").write_bytes(b"not a database")
    corrupt = ImageResultStore(corrupt_dir)
    with pytest.raises(ImageResultStoreError):
        corrupt.list_adoptions("v", "zh")


def test_workflow_service_lists_items_and_adopts_restores(tmp_path):
    data = _png()
    _write_images(tmp_path, {"images/a.png": data, "images/b.png": _png((0, 0, 255))})
    version = source_version_for(tmp_path)
    store = ImageResultStore(tmp_path)
    service = ImageWorkflowService(tmp_path, store=store)
    items = service.list_items("zh")
    assert {item.image_path for item in items} == {"images/a.png", "images/b.png"}
    assert all(item.state == "pending" for item in items)

    attempt = store.create_attempt(
        image_key="k-a",
        source_version=version,
        image_path="images/a.png",
        source_sha256=content_sha256(data),
        target_language="zh",
        status=STATUS_READY,
    )
    relative, digest = store.store_product(tmp_path, "k-a", _png((0, 255, 0)), ".png")
    store.update_attempt(
        attempt.attempt_id,
        status=STATUS_READY,
        output_sha256=digest,
        relative_path=relative,
    )
    assert service.adopt_attempt("images/a.png", "zh", attempt.attempt_id)
    items = {item.image_path: item for item in service.list_items("zh")}
    assert items["images/a.png"].state == "adopted"
    assert items["images/a.png"].relative_path == relative
    assert service.manifest_map("zh") == {"images/a.png": relative}

    service.restore_original("images/a.png", "zh")
    assert service.manifest_map("zh") == {}
    items = {item.image_path: item for item in service.list_items("zh")}
    assert items["images/a.png"].state == "original"

    # Corrupt adopted product is detected and not exported.
    store.adopt(
        source_version=version,
        image_path="images/a.png",
        target_language="zh",
        image_key="k-a",
        attempt_id=attempt.attempt_id,
        source_sha256=content_sha256(data),
    )
    (tmp_path / relative).write_bytes(b"corrupted")
    assert service.manifest_map("zh") == {}
    items = {item.image_path: item for item in service.list_items("zh")}
    assert items["images/a.png"].state == "corrupt"
    assert store.get_attempt(attempt.attempt_id).status == STATUS_CORRUPT
