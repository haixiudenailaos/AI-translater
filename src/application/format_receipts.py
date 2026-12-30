"""Durable format upgrade artifacts and bounded publication receipts."""

from __future__ import annotations

import hashlib
import json
import time
import uuid
from collections.abc import Mapping
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, cast

from ..infrastructure.atomic_file import write_bytes_atomic, write_json_atomic

RECEIPT_FILENAME = "format_publication.json"


class FormatPublicationError(ValueError):
    """An artifact differs from its last known publication; explicit recovery is required."""


def _pending_path(directory: Path, path: Path) -> Path:
    identity = hashlib.sha256(str(path.resolve()).encode()).hexdigest()[:16]
    return directory / f"format_write_{identity}.pending.json"


def prepare_publication(
    directory: Path,
    path: Path,
    payload: Mapping[str, object],
    *,
    upgrade_id: str = "",
    encoded: bytes | None = None,
) -> None:
    """Record the exact intended bytes before publishing, including ordinary saves."""
    upgrade_pending = directory / "format_upgrade_pending.json"
    if not upgrade_id and upgrade_pending.exists():
        upgrade = json.loads(upgrade_pending.read_text(encoding="utf-8"))
        if Path(upgrade["path"]).resolve() == path.resolve():
            upgrade_id = str(upgrade.get("upgrade_id", ""))
    hasher = hashlib.sha256()
    if encoded is not None:
        hasher.update(encoded)
    else:
        for chunk in json.JSONEncoder(ensure_ascii=False, indent=2).iterencode(payload):
            hasher.update(chunk.encode("utf-8"))
    prepared = {
        "upgrade_id": upgrade_id,
        "path": str(path.resolve()),
        "before_digest": hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else "",
        "expected_digest": hasher.hexdigest(),
        "schema": payload.get("schema_version", 1),
    }
    write_json_atomic(_pending_path(directory, path), prepared)
    if upgrade_id and upgrade_pending.exists():
        write_json_atomic(upgrade_pending, prepared)


def validate_publication(directory: Path, path: Path, data: Mapping[str, object]) -> None:
    """Reject rollback and external edits, never adopt an arbitrary changed digest."""
    receipt = read_publication(directory, artifact=path.name)
    if receipt and (
        data.get("schema_version", 1) != receipt.get("published_schema")
        or hashlib.sha256(path.read_bytes()).hexdigest() != receipt.get("published_digest")
    ):
        raise FormatPublicationError(
            f"{path.name} 与已发布的格式/摘要不符；请恢复新版备份或作为外部修改导入。"
        )


def prepare_upgrade(
    directory: Path,
    files: Mapping[str, Path],
    *,
    book_id: str,
    label: str,
    published_path: Path | None = None,
) -> str:
    upgrade_id = f"{label}_{datetime.now().strftime('%Y%m%d%H%M%S')}_{uuid.uuid4().hex[:8]}"
    root = directory / "format_backups" / upgrade_id
    root.mkdir(parents=True, exist_ok=True)
    digests = {}
    for name, path in files.items():
        if path.exists():
            payload = path.read_bytes()
            write_bytes_atomic(root / name, payload)
            digests[name] = hashlib.sha256(payload).hexdigest()
    first_source = next(iter(files.values()), None)
    source_version = 1
    if first_source is not None and first_source.exists():
        source_version = int(
            json.loads(first_source.read_text(encoding="utf-8")).get("schema_version", 1)
        )
    write_json_atomic(
        root / "upgrade.json",
        {
            "upgrade_id": upgrade_id,
            "book_id": book_id,
            "schema_version": source_version,
            "created_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "files": digests,
            "scope": "format_artifacts",
            "original_paths": {name: str(path) for name, path in files.items()},
        },
    )
    # Survives a crash after the primary publication but before receipt finalization.
    publish_path = published_path or next(
        (path for name, path in files.items() if not name.endswith(".previous.json")), None
    )
    if publish_path is not None:
        write_json_atomic(
            directory / "format_upgrade_pending.json",
            {
                "upgrade_id": upgrade_id,
                "path": str(publish_path),
                "before_digest": hashlib.sha256(publish_path.read_bytes()).hexdigest()
                if publish_path.exists()
                else "",
                "schema": 3 if label.startswith("project_") else 2,
            },
        )
    return upgrade_id


