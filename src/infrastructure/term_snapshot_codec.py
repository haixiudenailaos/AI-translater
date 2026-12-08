#!/usr/bin/env python3
"""规则快照的规范编码与有界增量格式（总体方案 §4.3.2）。

设计目标：

* **内容摘要仍是权威身份**：``digest = sha256(完整规范 JSON)``，不用
  ``state_revision``/全局版本号代替。
* **规范片段复用**：每条规则维护一份规范 UTF-8 片段；一次派发只有变化的
  规则值需要重新编码，未变化的直接复用不可变字节。拼接与完整 SHA-256
  仍是 O(完整字节数)，这里节省的是每批重新序列化上千个对象的 CPU。
* **有界增量**：节点 kind=``full``/``delta``，delta 深度最多 31 层；
  大补丁回退到 full 检查点。重建最多 32 节点、最终内容 ≤4 MiB。
* **修订缓存**：执行集合与执行值完全不变时复用 payload/摘要，键必须包含
  实际注入集合与能力版本，不能只看 ``state_revision``。
"""

from __future__ import annotations

import hashlib
import json
import unicodedata
import zlib
from bisect import bisect_left, bisect_right
from collections import OrderedDict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

from ..domain.glossary import GlossaryRule, normalize_target_language

#: delta 链最大深度；再变化生成 full 检查点。
MAX_DELTA_DEPTH = 31
#: 单次重建允许的最大节点数（含 full 与 delta）。
MAX_CHAIN_NODES = 32
#: 重建后规范内容上限。
MAX_CONTENT_BYTES = 4 * 1024 * 1024
#: 修订缓存上限（条目 / 重建字节）。
MAX_CACHE_ENTRIES = 8
MAX_CACHE_BYTES = 8 * 1024 * 1024
#: 大补丁回退阈值：变更值字节达到当前全量字节的 25%。
LARGE_PATCH_RATIO = 0.25
ENCODING_VERSION = 1
CODEC_ZLIB = "zlib"
KIND_FULL = "full"
KIND_DELTA = "delta"

RuleKey = tuple[str, str]


class SnapshotDecodeError(ValueError):
    """快照无法重建：缺 base、循环、摘要不符或超界。"""


def rule_key(rule: GlossaryRule) -> RuleKey:
    return (
        unicodedata.normalize("NFC", rule.source),
        normalize_target_language(rule.target_language),
    )


def _canonical_object(rule: GlossaryRule) -> dict[str, object]:
    return {
        "source": rule.source,
        "target": rule.target,
        "target_language": normalize_target_language(rule.target_language),
        "target_match_mode": rule.target_match_mode.value,
        "target_variants": sorted(rule.target_variants),
    }


def encode_rule_fragment(rule: GlossaryRule) -> bytes:
    """一条规则的规范 UTF-8 片段（可直接拼进 JSON 数组）。"""
    return json.dumps(_canonical_object(rule), ensure_ascii=False, separators=(",", ":")).encode(
        "utf-8"
    )


def _fragment_from_mapping(data: Mapping[str, object]) -> tuple[RuleKey, bytes]:
    rule = GlossaryRule.from_mapping(data)
    return rule_key(rule), encode_rule_fragment(rule)


def join_fragments(fragments: Mapping[RuleKey, bytes]) -> bytes:
    """按稳定键顺序拼接为与 ``json.dumps`` 完全一致的 JSON 数组字节。"""
    return b"[" + b",".join(fragments[key] for key in sorted(fragments)) + b"]"


def content_digest(payload: bytes) -> str:
    return hashlib.sha256(payload).hexdigest()


@dataclass(frozen=True, slots=True)
class EncodedRuleSet:
    """一次编码结果：规范片段 + 完整字节 + 内容摘要。"""

    fragments: Mapping[RuleKey, bytes]
    payload: bytes
    digest: str
    content_checked: bool = False

    @property
    def rule_count(self) -> int:
        return len(self.fragments)

    @property
    def size_bytes(self) -> int:
        return len(self.payload)


