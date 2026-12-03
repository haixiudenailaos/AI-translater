"""Language-scoped glossary rules shared by configuration and quality review."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import Enum
from typing import TypeGuard, cast
from unicodedata import normalize


class TargetMatchMode(str, Enum):
    AUTO = "auto"
    CONTINUOUS = "continuous"
    WORD = "word"
    INFLECTED = "inflected"


_LANGUAGE_ALIASES = {
    "中文": "zh",
    "chinese": "zh",
    "简体中文": "zh-hans",
    "繁体中文": "zh-hant",
    "繁體中文": "zh-hant",
    "zh-cn": "zh-hans",
    "zh-tw": "zh-hant",
    "英文": "en",
    "英语": "en",
    "english": "en",
    "日文": "ja",
    "日语": "ja",
    "japanese": "ja",
    "韩文": "ko",
    "韩语": "ko",
    "korean": "ko",
    "法文": "fr",
    "法语": "fr",
    "french": "fr",
    "德文": "de",
    "德语": "de",
    "german": "de",
    "西班牙文": "es",
    "西班牙语": "es",
    "spanish": "es",
    "俄文": "ru",
    "俄语": "ru",
    "russian": "ru",
    "芬兰文": "fi",
    "芬兰语": "fi",
    "finnish": "fi",
    "土耳其文": "tr",
    "土耳其语": "tr",
    "turkish": "tr",
    "阿拉伯文": "ar",
    "阿拉伯语": "ar",
    "arabic": "ar",
    "印地文": "hi",
    "印地语": "hi",
    "hindi": "hi",
    "泰文": "th",
    "泰语": "th",
    "thai": "th",
    "缅甸语": "my",
    "burmese": "my",
    "高棉语": "km",
    "khmer": "km",
    "老挝语": "lo",
    "lao": "lo",
}


def normalize_target_language(value: str) -> str:
    key = normalize("NFC", value.strip()).casefold().replace("_", "-")
    return _LANGUAGE_ALIASES.get(key, key)


def _mapping(value: object) -> TypeGuard[Mapping[str, object]]:
    return isinstance(value, Mapping) and all(
        isinstance(key, str) for key in cast(Mapping[object, object], value)
    )


def _strings(value: object) -> TypeGuard[list[str]]:
    return isinstance(value, list) and all(
        isinstance(item, str) for item in cast(list[object], value)
    )


@dataclass(frozen=True)
class GlossaryRule:
    source: str
    target: str
    target_language: str = ""
    target_match_mode: TargetMatchMode = TargetMatchMode.AUTO
    target_variants: tuple[str, ...] = ()

    @property
    def key(self) -> tuple[str, str]:
        return normalize("NFC", self.source), normalize_target_language(self.target_language)

    @classmethod
    def from_mapping(
        cls, data: Mapping[str, object], *, default_target_language: str = ""
    ) -> "GlossaryRule":
        source, target = data.get("source"), data.get("target")
        language = data.get("target_language", default_target_language)
        mode = data.get("target_match_mode", "auto")
        variants = data.get("target_variants", [])
        if not isinstance(source, str) or not source.strip():
            raise ValueError("原文术语不能为空")
        if not isinstance(target, str) or not target.strip():
            raise ValueError("译文术语不能为空")
        if not isinstance(language, str) or not language.strip():
            raise ValueError("术语必须指定目标语言")
        if not isinstance(mode, str):
            raise ValueError("目标匹配方式无效")
        if not _strings(variants) or not all(item.strip() for item in variants):
            raise ValueError("允许译法必须是非空字符串列表")
        return cls(
            source.strip(),
            target.strip(),
            normalize_target_language(language),
            TargetMatchMode(mode),
            tuple(item.strip() for item in variants),
        )


def normalize_glossary_payload(
    data: Mapping[str, object],
    *,
    default_target_language: str,
    deduplicate_legacy: bool = False,
    migration_warnings: list[str] | None = None,
) -> dict[str, object]:
    """Bind legacy terms once; only explicit legacy loading may deduplicate."""
    raw_terms = data.get("terms", [])
    if not isinstance(raw_terms, list):
        raise ValueError("术语列表格式无效")
    if "categories" in data and not _strings(data["categories"]):
        raise ValueError("术语分类必须是字符串列表")
    fallback = data.get(
        "legacy_target_language", data.get("target_language", default_target_language)
    )
    if not isinstance(fallback, str):
        raise ValueError("旧术语的目标语言无效")
    terms: list[dict[str, object]] = []
    keys: dict[tuple[str, str], int] = {}
    allow_duplicates = deduplicate_legacy and data.get("schema_version", 1) in (None, 1)
    duplicate_count = 0
    for raw in cast(list[object], raw_terms):
        if not _mapping(raw):
            raise ValueError("术语条目格式无效")
        if "category" in raw and not isinstance(raw["category"], str):
            raise ValueError("术语分类必须是字符串")
        rule = GlossaryRule.from_mapping(raw, default_target_language=fallback)
        if rule.key in keys and not allow_duplicates:
            raise ValueError(f"同一目标语言存在重复原文术语：{rule.source}")
        term = dict(raw)
        term.update(
            source=rule.source,
            target=rule.target,
            target_language=rule.target_language,
            target_match_mode=rule.target_match_mode.value,
            target_variants=list(rule.target_variants),
        )
        if rule.key in keys:
            terms[keys[rule.key]] = term
            duplicate_count += 1
        else:
            keys[rule.key] = len(terms)
            terms.append(term)
    result = dict(data)
    result.update(
        schema_version=2, terms=terms, legacy_target_language=normalize_target_language(fallback)
    )
    if duplicate_count and migration_warnings is not None:
        migration_warnings.append(
            f"旧术语库已合并 {duplicate_count} 条重复记录，按原文和目标语言保留最后一条；原文件已备份。"
        )
    return result


def select_glossary_rules(
    rules: Iterable[GlossaryRule], target_language: str
) -> tuple[GlossaryRule, ...]:
    """Inherit parent-language bindings per source; never inherit siblings.

    zh-hans may use zh, but zh and zh-hant cannot inherit zh-hans.
    A more specific binding replaces only the same canonical source alias.
    Unscoped rules remain compatible with callers supplying legacy pairs.
    """
    language = normalize_target_language(target_language)
    parts = language.split("-") if language else []
    chain = ["-".join(parts[:end]) for end in range(len(parts), 0, -1)]
    ranks = {item: rank for rank, item in enumerate((*chain, ""))}
    eligible = tuple(rule for rule in rules if rule.key[1] in ranks)
    best: dict[str, int] = {}
    for rule in eligible:
        source, rule_language = rule.key
        best[source] = min(best.get(source, len(ranks)), ranks[rule_language])
    return tuple(rule for rule in eligible if ranks[rule.key[1]] == best[rule.key[0]])


def glossary_language_notice(rules: Iterable[GlossaryRule], target_language: str) -> str:
    """Explain actual inherited bindings without changing their stored language."""
    language = normalize_target_language(target_language)
    inherited: dict[str, int] = {}
    for rule in select_glossary_rules(rules, language):
        parent = rule.key[1]
        if parent and parent != language:
            inherited[parent] = inherited.get(parent, 0) + 1
    labels = {"zh": "通用中文（zh）", "en": "通用英语（en）"}
    return "；".join(
        f"使用{labels.get(parent, '上级语言 ' + parent)}规则 {count} 条"
        for parent, count in sorted(inherited.items())
    )
