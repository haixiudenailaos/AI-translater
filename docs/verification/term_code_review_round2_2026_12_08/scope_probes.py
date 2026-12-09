"""Reproduce selected-rule safety context loss without network or user data."""

import json
import sys
from dataclasses import asdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from src.application.term_consistency import (
    PlanRow,
    build_term_consistency_plan,
    forward_policy_key,
)
from src.application.term_scoped_check import build_scoped_check
from src.domain.glossary import GlossaryRule


def show(name, row, rules, **kwargs):
    full = build_term_consistency_plan(
        book_id="probe",
        language="en",
        rows=(row,),
        rules=rules,
        **kwargs,
    )
    scoped = build_scoped_check(
        book_id="probe",
        rows=(row,),
        rules_for_language=lambda _: rules,
        action_rule_keys=frozenset({rules[0].key}),
        runtime=None,
        **kwargs,
    ).plan
    for label, plan in [("full", full), ("scoped", scoped)]:
        print(
            name,
            label,
            json.dumps(
                {
                    "patches": [asdict(p) for p in plan.patches],
                    "retranslation": plan.retranslation_indices,
                    "review": [asdict(r) for r in plan.review_items],
                    "protected": plan.protected_indices,
                }
            ),
        )
    if name == "ambiguous_owner":
        assert not full.patches and full.review_items[0].state == "ambiguous_owner"
        assert not scoped.patches and scoped.review_items[0].state == "ambiguous_owner"
    else:
        assert full.protected_indices == (0,) and not full.retranslation_indices
        assert not scoped.retranslation_indices and scoped.protected_indices == (0,)


show(
    "ambiguous_owner",
    PlanRow(0, "r", "Alice met Bob.", "Old", language="en"),
    (GlossaryRule("Alice", "NewAlice", "en"), GlossaryRule("Bob", "Old", "en")),
    retired_targets={("Alice", "en"): ("Old",)},
)
bob = GlossaryRule("Bob", "NewBob", "en")
show(
    "protected_other_term",
    PlanRow(0, "r", "Alice met Bob.", "Someone met OldBob.", language="en"),
    (GlossaryRule("Alice", "NewAlice", "en"), bob),
    protected=(forward_policy_key("r", bob),),
)
