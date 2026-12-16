"""C2/C3 SQLite usage ledger (``books_dir/accounting/usage.sqlite3``)."""

from __future__ import annotations

import json
import sqlite3
import threading
from collections.abc import Callable
from pathlib import Path

from ..application.usage_ledger import (
    BUDGET_MODE_OFF,
    BUDGET_MODE_STRICT,
    LEDGER_SCHEMA_VERSION,
    STATE_ESTIMATED,
    STATE_METERED,
    STATE_RELEASED,
    STATE_RESERVED,
    STATE_SENT,
    STATE_UNKNOWN,
    VALID_BUDGET_MODES,
    BudgetDenied,
    BudgetPolicy,
    BudgetStatus,
    CacheHitEvent,
    CurrencyUsage,
    LedgerConflict,
    LedgerError,
    LedgerUnavailableError,
    LedgerVersionError,
    ReserveRequest,
    UsageAdjustment,
    UsageAmounts,
    UsageAttempt,
)
from ..domain.pricing import PriceScheme

_USAGE_DB_FILENAME = "usage.sqlite3"

_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS price_snapshot (
        price_id TEXT PRIMARY KEY,
        currency TEXT NOT NULL,
        rates_json TEXT NOT NULL,
        captured_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_attempt (
        attempt_id TEXT PRIMARY KEY,
        book_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        logical_request_id TEXT NOT NULL,
        attempt_no INTEGER NOT NULL CHECK (attempt_no >= 1),
        feature TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '',
        model_id TEXT NOT NULL,
        price_id TEXT REFERENCES price_snapshot(price_id),
        currency TEXT NOT NULL,
        state TEXT NOT NULL CHECK (
            state IN ('reserved','sent','metered','estimated','unknown','released')
        ),
        meter_source TEXT NOT NULL,
        input_tokens INTEGER,
        cached_tokens INTEGER,
        output_tokens INTEGER,
        image_units INTEGER,
        reserved_units INTEGER NOT NULL DEFAULT 0 CHECK (reserved_units >= 0),
        cost_units INTEGER CHECK (cost_units IS NULL OR cost_units >= 0),
        started_utc TEXT NOT NULL,
        finished_utc TEXT,
        updated_utc TEXT NOT NULL,
        parent_request_id TEXT NOT NULL DEFAULT '',
        UNIQUE (book_id, run_id, logical_request_id, attempt_no)
    )
    """,
    """
    CREATE INDEX IF NOT EXISTS usage_by_book_time
    ON usage_attempt(book_id, started_utc)
    """,
    """
    CREATE INDEX IF NOT EXISTS usage_by_run
    ON usage_attempt(book_id, run_id, feature)
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_cache_hit (
        event_id TEXT PRIMARY KEY,
        book_id TEXT NOT NULL,
        run_id TEXT NOT NULL,
        logical_request_id TEXT NOT NULL,
        feature TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '',
        model_id TEXT NOT NULL,
        created_utc TEXT NOT NULL,
        UNIQUE (book_id, run_id, logical_request_id, feature)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS usage_adjustment (
        adjustment_id TEXT PRIMARY KEY,
        book_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        attempt_id TEXT NOT NULL DEFAULT '',
        delta_units INTEGER NOT NULL,
        reason TEXT NOT NULL,
        created_utc TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS budget_policy (
        book_id TEXT NOT NULL,
        currency TEXT NOT NULL,
        limit_units INTEGER NOT NULL CHECK (limit_units >= 0),
        policy_revision INTEGER NOT NULL CHECK (policy_revision >= 1),
        enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)),
        mode TEXT NOT NULL CHECK (mode IN ('off','remind','strict')),
        updated_utc TEXT NOT NULL,
        PRIMARY KEY (book_id, currency)
    )
    """,
)

_REQUIRED_TABLES = frozenset(
    {
        "price_snapshot",
        "usage_attempt",
        "usage_cache_hit",
        "usage_adjustment",
        "budget_policy",
    }
)

_ATTEMPT_COLUMNS = (
    "attempt_id, book_id, run_id, logical_request_id, attempt_no, feature, origin, "
    "model_id, price_id, currency, state, meter_source, input_tokens, cached_tokens, "
    "output_tokens, image_units, reserved_units, cost_units, started_utc, finished_utc, "
    "updated_utc, parent_request_id"
)


def _utc_now() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


class SqliteUsageLedger:
    """Per-operation short transactions with WAL and ``BEGIN IMMEDIATE``."""

    def __init__(
        self,
        directory: Path | str,
        *,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = 5000,
        filename: str = _USAGE_DB_FILENAME,
    ) -> None:
        self._directory = Path(directory)
        self._path = self._directory / filename
        self._clock = clock or _utc_now
        self._busy_timeout_ms = max(0, int(busy_timeout_ms))
        self._schema_lock = threading.Lock()

    @classmethod
    def from_books_dir(
        cls,
        books_dir: Path | str,
        *,
        clock: Callable[[], str] | None = None,
        busy_timeout_ms: int = 5000,
    ) -> SqliteUsageLedger:
        return cls(
            Path(books_dir) / "accounting",
            clock=clock,
            busy_timeout_ms=busy_timeout_ms,
        )

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def path(self) -> Path:
        return self._path

    def _connect(self, *, create_parent: bool) -> sqlite3.Connection:
        if create_parent:
            try:
                self._directory.mkdir(parents=True, exist_ok=True)
            except OSError as exc:
                raise LedgerUnavailableError("无法创建费用账本目录。") from exc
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
        if version > LEDGER_SCHEMA_VERSION:
            raise LedgerVersionError(f"费用账本版本过高（{version}），已拒绝使用，未覆盖原文件。")
        if version == LEDGER_SCHEMA_VERSION:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
                )
            }
            if not _REQUIRED_TABLES.issubset(tables):
                raise LedgerUnavailableError("费用账本缺少必要数据表。")
            return True
        existing = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            )
        }
        if existing and not existing.issubset(_REQUIRED_TABLES):
            raise LedgerUnavailableError("费用账本格式无法识别。")
        if not create:
            return bool(existing) and _REQUIRED_TABLES.issubset(existing)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA_STATEMENTS:
                connection.execute(statement)
            connection.execute(f"PRAGMA user_version = {LEDGER_SCHEMA_VERSION}")
            connection.execute("COMMIT")
        except BaseException:
            try:
                connection.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        return True

    @staticmethod
    def _attempt(row: sqlite3.Row) -> UsageAttempt:
        return UsageAttempt(
            attempt_id=str(row["attempt_id"]),
            book_id=str(row["book_id"]),
            run_id=str(row["run_id"]),
            logical_request_id=str(row["logical_request_id"]),
            attempt_no=int(row["attempt_no"]),
            feature=str(row["feature"]),
            origin=str(row["origin"]),
            model_id=str(row["model_id"]),
            price_id=str(row["price_id"] or ""),
            state=str(row["state"]),
            meter_source=str(row["meter_source"]),
            input_tokens=(int(row["input_tokens"]) if row["input_tokens"] is not None else None),
            cached_tokens=(int(row["cached_tokens"]) if row["cached_tokens"] is not None else None),
            output_tokens=(int(row["output_tokens"]) if row["output_tokens"] is not None else None),
            image_units=(int(row["image_units"]) if row["image_units"] is not None else None),
            reserved_units=int(row["reserved_units"]),
            cost_units=(int(row["cost_units"]) if row["cost_units"] is not None else None),
            currency=str(row["currency"]),
            started_utc=str(row["started_utc"]),
            finished_utc=(str(row["finished_utc"]) if row["finished_utc"] is not None else None),
            parent_request_id=str(row["parent_request_id"]),
            updated_utc=str(row["updated_utc"]),
        )

    def _fetch_attempt(
        self, connection: sqlite3.Connection, attempt_id: str
    ) -> UsageAttempt | None:
        row = connection.execute(
            f"SELECT {_ATTEMPT_COLUMNS} FROM usage_attempt WHERE attempt_id=?",
            (attempt_id,),
        ).fetchone()
        return self._attempt(row) if row is not None else None

    def record_price_snapshot(self, scheme: PriceScheme, *, captured_utc: str) -> None:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                rates = json.dumps(
                    scheme.to_dict(), ensure_ascii=False, separators=(",", ":"), sort_keys=True
                )
                row = connection.execute(
                    "SELECT currency, rates_json FROM price_snapshot WHERE price_id=?",
                    (scheme.price_id,),
                ).fetchone()
                if row is not None:
                    if str(row["rates_json"]) != rates or str(row["currency"]) != scheme.currency:
                        raise LedgerConflict(f"价格快照 {scheme.price_id} 已存在且内容不同")
                    connection.execute("COMMIT")
                    return
                connection.execute(
                    "INSERT INTO price_snapshot(price_id, currency, rates_json, captured_utc) "
                    "VALUES (?, ?, ?, ?)",
                    (scheme.price_id, scheme.currency, rates, captured_utc),
                )
                connection.execute("COMMIT")
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except (LedgerConflict, LedgerError):
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("写入价格快照失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    @staticmethod
    def _summary_rows(
        connection: sqlite3.Connection, book_id: str, currency: str | None = None
    ) -> tuple[int, int, int]:
        where = "book_id=?" + (" AND currency=?" if currency is not None else "")
        params: tuple[object, ...] = (book_id, currency) if currency is not None else (book_id,)
        try:
            row = connection.execute(
                "SELECT "
                "COALESCE(SUM(CASE WHEN state='metered' THEN COALESCE(cost_units, 0) "
                "WHEN state='estimated' AND cost_units IS NOT NULL THEN cost_units ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN state IN ('reserved','sent','unknown') "
                "OR (state='estimated' AND cost_units IS NULL) THEN reserved_units ELSE 0 END), 0), "
                "COALESCE(SUM(CASE WHEN state='estimated' AND cost_units IS NOT NULL "
                "THEN cost_units ELSE 0 END), 0) "
                f"FROM usage_attempt WHERE {where}",
                params,
            ).fetchone()
            adjustment = connection.execute(
                f"SELECT COALESCE(SUM(delta_units), 0) FROM usage_adjustment WHERE {where}",
                params,
            ).fetchone()
            return (
                int(row[0] or 0) + int(adjustment[0] or 0),
                int(row[1] or 0),
                int(row[2] or 0),
            )
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("读取费用汇总失败。") from exc

    def _policy(
        self, connection: sqlite3.Connection, book_id: str, currency: str
    ) -> BudgetPolicy | None:
        row = connection.execute(
            "SELECT book_id, currency, limit_units, policy_revision, enabled, mode "
            "FROM budget_policy WHERE book_id=? AND currency=?",
            (book_id, currency),
        ).fetchone()
        if row is None:
            return None
        return BudgetPolicy(
            book_id=str(row["book_id"]),
            currency=str(row["currency"]),
            limit_units=int(row["limit_units"]),
            policy_revision=int(row["policy_revision"]),
            enabled=bool(row["enabled"]),
            mode=str(row["mode"]),
        )

    def _status(
        self,
        connection: sqlite3.Connection,
        book_id: str,
        currency: str,
        policy: BudgetPolicy | None,
    ) -> BudgetStatus:
        spent, held, _estimated = self._summary_rows(connection, book_id, currency)
        spent = max(0, spent)
        if policy is None:
            return BudgetStatus(book_id, currency, spent, held, None)
        return BudgetStatus(
            book_id=book_id,
            currency=currency,
            spent_units=spent,
            held_units=held,
            limit_units=policy.limit_units,
            policy_revision=policy.policy_revision,
            enabled=policy.enabled,
            mode=policy.mode,
        )

    def reserve(
        self, request: ReserveRequest, *, budget_mode: str = BUDGET_MODE_OFF
    ) -> UsageAttempt:
        if budget_mode not in VALID_BUDGET_MODES:
            raise LedgerError(f"未知预算模式：{budget_mode}")
        if request.attempt_no < 1:
            raise LedgerError("attempt_no 必须 >= 1")
        if request.reserved_units < 0:
            raise LedgerError("reserved_units 不能为负数")
        for field_name in (
            "attempt_id",
            "book_id",
            "run_id",
            "logical_request_id",
            "feature",
            "model_id",
            "currency",
        ):
            if (
                not isinstance(getattr(request, field_name), str)
                or not getattr(request, field_name).strip()
            ):
                raise LedgerError(f"usage 记录缺少 {field_name}")
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                existing = self._fetch_attempt(connection, request.attempt_id)
                if existing is not None:
                    connection.execute("COMMIT")
                    return existing
                row = connection.execute(
                    "SELECT attempt_id FROM usage_attempt "
                    "WHERE book_id=? AND run_id=? AND logical_request_id=? AND attempt_no=?",
                    (
                        request.book_id,
                        request.run_id,
                        request.logical_request_id,
                        request.attempt_no,
                    ),
                ).fetchone()
                if row is not None:
                    existing = self._fetch_attempt(connection, str(row[0]))
                    connection.execute("COMMIT")
                    assert existing is not None
                    return existing
                if request.price_id:
                    price_row = connection.execute(
                        "SELECT 1 FROM price_snapshot WHERE price_id=?",
                        (request.price_id,),
                    ).fetchone()
                    if price_row is None:
                        raise LedgerError("价格快照尚未登记，无法写入费用预留")
                if budget_mode == BUDGET_MODE_STRICT:
                    policy = self._policy(connection, request.book_id, request.currency)
                    if policy is not None and policy.enabled:
                        status = self._status(connection, request.book_id, request.currency, policy)
                        if (
                            status.limit_units is not None
                            and status.committed_units + request.reserved_units > status.limit_units
                        ):
                            connection.execute("ROLLBACK")
                            raise BudgetDenied(status, request.reserved_units)
                now = request.started_utc
                connection.execute(
                    "INSERT INTO usage_attempt("
                    "attempt_id, book_id, run_id, logical_request_id, attempt_no, feature, "
                    "origin, model_id, price_id, currency, state, meter_source, input_tokens, "
                    "cached_tokens, output_tokens, image_units, reserved_units, cost_units, "
                    "started_utc, finished_utc, updated_utc, parent_request_id"
                    ") VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        request.attempt_id,
                        request.book_id,
                        request.run_id,
                        request.logical_request_id,
                        request.attempt_no,
                        request.feature,
                        request.origin,
                        request.model_id,
                        request.price_id or None,
                        request.currency,
                        STATE_RESERVED,
                        "",
                        None,
                        None,
                        None,
                        None,
                        request.reserved_units,
                        None,
                        now,
                        None,
                        now,
                        request.parent_request_id,
                    ),
                )
                attempt = self._fetch_attempt(connection, request.attempt_id)
                connection.execute("COMMIT")
                assert attempt is not None
                return attempt
            except (BudgetDenied, LedgerError):
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except (BudgetDenied, LedgerError):
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("写入费用预留失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def _transition(
        self,
        attempt_id: str,
        *,
        allowed_from: frozenset[str],
        updates: dict[str, object],
    ) -> UsageAttempt:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                attempt = self._fetch_attempt(connection, attempt_id)
                if attempt is None:
                    raise LedgerError(f"未知 usage attempt：{attempt_id}")
                if attempt.state not in allowed_from:
                    connection.execute("COMMIT")
                    return attempt
                assignments = ", ".join(f"{key}=?" for key in updates)
                values = [*updates.values(), attempt_id, attempt.state]
                cursor = connection.execute(
                    f"UPDATE usage_attempt SET {assignments} " "WHERE attempt_id=? AND state=?",
                    values,
                )
                if cursor.rowcount != 1:
                    raise LedgerConflict("费用记录状态已变化，请重试")
                updated = self._fetch_attempt(connection, attempt_id)
                connection.execute("COMMIT")
                assert updated is not None
                return updated
            except (LedgerConflict, LedgerError):
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("更新费用记录失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def mark_sent(self, attempt_id: str, *, sent_utc: str | None = None) -> UsageAttempt:
        return self._transition(
            attempt_id,
            allowed_from=frozenset({STATE_RESERVED}),
            updates={"state": STATE_SENT, "updated_utc": sent_utc or self._clock()},
        )

    def release(self, attempt_id: str, *, finished_utc: str | None = None) -> UsageAttempt:
        timestamp = finished_utc or self._clock()
        return self._transition(
            attempt_id,
            allowed_from=frozenset({STATE_RESERVED}),
            updates={
                "state": STATE_RELEASED,
                "finished_utc": timestamp,
                "updated_utc": timestamp,
            },
        )

    def finalize(
        self,
        attempt_id: str,
        *,
        state: str,
        meter_source: str,
        expected_state: str | None = None,
        amounts: UsageAmounts | None = None,
        cost_units: int | None = None,
        finished_utc: str | None = None,
    ) -> UsageAttempt:
        if state not in (STATE_METERED, STATE_ESTIMATED, STATE_UNKNOWN):
            raise LedgerError(f"终态无效：{state}")
        if cost_units is not None and cost_units < 0:
            raise LedgerError("cost_units 不能为负数")
        timestamp = finished_utc or self._clock()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                attempt = self._fetch_attempt(connection, attempt_id)
                if attempt is None:
                    raise LedgerError(f"未知 usage attempt：{attempt_id}")
                if attempt.state == STATE_RELEASED:
                    raise LedgerError("已释放的预留不能写入终态")
                if expected_state is not None and attempt.state != expected_state:
                    raise LedgerConflict("该请求已更新，请刷新后核对。")
                # A repeated terminal delivery is idempotent and never charges twice.
                if attempt.state == STATE_METERED:
                    connection.execute("COMMIT")
                    return attempt
                if attempt.state == STATE_ESTIMATED and state != STATE_METERED:
                    connection.execute("COMMIT")
                    return attempt
                updates: dict[str, object] = {
                    "state": state,
                    "meter_source": meter_source,
                    "cost_units": cost_units,
                    "updated_utc": timestamp,
                    "finished_utc": timestamp,
                }
                if amounts is not None:
                    updates.update(
                        input_tokens=amounts.input_tokens,
                        cached_tokens=amounts.cached_tokens,
                        output_tokens=amounts.output_tokens,
                        image_units=amounts.image_units,
                    )
                assignments = ", ".join(f"{key}=?" for key in updates)
                cursor = connection.execute(
                    f"UPDATE usage_attempt SET {assignments} " "WHERE attempt_id=? AND state=?",
                    [*updates.values(), attempt_id, attempt.state],
                )
                if cursor.rowcount != 1:
                    raise LedgerConflict("费用记录状态已变化，请重试")
                updated = self._fetch_attempt(connection, attempt_id)
                connection.execute("COMMIT")
                assert updated is not None
                return updated
            except LedgerError:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("写入费用终态失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def get_attempt(self, attempt_id: str) -> UsageAttempt | None:
        if not self._path.is_file():
            return None
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return None
            return self._fetch_attempt(connection, attempt_id)
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("费用账本损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def list_attempts(self, book_id: str, *, run_id: str | None = None) -> list[UsageAttempt]:
        if not self._path.is_file():
            return []
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return []
            if run_id is None:
                rows = connection.execute(
                    f"SELECT {_ATTEMPT_COLUMNS} FROM usage_attempt WHERE book_id=? "
                    "ORDER BY started_utc, attempt_id",
                    (book_id,),
                ).fetchall()
            else:
                rows = connection.execute(
                    f"SELECT {_ATTEMPT_COLUMNS} FROM usage_attempt WHERE book_id=? AND run_id=? "
                    "ORDER BY started_utc, attempt_id",
                    (book_id, run_id),
                ).fetchall()
            return [self._attempt(row) for row in rows]
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("费用账本损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def record_cache_hit(self, event: CacheHitEvent) -> bool:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                cursor = connection.execute(
                    "INSERT OR IGNORE INTO usage_cache_hit("
                    "event_id, book_id, run_id, logical_request_id, feature, origin, "
                    "model_id, created_utc) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        event.event_id,
                        event.book_id,
                        event.run_id,
                        event.logical_request_id,
                        event.feature,
                        event.origin,
                        event.model_id,
                        event.created_utc,
                    ),
                )
                inserted = cursor.rowcount == 1
                connection.execute("COMMIT")
                return inserted
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("写入缓存命中记录失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def add_adjustment(self, adjustment: UsageAdjustment) -> UsageAdjustment:
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                row = connection.execute(
                    "SELECT adjustment_id, book_id, currency, attempt_id, delta_units, "
                    "reason, created_utc FROM usage_adjustment WHERE adjustment_id=?",
                    (adjustment.adjustment_id,),
                ).fetchone()
                if row is not None:
                    connection.execute("COMMIT")
                    return UsageAdjustment(
                        adjustment_id=str(row["adjustment_id"]),
                        book_id=str(row["book_id"]),
                        currency=str(row["currency"]),
                        attempt_id=str(row["attempt_id"]),
                        delta_units=int(row["delta_units"]),
                        reason=str(row["reason"]),
                        created_utc=str(row["created_utc"]),
                    )
                connection.execute(
                    "INSERT INTO usage_adjustment(adjustment_id, book_id, currency, "
                    "attempt_id, delta_units, reason, created_utc) VALUES (?,?,?,?,?,?,?)",
                    (
                        adjustment.adjustment_id,
                        adjustment.book_id,
                        adjustment.currency,
                        adjustment.attempt_id,
                        adjustment.delta_units,
                        adjustment.reason,
                        adjustment.created_utc,
                    ),
                )
                connection.execute("COMMIT")
                return adjustment
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("写入费用更正失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def summary(self, book_id: str) -> tuple[CurrencyUsage, ...]:
        if not self._path.is_file():
            return ()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return ()
            currencies = {
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT currency FROM usage_attempt WHERE book_id=?",
                    (book_id,),
                )
            } | {
                str(row[0])
                for row in connection.execute(
                    "SELECT DISTINCT currency FROM usage_adjustment WHERE book_id=?",
                    (book_id,),
                )
            }
            results: list[CurrencyUsage] = []
            for currency in sorted(currencies):
                spent, held, estimated = self._summary_rows(connection, book_id, currency)
                adjustments_row = connection.execute(
                    "SELECT COALESCE(SUM(delta_units), 0) FROM usage_adjustment "
                    "WHERE book_id=? AND currency=?",
                    (book_id, currency),
                ).fetchone()
                adjustments = int(adjustments_row[0] or 0)
                metered_row = connection.execute(
                    "SELECT COALESCE(SUM(COALESCE(cost_units, 0)), 0) FROM usage_attempt "
                    "WHERE book_id=? AND currency=? AND state='metered'",
                    (book_id, currency),
                ).fetchone()
                results.append(
                    CurrencyUsage(
                        currency=currency,
                        metered_units=int(metered_row[0] or 0),
                        estimated_units=estimated,
                        pending_units=held,
                        adjustments_units=adjustments,
                    )
                )
            return tuple(results)
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("费用账本损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def set_budget(
        self,
        book_id: str,
        currency: str,
        limit_units: int,
        *,
        enabled: bool = True,
        mode: str = BUDGET_MODE_STRICT,
        expected_revision: int | None = None,
        updated_utc: str = "",
    ) -> BudgetPolicy:
        if limit_units < 0:
            raise LedgerError("预算上限不能为负数")
        if mode not in VALID_BUDGET_MODES:
            raise LedgerError(f"未知预算模式：{mode}")
        timestamp = updated_utc or self._clock()
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=True)
            self._prepare_schema(connection, create=True)
            connection.execute("BEGIN IMMEDIATE")
            try:
                policy = self._policy(connection, book_id, currency)
                current_revision = policy.policy_revision if policy is not None else 0
                if expected_revision is not None and expected_revision != current_revision:
                    raise LedgerConflict("预算策略版本冲突")
                next_revision = current_revision + 1
                cursor = (
                    connection.execute(
                        "UPDATE budget_policy SET limit_units=?, policy_revision=?, enabled=?, "
                        "mode=?, updated_utc=? WHERE book_id=? AND currency=? AND policy_revision=?",
                        (
                            limit_units,
                            next_revision,
                            int(enabled),
                            mode,
                            timestamp,
                            book_id,
                            currency,
                            current_revision,
                        ),
                    )
                    if policy is not None
                    else connection.execute(
                        "INSERT INTO budget_policy(book_id, currency, limit_units, policy_revision, "
                        "enabled, mode, updated_utc) VALUES (?,?,?,?,?,?,?)",
                        (
                            book_id,
                            currency,
                            limit_units,
                            next_revision,
                            int(enabled),
                            mode,
                            timestamp,
                        ),
                    )
                )
                if cursor.rowcount != 1:
                    raise LedgerConflict("预算策略版本冲突")
                connection.execute("COMMIT")
                return BudgetPolicy(
                    book_id=book_id,
                    currency=currency,
                    limit_units=limit_units,
                    policy_revision=next_revision,
                    enabled=enabled,
                    mode=mode,
                )
            except LedgerConflict:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
            except BaseException:
                try:
                    connection.execute("ROLLBACK")
                except sqlite3.Error:
                    pass
                raise
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("写入预算策略失败。") from exc
        finally:
            if connection is not None:
                connection.close()

    def get_budget(self, book_id: str, currency: str) -> BudgetPolicy | None:
        if not self._path.is_file():
            return None
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return None
            return self._policy(connection, book_id, currency)
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("费用账本损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()

    def budget_status(self, book_id: str, currency: str) -> BudgetStatus:
        if not self._path.is_file():
            return BudgetStatus(book_id, currency, 0, 0, None)
        connection: sqlite3.Connection | None = None
        try:
            connection = self._connect(create_parent=False)
            if not self._prepare_schema(connection, create=False):
                return BudgetStatus(book_id, currency, 0, 0, None)
            policy = self._policy(connection, book_id, currency)
            return self._status(connection, book_id, currency, policy)
        except LedgerError:
            raise
        except sqlite3.Error as exc:
            raise LedgerUnavailableError("费用账本损坏或无法读取。") from exc
        finally:
            if connection is not None:
                connection.close()


__all__ = ["SqliteUsageLedger"]
