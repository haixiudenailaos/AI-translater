"""I1/I2 per-mapping image job and product store (``image_jobs.sqlite3``)."""

from __future__ import annotations

import hashlib
import sqlite3
import threading
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import cast

from .atomic_file import write_bytes_atomic

IMAGE_RESULT_SCHEMA_VERSION = 1
IMAGE_JOB_DB_FILENAME = "image_jobs.sqlite3"
PRODUCTS_DIR = "translated_images"

STATUS_OCR_NO_TEXT = "no_text"
STATUS_OCR_FOREIGN = "foreign_text"
STATUS_OCR_FAILED = "detection_failed"

STATUS_PENDING = "pending"
STATUS_CANCELLED = "cancelled_before_send"
STATUS_GENERATING = "generating"
STATUS_SENT_UNKNOWN = "sent_unknown"
STATUS_PENDING_DOWNLOAD = "generated_pending_download"
STATUS_GENERATION_FAILED = "generation_failed"
STATUS_READY = "ready"
STATUS_ADOPTED = "adopted"
STATUS_STALE = "stale"
STATUS_CORRUPT = "corrupt"

VALID_ATTEMPT_STATUSES = frozenset(
    {
        STATUS_PENDING,
        STATUS_CANCELLED,
        STATUS_GENERATING,
        STATUS_SENT_UNKNOWN,
        STATUS_PENDING_DOWNLOAD,
        STATUS_GENERATION_FAILED,
        STATUS_READY,
        STATUS_ADOPTED,
        STATUS_STALE,
        STATUS_CORRUPT,
    }
)

