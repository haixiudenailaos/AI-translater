"""Content-addressed, bounded leaves for immutable protection set versions."""

from __future__ import annotations

import hashlib
import json
import sqlite3
import zlib
from collections.abc import Callable, Iterable, Iterator
from typing import Any

LEAF_ITEMS = 512
_ROOT_FORMAT = "hash-prefix-chunks-v1"


def _encode(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _hash(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def _table(kind: str) -> str:
    if kind not in ("policy", "exception"):
        raise ValueError(f"未知集合类型：{kind}")
    return f"{kind}_sets"


class ImmutableSets:
    """The caller serializes access with the runtime connection lock."""

    def __init__(
        self,
        db: sqlite3.Connection,
        admit: Callable[[int], None],
        owner: str = "",
        identity: str = "",
    ) -> None:
        self.db = db
        self.admit = admit
        self.owner = owner
        self.identity = identity

    def _root(self, set_id: str) -> tuple[dict[str, Any] | list[str], int]:
        table = _table(set_id.partition(":")[0])
        row = self.db.execute(
            f"SELECT payload,root_digest,item_count FROM {table} WHERE set_id=?", (set_id,)
        ).fetchone()
        if row is None:
            raise ValueError(f"集合 {set_id} 不存在")
        # Roots contain only leaf references. Legacy blobs remain readable.
        raw = zlib.decompress(bytes(row["payload"]))
        if _hash(raw) != row["root_digest"]:
            raise ValueError(f"集合 {set_id} 摘要不符")
        value = json.loads(raw)
        count = int(row["item_count"])
        if isinstance(value, list):
            if len(value) != count or not all(isinstance(x, str) for x in value):
                raise ValueError("旧集合结构无效")
            return value, count
        if not isinstance(value, dict) or value.get("format") != _ROOT_FORMAT:
            raise ValueError("集合根结构无效")
        leaves = value.get("leaves")
        if not isinstance(leaves, list):
            raise ValueError("集合叶引用无效")
        prefixes: set[str] = set()
        total = 0
        for entry in leaves:
            if (
                not isinstance(entry, list)
                or len(entry) != 3
                or not isinstance(entry[0], str)
                or len(entry[0]) > 64
                or any(c not in "0123456789abcdef" for c in entry[0])
                or not isinstance(entry[1], str)
                or len(entry[1]) != 64
                or not isinstance(entry[2], int)
                or not 1 <= entry[2] <= LEAF_ITEMS
                or entry[0] in prefixes
            ):
                raise ValueError("集合叶引用无效")
            prefixes.add(entry[0])
            total += entry[2]
        for prefix in prefixes:
            if any(prefix[:i] in prefixes for i in range(len(prefix))):
                raise ValueError("集合叶区间重叠")
        if total != count:
            raise ValueError("集合数量不符")
        # A missing shared leaf is a recovery error even on an untouched branch.
        linked = self.db.execute(
            "SELECT c.digest FROM immutable_set_links l JOIN immutable_set_chunks c "
            "ON c.digest=l.chunk_digest WHERE l.set_id=?",
            (set_id,),
        ).fetchall()
        if {row[0] for row in linked} != {leaf[1] for leaf in leaves}:
            raise ValueError("集合引用缺失")
        return value, count

    def _leaf(self, prefix: str, digest: str, count: int) -> list[str]:
        row = self.db.execute(
            "SELECT payload,item_count FROM immutable_set_chunks WHERE digest=?", (digest,)
        ).fetchone()
        if row is None:
            raise ValueError(f"集合块 {digest} 不存在")
        raw = zlib.decompress(bytes(row["payload"]))
        if _hash(raw) != digest:
            raise ValueError("集合块摘要不符")
        items = json.loads(raw)
        if (
            not isinstance(items, list)
            or not all(isinstance(x, str) for x in items)
            or not 1 <= len(items) <= LEAF_ITEMS
            or len(items) != count
            or int(row["item_count"]) != count
            or items != sorted(set(items))
            or any(not _hash(item.encode()).startswith(prefix) for item in items)
        ):
            raise ValueError("集合块结构无效")
        return items

    def count(self, set_id: str) -> int:
        return self._root(set_id)[1]

    def iter_pages(self, set_id: str, page_size: int) -> Iterator[tuple[str, ...]]:
        root, _ = self._root(set_id)
        if isinstance(root, list):
            # Reading pre-v4 sets is a compatibility path, never the new writer.
            for offset in range(0, len(root), page_size):
                yield tuple(root[offset : offset + page_size])
            return
        for prefix, digest, count in root["leaves"]:
            leaf = self._leaf(prefix, digest, count)
            for offset in range(0, len(leaf), page_size):
                yield tuple(leaf[offset : offset + page_size])

    def _store_leaves(self, prefix: str, items: dict[str, str]) -> list[list[Any]]:
        if not items:
            return []
        if len(items) > LEAF_ITEMS:
            groups: dict[str, dict[str, str]] = {}
            for item, digest in items.items():
                child = digest[: len(prefix) + 1]
                groups.setdefault(child, {})[item] = digest
            return [
                leaf
                for child in sorted(groups)
                for leaf in self._store_leaves(child, groups[child])
            ]
        raw = _encode(sorted(items))
        digest = _hash(raw)
        if (
            self.db.execute(
                "SELECT 1 FROM immutable_set_chunks WHERE digest=?", (digest,)
            ).fetchone()
            is None
        ):
            compressed = zlib.compress(raw, 6)
            self.admit(len(compressed) * 2 + 4096)
            self.db.execute(
                "INSERT INTO immutable_set_chunks VALUES(?,?,?)", (digest, len(items), compressed)
            )
        return [[prefix, digest, len(items)]]

    def _publish(self, kind: str, leaves: list[list[Any]], now: str) -> str:
        table = _table(kind)
        leaves.sort(key=lambda leaf: leaf[0])
        raw = _encode({"format": _ROOT_FORMAT, "leaves": leaves})
        digest = _hash(raw)
        set_id = f"{kind}:{digest[:32]}"
        count = sum(leaf[2] for leaf in leaves)
        self.admit(len(raw) * 2 + 32768)
        self.db.execute(
            f"INSERT OR IGNORE INTO {table} VALUES(?,?,?,?,?)",
            (set_id, count, digest, zlib.compress(raw, 6), now),
        )
        self.db.executemany(
            "INSERT OR IGNORE INTO immutable_set_links VALUES(?,?)",
            ((set_id, leaf[1]) for leaf in leaves),
        )
        # Pin the new root until the authoritative JSON publishes it.
        self.db.execute(
            "INSERT OR IGNORE INTO prepare_tokens VALUES(?,?,?,?)",
            (
                f"set-{set_id}@{self.identity}" if self.identity else f"set-{set_id}",
                "immutable_set",
                json.dumps({"new_ref": set_id, "preparation_owner": self.owner}),
                now,
            ),
        )
        return set_id

    def publish(self, kind: str, items: Iterable[str], now: str) -> str:
        hashed = {str(item): _hash(str(item).encode()) for item in items}
        self.db.execute("BEGIN IMMEDIATE")
        try:
            result = self._publish(kind, self._store_leaves("", hashed), now)
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise

    def update(
        self, set_id: str, additions: Iterable[str], removals: Iterable[str], now: str
    ) -> str:
        self.db.execute("BEGIN IMMEDIATE")
        try:
            root, _ = self._root(set_id)
            added, removed = set(additions), set(removals)
            if isinstance(root, list):
                items = (set(root) - removed) | added
                leaves = self._store_leaves("", {x: _hash(x.encode()) for x in items})
            else:
                unchanged = {entry[0]: entry for entry in root["leaves"]}
                branches = {p[:i] for p in unchanged for i in range(len(p))}
                changed: dict[str, set[str]] = {}
                for item in added | removed:
                    digest = _hash(item.encode())
                    prefix = ""
                    while prefix in branches:
                        prefix = digest[: len(prefix) + 1]
                    if prefix not in changed:
                        entry = unchanged.pop(prefix, None)
                        changed[prefix] = set(self._leaf(*entry)) if entry else set()
                    if item in removed:
                        changed[prefix].discard(item)
                    if item in added:
                        changed[prefix].add(item)
                leaves = list(unchanged.values())
                for prefix, members in changed.items():
                    leaves.extend(
                        self._store_leaves(prefix, {x: _hash(x.encode()) for x in members})
                    )
            result = self._publish(set_id.partition(":")[0], leaves, now)
            self.db.commit()
            return result
        except BaseException:
            self.db.rollback()
            raise
