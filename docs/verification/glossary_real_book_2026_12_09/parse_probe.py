"""Inject one malformed model item alongside a real-book valid term."""

import json
import os
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(REPO))
from src.application.automatic_glossary import parse_terms  # noqa: E402

valid = {"source": "八奈見杏菜", "target": "八奈见杏菜", "category": "person"}
for bad in (None, {**valid, "target": ""}, {**valid, "category": "character"}):
    response = json.dumps({"source_language": "ja", "target_language": "zh", "terms": [valid, bad]})
    try:
        terms = parse_terms(response, ["八奈見杏菜が来た。"], "ja", "zh")
        outcome = {"saved_terms": len(terms)}
    except ValueError as exc:
        outcome = {"error": str(exc), "saved_terms": 0}
    payload = {
        "sessionId": "glossary-real-book",
        "runId": os.environ.get("GLOSSARY_PROBE_RUN", "parser-pre-fix"),
        "hypothesisId": "B",
        "msg": "[DEBUG] mixed malformed term response",
        "data": {"item": bad, **outcome},
    }
    urllib.request.urlopen(
        urllib.request.Request(
            "http://127.0.0.1:7777/event",
            data=json.dumps(payload, ensure_ascii=False).encode(),
            headers={"Content-Type": "application/json"},
        ),
        timeout=3,
    ).close()
