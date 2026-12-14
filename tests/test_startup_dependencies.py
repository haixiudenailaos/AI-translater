"""Keep startup boundaries light in fresh interpreters, independent of test order."""

import subprocess
import sys
import tkinter as tk
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

PROJECT = Path(__file__).resolve().parent.parent


def _tk_display_available() -> bool:
    """真实 Tk 需要显示环境；无 X 显示的 Linux CI 需要跳过。"""
    try:
        root = tk.Tk()
    except tk.TclError:
        return False
    root.destroy()
    return True


requires_display = pytest.mark.skipif(not _tk_display_available(), reason="需要可用的 Tk 显示环境")


def run_isolated(script):
    result = subprocess.run(
        [sys.executable, "-c", script],
        cwd=PROJECT,
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    ("statement", "excluded"),
    [
        (
            "import main",
            ["src.bootstrap", "src.config.config_manager", "sqlite3", "logging.handlers"],
        ),
        (
            "from src.config.translation_profile import build_queue_policy_from_app_config\n"
            "policy = build_queue_policy_from_app_config({})\n"
            "assert policy.max_in_flight_requests >= 1",
            ["src.core.queue_scheduler", "src.core.translator", "httpx"],
        ),
        (
            "import src.ui.main_window",
            [
                "src.core.epub_processor",
                "src.core.queue_scheduler",
                "src.core.translator",
                "httpx",
                "src.application.preflight",
                "src.application.quality_review",
                "src.application.export_job",
                "src.domain.project",
            ],
        ),
    ],
)
def test_startup_does_not_load_unused_runtimes(statement, excluded):
    run_isolated(
        f"import sys\n{statement}\n"
        f"loaded = [name for name in {excluded!r} if name in sys.modules]\n"
        "assert not loaded, loaded\n"
    )


def test_moved_types_keep_legacy_import_identity():
    from src.core.epub_processor import EpubImportCancelled as LegacyCancelled
    from src.core.queue_scheduler import QueuePolicy as LegacyPolicy
    from src.domain.errors import EpubImportCancelled
    from src.domain.queue_policy import QueuePolicy

    assert LegacyCancelled is EpubImportCancelled
    assert LegacyPolicy is QueuePolicy


def test_only_root_mapping_schedules_initialization_once():
    import main

    app = main.TranslatorApp.__new__(main.TranslatorApp)
    app.root = Mock()
    app._startup_scheduled = False
    app._startup_map_binding = "map-binding"
    app._on_startup_map(SimpleNamespace(widget=object()))
    app.root.after.assert_not_called()

    app._on_startup_map(SimpleNamespace(widget=app.root))
    app._on_startup_map(SimpleNamespace(widget=app.root))

    app.root.unbind.assert_called_once_with("<Map>", "map-binding")
    app.root.after.assert_called_once_with(1, app._initialize_main_window)


@requires_display
def test_native_window_is_visible_before_initialization_and_remap_is_safe():
    run_isolated(
        """
import main
observed = []
def initialize(app):
    observed.append(bool(app.root.winfo_ismapped()))
    app.root.quit()
main.TranslatorApp._initialize_main_window = initialize
app = main.TranslatorApp()
app.root.after(4000, app.root.quit)
try:
    app.run()
    assert observed == [True], observed
    app.root.withdraw()
    app.root.update()
    app.root.deiconify()
    app.root.after(50, app.root.quit)
    app.run()
    assert observed == [True], observed
finally:
    for callback in app.root.tk.splitlist(app.root.tk.call('after', 'info')):
        app.root.tk.call('after', 'cancel', callback)
    app.root.destroy()
"""
    )


@requires_display
def test_loading_window_can_close_before_initialization():
    run_isolated(
        """
import main
observed = []
main.TranslatorApp._initialize_main_window = lambda app: observed.append('initialized')
app = main.TranslatorApp()
app.root.after(0, app.on_closing)
app.run()
assert observed == [], observed
"""
    )
