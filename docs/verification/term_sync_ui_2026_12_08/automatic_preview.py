"""Open the real release UI with temporary data and no credentials."""

import json
import tkinter as tk
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from src.app_paths import AppPaths
from src.application.feature_availability import (
    FeatureAvailability,
    FeatureLevel,
    configure_default_feature_availability,
)
from src.config.config_manager import ConfigManager
from src.infrastructure.storage_paths import StoragePathResolver
from src.ui.main_window import MainWindow
from src.ui.windows_dpi import enable_per_monitor_dpi_awareness

enable_per_monitor_dpi_awareness()
with TemporaryDirectory(prefix="term-ui-preview-") as temporary:
    directory = Path(temporary)
    paths = AppPaths.create(
        data_dir=directory,
        config_dir=directory / "config",
        workspace_dir=directory / "workspace",
        log_dir=directory / "logs",
    )
    config = ConfigManager(app_paths=paths, secret_store=SimpleNamespace(retrieve=lambda _key: ""))
    settings = config.get_app_config()
    settings["target_language"] = "俄语"
    settings["onboarding"] = {"status": "dismissed"}
    config.save_app_config(settings)
    resolver = StoragePathResolver(paths)
    storage = resolver.resolve(None)
    resolver.ensure_directories(storage)
    configure_default_feature_availability(FeatureAvailability(FeatureLevel.FULL))
    root = tk.Tk()
    root.title("术语同步 UI 验证 · 临时数据")
    root.geometry("1115x740")
    root.minsize(800, 600)
    window = MainWindow(root, config, paths, storage_paths=storage)

    def request(prompt, system):
        data = json.loads(prompt)
        if "original_samples" in data:
            return '{"source_language":"ja"}'
        return json.dumps({"source_language":"ja", "target_language":"ru", "terms":[
            {"source":"アリス", "target":"Алиса", "category":"person"},
            {"source":"王都", "target":"Королевская столица", "category":"place"}
        ]})

    window._automatic_glossary_request_fn = lambda: request
    window._candidate_ai_request_fn = lambda: None
    config.is_api_configured = lambda: True
    from src.application.document_session import DocumentSession, SessionKind
    window.file_importer._commit_session(DocumentSession.create(
        SessionKind.CLIPBOARD, source_lines=["アリスは王都に着いた。"], target_lines=[]))

    def open_table():
        if window._book_context is None or getattr(window, "_table_loading", False):
            root.after(50, open_table)
            return
        window.term_consistency_btn.invoke()
        window.open_auto_glossary()
    root.after(50, open_table)

    def close():
        window.close()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    root.mainloop()
