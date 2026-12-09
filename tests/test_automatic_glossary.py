import json
import threading
from dataclasses import replace

import pytest

from src.application.automatic_glossary import (
    GeneratedGlossary,
    GeneratedTerm,
    generate_glossary,
    language_sample,
    merge_generated_glossary,
    parse_terms,
    source_batches,
)
from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument


def response(source="アリス", target="Alice", language="en", source_language="ja"):
    return json.dumps(
        {
            "source_language": source_language,
            "target_language": language,
            "terms": [{"source": source, "target": target, "category": "person"}],
        }
    )


@pytest.mark.parametrize(
    "setting,code,target",
    [
        ("英语", "en", "Alice"),
        ("俄语", "ru", "Алиса"),
        ("简体中文", "zh-hans", "爱丽丝"),
        ("泰语", "th", "อลิซ"),
    ],
)
def test_ai_detects_original_language_and_translates_to_configured_language(setting, code, target):
    calls = []

    def request(prompt, system):
        payload = json.loads(prompt)
        calls.append((payload, system))
        if "original_samples" in payload:
            return '{"source_language":"ja"}'
        assert payload["source_language"] == "ja"
        assert payload["target_language"] == code
        assert payload["original_lines"] == ["アリスは王都に着いた。"]
        assert "逐字" in system
        assert code in system
        return response(target=target, language=code)

    result = generate_glossary(["アリスは王都に着いた。"], setting, request=request)
    assert result.source_language == "ja"
    assert result.target_language == code
    assert result.terms[0].source == "アリス"
    assert result.terms[0].target == target
    assert len(calls) == 2


def test_language_samples_span_entire_book_instead_of_preface_only():
    lines = ["English preface"] + [f"日本語の本文 {index}" for index in range(1000)]
    sample = language_sample(lines)
    assert sample[0] == "English preface"
    assert sample[-1] == "日本語の本文 999"
    assert len(sample) == 24
    assert len(source_batches(["あ" * 20000])) > 1
    assert all(sum(len(line) + 1 for line in batch) <= 6000 for batch in source_batches(lines))


@pytest.mark.parametrize(
    "invalid",
    [
        response(language="zh"),
        response(source_language="en"),
        response(target=""),
        response(source=""),
        '{"terms":[]}',
        "```json\n{}\n```",
        response().replace('"person"', '"invalid"'),
    ],
)
def test_wrong_language_and_invalid_schema_are_rejected(invalid):
    with pytest.raises(ValueError):
        parse_terms(invalid, ["アリスは王都に着いた。"], "ja", "en")


def test_invented_term_is_skipped_without_discarding_valid_terms():
    payload = json.dumps(
        {
            "source_language": "ja",
            "target_language": "en",
            "terms": [
                {"source": "Alice", "target": "Alice", "category": "person"},
                {"source": "アリス", "target": "Alice", "category": "person"},
            ],
        }
    )
    terms = parse_terms(payload, ["アリスは王都に着いた。"], "ja", "en")
    assert tuple((term.source, term.target) for term in terms) == (("アリス", "Alice"),)


@pytest.mark.parametrize(
    "invalid",
    [
        None,
        "not an object",
        {},
        {"source": "王都", "target": "", "category": "place"},
        {"source": "王都", "target": "Capital", "category": "invalid"},
        {"source": "アリス", "target": "Conflicting Alice", "category": "person"},
    ],
)
def test_malformed_item_does_not_discard_valid_items_or_earlier_batches(invalid, caplog):
    calls = 0

    def request(prompt, system):
        nonlocal calls
        payload = json.loads(prompt)
        if "original_samples" in payload:
            return '{"source_language":"ja"}'
        calls += 1
        if calls == 1:
            return response(source="王都", target="Capital")
        return json.dumps(
            {
                "source_language": "ja",
                "target_language": "en",
                "terms": [
                    {"source": "アリス", "target": "Alice", "category": "person"},
                    invalid,
                ],
            }
        )

    generated = generate_glossary(
        ["王都" + "あ" * 5990, "アリスは王都に着いた。"], "en", request=request
    )
    assert calls == 2
    assert [(term.source, term.target) for term in generated.terms] == [
        ("王都", "Capital"),
        ("アリス", "Alice"),
    ]
    assert "忽略 AI" in caplog.text


def test_existing_names_are_not_overwritten_and_batches_use_same_detected_language():
    payloads = []

    def request(prompt, system):
        payload = json.loads(prompt)
        payloads.append(payload)
        if "original_samples" in payload:
            return '{"source_language":"ja"}'
        assert payload["source_language"] == "ja"
        return response(target="Different")

    result = generate_glossary(
        ["アリス" + "あ" * 5990, "アリスは帰った。"],
        "en",
        request=request,
        existing=[("アリス", "Alice")],
    )
    assert not result.terms
    assert len(payloads) == 3
    assert payloads[-1]["existing_terms"] == [{"source": "アリス", "target": "Alice"}]


def test_cancel_during_request_stops_next_batch_and_never_returns_publishable_results():
    cancel = threading.Event()
    calls = []

    def request(prompt, system):
        calls.append(prompt)
        cancel.set()
        return '{"source_language":"ja"}'

    with pytest.raises(InterruptedError):
        generate_glossary(["アリス"], "en", request=request, cancel=cancel)
    assert len(calls) == 1


def test_merge_preserves_human_translations_and_keeps_languages_separate():
    document = BookGlossaryDocument(
        book_id="book",
        entities=(
            BookEntity(
                id="alice",
                label="アリス",
                source_language="ja",
                rules=(
                    BookAliasRule("アリス", "爱丽丝", "zh"),
                    BookAliasRule("アリス", "User Alice", "en"),
                ),
                note="human note",
            ),
        ),
    )
    result = GeneratedGlossary(
        "ja",
        "en",
        (
            GeneratedTerm("アリス", "AI Alice", "person"),
            GeneratedTerm("王都", "Royal Capital", "place"),
        ),
    )
    updated = merge_generated_glossary(document, result)
    assert updated.entities[0] == document.entities[0]
    assert updated.entities[1].source_language == "ja"
    assert updated.entities[1].rules[0].target_language == "en"
    assert updated.entities[1].rules[0].confirmed
    assert updated.entities[1].rules[0].origin == "ai_generated"
    russian = merge_generated_glossary(
        updated,
        replace(result, target_language="ru", terms=(GeneratedTerm("アリス", "Алиса", "person"),)),
    )
    assert [r.target_language for r in russian.entities[0].rules] == ["zh", "en", "ru"]
    assert russian.entities[0].note == "human note"
    assert russian.entities[0].execution_revision == updated.entities[0].execution_revision + 1


@pytest.mark.parametrize("original", [[], ["", "   "]])
def test_no_requests_without_original_text(original):
    def request(*args):
        pytest.fail("No request may be sent without original text")

    with pytest.raises(ValueError, match="原文"):
        generate_glossary(original, "en", request=request)


def test_completed_scan_is_saved_even_without_terms_and_keeps_other_languages():
    document = BookGlossaryDocument(book_id="book", automatic_glossary_scans=(("en", "old"),))
    updated = merge_generated_glossary(
        document, GeneratedGlossary("ja", "ru", ()), source_fingerprint="new"
    )
    restored = BookGlossaryDocument.from_dict(updated.to_dict())
    assert dict(restored.automatic_glossary_scans) == {"en": "old", "ru": "new"}
    assert restored.execution_digest() == document.execution_digest()
    assert restored.with_entities(()).automatic_glossary_scans == restored.automatic_glossary_scans
