"""Run authentic pre-consistency readers in an isolated Python process."""

from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from src.domain.book_glossary import BookAliasRule, BookEntity, BookGlossaryDocument
from src.domain.term_candidate import CandidateDocument, TermCandidate

FIXTURE = Path(__file__).parent / "fixtures" / "legacy_reader_2026_12_03"


def test_authentic_legacy_readers_reject_new_formats_and_project_writer_drops_unknown_fields(
    tmp_path,
):
    provenance = json.loads((FIXTURE / "provenance.json").read_text(encoding="utf-8"))
    assert provenance["commit"] == "cb75be605b6aa136b379f41dd0e12e2743730714"
    for relative, digest in provenance["sha256"].items():
        data = (FIXTURE / (relative + ".txt")).read_bytes()
        assert hashlib.sha256(data).hexdigest() == digest
        destination = tmp_path / relative
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        for parent in destination.parents:
            if parent == tmp_path:
                break
            (parent / "__init__.py").touch()
    modern_book = BookGlossaryDocument(
        book_id="stable-book",
        entities=(BookEntity("alice", "Alice", rules=(BookAliasRule("Alice", "Book", "en"),)),),
    )
    (tmp_path / "book_glossary.json").write_text(
        json.dumps(modern_book.to_dict()), encoding="utf-8"
    )
    modern_candidates = CandidateDocument(
        candidates=(TermCandidate("c", "Alice").with_draft("en", "User draft", origin="user"),)
    )
    (tmp_path / "term_candidates.json").write_text(
        json.dumps(modern_candidates.to_dict()), encoding="utf-8"
    )
    global_payload = [{"source": "Alice", "target": "Global", "target_language": "en"}]
    (tmp_path / "global.json").write_text(json.dumps(global_payload), encoding="utf-8")
    script = r"""
import json, sys
from pathlib import Path
sys.path.insert(0, str(Path.cwd()))
from src.application.book_glossary_store import BookGlossaryStore
from src.application.candidate_store import CandidateStore
from src.domain.book_glossary import BookGlossaryDocument, merge_effective_rules
from src.domain.glossary import GlossaryRule
from src.domain.project import TranslationProject
root = Path.cwd()
book_path = root / "book_glossary.json"
original = book_path.read_bytes()
store = BookGlossaryStore(book_path)
assert store.load() is None and store.corrupt_error
global_rules = tuple(GlossaryRule.from_mapping(item) for item in json.loads((root / "global.json").read_text()))
assert merge_effective_rules(global_rules, (), "en")[0].target == "Global"
try:
    store.save(BookGlossaryDocument(book_id="stable-book"))
except Exception:
    pass
else:
    raise AssertionError("legacy writer overwrote a future glossary")
assert book_path.read_bytes() == original
candidate_path = root / "term_candidates.json"
original_candidates = candidate_path.read_bytes()
candidate_store = CandidateStore(root)
assert candidate_store.load() is None and candidate_store.corrupt_error
assert candidate_path.read_bytes() == original_candidates
project = TranslationProject.from_dict({"schema_version": 3, "project_id": "p", "book_id": "stable-book", "source_path": "source.txt"})
old_written = project.to_dict()
assert old_written["schema_version"] == 2 and "book_id" not in old_written
(root / "legacy_project.json").write_text(json.dumps(old_written))
print(json.dumps({"book_refused": True, "global_fallback": True, "candidate_refused": True, "project_unknown_fields_dropped": True}))
"""
    result = subprocess.run(
        [sys.executable, "-I", "-c", script],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert result.returncode == 0, result.stderr
    assert all(json.loads(result.stdout).values())
    assert "book_id" not in json.loads((tmp_path / "legacy_project.json").read_text())
