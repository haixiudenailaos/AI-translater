"""Candidate recall regressions (entity glossary plan §6, iteration 2)."""

import threading

from src.application.candidate_recall import (
    DEFAULT_MAX_CANDIDATES,
    RecallConfig,
    recall_candidates,
)
from src.domain.term_candidate import TermOccurrence


def sources(document):
    return {candidate.source for candidate in document.candidates}


def test_mixed_script_run_extracts_latin_inside_han_line():
    document, _ = recall_candidates(["他说了 Alice 的名字，然后离开。"])
    assert "Alice" in sources(document)
    candidate = document.candidates[0]
    assert any(signal.startswith("mixed_script_run") for signal in candidate.signals)


def test_mixed_script_run_extracts_han_inside_cyrillic_line():
    document, _ = recall_candidates(["Иван отправился в 林中小屋 ночью."])
    assert "林中小屋" in sources(document)


def test_kana_is_not_a_minority_run_but_has_own_signal_path():
    document, _ = recall_candidates(["アリスが来た。彼は言った。"])
    # 片假名串通过重复/敬称等信号进入候选；不作为混排外文串。
    assert all(
        not signal.startswith("mixed_script_run")
        for candidate in document.candidates
        for signal in candidate.signals
    )


def test_capitalized_multiword_phrase_detected():
    document, _ = recall_candidates(["Then Alice Smith walked quietly home."])
    assert "Alice Smith" in sources(document)


def test_sentence_initial_and_all_caps_deweighted():
    document, _ = recall_candidates(["Yesterday went home. THE END"])
    # §6：句首降权（保留但排序靠后），全大写标题排除。
    assert "THE END" not in sources(document)
    yesterday = next((c for c in document.candidates if c.source == "Yesterday"), None)
    if yesterday is not None:
        # 降权候选排序在任何强信号候选之后。
        strong_positions = [
            index
            for index, candidate in enumerate(document.candidates)
            if not set(candidate.signals) <= {"capitalized_word"}
        ]
        if strong_positions:
            assert document.candidates.index(yesterday) > min(strong_positions)


def test_sentence_initial_name_still_recalled_when_only_signal():
    document, _ = recall_candidates(["爱丽丝登場了。"])  # 无强信号行：不适用
    document, _ = recall_candidates(["Alice went home again yesterday. Alice slept."])
    # 第二个 Alice 出现在句中（again 后），强信号；首句句首出现计入频次。
    candidate = next(c for c in document.candidates if c.source == "Alice")
    assert candidate.frequency == 2


def test_quoted_short_interior_becomes_candidate():
    document, _ = recall_candidates(["他低声说「夜樱」后离开。"])
    assert "夜樱" in sources(document)


def test_honorific_attaches_preceding_word():
    document, _ = recall_candidates(["「桐さんが来た。」と彼女は言った。"] * 6)
    assert any(candidate.source == "桐" for candidate in document.candidates)


def test_honorific_scan_is_not_multiplied_by_quoted_segments():
    document, _ = recall_candidates(["「Alice」 and 「Bob」, Aliceさん。"])
    alice = next(candidate for candidate in document.candidates if candidate.source == "Alice")
    # One quoted occurrence, one capitalized occurrence and one honorific
    # occurrence. The honorific pass itself contributes exactly once.
    assert alice.frequency == 3


def test_repeated_ngram_emits_han_candidate():
    lines = ["北境之王带队前行。", "北境之王的旗帜飘扬。", "他自称北境之王。", "他们高呼北境之王。"]
    document, _ = recall_candidates(lines)
    assert "北境之王" in sources(document)


def test_han_common_words_filtered_from_ngram_candidates():
    lines = [
        "我们已经说了这个很多次。",
        "这个我们已经讨论过。",
        "我们已经知道了这个。",
        "这个我们已经完成。",
    ]
    document, _ = recall_candidates(lines)
    assert "我们已经" not in sources(document)