@dataclass(slots=True)
class EncodingStats:
    """可观测计数：证明“不变集合免编码/单条变更只编码该值”。"""

    full_encodings: int = 0
    content_hashes: int = 0
    value_encodings: int = 0
    fragment_reuses: int = 0


class CanonicalRuleEncoder:
    """稳定键 + 规范片段缓存；只重编码变化的值。"""

    def __init__(self) -> None:
        self._fragments: dict[RuleKey, bytes] = {}
        self._signatures: dict[RuleKey, tuple[str, str, tuple[str, ...]]] = {}
        self.stats = EncodingStats()
        self._json_values: dict[RuleKey, dict[str, object]] = {}
        self._wire_payload = ""
        self._wire_starts: list[int] = []
        self._wire_ends: list[int] = []
        self._wire_keys: list[RuleKey] = []

    @property
    def fragments(self) -> Mapping[RuleKey, bytes]:
        return self._fragments

    def reset(self) -> None:
        self._wire_payload = ""
        self._wire_starts.clear()
        self._wire_ends.clear()
        self._json_values.clear()
        self._fragments.clear()
        self._signatures.clear()

    def load_fragments(self, fragments: Mapping[RuleKey, bytes]) -> None:
        """从已重建快照恢复片段缓存；值签名未知时下一次只重编码这些键。"""
        self._wire_payload = ""
        self._fragments = dict(fragments)
        self._signatures.clear()

    def encode(self, rules: Iterable[GlossaryRule]) -> EncodedRuleSet:
        """编码规则集合：值未变化时直接复用不可变片段，不重新序列化。

        §4.3.2 要求“不变集合免编码、单条改动只编码变更值”；这里用轻量值签名
        判断变化，避免对未变化的规则重复 ``json.dumps``（完整内容 SHA 仍保留）。
        """
        self._wire_payload = ""
        next_fragments: dict[RuleKey, bytes] = {}
        next_signatures: dict[RuleKey, tuple[str, str, tuple[str, ...]]] = {}
        for rule in rules:
            key = rule_key(rule)
            if key in next_fragments:
                raise ValueError(f"规则键重复：{key[0]!r}/{key[1]!r}")
            signature = (
                rule.target,
                rule.target_match_mode.value,
                tuple(sorted(rule.target_variants)),
            )
            previous = self._fragments.get(key)
            if previous is not None and self._signatures.get(key) == signature:
                self.stats.fragment_reuses += 1
                fragment = previous
            else:
                fragment = encode_rule_fragment(rule)
                self.stats.value_encodings += 1
            next_fragments[key] = fragment
            next_signatures[key] = signature
        self._fragments = next_fragments
        self._signatures = next_signatures
        payload = join_fragments(next_fragments)
        if len(payload) > MAX_CONTENT_BYTES:
            raise SnapshotDecodeError(
                f"规范规则内容超过 {MAX_CONTENT_BYTES} 字节上限，拒绝发布快照"
            )
        self.stats.full_encodings += 1
        self.stats.content_hashes += 1
        return EncodedRuleSet(
            fragments=dict(next_fragments),
            payload=payload,
            digest=content_digest(payload),
            content_checked=True,
        )

    def update_rules(self, changed: Sequence[GlossaryRule]) -> EncodedRuleSet:
        """Update proven changed values; preserve full canonical bytes and content SHA."""
        for rule in changed:
            key = rule_key(rule)
            self._fragments[key] = encode_rule_fragment(rule)
            self.stats.value_encodings += 1
        self._wire_payload = ""
        self._signatures.clear()
        payload = join_fragments(self._fragments)
        if len(payload) > MAX_CONTENT_BYTES:
            raise SnapshotDecodeError("规范规则内容超过上限")
        self.stats.full_encodings += 1
        self.stats.content_hashes += 1
        return EncodedRuleSet(dict(self._fragments), payload, content_digest(payload), True)

    def encode_json(self, payload: str) -> EncodedRuleSet:
        """Reuse proven unchanged wire ranges; parse/validate only whole changed entries.

        Prefix/suffix equality is byte-content evidence, not a revision-key shortcut.
        Key/order/count changes fall back to the full validated decoder. Content SHA
        is still computed for every changed execution set.
        """
        fragments = dict(self._fragments)
        patched = False
        previous = self._wire_payload
        if previous and self._wire_starts:
            quick = -1
            for candidate in (
                (getattr(self, "_wire_last", -1) + 1) % len(self._wire_starts),
                getattr(self, "_wire_last", 0),
            ):
                if not 0 <= candidate < len(self._wire_starts):
                    continue
                begin, end = self._wire_starts[candidate], self._wire_ends[candidate]
                if payload.startswith(previous[:begin]) and payload.endswith(previous[end:]):
                    quick = candidate
                    break
            if quick >= 0:
                first = last = quick
                prefix = self._wire_starts[first]
            else:
                low, high = 0, min(len(previous), len(payload))
                while low < high:
                    middle = (low + high + 1) // 2
                    if previous[:middle] == payload[:middle]:
                        low = middle
                    else:
                        high = middle - 1
                prefix = low
                low, high = 0, min(len(previous), len(payload)) - prefix
                while low < high:
                    middle = (low + high + 1) // 2
                    if previous[-middle:] == payload[-middle:]:
                        low = middle
                    else:
                        high = middle - 1
                suffix = low
                first = max(0, bisect_right(self._wire_starts, prefix) - 1)
                last = min(
                    len(self._wire_ends) - 1, bisect_left(self._wire_ends, len(previous) - suffix)
                )
            shift = len(payload) - len(previous)
            if first <= last:
                begin = self._wire_starts[first]
                end = self._wire_ends[last] + shift
                try:
                    if (
                        payload[:begin] != previous[:begin]
                        or payload[end:] != previous[self._wire_ends[last] :]
                    ):
                        raise ValueError("变化超出完整规则条目边界")
                    changed = json.loads("[" + payload[begin:end] + "]")
                    if len(changed) == last - first + 1:
                        parsed = [GlossaryRule.from_mapping(item) for item in changed]
                        if [rule_key(r) for r in parsed] == self._wire_keys[first : last + 1]:
                            for rule in parsed:
                                key = rule_key(rule)
                                fragments[key] = encode_rule_fragment(rule)
                                self.stats.value_encodings += 1
                            starts = self._wire_starts[:first]
                            ends = self._wire_ends[:first]
                            decoder = json.JSONDecoder()
                            position = begin
                            for _ in changed:
                                while payload[position].isspace():
                                    position += 1
                                starts.append(position)
                                _, position = decoder.raw_decode(payload, position)
                                ends.append(position)
                                while position < len(payload) and payload[position].isspace():
                                    position += 1
                                if position < len(payload) and payload[position] == ",":
                                    position += 1
                            starts.extend(x + shift for x in self._wire_starts[last + 1 :])
                            ends.extend(x + shift for x in self._wire_ends[last + 1 :])
                            self._wire_starts, self._wire_ends = starts, ends
                            self.stats.fragment_reuses += len(fragments) - len(changed)
                            self._wire_last = first
                            patched = True
                except (ValueError, TypeError, KeyError, IndexError):
                    patched = False
        if not patched:
            raw = json.loads(payload)
            if not isinstance(raw, list):
                raise ValueError("规则负载必须是数组")
            fragments = {}
            keys = []
            starts = []
            ends = []
            decoder = json.JSONDecoder()
            position = payload.index("[") + 1
            for item in raw:
                if not isinstance(item, dict):
                    raise ValueError("规则条目必须是对象")
                rule = GlossaryRule.from_mapping(item)
                key = rule_key(rule)
                if key in fragments:
                    raise ValueError("规则键重复")
                fragments[key] = encode_rule_fragment(rule)
                self.stats.value_encodings += 1
                keys.append(key)
                while payload[position].isspace():
                    position += 1
                starts.append(position)
                _, position = decoder.raw_decode(payload, position)
                ends.append(position)
                while position < len(payload) and payload[position].isspace():
                    position += 1
                if position < len(payload) and payload[position] == ",":
                    position += 1
            self._wire_keys, self._wire_starts, self._wire_ends = keys, starts, ends
            self._wire_last = -1
        self._wire_payload = payload
        self._fragments = fragments
        self._signatures.clear()
        canonical = join_fragments(fragments)
        if len(canonical) > MAX_CONTENT_BYTES:
            raise SnapshotDecodeError("规范规则内容超过上限")
        self.stats.full_encodings += 1
        self.stats.content_hashes += 1
        return EncodedRuleSet(dict(fragments), canonical, content_digest(canonical), True)


