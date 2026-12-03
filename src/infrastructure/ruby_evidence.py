"""Read-only ruby evidence extraction; never rewrites legacy source text."""

from typing import TypedDict

RUBY_EVIDENCE_VERSION = 1


class RubyEvidence(TypedDict):
    base: str
    readings: list[str]
    ambiguous: bool


def extract_ruby_evidence(node) -> list[RubyEvidence]:
    """Retain annotations as evidence, not confirmed pronunciation or language."""
    evidence: list[RubyEvidence] = []
    for ruby in node.find_all("ruby"):
        if ruby.find_parent("ruby") is not None:
            continue
        base = "".join(
            str(part)
            for part in ruby.find_all(string=True)
            if not any(
                parent.name in {"rt", "rp", "rtc"} for parent in part.parents if parent is not ruby
            )
        ).strip()
        readings = [rt.get_text().strip() for rt in ruby.find_all("rt")]
        readings = [reading for reading in readings if reading]
        if base and readings:
            evidence.append(
                {
                    "base": base,
                    "readings": readings,
                    "ambiguous": len(readings) != 1 or ruby.find("ruby") is not None,
                }
            )
    return evidence
