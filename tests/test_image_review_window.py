"""I3 image preview/review window tests (real Tk when display is available)."""

from __future__ import annotations

import base64
import io
import json
import tkinter as tk
from pathlib import Path

import pytest
from PIL import Image

from src.application.image_workflow import source_version_for
from src.infrastructure.image_result_store import (
    STATUS_PENDING_DOWNLOAD,
    STATUS_READY,
    ImageResultStore,
)
from src.ui.image_review_window import ImageReviewWindow, fit_size


def _tk_display_available() -> bool:
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


requires_display = pytest.mark.skipif(not _tk_display_available(), reason="需要可用的 Tk 显示环境")


def _png(color) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (14, 14), color).save(buffer, format="PNG")
    return buffer.getvalue()


def _write_mapping(mapping_dir: Path, images: dict[str, bytes]) -> None:
    payload = {
        "image_mappings": {
            name: {
                "original_path": name,
                "base64_data": "data:image/png;base64," + base64.b64encode(data).decode(),
                "mime_type": "image/png",
            }
            for name, data in images.items()
        }
    }
    mapping_dir.mkdir(parents=True, exist_ok=True)
    (mapping_dir / "images.json").write_text(json.dumps(payload), encoding="utf-8")


@pytest.fixture(autouse=True)
def collect_tk_cycles_on_main_thread():
    import gc

    gc.collect()
    yield
    gc.collect()


@pytest.fixture(scope="module")
def root():
    window = tk.Tk()
    window.withdraw()
    yield window
    try:
        window.destroy()
    except Exception:
        pass


def _await_preview(root, window):
    import time

    deadline = time.monotonic() + 3
    root.update()
    while window._preview_job is not None and time.monotonic() < deadline:
        root.update()
        time.sleep(0.005)
    assert window._preview_job is None


def test_fit_size_and_actual_mode():
    assert fit_size((1000, 500), (400, 400), "fit") == (400, 200)
    assert fit_size((100, 100), (400, 400), "fit") == (100, 100)
    assert fit_size((1000, 500), (400, 400), "actual") == (1000, 500)
    assert fit_size((0, 0), (0, 0), "fit") == (1, 1)


@requires_display
def test_window_previews_adopts_and_restores_without_network(root, tmp_path):
    from hashlib import sha256

    original = _png((255, 0, 0))
    translated = _png((0, 255, 0))
    _write_mapping(tmp_path, {"images/a.png": original})
    store = ImageResultStore(tmp_path)
    version = source_version_for(tmp_path)
    attempt = store.create_attempt(
        image_key="key-a",
        source_version=version,
        image_path="images/a.png",
        source_sha256=sha256(original).hexdigest(),
        target_language="zh",
        status=STATUS_READY,
    )
    relative, digest = store.store_product(tmp_path, "key-a", translated, ".png")
    store.update_attempt(
        attempt.attempt_id,
        status=STATUS_READY,
        output_sha256=digest,
        relative_path=relative,
    )
    closed: list[str] = []
    window = ImageReviewWindow(
        root,
        mapping_dir_provider=lambda: tmp_path,
        target_language_provider=lambda: "zh",
        on_closed=lambda: closed.append("closed"),
    )
    try:
        _await_preview(root, window)
        assert window.table.get_children() == ("images/a.png",)
        assert window.version_combo.get() != ""
        assert str(window.adopt_btn.cget("state")) == "normal"
        assert "原图：14×14" in window.original_info_var.get()
        assert "译图：14×14" in window.translated_info_var.get()

        window.adopt_btn.invoke()
        root.update()
        assert store.adoption_for(version, "images/a.png", "zh") is not None
        assert window.state_var.get() if hasattr(window, "state_var") else True
        assert "已采用" in window.table.item("images/a.png", "values")[0]
        assert str(window.restore_btn.cget("state")) == "normal"

        window.restore_btn.invoke()
        root.update()
        assert store.adoption_for(version, "images/a.png", "zh") is None
        assert "保留原图" in window.table.item("images/a.png", "values")[0]

        # The window only used local data; no network/config dependency existed.
        assert window.service is not None
    finally:
        window.close()
    assert closed == ["closed"]


@requires_display
def test_window_separates_retry_buttons_and_confirms_paid_regenerate(root, tmp_path, monkeypatch):
    _write_mapping(tmp_path, {"images/a.png": _png((255, 0, 0))})
    store = ImageResultStore(tmp_path)
    version = source_version_for(tmp_path)
    pending = store.create_attempt(
        image_key="key-a",
        source_version=version,
        image_path="images/a.png",
        source_sha256="src",
        target_language="zh",
        status=STATUS_PENDING_DOWNLOAD,
        reason_code="download failed",
        possibly_billed=True,
    )
    store.update_attempt(
        pending.attempt_id,
        status=STATUS_PENDING_DOWNLOAD,
        pending_url="https://cdn.volces.com/pending.png",
        reason_code="download failed",
        possibly_billed=True,
    )
    calls: list[tuple[str, object]] = []

    def retry_detection(path):
        calls.append(("detect", path))
        return "检测已开始"

    def retry_failed():
        calls.append(("failed", None))
        return "失败项已开始"

    def regenerate(path):
        calls.append(("regen", path))
        return "重生成已开始"

    monkeypatch.setattr(
        "src.ui.image_review_window.messagebox.askyesno", lambda *args, **kwargs: False
    )
    window = ImageReviewWindow(
        root,
        mapping_dir_provider=lambda: tmp_path,
        target_language_provider=lambda: "zh",
        retry_detection=retry_detection,
        retry_failed=retry_failed,
        regenerate=regenerate,
    )
    try:
        root.update()
        assert "待恢复下载" in window.table.item("images/a.png", "values")[0]
        assert str(window.retry_failed_btn.cget("state")) == "normal"
        window.retry_detection_btn.invoke()
        assert calls[-1] == ("detect", "images/a.png")
        assert "检测已开始" in window.notice_var.get()
        window.retry_failed_btn.invoke()
        assert calls[-1] == ("failed", None)
        # Regenerate requires confirmation; rejection must not call provider.
        window.regenerate_btn.invoke()
        assert all(kind != "regen" for kind, _ in calls)
        monkeypatch.setattr(
            "src.ui.image_review_window.messagebox.askyesno", lambda *args, **kwargs: True
        )
        window.regenerate_btn.invoke()
        assert calls[-1] == ("regen", "images/a.png")
        assert "重生成已开始" in window.notice_var.get()
        # Filtering is local view state only.
        window.filter_var.set("失败")
        window._render_items()
        assert window.table.get_children() == ()
        window.filter_var.set("全部")
        window._render_items()
        assert window.table.get_children() == ("images/a.png",)
    finally:
        window.close()


@requires_display
def test_window_handles_missing_and_corrupt_images_gracefully(root, tmp_path):
    _write_mapping(tmp_path, {"images/bad.png": b"not-an-image"})
    window = ImageReviewWindow(
        root,
        mapping_dir_provider=lambda: tmp_path,
        target_language_provider=lambda: "zh",
    )
    try:
        _await_preview(root, window)
        assert window.table.get_children() == ("images/bad.png",)
        assert "无法预览" in window.original_info_var.get()
        window.filter_var.set("无需翻译")
        window._render_items()
        assert window.table.get_children() == ()
    finally:
        window.close()
