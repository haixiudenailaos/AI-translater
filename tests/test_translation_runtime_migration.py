"""Single idempotent runtime-config compatibility migration (spec A5)."""

import json

import pytest

from src.config.translation_runtime_migration import (
    TRANSLATION_RUNTIME_MIGRATION_VERSION,
    TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY,
    migrate_translation_runtime_config,
)
from src.infrastructure.config_migration_backup import read_config_migration_backup


def test_api_migration_keeps_deprecated_key_and_sets_marker():
    result = migrate_translation_runtime_config(
        {"provider": "deepseek", "disable_thinking": False},
        kind="api",
    )
    assert result.changed is True
    assert result.from_version == 0
    assert result.to_version == TRANSLATION_RUNTIME_MIGRATION_VERSION
    assert result.config["disable_thinking"] is False
    assert (
        result.config[TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY]
        == TRANSLATION_RUNTIME_MIGRATION_VERSION
    )
    assert result.warnings and "disable_thinking" in result.warnings[0]


def test_app_legacy_budget_keys_are_preserved_and_flagged():
    result = migrate_translation_runtime_config(
        {
            "long_context": {"schema_version": 1, "context_window_tokens": 262144},
            "long_context_input_tokens": 500000,
            "long_context_output_tokens": 500000,
        },
        kind="app",
    )
    assert result.config["long_context_input_tokens"] == 500000
    assert result.config["long_context_output_tokens"] == 500000
    assert len(result.warnings) == 2
    # Legacy keys never alter the effective budget field.
    assert result.config["long_context"]["context_window_tokens"] == 262144


def test_migration_is_idempotent():
    first = migrate_translation_runtime_config({"disable_thinking": True}, kind="api")
    second = migrate_translation_runtime_config(first.config, kind="api")
    assert second.changed is False
    assert second.config == first.config
    assert second.from_version == TRANSLATION_RUNTIME_MIGRATION_VERSION


def test_newer_migration_version_is_never_downgraded():
    newer = {
        TRANSLATION_RUNTIME_MIGRATION_VERSION_KEY: (TRANSLATION_RUNTIME_MIGRATION_VERSION + 5),
        "future_field": {"keep": True},
    }
    result = migrate_translation_runtime_config(newer, kind="preset")
    assert result.changed is False
    assert result.to_version == TRANSLATION_RUNTIME_MIGRATION_VERSION + 5
    assert result.config["future_field"] == {"keep": True}


def test_unknown_fields_are_preserved_verbatim():
    result = migrate_translation_runtime_config(
        {"model_name": "m", "custom": [1, 2, 3]}, kind="preset"
    )
    assert result.config["model_name"] == "m"
    assert result.config["custom"] == [1, 2, 3]


def test_unknown_kind_is_rejected():
    with pytest.raises(ValueError):
        migrate_translation_runtime_config({}, kind="unknown")


def test_loading_is_readonly_and_first_save_creates_protected_recovery_point(tmp_config_manager):
    manager = tmp_config_manager
    original = {
        "target_language": "old",
        "disable_thinking": False,
        "custom": {"keep": True},
        "api_key": "never-back-up-this-secret",
    }
    manager.app_config_file.write_text(json.dumps(original), encoding="utf-8")
    before = manager.app_config_file.read_bytes()
    candidate = manager.load_app_config()
    assert manager.app_config_file.read_bytes() == before
    assert not list(manager.config_dir.glob(".translation_runtime_backups/*"))
    candidate["target_language"] = "new"
    candidate.pop("api_key")
    assert manager.save_app_config(candidate)
    backups = list(manager.config_dir.glob(".translation_runtime_backups/*"))
    assert len(backups) == 1
    restored = read_config_migration_backup(backups[0])
    assert restored == {k: v for k, v in original.items() if k != "api_key"}
    assert b"never-back-up-this-secret" not in backups[0].read_bytes()
    assert (
        json.loads(manager.app_config_file.read_text(encoding="utf-8"))["target_language"] == "new"
    )
    assert manager.save_app_config(candidate)
    assert list(manager.config_dir.glob(".translation_runtime_backups/*")) == backups


@pytest.mark.parametrize("kind", ["api", "app", "preset"])
def test_backup_failure_preserves_original_and_reports_save_failure(
    tmp_config_manager, monkeypatch, kind
):
    manager = tmp_config_manager
    path = (
        manager.config_dir
        / {"api": "api_config.json", "app": "app_config.json", "preset": "api_presets.json"}[kind]
    )
    old = (
        {"old": {"model_name": "old-model"}}
        if kind == "preset"
        else {"model_name": "old-model", "custom": True}
    )
    path.write_text(json.dumps(old), encoding="utf-8")
    before = path.read_bytes()

    def fail(_):
        raise OSError("protected backup unavailable")

    monkeypatch.setattr("src.config.config_manager.create_config_migration_backup", fail)
    if kind == "app":
        result = manager.save_app_config(dict(manager.app_config))
        assert result is False
    elif kind == "api":
        result = manager.save_api_config(dict(manager.api_config, api_key="synthetic-key"))
        assert result.config_saved is False
    else:
        result = manager.save_api_and_model_preset("old", "synthetic-key", "new-model")
        assert result.config_saved is False
    assert path.read_bytes() == before


@pytest.mark.parametrize("kind", ["api", "preset"])
def test_successful_api_and_preset_saves_backup_only_disk_metadata(tmp_config_manager, kind):
    manager = tmp_config_manager
    if kind == "api":
        path = manager.api_config_file
        old = {"provider": "deepseek", "model_name": "old", "disable_thinking": False}
    else:
        path = manager.config_dir / "api_presets.json"
        old = {"old": {"model_name": "old", "api_key": "legacy-secret"}}
    path.write_text(json.dumps(old), encoding="utf-8")
    if kind == "api":
        result = manager.save_api_config(dict(manager.api_config, api_key="runtime-secret"))
    else:
        result = manager.save_api_and_model_preset("old", "runtime-secret", "new")
    assert result.config_saved
    backups = list(manager.config_dir.glob(".translation_runtime_backups/*"))
    assert len(backups) == 1
    restored = read_config_migration_backup(backups[0])
    assert "runtime-secret" not in json.dumps(restored)
    assert "legacy-secret" not in json.dumps(restored)
    if kind == "api":
        assert restored == old
    else:
        assert restored == {"old": {"model_name": "old"}}
