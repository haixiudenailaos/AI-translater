"""Completed check results, stored in bounded SQLite pages, never as task intent."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable
from dataclasses import asdict, fields, is_dataclass
from itertools import chain, islice
from typing import Any, cast

from ..infrastructure.book_runtime_store import BookRuntimeStore
from .term_consistency import FragmentPatch, ReviewItem, TermConsistencyPlan
from .term_consistency_ui_state import iter_pending_items

PAGE_SIZE = 500


def check_key(value: object) -> str:
    return hashlib.sha256(
        json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def save_check(
    runtime: BookRuntimeStore,
    key: str,
    plan: TermConsistencyPlan,
    *,
    keep_refs: Iterable[str] = (),
) -> str:
    value: dict[str, Any] = {field.name: getattr(plan, field.name) for field in fields(plan)}
    header = {name: item for name, item in value.items() if not isinstance(item, tuple)}
    header["__tuple_lengths"] = {
        name: len(cast(tuple[Any, ...], item))
        for name, item in value.items()
        if isinstance(item, tuple)
    }
    pages = (
        (
            name,
            offset // PAGE_SIZE,
            json.dumps(
                [
                    asdict(item) if is_dataclass(item) and not isinstance(item, type) else item
                    for item in cast(tuple[Any, ...], items)[offset : offset + PAGE_SIZE]
                ],
                ensure_ascii=False,
            ),
        )
        for name, items in value.items()
        if isinstance(items, tuple)
        for offset in range(0, len(cast(tuple[Any, ...], items)), PAGE_SIZE)
    )
    pending_items = iter_pending_items(plan)
    display_pages = (
        ("_pending_display", index, json.dumps(page, ensure_ascii=False))
        for index, page in enumerate(iter(lambda: tuple(islice(pending_items, PAGE_SIZE)), ()))
    )
    runtime.save_completed_check(
        key,
        plan.signature,
        json.dumps(header, ensure_ascii=False),
        chain(pages, display_pages),
        # §8.3：仍被书籍状态引用的结果不得被数量裁剪删除。
        keep_keys=(ref[6:] for ref in keep_refs if ref.startswith("check:")),
    )
    return f"check:{key}"


def load_check(runtime: BookRuntimeStore, ref: str) -> TermConsistencyPlan | None:
    try:
        return _load_check(runtime, ref)
    except Exception:
        # A cache is never evidence that missing/corrupt work completed.
        return None


def _load_check(runtime: BookRuntimeStore, ref: str) -> TermConsistencyPlan | None:
    if not ref.startswith("check:"):
        return None
    stored = runtime.completed_check(ref[6:])
    if stored is None:
        return None
    header, pages = stored
    value: dict[str, Any] = json.loads(header)
    manifest = value.pop("__pages")
    lengths = value.pop("__tuple_lengths")
    expected_fields = {field.name for field in fields(TermConsistencyPlan)} - {
        "book_id",
        "language",
        "signature",
        "rules_digest",
        "summary",
        "history_complete",
        "execution_rule_digests",
        "has_usable_rules",
    }
    if set(lengths) != expected_fields or not isinstance(value.get("has_usable_rules"), bool):
        return None
    if manifest != [
        [name, page, hashlib.sha256(payload.encode()).hexdigest()] for name, page, payload in pages
    ]:
        return None
    arrays: dict[str, list[Any]] = {}
    for name, _page, payload in pages:
        if name == "_pending_display":
            continue
        arrays.setdefault(name, []).extend(json.loads(payload))
    for name, count in lengths.items():
        if len(arrays.get(name, ())) != count:
            return None
    for name, items in arrays.items():
        if name in ("patches", "manual_patch_proposals"):
            for item in items:
                item["rule_key"] = tuple(item["rule_key"])
                item["span"] = tuple(item["span"])
            value[name] = tuple(FragmentPatch(**item) for item in items)
        elif name == "review_items":
            value[name] = tuple(ReviewItem(**item) for item in items)
        else:
            value[name] = tuple(items)
    return TermConsistencyPlan(**value)
