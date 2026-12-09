"""Round-4 lead verification: (1) unrelated edit cancels learning; (2) schema-2 repair fakes AI original."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT))

from src.application.glossary_edit_learning import propose_term_changes
from src.domain.glossary import GlossaryRule
from src.domain.term_candidate import CandidateDocument

rules = (GlossaryRule("Alice", "艾丽斯", "zh"), GlossaryRule("Bob", "鲍勃", "zh"))
cases = {
    "only_alice": ("艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃。"),
    "alice_plus_far_tail": ("艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃。她走了。"),
    "alice_plus_far_prefix": ("艾丽斯见到了鲍勃。", "那天，艾丽斯见到了鲍勃。".replace("艾丽斯", "爱丽丝")),
    "alice_plus_comma_after_bob": ("艾丽斯见到了鲍勃。", "爱丽丝见到了鲍勃，然后离开了。"),
}
for name, (old, new) in cases.items():
    r = propose_term_changes(source_line="Alice met Bob.", old_target=old, new_target=new, language="zh", rules=rules)
    print(f"[{name}] confident={[(p.source, p.old_target, p.new_target) for p in r.proposals]} ambiguous={len(r.ambiguous)}")

def doc(version):
    return {
        "schema_version": version,
        "source_fingerprint": "f",
        "extractor_version": 1,
        "truncated_count": 0,
        "languages": ["zh"],
        "suggestion_language": "zh",
        "candidates": [{
            "id": "c1", "source": "Alice", "category_hint": "person",
            "suggested_target": "爱丽丝", "suggested_language": "zh",
            "ai_confidence": "high", "suggestion_evidence_count": 2,
            "status": "pending", "occurrences": [],
        }],
    }

for version in (1, 2):
    c = CandidateDocument.from_dict(doc(version)).candidates[0]
    st = c.state_for("zh")
    print(f"[schema{version}] draft={st.draft_target!r} origin={st.draft_origin!r} ai={st.ai_original.target if st.ai_original else None!r}")