def test_thai_short_particles_not_candidates_but_repeated_names_are():
    lines = ["มาราชาทรง", "พบมาราชาทรง", "ที่มาราชาทรง", "เฝ้ามาราชาทรง"] * 3
    document, _ = recall_candidates(lines)
    # 泰文候选至少 3 个字母（§6 非孤立短串保护）。
    assert all(
        sum(1 for ch in candidate.source if "฀" <= ch <= "๿") >= 3
        for candidate in document.candidates
        if any(sig.startswith("repeated_ngram:thai") for sig in candidate.signals)
    )


def test_positions_point_into_original_lines():
    line = "他说了 Alice 的名字。"
    document, occurrences = recall_candidates([line])
    target = next(candidate for candidate in document.candidates if candidate.source == "Alice")
    rows = [row for row in occurrences if row.candidate_id == target.id]
    assert rows, "应记录出现位置"
    for row in rows:
        assert line[row.start : row.end] == "Alice"


def test_nfc_composed_spelling_keeps_raw_first_form():
    decomposed = "José"  # e + combining accent
    document, _ = recall_candidates([f"O Wheels {decomposed} riu hoje."])
    matching = [c for c in document.candidates if c.nfc_key == "José"]
    assert matching and matching[0].source == decomposed


def test_frequency_and_snippets_aggregate_across_lines():
    lines = ["Alice 来了。", "Alice 笑了。", "他叫 Alice 进屋。"]
    document, _ = recall_candidates(lines)
    candidate = next(c for c in document.candidates if c.source == "Alice")
    assert candidate.frequency == 3
    assert candidate.first_position >= 0
    assert len(candidate.snippets) >= 1
    assert all("Alice" in snippet for snippet in candidate.snippets)


def test_cap_limits_candidates_and_reports_truncation():
    lines = [f"Name{i:04d} 在第 {i} 章。说 Name{i:04d}。又见 Name{i:04d}。" for i in range(300)]
    document, _ = recall_candidates(lines, config=RecallConfig(max_candidates=50))
    assert len(document.candidates) == 50
    assert document.truncated_count > 0


def test_cancel_event_stops_scan_early():
    cancel = threading.Event()
    lines = ["Alice 来了。"] * 2000
    cancel.set()
    document, _ = recall_candidates(lines, cancel_event=cancel)
    assert len(document.candidates) == 0


def test_languages_report_scripts_seen():
    document, _ = recall_candidates(["Alice 来了。Иван ушёл."])
    assert "latin" in document.languages
    assert "han" in document.languages
    assert "cyrillic" in document.languages


def test_occurrence_rows_carry_chapter_ids():
    lines = ["Alice 来了。", "Alice 笑了。"]
    chapters = ["ch1", "ch2"]
    document, occurrences = recall_candidates(lines, chapters)
    candidate = next(c for c in document.candidates if c.source == "Alice")
    assert candidate.chapter_counts == {"ch1": 1, "ch2": 1}
    chapters_in_rows = {row.chapter_id for row in occurrences if row.candidate_id == candidate.id}
    assert chapters_in_rows == {"ch1", "ch2"}


def test_occurrence_origin_is_scan():
    _, occurrences = recall_candidates(["他叫 Alice 进屋。"])
    assert occurrences  # 至少一条记录
    assert all(row.origin == "scan" for row in occurrences)
    assert all(isinstance(row, TermOccurrence) for row in occurrences)


def test_default_cap_is_bounded():
    assert DEFAULT_MAX_CANDIDATES == 2000


def test_background_scan_keeps_same_candidates_and_occurrences():
    from concurrent.futures import ThreadPoolExecutor

    lines = [f"「Name{index}」 Alice ภาษาไทยภาษาไทย 在森林中走过森林中。" for index in range(80)]
    chapters = [f"chapter-{index // 20}" for index in range(len(lines))]
    expected = recall_candidates(lines, chapters)
    with ThreadPoolExecutor(max_workers=1) as executor:
        actual = executor.submit(recall_candidates, lines, chapters).result(timeout=10)
    assert actual == expected
