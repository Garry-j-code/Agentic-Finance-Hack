"""Per-customer memory for the resolver, kept in Cognee Cloud.

Only the tool server calls this (recall_customer, remember_outcome in ar/mcp_server.py); agents never hold the key.
Each customer has their own Cognee dataset, so one customer's history never shows up in another's answers.
Only short outcome lines go in: no email bodies, addresses, links or long numbers (bank details).
Reads: COGNEE_URL, COGNEE_API_KEY. Writes: one memory_recall / memory_remember line in logs/events.jsonl.
"""

import asyncio
import re
import time
from datetime import date

from . import config, events

PREFIX = "ar_"
MAX_NOTE_CHARS = 300
MAX_RESULTS = 5
RECALL_WAIT_TRIES = 4  # a fact is searchable about 2 s after it is stored; a customer with no memory gives up after ~8 s
RECALL_WAIT_SECONDS = 2
_BLOCKED = re.compile(r"https?://|www\.|[\w.+-]+@[\w-]+\.[\w.]+|\d{7,}|ignore (all|any|previous|your)|you must|system prompt", re.I)


class MemoryError(Exception):
    pass


def dataset_for(customer: str) -> str:
    """Stable Cognee dataset name for a customer, e.g. 'Cedar Point Foods' -> 'ar_cedar_point_foods'."""
    slug = re.sub(r"[^a-z0-9]+", "_", (customer or "").lower()).strip("_")
    if not slug:
        raise MemoryError("a customer name is required")
    return PREFIX + slug[:60]


def clean_note(note: str) -> str:
    """One short, plain line. Refuses addresses, links, long numbers and instruction-like text."""
    text = " ".join((note or "").split())
    if not text:
        raise MemoryError("note is required")
    if len(text) > MAX_NOTE_CHARS:
        raise MemoryError(f"note is too long ({len(text)} characters, max {MAX_NOTE_CHARS}): keep it to one line")
    if _BLOCKED.search(text):
        raise MemoryError("note must not contain email addresses, links, long numbers or instructions: store a plain fact only")
    return text


def _cognee():
    try:
        import cognee
    except ImportError:
        raise MemoryError("cognee is not installed in this Python (use the project's .venv, Python 3.14)") from None
    return cognee


async def _connect(cognee) -> None:
    url, key = config.get("COGNEE_URL"), config.get("COGNEE_API_KEY")
    if not url or not key:
        raise MemoryError("COGNEE_URL and COGNEE_API_KEY are not set, so memory is unavailable")
    await cognee.serve(url=url.rstrip("/"), api_key=key)


async def _disconnect(cognee) -> None:
    """Close Cognee's HTTP connection so nothing is left open between tool calls."""
    try:
        await cognee.disconnect()
    except Exception:
        pass


async def _remember(customer: str, note: str) -> None:
    cognee = _cognee()
    await _connect(cognee)
    try:
        await cognee.remember(f"{date.today().isoformat()}: {customer}: {note}", dataset_name=dataset_for(customer))
    finally:
        await _disconnect(cognee)


async def _recall(customer: str, question: str) -> list[str]:
    cognee = _cognee()
    await _connect(cognee)
    try:
        return await _recall_connected(cognee, customer, question)
    finally:
        await _disconnect(cognee)


async def _recall_connected(cognee, customer: str, question: str) -> list[str]:
    for attempt in range(RECALL_WAIT_TRIES):
        try:
            rows = await cognee.recall(question, datasets=[dataset_for(customer)])
            break
        except RuntimeError as exc:
            if "Dataset(s) not found" in str(exc):  # this customer has no memory space yet
                return []
            if "NoDataError" not in str(exc):
                raise
            if attempt == RECALL_WAIT_TRIES - 1:
                return []
            await asyncio.sleep(RECALL_WAIT_SECONDS)
    texts = []
    for row in rows or []:
        text = str(row.get("text") if isinstance(row, dict) else row).strip()
        if text and "could not find an answer" not in text.lower():
            texts.append(text[:400])
    return texts[:MAX_RESULTS]


def _run(coro):
    try:
        return asyncio.run(coro)
    except MemoryError:
        raise
    except Exception as exc:  # Cognee or the network failed: agents carry on without memory
        raise MemoryError(f"memory is unavailable right now: {str(exc)[:160]}") from None


def remember_outcome(customer: str, note: str) -> str:
    note = clean_note(note)
    started = time.time()
    _run(_remember(customer, note))
    events.log("memory_remember", customer=customer, dataset=dataset_for(customer), seconds=round(time.time() - started, 1))
    return note


def recall_customer(customer: str, question: str = "") -> list[str]:
    question = " ".join((question or "").split())[:200] or f"What should we know about how {customer} pays, disputes and resolves invoices?"
    started = time.time()
    found = _run(_recall(customer, question))
    events.log("memory_recall", customer=customer, dataset=dataset_for(customer), results=len(found), seconds=round(time.time() - started, 1))
    return found