def record_publication(directory: Path, upgrade_id: str, path: Path, schema: int) -> None:
    from .book_glossary_store import BookGlossaryStore

    with BookGlossaryStore(directory / RECEIPT_FILENAME).publication_lock():
        _record_publication(directory, upgrade_id, path, schema)


def _record_publication(directory: Path, upgrade_id: str, path: Path, schema: int) -> None:
    # A failure leaves the old artifacts and the preparation receipt available.
    prepared_path = _pending_path(directory, path)
    if not upgrade_id and prepared_path.exists():
        upgrade_id = str(
            json.loads(prepared_path.read_text(encoding="utf-8")).get("upgrade_id", "")
        )
    if not upgrade_id:
        upgrade_id = str(read_publication(directory, artifact=path.name).get("upgrade_id", ""))
    receipt = {
        "upgrade_id": upgrade_id,
        "published_format": path.name,
        "published_schema": schema,
        "published_digest": hashlib.sha256(path.read_bytes()).hexdigest(),
    }
    upgrade = directory / "format_backups" / upgrade_id / "upgrade.json"
    if upgrade.exists():
        prepared = json.loads(upgrade.read_text(encoding="utf-8"))
        prepared.update(receipt)
        write_json_atomic(upgrade, prepared)
    publication_path = directory / RECEIPT_FILENAME
    previous: dict[str, Any] = (
        json.loads(publication_path.read_text(encoding="utf-8"))
        if publication_path.exists()
        else {}
    )
    artifacts: dict[str, Any] = dict(previous.get("artifacts", {}))
    if previous.get("published_format"):
        artifacts[previous["published_format"]] = {
            key: previous[key] for key in receipt if key in previous
        }
    artifacts[path.name] = receipt
    write_json_atomic(publication_path, {**receipt, "artifacts": artifacts})
    _publish_manifest_receipt(directory, receipt)
    _pending_path(directory, path).unlink(missing_ok=True)
    pending = directory / "format_upgrade_pending.json"
    if pending.exists():
        prepared = json.loads(pending.read_text(encoding="utf-8"))
        if (
            prepared.get("upgrade_id") == upgrade_id
            and Path(prepared["path"]).resolve() == path.resolve()
        ):
            pending.unlink()


def _publish_manifest_receipt(directory: Path, receipt: dict[str, Any]) -> None:
    state = directory / "document_state.json"
    if state.exists():
        from .document_state_store import DocumentStateStore

        store = DocumentStateStore(state)
        # 读取与写回必须是一个原子事务：正文保存线程可能同时登记
        # pending_save_token，若在此读取旧清单后整体写回，会覆盖该凭证。
        with store.lock():
            manifest = store.load()
            if manifest is None:
                raise ValueError("升级发布清单不可读，保留升级准备凭证")
            store.publish_manifest(replace(manifest, **receipt))
        from .book_registry import BookRegistry

        registry = BookRegistry.registry_for_directory(directory)
        if registry is None and (directory.parent / "registry.json").exists():
            registry = directory.parent / "registry.json"
        if registry is not None:
            BookRegistry(registry.parent).record_format_publication(manifest.book_id, receipt)


def _read_receipt_json(path: Path) -> object:
    """Read a receipt, retrying the transient Windows sharing error."""
    for attempt in range(4):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except PermissionError:
            if attempt == 3:
                raise
            time.sleep(0.02 * (attempt + 1))
    raise AssertionError("unreachable")


def read_publication(directory: Path, *, artifact: str = "") -> dict[str, Any]:
    path = directory / RECEIPT_FILENAME
    if not path.exists():
        return {}
    # Windows 上发布凭证正被替换时，读取可能短暂返回 PermissionError；
    # 与原子写入的重试对称处理，避免把瞬态占用误判为词表损坏。
    raw = _read_receipt_json(path)
    if not isinstance(raw, dict):
        raise ValueError("格式发布凭证无效")
    typed = cast(dict[str, Any], raw)
    if artifact and typed.get("published_format") != artifact:
        typed = typed.get("artifacts", {}).get(artifact, {})
    return {
        key: typed[key]
        for key in ("upgrade_id", "published_format", "published_schema", "published_digest")
        if key in typed
    }