@dataclass(frozen=True, slots=True)
class DeltaPayload:
    """``upserts`` 为 (键, 片段) 列表，``deletes`` 为被删除键。"""

    upserts: tuple[tuple[RuleKey, bytes], ...]
    deletes: tuple[RuleKey, ...]

    @property
    def empty(self) -> bool:
        return not self.upserts and not self.deletes


def _serialize_delta(delta: DeltaPayload) -> bytes:
    payload = {
        "u": [[key[0], key[1], fragment.decode("utf-8")] for key, fragment in delta.upserts],
        "d": [[key[0], key[1]] for key in delta.deletes],
    }
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def build_delta(base: Mapping[RuleKey, bytes], current: Mapping[RuleKey, bytes]) -> DeltaPayload:
    upserts: list[tuple[RuleKey, bytes]] = []
    for key, fragment in current.items():
        if base.get(key) != fragment:
            upserts.append((key, fragment))
    deletes = tuple(sorted(key for key in base if key not in current))
    return DeltaPayload(upserts=tuple(sorted(upserts, key=lambda item: item[0])), deletes=deletes)


def apply_delta(base: Mapping[RuleKey, bytes], compressed: bytes) -> dict[RuleKey, bytes]:
    try:
        raw = json.loads(zlib.decompress(compressed).decode("utf-8"))
    except (zlib.error, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotDecodeError(f"delta 负载无法解析: {exc}") from exc
    if not isinstance(raw, dict):
        raise SnapshotDecodeError("delta 负载结构无效")
    data = cast(dict[str, object], raw)
    result = dict(base)
    upserts = data.get("u", [])
    deletes = data.get("d", [])
    if not isinstance(upserts, list) or not isinstance(deletes, list):
        raise SnapshotDecodeError("delta 负载结构无效")
    for item in cast(list[object], upserts):
        if not isinstance(item, list) or len(item) != 3:
            raise SnapshotDecodeError("delta upsert 条目无效")
        source, language, fragment = cast(list[object], item)
        if not all(isinstance(part, str) for part in (source, language, fragment)):
            raise SnapshotDecodeError("delta upsert 条目无效")
        key = (str(source), str(language))
        result[key] = str(fragment).encode("utf-8")
    for item in cast(list[object], deletes):
        if not isinstance(item, list) or len(item) != 2:
            raise SnapshotDecodeError("delta delete 条目无效")
        parts = cast(list[object], item)
        if not all(isinstance(part, str) for part in parts):
            raise SnapshotDecodeError("delta delete 条目无效")
        result.pop((str(parts[0]), str(parts[1])), None)
    return result


@dataclass(frozen=True, slots=True)
class SnapshotNode:
    """一个不可变快照节点；``payload`` 为 zlib 压缩字节。"""

    digest: str
    kind: str
    payload: bytes
    base_digest: str = ""
    depth: int = 0
    codec: str = CODEC_ZLIB
    encoding_version: int = ENCODING_VERSION
    content_length: int = 0
    check_digest: str = ""

    @property
    def payload_size(self) -> int:
        return len(self.payload)

    @property
    def is_full(self) -> bool:
        return self.kind == KIND_FULL


def _compress(payload: bytes) -> bytes:
    return zlib.compress(payload, 6)


def build_snapshot_node(
    encoded: EncodedRuleSet,
    *,
    previous: SnapshotNode | None = None,
    previous_fragments: Mapping[RuleKey, bytes] | None = None,
    previous_full_size: int | None = None,
) -> SnapshotNode:
    """构造 full/delta 节点；必要时比较压缩体积后回退 full。

    ``previous`` 必须是本次运行的上一已提交节点；``previous_fragments`` 是
    该节点重建后的片段（用于计算最小 delta）。
    """
    digest = encoded.digest
    if previous is not None and previous.digest == digest:
        return previous
    check = (
        encoded.digest if encoded.content_checked else hashlib.sha256(encoded.payload).hexdigest()
    )
    if previous is None or previous.depth >= MAX_DELTA_DEPTH or previous_fragments is None:
        return SnapshotNode(
            digest=digest,
            kind=KIND_FULL,
            payload=_compress(encoded.payload),
            depth=0,
            content_length=len(encoded.payload),
            check_digest=check,
        )
    delta = build_delta(previous_fragments, encoded.fragments)
    changed_bytes = sum(len(fragment) for _, fragment in delta.upserts) + sum(
        len(previous_fragments.get(key, b"")) for key in delta.deletes
    )
    compressed_delta = _compress(_serialize_delta(delta))
    large_patch = changed_bytes >= len(encoded.payload) * LARGE_PATCH_RATIO
    exceeds_previous_full = (
        previous_full_size is not None and len(compressed_delta) >= previous_full_size
    )
    if large_patch or exceeds_previous_full:
        compressed_full = _compress(encoded.payload)
        if len(compressed_full) <= len(compressed_delta):
            return SnapshotNode(
                digest=digest,
                kind=KIND_FULL,
                payload=compressed_full,
                depth=0,
                content_length=len(encoded.payload),
                check_digest=check,
            )
    return SnapshotNode(
        digest=digest,
        kind=KIND_DELTA,
        payload=compressed_delta,
        base_digest=previous.digest,
        depth=previous.depth + 1,
        content_length=len(encoded.payload),
        check_digest=check,
    )


def decompress_content(node: SnapshotNode) -> bytes:
    """解压 full 节点内容并校验完整性摘要。"""
    try:
        payload = zlib.decompress(node.payload)
    except zlib.error as exc:
        raise SnapshotDecodeError(f"快照 {node.digest[:12]} 解压失败: {exc}") from exc
    if node.check_digest and hashlib.sha256(payload).hexdigest() != node.check_digest:
        raise SnapshotDecodeError(f"快照 {node.digest[:12]} 完整性校验失败")
    return payload


def restore_fragments(
    head_digest: str,
    resolver: object,
    *,
    max_nodes: int = MAX_CHAIN_NODES,
    max_content_bytes: int = MAX_CONTENT_BYTES,
) -> tuple[dict[RuleKey, bytes], int]:
    """从任意 head 有界重建规范片段；返回 ``(fragments, nodes_read)``。

    ``resolver`` 需提供 ``resolve_node(digest) -> SnapshotNode | None``。
    分支不会无限重放：超过节点数或内容上限即报恢复错误。
    """
    load = getattr(resolver, "resolve_node", None)
    if not callable(load):
        raise SnapshotDecodeError("resolver 缺少 resolve_node")
    chain: list[SnapshotNode] = []
    seen: set[str] = set()
    current = head_digest
    while current:
        if current in seen:
            raise SnapshotDecodeError("快照依赖出现循环")
        if len(chain) >= max_nodes:
            raise SnapshotDecodeError("快照依赖超过最大节点数")
        seen.add(current)
        node = cast("SnapshotNode | None", load(current))
        if node is None:
            raise SnapshotDecodeError(f"缺少快照节点 {current[:12]}")
        chain.append(node)
        if node.is_full:
            break
        current = node.base_digest
    if not chain or not chain[-1].is_full:
        raise SnapshotDecodeError("快照链缺少 full 检查点")
    fragments: dict[RuleKey, bytes] = {}
    nodes_read = 0
    for node in reversed(chain):
        nodes_read += 1
        if node.content_length > max_content_bytes:
            raise SnapshotDecodeError("快照内容超过上限")
        if node.is_full:
            fragments = decode_full_payload(decompress_content(node))
        else:
            fragments = apply_delta(fragments, node.payload)
        validated = join_fragments(fragments)
        if len(validated) != node.content_length or content_digest(validated) != node.digest:
            raise SnapshotDecodeError("历史依赖节点摘要不符")
    payload = join_fragments(fragments)
    if len(payload) > max_content_bytes:
        raise SnapshotDecodeError("重建内容超过上限")
    if content_digest(payload) != head_digest:
        raise SnapshotDecodeError("重建内容与快照摘要不符")
    return fragments, nodes_read


def decode_full_payload(payload: bytes) -> dict[RuleKey, bytes]:
    """把完整规范 JSON 数组还原为片段映射。"""
    try:
        raw = json.loads(payload.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SnapshotDecodeError(f"规范负载无法解析: {exc}") from exc
    if not isinstance(raw, list):
        raise SnapshotDecodeError("规范负载必须是数组")
    fragments: dict[RuleKey, bytes] = {}
    for item in cast(list[object], raw):
        if not isinstance(item, dict):
            raise SnapshotDecodeError("规则条目必须是对象")
        try:
            key, fragment = _fragment_from_mapping(cast(Mapping[str, object], item))
        except ValueError as exc:
            raise SnapshotDecodeError(f"规则条目不合法: {exc}") from exc
        if key in fragments:
            raise SnapshotDecodeError("规则键重复")
        fragments[key] = fragment
    return fragments


def fragments_to_rules(fragments: Mapping[RuleKey, bytes]) -> tuple[GlossaryRule, ...]:
    """把片段映射还原为领域规则（顺序稳定，变体已排序）。"""
    rules: list[GlossaryRule] = []
    for key in sorted(fragments):
        try:
            data = json.loads(fragments[key].decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise SnapshotDecodeError(f"规则片段无法解析: {exc}") from exc
        if not isinstance(data, dict):
            raise SnapshotDecodeError("规则片段必须是对象")
        rules.append(GlossaryRule.from_mapping(cast(Mapping[str, object], data)))
    return tuple(rules)


@dataclass
class SnapshotRevisionCache:
    """按实际注入集合定位的有界缓存；不是第二个规则权威。"""

    max_entries: int = MAX_CACHE_ENTRIES
    max_bytes: int = MAX_CACHE_BYTES
    _items: OrderedDict[str, EncodedRuleSet] = field(default_factory=OrderedDict)
    hits: int = 0
    misses: int = 0

    def get(self, key: str) -> EncodedRuleSet | None:
        value = self._items.get(key)
        if value is None:
            self.misses += 1
            return None
        self._items.move_to_end(key)
        self.hits += 1
        return value

    def put(self, key: str, value: EncodedRuleSet) -> None:
        self._items[key] = value
        self._items.move_to_end(key)
        while len(self._items) > self.max_entries or self._total_bytes() > self.max_bytes:
            if len(self._items) <= 1:
                break
            self._items.popitem(last=False)

    def _total_bytes(self) -> int:
        return sum(item.size_bytes for item in self._items.values())

    def clear(self) -> None:
        self._items.clear()


__all__ = [
    "CODEC_ZLIB",
    "ENCODING_VERSION",
    "KIND_DELTA",
    "KIND_FULL",
    "LARGE_PATCH_RATIO",
    "MAX_CACHE_BYTES",
    "MAX_CACHE_ENTRIES",
    "MAX_CHAIN_NODES",
    "MAX_CONTENT_BYTES",
    "MAX_DELTA_DEPTH",
    "CanonicalRuleEncoder",
    "DeltaPayload",
    "EncodedRuleSet",
    "EncodingStats",
    "RuleKey",
    "SnapshotDecodeError",
    "SnapshotNode",
    "SnapshotRevisionCache",
    "apply_delta",
    "build_delta",
    "build_snapshot_node",
    "content_digest",
    "decode_full_payload",
    "decompress_content",
    "encode_rule_fragment",
    "fragments_to_rules",
    "join_fragments",
    "restore_fragments",
    "rule_key",
]
