"""Terminology matching and ruby compatibility regressions."""

import pytest
from bs4 import BeautifulSoup

from src.application.glossary_matching import (
    GlossaryMatcher,
    TargetMatchState,
    contains_target,
    match_target,
    requires_segmentation,
)
from src.application.quality_review import QualityIssueType, inspect_quality
from src.domain.project import TranslationProject
from src.infrastructure.ruby_evidence import extract_ruby_evidence
from src.infrastructure.segment_extractor import (
    compute_source_checksum,
    extract_segments_from_document,
)


def misses(source, target, rules, ignored=()):
    project = TranslationProject("test", "book.epub", "sha", "epub", "", [source], [target])
    return [
        issue
        for issue in inspect_quality(
            project, glossary_terms=rules, ignored_issue_ids=ignored
        ).issues
        if issue.issue_type is QualityIssueType.GLOSSARY_MISS
    ]


@pytest.mark.parametrize("source", ["森林へ向かう。", "桐の花が咲く。", "桐谷が言う。"])
def test_single_kanji_does_not_match_inside_ordinary_words(source):
    assert not misses(source, "走向森林，花开了。", [("森", "阿森"), ("桐", "小桐")])


@pytest.mark.parametrize("source", ["桐さんが言った。", "「桐」", "桐先輩が来る。"])
def test_single_kanji_checked_with_honorific_or_isolation(source):
    assert len(misses(source, "有人说话了。", [("桐", "小桐")])) == 1


def test_longest_name_suppresses_shorter_alias():
    rules = [("桐", "小桐"), ("桐谷", "桐谷"), ("桐谷和人", "桐谷和人")]
    assert not misses("桐谷和人が来た。", "桐谷和人来了。", rules)
    assert len(misses("桐谷和人が来た。", "那个人来了。", rules)) == 1


def test_latin_source_and_target_do_not_match_inside_words():
    assert not misses("A Malice story.", "恶意的故事。", [("Alice", "爱丽丝")])
    assert len(misses("アリスが来る。", "Malice arrived.", [("アリス", "Alice")])) == 1


@pytest.mark.parametrize(
    ("term", "sentence", "embedded"),
    [
        ("Alice", "Alice arrived.", "MaliceAlice"),
        ("José", "José llegó.", "Joséson"),
        ("Éva", "Éva arrive.", "PréÉva"),
        ("Ира", "Ира пришла.", "Ирак"),
        ("Άρης", "Ο Άρης ήρθε.", "Άρηςος"),
        ("علي", "وصل علي اليوم.", "علياء"),
        ("דן", "דן הגיע.", "דנה"),
        ("राम", "राम आया।", "आराम"),
        ("राम", "राम आया।", "रामा"),
        ("Alice", "Alice arrived.", "éAlice"),
        ("علي", "علي", "علي\u200dا"),
    ],
)
def test_unicode_word_edges_apply_to_source_and_target(term, sentence, embedded):
    assert list(GlossaryMatcher([term]).find(sentence)) == [term]
    assert contains_target(sentence, term)
    assert not list(GlossaryMatcher([term]).find(embedded))
    assert not contains_target(embedded, term)
    assert len(misses(sentence, "某人来了。", [(term, "指定译名")])) == 1


@pytest.mark.parametrize(
    ("term", "sentence"),
    [
        ("张三", "张三走进房间。"),
        ("김민수", "김민수는 도착했다."),
        ("สมชาย", "สมชายเดินเข้ามา"),
        ("アリス", "アリスが来た。"),
        ("Alice", "张三和Alice说话。"),
        ("张三", "Alice和张三说话。"),
    ],
)
def test_continuous_and_mixed_scripts_use_literal_fallback(term, sentence):
    assert list(GlossaryMatcher([term]).find(sentence)) == [term]
    if requires_segmentation(term):
        assert match_target(sentence, term).state is TargetMatchState.POSSIBLE
        assert not contains_target(sentence, term)
    else:
        assert contains_target(sentence, term)


def test_canonical_unicode_matching_preserves_configured_spelling_and_source():
    term = "Jose\u0301"
    source = "José est arrivé."
    assert list(GlossaryMatcher([term]).find(source)) == [term]
    assert contains_target("Jose\u0301 llegó.", "José")
    assert not misses(source, "Jose\u0301 llegó.", [(term, "José")])
    assert source == "José est arrivé."


def test_longest_multilingual_name_and_separate_short_occurrence():
    assert list(GlossaryMatcher(["张三", "张三丰"]).find("张三丰遇见张三。")) == ["张三丰", "张三"]
    assert list(GlossaryMatcher(["Ana", "Ana María"]).find("Ana María y Ana.")) == [
        "Ana María",
        "Ana",
    ]


def test_ignores_bind_to_individual_rule_and_source_target_evidence():
    rules = [("キリト", "桐人"), ("アスナ", "亚丝娜")]
    first = misses("キリトとアスナ。", "两个人。", rules)
    assert len({issue.issue_id for issue in first}) == 2
    remaining = misses("キリトとアスナ。", "两个人。", rules, [first[0].issue_id])
    assert [issue.issue_id for issue in remaining] == [first[1].issue_id]
    assert misses("キリトとアスナ。", "两个人。", [("キリト", "基里托")], [first[0].issue_id])
    assert misses("キリトが来た。", "两个人。", rules, [first[0].issue_id])
    assert misses("キリトとアスナ。", "他们来了。", rules, [first[0].issue_id])
    assert misses("キリトとアスナ。", "两个人。", rules, ["glossary_miss:0"])


def test_ruby_preserves_legacy_text_checksum_and_dom():
    soup = BeautifulSoup(
        "<p><ruby><span>一郎</span><rp>（</rp><rt>いちろう</rt><rp>）</rp></ruby>が言った。</p>",
        "html.parser",
    )
    html = str(soup)
    source = soup.p.get_text().strip()
    records, _, _ = extract_segments_from_document(soup, "ch1.xhtml", 1)
    record = records["line_000001"]
    assert record["original_text"] == source
    assert record["source_checksum"] == compute_source_checksum(source)
    assert record["ruby_evidence"] == [
        {"base": "一郎", "readings": ["いちろう"], "ambiguous": False}
    ]
    assert str(soup) == html


def test_group_ruby_keeps_uncertainty():
    soup = BeautifulSoup("<p><ruby>東京<rt>とう</rt><rt>きょう</rt></ruby></p>", "html.parser")
    assert extract_ruby_evidence(soup.p) == [
        {"base": "東京", "readings": ["とう", "きょう"], "ambiguous": True}
    ]


def test_ruby_annotation_is_not_assumed_to_be_japanese():
    soup = BeautifulSoup("<p><ruby>北京<rt>Běijīng</rt></ruby></p>", "html.parser")
    assert extract_ruby_evidence(soup.p) == [
        {"base": "北京", "readings": ["Běijīng"], "ambiguous": False}
    ]
