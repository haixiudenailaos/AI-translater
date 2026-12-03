"""Immutable book scan inputs captured by the UI thread."""

from dataclasses import dataclass

from ..domain.glossary import normalize_target_language


@dataclass(frozen=True, slots=True)
class CandidateScanContext:
    source_lines: tuple[str, ...]
    translated_lines: tuple[str, ...]
    fingerprint: str
    chapter_ids: tuple[str, ...] = ()
    target_languages: tuple[str, ...] = ()

    def evidence_lines(self, language: str) -> tuple[str, ...]:
        """Only translations whose recorded language matches may contribute."""
        language = normalize_target_language(language)
        return tuple(
            target
            if language
            and index < len(self.target_languages)
            and normalize_target_language(self.target_languages[index]) == language
            else ""
            for index, target in enumerate(self.translated_lines)
        )
