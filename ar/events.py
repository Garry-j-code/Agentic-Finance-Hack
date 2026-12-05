"""Append-only event log (JSON lines). Every step writes here; the dashboard reads it."""

import json
from datetime import datetime, timezone

from .config import ROOT

LOG_DIR = ROOT / "logs"
EVENTS = LOG_DIR / "events.jsonl"


def log(kind: str, **fields) -> dict:
    LOG_DIR.mkdir(exist_ok=True)
    entry = {"ts": datetime.now(timezone.utc).isoformat(timespec="seconds"), "kind": kind, **fields}
    with EVENTS.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    from . import store  # late import: store imports config only
    store.put_event(entry)
    return entry