def restore_publication(directory: Path, path: Path, payload: bytes | None) -> None:
    """Publish an explicitly authorised recovery, including its exact original bytes."""
    from .book_glossary_store import BookGlossaryStore

    with BookGlossaryStore(path).publication_lock():
        schema = 1
        if payload is not None:
            data = json.loads(payload)
            if not isinstance(data, dict):
                raise FormatPublicationError("恢复内容必须为 JSON 对象")
            schema = int(cast(dict[str, Any], data).get("schema_version", 1))
        # Replace this artifact's abandoned intent only after the recovery
        # payload has been validated. A crash can resume these exact bytes.
        upgrade_pending = directory / "format_upgrade_pending.json"
        if upgrade_pending.exists():
            upgrade = json.loads(upgrade_pending.read_text(encoding="utf-8"))
            if Path(upgrade["path"]).resolve() == path.resolve():
                upgrade_pending.unlink()
        write_json_atomic(
            _pending_path(directory, path),
            {
                "upgrade_id": "",
                "path": str(path.resolve()),
                "before_digest": hashlib.sha256(path.read_bytes()).hexdigest()
                if path.exists()
                else "",
                "expected_digest": hashlib.sha256(payload).hexdigest()
                if payload is not None
                else "",
                "expected_missing": payload is None,
                "schema": schema,
            },
        )
        if payload is None:
            path.unlink(missing_ok=True)
            _remove_publication(directory, path)
        else:
            write_bytes_atomic(path, payload)
            record_publication(directory, "", path, schema)


def _remove_publication(directory: Path, path: Path) -> None:
    from .book_glossary_store import BookGlossaryStore

    with BookGlossaryStore(directory / RECEIPT_FILENAME).publication_lock():
        publication = directory / RECEIPT_FILENAME
        if publication.exists():
            raw = json.loads(publication.read_text(encoding="utf-8"))
            artifacts = dict(raw.get("artifacts", {}))
            if raw.get("published_format") and raw["published_format"] != path.name:
                artifacts.setdefault(
                    raw["published_format"],
                    {
                        key: raw[key]
                        for key in (
                            "upgrade_id",
                            "published_format",
                            "published_schema",
                            "published_digest",
                        )
                        if key in raw
                    },
                )
            artifacts.pop(path.name, None)
            if artifacts:
                last = next(reversed(artifacts.values()))
                write_json_atomic(publication, {**last, "artifacts": artifacts})
            else:
                publication.unlink()
        receipt = read_publication(directory) or {
            "upgrade_id": "",
            "published_format": "",
            "published_schema": 0,
            "published_digest": "",
        }
        _publish_manifest_receipt(directory, receipt)
        _pending_path(directory, path).unlink(missing_ok=True)


def resume_publication(directory: Path, *, path: Path | None = None) -> None:
    """Resume this artifact only when a shared legacy directory is being read."""
    target = path.resolve() if path is not None else None
    pending_paths = [
        directory / "format_upgrade_pending.json",
        *(
            [_pending_path(directory, target)]
            if target
            else directory.glob("format_write_*.pending.json")
        ),
    ]
    for pending in pending_paths:
        if not pending.exists():
            continue
        raw = json.loads(pending.read_text(encoding="utf-8"))
        path = Path(raw["path"])
        if target is not None and path.resolve() != target:
            continue
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.exists() else ""
        if digest == raw.get("expected_digest"):
            if raw.get("expected_missing") and not path.exists():
                _remove_publication(directory, path)
                continue
            current = json.loads(path.read_text(encoding="utf-8"))
            if current.get("schema_version", 1) != raw["schema"]:
                raise FormatPublicationError("准备凭证与目标 schema 不符")
            record_publication(directory, str(raw["upgrade_id"]), path, int(raw["schema"]))
        elif digest != raw.get("before_digest"):
            raise FormatPublicationError("格式准备期间文件被外部修改，请恢复或显式导入。")