_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS image_job (
        job_id TEXT PRIMARY KEY,
        book_id TEXT NOT NULL,
        source_version TEXT NOT NULL,
        target_language TEXT NOT NULL,
        mode TEXT NOT NULL,
        started_utc TEXT NOT NULL,
        finished_utc TEXT,
        status TEXT NOT NULL,
        schema_version INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS image_ocr (
        ocr_key TEXT PRIMARY KEY,
        status TEXT NOT NULL CHECK (status IN ('no_text','foreign_text','detection_failed')),
        strategy_version TEXT NOT NULL,
        model TEXT NOT NULL,
        text_digest TEXT NOT NULL DEFAULT '',
        updated_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS image_attempt (
        attempt_id TEXT PRIMARY KEY,
        image_key TEXT NOT NULL,
        source_version TEXT NOT NULL,
        image_path TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        target_language TEXT NOT NULL,
        attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
        status TEXT NOT NULL,
        output_sha256 TEXT,
        relative_path TEXT,
        pending_url TEXT,
        reason_code TEXT NOT NULL DEFAULT '',
        possibly_billed INTEGER NOT NULL DEFAULT 0,
        updated_utc TEXT NOT NULL,
        UNIQUE (image_key, attempt_no)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS image_attempt_by_key
    ON image_attempt(image_key, attempt_no)
    """,
    """
    CREATE TABLE IF NOT EXISTS image_adoption (
        source_version TEXT NOT NULL,
        image_path TEXT NOT NULL,
        target_language TEXT NOT NULL,
        image_key TEXT NOT NULL,
        attempt_id TEXT NOT NULL,
        source_sha256 TEXT NOT NULL,
        adopted_utc TEXT NOT NULL,
        PRIMARY KEY (source_version, image_path, target_language)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS image_reference_state (
        source_version TEXT NOT NULL,
        image_path TEXT NOT NULL,
        target_language TEXT NOT NULL,
        state TEXT NOT NULL,
        reason_code TEXT NOT NULL DEFAULT '',
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (source_version, image_path, target_language)
    )
    """,
)

_REQUIRED_TABLES = frozenset(
    {"image_job", "image_ocr", "image_attempt", "image_adoption", "image_reference_state"}
)

_ATTEMPT_COLUMNS = (
    "attempt_id, image_key, source_version, image_path, source_sha256, target_language, "
    "attempt_no, status, output_sha256, relative_path, pending_url, reason_code, "
    "possibly_billed, updated_utc"
)


class ImageResultStoreError(RuntimeError):
    pass


class ImageResultStoreVersionError(ImageResultStoreError):
    pass


def _utc_now() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


@dataclass(frozen=True, slots=True)
class ImageOcrRecord:
    ocr_key: str
    status: str
    strategy_version: str
    model: str
    text_digest: str
    updated_utc: str


@dataclass(frozen=True, slots=True)
class ImageAttempt:
    attempt_id: str
    image_key: str
    source_version: str
    image_path: str
    source_sha256: str
    target_language: str
    attempt_no: int
    status: str
    output_sha256: str | None
    relative_path: str | None
    pending_url: str | None
    reason_code: str
    possibly_billed: bool
    updated_utc: str


@dataclass(frozen=True, slots=True)
class ImageAdoption:
    source_version: str
    image_path: str
    target_language: str
    image_key: str
    attempt_id: str
    source_sha256: str
    adopted_utc: str


class ImageResultStore:
    """Short-transaction SQLite store; independent connection per operation."""

    def __init__(
        self,
        mapping_dir: Path | str,
        *,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = 5000,
    ) -> None:
        self._mapping_dir = Path(mapping_dir).resolve()
        self._path = self._mapping_dir / IMAGE_JOB_DB_FILENAME
        self._clock = clock or _utc_now
        self._busy_timeout_ms = max(0, int(busy_timeout_ms))
        self._schema_lock = threading.Lock()

    @property
    def mapping_dir(self) -> Path:
        return self._mapping_dir

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self, *, create_parent: bool) -> sqlite3.Connection:
        if create_parent:
            self._mapping_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(
            str(self._path),
            timeout=self._busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute(f"PRAGMA busy_timeout={self._busy_timeout_ms}")
        connection.execute("PRAGMA foreign_keys=ON")
        return connection

    def _prepare_schema(self, connection: sqlite3.Connection, *, create: bool) -> bool:
        version = int(connection.execute("PRAGMA user_version").fetchone()[0])
        if version > IMAGE_RESULT_SCHEMA_VERSION:
            raise ImageResultStoreVersionError(
                f"图片任务库版本过高（{version}），已拒绝使用，未覆盖原文件。"
            )
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if version == IMAGE_RESULT_SCHEMA_VERSION:
            if not _REQUIRED_TABLES.issubset(tables):
                raise ImageResultStoreError("图片任务库缺少必要数据表。")
            return True
        if version == 0 and not tables:
            if not create:
                return False
        elif not tables.issubset(_REQUIRED_TABLES):
            raise ImageResultStoreError("图片任务库格式无法识别。")
        if not create:
            return _REQUIRED_TABLES.issubset(tables)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {IMAGE_RESULT_SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return True

    @staticmethod
    def _attempt(row: sqlite3.Row) -> ImageAttempt:
        return ImageAttempt(
            attempt_id=str(row["attempt_id"]),
            image_key=str(row["image_key"]),
            source_version=str(row["source_version"]),
            image_path=str(row["image_path"]),
            source_sha256=str(row["source_sha256"]),
            target_language=str(row["target_language"]),
            attempt_no=int(row["attempt_no"]),
            status=str(row["status"]),
            output_sha256=(str(row["output_sha256"]) if row["output_sha256"] else None),
            relative_path=(str(row["relative_path"]) if row["relative_path"] else None),
            pending_url=(str(row["pending_url"]) if row["pending_url"] else None),
            reason_code=str(row["reason_code"] or ""),
            possibly_billed=bool(row["possibly_billed"]),
            updated_utc=str(row["updated_utc"]),
        )

    def _write(self, operation):
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                result = operation(connection)
                connection.execute("COMMIT")
                return result
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except ImageResultStoreError:
            raise
        except sqlite3.Error as exc:
            raise ImageResultStoreError("写入图片任务库失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def _read(self, operation, default=None):
        if not self._path.is_file():
            return default
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return default
            return operation(connection)
        except ImageResultStoreError:
            raise
        except sqlite3.Error as exc:
            raise ImageResultStoreError("图片任务库损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def get_ocr(self, ocr_key: str) -> ImageOcrRecord | None:
        def op(connection):
            row = connection.execute(
                "SELECT ocr_key, status, strategy_version, model, text_digest, updated_utc "
                "FROM image_ocr WHERE ocr_key=?",
                (ocr_key,),
            ).fetchone()
            if row is None:
                return None
            return ImageOcrRecord(
                ocr_key=str(row["ocr_key"]),
                status=str(row["status"]),
                strategy_version=str(row["strategy_version"]),
                model=str(row["model"]),
                text_digest=str(row["text_digest"]),
                updated_utc=str(row["updated_utc"]),
            )

        return self._read(op)

    def put_ocr(
        self,
        ocr_key: str,
        *,
        status: str,
        strategy_version: str,
        model: str,
        text_digest: str = "",
        updated_utc: str | None = None,
    ) -> None:
        if status not in {
            STATUS_OCR_NO_TEXT,
            STATUS_OCR_FOREIGN,
            STATUS_OCR_FAILED,
        }:
            raise ValueError(f"无效 OCR 状态：{status}")
        timestamp = updated_utc or self._clock()

        def op(connection):
            connection.execute(
                "INSERT INTO image_ocr(ocr_key, status, strategy_version, model, text_digest, "
                "updated_utc) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(ocr_key) DO UPDATE SET status=excluded.status, "
                "strategy_version=excluded.strategy_version, model=excluded.model, "
                "text_digest=excluded.text_digest, updated_utc=excluded.updated_utc",
                (ocr_key, status, strategy_version, model, text_digest, timestamp),
            )

        self._write(op)

    def create_attempt(
        self,
        *,
        image_key: str,
        source_version: str,
        image_path: str,
        source_sha256: str,
        target_language: str,
        status: str = STATUS_GENERATING,
        reason_code: str = "",
        possibly_billed: bool = False,
    ) -> ImageAttempt:
        if status not in VALID_ATTEMPT_STATUSES:
            raise ValueError(f"无效图片尝试状态：{status}")
        timestamp = self._clock()

        def op(connection):
            row = connection.execute(
                "SELECT COALESCE(MAX(attempt_no), 0) FROM image_attempt WHERE image_key=?",
                (image_key,),
            ).fetchone()
            attempt_no = int(row[0]) + 1
            attempt_id = f"img-{uuid.uuid4().hex[:20]}"
            connection.execute(
                f"INSERT INTO image_attempt({_ATTEMPT_COLUMNS}) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    attempt_id,
                    image_key,
                    source_version,
                    image_path,
                    source_sha256,
                    target_language,
                    attempt_no,
                    status,
                    None,
                    None,
                    None,
                    reason_code,
                    int(possibly_billed),
                    timestamp,
                ),
            )
            row = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            return self._attempt(row)

        return self._write(op)

    def update_attempt(
        self,
        attempt_id: str,
        *,
        status: str | None = None,
        output_sha256: str | None = None,
        relative_path: str | None = None,
        pending_url: str | None = None,
        clear_pending_url: bool = False,
        reason_code: str | None = None,
        possibly_billed: bool | None = None,
    ) -> ImageAttempt:
        if status is not None and status not in VALID_ATTEMPT_STATUSES:
            raise ValueError(f"无效图片尝试状态：{status}")
        timestamp = self._clock()

        def op(connection):
            current = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            if current is None:
                raise ImageResultStoreError("未知图片尝试记录。")
            fields: dict[str, object] = {"updated_utc": timestamp}
            if status is not None:
                fields["status"] = status
            if output_sha256 is not None:
                fields["output_sha256"] = output_sha256
            if relative_path is not None:
                fields["relative_path"] = relative_path
            if pending_url is not None:
                fields["pending_url"] = pending_url
            if clear_pending_url:
                fields["pending_url"] = None
            if reason_code is not None:
                fields["reason_code"] = reason_code
            if possibly_billed is not None:
                fields["possibly_billed"] = int(possibly_billed)
            assignments = ", ".join(f"{key}=?" for key in fields)
            connection.execute(
                f"UPDATE image_attempt SET {assignments} WHERE attempt_id=?",
                [*fields.values(), attempt_id],
            )
            row = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            return self._attempt(row)

        return self._write(op)

    def get_attempt(self, attempt_id: str) -> ImageAttempt | None:
        def op(connection):
            row = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt WHERE attempt_id=?",
                (attempt_id,),
            ).fetchone()
            return self._attempt(row) if row is not None else None

        return self._read(op)

    def list_attempts(self, image_key: str) -> list[ImageAttempt]:
        def op(connection):
            rows = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt WHERE image_key=? "
                "ORDER BY attempt_no",
                (image_key,),
            ).fetchall()
            return [self._attempt(row) for row in rows]

        return cast(list[ImageAttempt], self._read(op, default=[]) or [])

    def list_attempts_for_reference(
        self, source_version: str, image_path: str, target_language: str
    ) -> list[ImageAttempt]:
        def op(connection):
            rows = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt "
                "WHERE source_version=? AND image_path=? AND target_language=? "
                "ORDER BY rowid",
                (source_version, image_path, target_language),
            ).fetchall()
            return [self._attempt(row) for row in rows]

        return cast(list[ImageAttempt], self._read(op, default=[]) or [])

    def latest_attempt(self, image_key: str) -> ImageAttempt | None:
        attempts = self.list_attempts(image_key)
        return attempts[-1] if attempts else None

    def ready_attempt(self, image_key: str) -> ImageAttempt | None:
        def op(connection):
            row = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt "
                "WHERE image_key=? AND status IN ('ready','adopted') "
                "AND relative_path IS NOT NULL ORDER BY attempt_no DESC LIMIT 1",
                (image_key,),
            ).fetchone()
            return self._attempt(row) if row is not None else None

        return self._read(op)

    def pending_attempt(self, image_key: str) -> ImageAttempt | None:
        def op(connection):
            row = connection.execute(
                f"SELECT {_ATTEMPT_COLUMNS} FROM image_attempt "
                "WHERE image_key=? AND status='generated_pending_download' "
                "AND pending_url IS NOT NULL ORDER BY attempt_no DESC LIMIT 1",
                (image_key,),
            ).fetchone()
            return self._attempt(row) if row is not None else None

        return self._read(op)

    def adopt(
        self,
        *,
        source_version: str,
        image_path: str,
        target_language: str,
        image_key: str,
        attempt_id: str,
        source_sha256: str,
        adopted_utc: str | None = None,
    ) -> ImageAdoption:
        timestamp = adopted_utc or self._clock()

        def op(connection):
            attempt = connection.execute(
                "SELECT status FROM image_attempt WHERE attempt_id=? AND image_key=?",
                (attempt_id, image_key),
            ).fetchone()
            if attempt is None or str(attempt[0]) not in {STATUS_READY, STATUS_ADOPTED}:
                raise ImageResultStoreError("只能采用已核验的译图产物。")
            connection.execute(
                "INSERT INTO image_adoption(source_version, image_path, target_language, "
                "image_key, attempt_id, source_sha256, adopted_utc) VALUES (?,?,?,?,?,?,?) "
                "ON CONFLICT(source_version,image_path,target_language) DO UPDATE SET "
                "image_key=excluded.image_key, attempt_id=excluded.attempt_id, "
                "source_sha256=excluded.source_sha256, adopted_utc=excluded.adopted_utc",
                (
                    source_version,
                    image_path,
                    target_language,
                    image_key,
                    attempt_id,
                    source_sha256,
                    timestamp,
                ),
            )
            connection.execute(
                "UPDATE image_attempt SET status='adopted', updated_utc=? WHERE attempt_id=?",
                (timestamp, attempt_id),
            )
            return ImageAdoption(
                source_version=source_version,
                image_path=image_path,
                target_language=target_language,
                image_key=image_key,
                attempt_id=attempt_id,
                source_sha256=source_sha256,
                adopted_utc=timestamp,
            )

        return self._write(op)

    def restore_original(self, source_version: str, image_path: str, target_language: str) -> None:
        def op(connection):
            connection.execute(
                "DELETE FROM image_adoption WHERE source_version=? AND image_path=? "
                "AND target_language=?",
                (source_version, image_path, target_language),
            )

        self._write(op)

    def adoption_for(
        self, source_version: str, image_path: str, target_language: str
    ) -> ImageAdoption | None:
        def op(connection):
            row = connection.execute(
                "SELECT source_version, image_path, target_language, image_key, attempt_id, "
                "source_sha256, adopted_utc FROM image_adoption "
                "WHERE source_version=? AND image_path=? AND target_language=?",
                (source_version, image_path, target_language),
            ).fetchone()
            if row is None:
                return None
            return ImageAdoption(
                source_version=str(row["source_version"]),
                image_path=str(row["image_path"]),
                target_language=str(row["target_language"]),
                image_key=str(row["image_key"]),
                attempt_id=str(row["attempt_id"]),
                source_sha256=str(row["source_sha256"]),
                adopted_utc=str(row["adopted_utc"]),
            )

        return self._read(op)

    def list_adoptions(self, source_version: str, target_language: str) -> list[ImageAdoption]:
        def op(connection):
            rows = connection.execute(
                "SELECT source_version, image_path, target_language, image_key, attempt_id, "
                "source_sha256, adopted_utc FROM image_adoption "
                "WHERE source_version=? AND target_language=? ORDER BY image_path",
                (source_version, target_language),
            ).fetchall()
            return [
                ImageAdoption(
                    source_version=str(row["source_version"]),
                    image_path=str(row["image_path"]),
                    target_language=str(row["target_language"]),
                    image_key=str(row["image_key"]),
                    attempt_id=str(row["attempt_id"]),
                    source_sha256=str(row["source_sha256"]),
                    adopted_utc=str(row["adopted_utc"]),
                )
                for row in rows
            ]

        return cast(list[ImageAdoption], self._read(op, default=[]) or [])

    def set_reference_state(
        self,
        source_version: str,
        image_path: str,
        target_language: str,
        state: str,
        reason_code: str = "",
    ) -> None:
        timestamp = self._clock()

        def op(connection):
            connection.execute(
                "INSERT INTO image_reference_state(source_version, image_path, target_language, "
                "state, reason_code, updated_utc) VALUES (?,?,?,?,?,?) "
                "ON CONFLICT(source_version,image_path,target_language) DO UPDATE SET "
                "state=excluded.state, reason_code=excluded.reason_code, "
                "updated_utc=excluded.updated_utc",
                (source_version, image_path, target_language, state, reason_code, timestamp),
            )

        self._write(op)

    def get_reference_state(
        self, source_version: str, image_path: str, target_language: str
    ) -> tuple[str, str] | None:
        def op(connection):
            row = connection.execute(
                "SELECT state, reason_code FROM image_reference_state "
                "WHERE source_version=? AND image_path=? AND target_language=?",
                (source_version, image_path, target_language),
            ).fetchone()
            return (str(row["state"]), str(row["reason_code"])) if row is not None else None

        return self._read(op)

    def create_job(
        self,
        *,
        book_id: str,
        source_version: str,
        target_language: str,
        mode: str,
    ) -> str:
        job_id = f"job-{uuid.uuid4().hex[:20]}"
        timestamp = self._clock()

        def op(connection):
            connection.execute(
                "INSERT INTO image_job(job_id, book_id, source_version, target_language, mode, "
                "started_utc, finished_utc, status, schema_version) VALUES (?,?,?,?,?,?,?,?,?)",
                (
                    job_id,
                    book_id,
                    source_version,
                    target_language,
                    mode,
                    timestamp,
                    None,
                    "running",
                    IMAGE_RESULT_SCHEMA_VERSION,
                ),
            )

        self._write(op)
        return job_id

    def finish_job(self, job_id: str, *, status: str) -> None:
        timestamp = self._clock()

        def op(connection):
            connection.execute(
                "UPDATE image_job SET finished_utc=?, status=? WHERE job_id=?",
                (timestamp, status, job_id),
            )

        self._write(op)

    def stage_product(self, attempt: ImageAttempt, data: bytes, extension: str) -> tuple[str, str]:
        """Journal the expected product before the atomic rename, including URL-less attempts."""
        digest = hashlib.sha256(data).hexdigest()
        relative = f"{PRODUCTS_DIR}/{attempt.image_key}/{digest}.{extension.lstrip('.')}"
        self.update_attempt(
            attempt.attempt_id,
            status=STATUS_PENDING_DOWNLOAD,
            output_sha256=digest,
            relative_path=relative,
            possibly_billed=True,
        )
        return ImageResultStore.store_product(self.mapping_dir, attempt.image_key, data, extension)

    def staged_data(self, attempt: ImageAttempt) -> bytes | None:
        if attempt.status != STATUS_PENDING_DOWNLOAD or not attempt.output_sha256:
            return None
        return self.verify_product(self.mapping_dir, attempt.relative_path, attempt.output_sha256)

    @staticmethod
    def store_product(
        mapping_dir: Path,
        image_key: str,
        data: bytes,
        extension: str,
    ) -> tuple[str, str]:
        """Atomically store an immutable translated product; returns (relative, sha256)."""
        if not data:
            raise ImageResultStoreError("译图产物为空。")
        if not extension.startswith("."):
            extension = "." + extension
        digest = hashlib.sha256(data).hexdigest()
        relative = f"{PRODUCTS_DIR}/{image_key}/{digest}{extension}"
        target = (mapping_dir / relative).resolve()
        products_root = (mapping_dir / PRODUCTS_DIR).resolve()
        try:
            target.relative_to(products_root)
        except ValueError as exc:
            raise ImageResultStoreError("译图产物路径越出 mapping 目录。") from exc
        target.parent.mkdir(parents=True, exist_ok=True)
        if not target.exists() or hashlib.sha256(target.read_bytes()).hexdigest() != digest:
            write_bytes_atomic(target, data)
        return relative, digest

    @staticmethod
    def verify_product(
        mapping_dir: Path, relative_path: str | None, expected_sha256: str | None
    ) -> bytes | None:
        if not relative_path:
            return None
        normalized = relative_path.replace("\\", "/")
        candidate = Path(normalized)
        if candidate.is_absolute() or ".." in candidate.parts:
            return None
        root = Path(mapping_dir).resolve()
        target = (root / normalized).resolve()
        try:
            target.relative_to(root)
        except ValueError:
            return None
        if not target.is_file():
            return None
        try:
            data = target.read_bytes()
        except OSError:
            return None
        if not data:
            return None
        digest = hashlib.sha256(data).hexdigest()
        if expected_sha256 and digest != expected_sha256:
            return None
        if not is_decodable_image(data):
            return None
        return data


def is_decodable_image(data: bytes) -> bool:
    """Check image magic and, when Pillow is installed, full decoding."""
    if not data:
        return False
    known = (
        data[:8] == b"\x89PNG\r\n\x1a\n"
        or data[:2] == b"\xff\xd8"
        or data[:6] in (b"GIF87a", b"GIF89a")
        or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
        or b"<svg" in data[:512].lower()
    )
    if not known:
        return False
    try:
        import io

        import PIL.Image

        with PIL.Image.open(io.BytesIO(data)) as image:
            image.load()
            width, height = image.size
        return width > 0 and height > 0
    except ImportError:
        return True
    except Exception:
        return False


__all__ = [
    "IMAGE_RESULT_SCHEMA_VERSION",
    "PRODUCTS_DIR",
    "STATUS_ADOPTED",
    "STATUS_CANCELLED",
    "STATUS_CORRUPT",
    "STATUS_GENERATING",
    "STATUS_GENERATION_FAILED",
    "STATUS_OCR_FAILED",
    "STATUS_OCR_FOREIGN",
    "STATUS_OCR_NO_TEXT",
    "STATUS_PENDING",
    "STATUS_PENDING_DOWNLOAD",
    "STATUS_READY",
    "STATUS_SENT_UNKNOWN",
    "STATUS_STALE",
    "ImageAdoption",
    "ImageAttempt",
    "ImageOcrRecord",
    "ImageResultStore",
    "ImageResultStoreError",
    "ImageResultStoreVersionError",
    "is_decodable_image",
]
