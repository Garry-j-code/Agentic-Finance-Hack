"""MongoDB store: events, saved emails and the human queue, for the dashboard.

  python -m ar.store import     copy the existing log files and saved emails into MongoDB (safe to rerun)
  python -m ar.store status     show what is stored

Set MONGO_URL in .env (default mongodb://127.0.0.1:27017; a MongoDB Atlas connection string works the
same) and MONGO_DB (default ar). The log files under logs/ and data/mailbox/ stay the source the agents'
tools work from; MongoDB holds the same records for querying and for the dashboard.

Writing never blocks the AR flow: if MongoDB is down, a write is skipped and noted in logs/store_errors.log,
and the agents carry on.
"""

import argparse
import json
import sys
from datetime import datetime, timezone

from . import config

_client = None
_down_until = 0.0


def db():
    """The AR database, or None if MongoDB cannot be reached (retried after 30 s)."""
    global _client, _down_until
    import time

    if config.get("AR_STORE", "on").lower() == "off" or time.monotonic() < _down_until:
        return None
    try:
        from pymongo import MongoClient

        if _client is None:
            _client = MongoClient(config.get("MONGO_URL", "mongodb://127.0.0.1:27017"),
                                  serverSelectionTimeoutMS=1500, connectTimeoutMS=1500, socketTimeoutMS=5000)
        database = _client[config.get("MONGO_DB", "ar")]
        return database
    except Exception as exc:  # pymongo missing, bad URL
        _note(exc)
        _down_until = time.monotonic() + 30
        return None


def _note(exc: Exception) -> None:
    try:
        path = config.ROOT / "logs" / "store_errors.log"
        path.parent.mkdir(exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            f.write(f"{datetime.now(timezone.utc).isoformat(timespec='seconds')} {type(exc).__name__}: {exc}\n")
    except OSError:
        pass


def _safely(fn) -> bool:
    global _down_until
    import time

    database = db()
    if database is None:
        return False
    try:
        fn(database)
        return True
    except Exception as exc:  # server down, timeout: never break the AR flow
        _note(exc)
        _down_until = time.monotonic() + 30
        return False


def put_event(entry: dict) -> bool:
    return _safely(lambda d: d.events.insert_one(dict(entry)))


def put_email(record: dict) -> bool:
    return _safely(lambda d: d.emails.replace_one({"key": record["key"]}, dict(record), upsert=True))


def put_escalation(item: dict) -> bool:
    doc = {"status": "open", **item}
    return _safely(lambda d: d.human_queue.update_one({"id": item["id"]}, {"$setOnInsert": doc}, upsert=True))


def ensure_indexes() -> None:
    def go(d):
        d.events.create_index("ts")
        d.events.create_index("key")
        d.emails.create_index("key", unique=True)
        d.human_queue.create_index("id", unique=True)
        d.human_queue.create_index("status")
    _safely(go)


# --- CLI --------------------------------------------------------------------------------------------

def _import() -> None:
    from . import events, mailbox

    d = db()
    if d is None:
        raise SystemExit("MongoDB is not reachable; check MONGO_URL in .env and that the container is running")
    ensure_indexes()
    n_ev = 0
    if events.EVENTS.exists():
        known = {(e["ts"], e["kind"], e.get("key"), e.get("agent")) for e in d.events.find({}, {"ts": 1, "kind": 1, "key": 1, "agent": 1})}
        for line in events.EVENTS.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if (e["ts"], e["kind"], e.get("key"), e.get("agent")) not in known:
                d.events.insert_one(e)
                n_ev += 1
    n_mail = 0
    for p in sorted(mailbox.MAILBOX.glob("MAIL-*.json")):
        put_email(json.loads(p.read_text(encoding="utf-8")))
        n_mail += 1
    n_q = 0
    queue = events.LOG_DIR / "human_queue.jsonl"
    if queue.exists():
        for line in queue.read_text(encoding="utf-8").splitlines():
            try:
                put_escalation(json.loads(line))
                n_q += 1
            except ValueError:
                continue
    print(f"imported {n_ev} new events, {n_mail} emails, {n_q} escalations")


def _status() -> None:
    d = db()
    if d is None:
        raise SystemExit("MongoDB is not reachable")
    print(f"database {d.name}: {d.events.count_documents({})} events, {d.emails.count_documents({})} emails, "
          f"{d.human_queue.count_documents({})} escalations ({d.human_queue.count_documents({'status': 'open'})} open)")


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m ar.store")
    p.add_argument("cmd", choices=["import", "status"])
    {"import": _import, "status": _status}[p.parse_args().cmd]()


if __name__ == "__main__":
    sys.exit(main())
