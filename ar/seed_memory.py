"""Give each demo customer a starting memory in Cognee: their persona, as one plain line.

Run once after the ERPNext seed:  .venv/bin/python -m ar.seed_memory
Reads data/customers.local.json (fields name, persona). Skips customers that already remember something,
so running it twice does not pile up duplicates.
"""

import json

from . import config, memory

DATA = config.ROOT / "data"


def main() -> None:
    customers = json.loads((DATA / "customers.local.json").read_text(encoding="utf-8"))["customers"]
    for c in customers:
        name, persona = c["name"], (c.get("persona") or "").strip()
        if not persona:
            continue
        if memory.recall_customer(name):
            print(f"{name}: already has memory, skipped")
            continue
        memory.remember_outcome(name, f"Customer profile: {persona}.")
        print(f"{name}: remembered '{persona}'")


if __name__ == "__main__":
    main()
