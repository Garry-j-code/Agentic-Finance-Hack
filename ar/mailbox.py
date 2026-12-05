"""The AR desk's mailbox: one IMAP watcher in, SMTP out. Plumbing only: no rules live here.

  python -m ar.mailbox check     log in over IMAP and SMTP, change nothing
  python -m ar.mailbox watch     save each new email to data/mailbox/ and wake the triage agent

Agents never log in to Gmail. The watcher saves every new email as data/mailbox/<key>.json and posts
only its key and headers to the triage webhook. Agents read and send through the MCP server's tools,
which run every send through ar.policy before calling send_email() here.
"""

import argparse
import email
import email.header
import imaplib
import json
import re
import smtplib
import ssl
import time
import urllib.error
import urllib.request
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from . import config, events

MAILBOX = config.ROOT / "data" / "mailbox"
MAX_BODY_CHARS = 6000
KEY = re.compile(r"^MAIL-\d{4,}$")
ADDRESS = re.compile(r"^[^@\s<>]+@[^@\s<>]+\.[^@\s<>]+$")


class MailError(Exception):
    pass


# --- local store ------------------------------------------------------------------------------------

def load(key: str) -> dict | None:
    if not KEY.match(key or ""):
        return None
    path = MAILBOX / f"{key}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def list_saved(limit: int = 20) -> list[dict]:
    """Newest first: key, sender, subject, date, and whether it has been replied to."""
    records = []
    for path in sorted(MAILBOX.glob("MAIL-*.json"), reverse=True)[:limit]:
        r = json.loads(path.read_text(encoding="utf-8"))
        records.append({k: r.get(k) for k in ("key", "from", "from_name", "subject", "date")} | {"replied": bool(r.get("replies"))})
    return records


def annotate(key: str, **fields) -> dict:
    """Store extra fields (such as triage's label) on a saved email."""
    record = load(key)
    if record is None:
        raise MailError(f"no saved email {key}")
    record.update(fields)
    _save(record)
    return record


def _save(record: dict) -> None:
    MAILBOX.mkdir(parents=True, exist_ok=True)
    (MAILBOX / f"{record['key']}.json").write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")


def _next_key() -> str:
    MAILBOX.mkdir(parents=True, exist_ok=True)
    numbers = [int(p.stem.split("-")[1]) for p in MAILBOX.glob("MAIL-*.json")]
    return f"MAIL-{max(numbers, default=0) + 1:04d}"


def _known_message_ids() -> set[str]:
    ids = set()
    for p in MAILBOX.glob("MAIL-*.json"):
        mid = json.loads(p.read_text(encoding="utf-8")).get("message_id")
        if mid:
            ids.add(mid)
    return ids


# --- parsing ----------------------------------------------------------------------------------------

def _decode(value: str) -> str:
    return str(email.header.make_header(email.header.decode_header(value or "")))


def parse(raw: bytes) -> dict:
    """Turn a raw RFC 822 message into the stored record (without a key)."""
    msg = email.message_from_bytes(raw)
    plain, html, attachments = [], [], []
    for part in msg.walk():
        if part.get_content_maintype() == "multipart":
            continue
        if part.get_filename():
            attachments.append(_decode(part.get_filename()))
            continue
        payload = part.get_payload(decode=True) or b""
        text = payload.decode(part.get_content_charset() or "utf-8", errors="replace")
        if part.get_content_type() == "text/plain":
            plain.append(text)
        elif part.get_content_type() == "text/html":
            html.append(text)
    body = "\n".join(plain) if plain else re.sub(r"<[^>]+>", " ", "\n".join(html))
    body = re.sub(r"\n{3,}", "\n\n", body).strip()[:MAX_BODY_CHARS]
    name, addr = parseaddr(_decode(msg.get("From", "")))
    return {
        "message_id": msg.get("Message-ID", "").strip(),
        "from_name": name,
        "from": addr.lower(),
        "subject": _decode(msg.get("Subject", "")) or "(no subject)",
        "date": msg.get("Date", ""),
        "body": body,
        "attachments": attachments,
    }


# --- inbound: the one IMAP connection ---------------------------------------------------------------

def _imap() -> imaplib.IMAP4_SSL:
    box = imaplib.IMAP4_SSL(config.get("AR_MAIL_IMAP_HOST", "imap.gmail.com"))
    box.login(config.get("AR_MAIL_ADDRESS", required=True), config.get("AR_MAIL_APP_PASSWORD", required=True))
    return box


def _wake_triage(record: dict) -> dict:
    """Tell the triage agent a new email is waiting. Only the key and headers travel; the body stays local."""
    note = (
        f"New customer email {record['key']} from {record['from_name']} <{record['from']}>, "
        f"subject: {record['subject']}. Read it with read_email(\"{record['key']}\")."
    )
    req = urllib.request.Request(
        config.get("AR_WEBHOOK_URL", required=True),
        data=json.dumps({"title": f"{record['key']}: {record['subject']}"[:180], "from": record["from"], "kind": "directive", "message": note}).encode("utf-8"),
        method="POST",
        headers={"content-type": "application/json", "x-md-webhook-secret": config.get("MD_WEBHOOK_SECRET", required=True)},
    )
    with urllib.request.urlopen(req, timeout=15) as r:
        return json.loads(r.read() or b"{}")


def poll_once(box: imaplib.IMAP4_SSL) -> int:
    """Save and announce every unread email, then mark it read. Returns how many were new."""
    own = config.get("AR_MAIL_ADDRESS", required=True).lower()
    known = _known_message_ids()
    box.select("INBOX")
    _, data = box.search(None, "UNSEEN")
    new = 0
    for num in data[0].split():
        _, parts = box.fetch(num, "(BODY.PEEK[])")
        record = parse(parts[0][1])
        if record["from"] == own or (record["message_id"] and record["message_id"] in known):
            box.store(num, "+FLAGS", "\\Seen")
            continue
        record["key"] = _next_key()
        _save(record)
        try:
            record["task"] = _wake_triage(record).get("taskId")
            _save(record)
        except (urllib.error.URLError, OSError) as exc:
            events.log("mail_wake_failed", key=record["key"], error=str(exc))
        box.store(num, "+FLAGS", "\\Seen")
        events.log("mail_received", key=record["key"], sender=record["from"], subject=record["subject"], task=record.get("task"))
        new += 1
    return new


def watch() -> None:
    interval = int(config.get("AR_MAIL_POLL_SECONDS", "15"))
    print(f"Watching {config.get('AR_MAIL_ADDRESS', required=True)} every {interval}s (Ctrl+C to stop)")
    box = None
    while True:
        try:
            box = box or _imap()
            n = poll_once(box)
            if n:
                print(f"{n} new email(s)")
        except (imaplib.IMAP4.error, OSError) as exc:
            events.log("mail_poll_failed", error=str(exc))
            print(f"poll failed, reconnecting: {exc}")
            box = None
        time.sleep(interval)


# --- outbound ---------------------------------------------------------------------------------------

def reply_subject(original: dict) -> str:
    """'Re: ' + the original subject. Gmail threads a reply only when the subject matches (ignoring 'Re:')."""
    subject = (original.get("subject") or "").strip()
    return subject if re.match(r"(?i)^re\s*:", subject) else f"Re: {subject}"


def quote_original(original: dict) -> str:
    """The original email quoted under a reply, the way email programs do."""
    who = f"{original.get('from_name') or ''} <{original.get('from', '')}>".strip()
    quoted = "\n".join(f"> {line}" if line else ">" for line in (original.get("body") or "").splitlines())
    return f"\n\nOn {original.get('date') or 'an earlier date'}, {who} wrote:\n{quoted}"


def send_email(to: str, subject: str, body: str, reply_to_key: str | None = None) -> dict:
    """Send one email. Only the MCP server calls this, and only after ar.policy allowed the send.
    With reply_to_key it threads under that saved email."""
    recipient = parseaddr(to or "")[1].lower()
    if not ADDRESS.match(recipient):
        raise MailError(f"{to!r} is not an email address")
    if not (subject or "").strip() or not (body or "").strip():
        raise MailError("subject and body are required")
    original = load(reply_to_key) if reply_to_key else None
    if reply_to_key and original is None:
        raise MailError(f"no saved email {reply_to_key}")
    sender = config.get("AR_MAIL_ADDRESS", required=True)
    if original:
        subject = reply_subject(original)  # replies keep the thread's subject, whatever the caller passed
    msg = EmailMessage()
    msg["From"], msg["To"], msg["Subject"] = sender, recipient, subject.strip()[:200]
    msg["Message-ID"] = make_msgid(domain=sender.split("@")[-1])
    if original and original.get("message_id"):
        msg["In-Reply-To"] = msg["References"] = original["message_id"]
    msg.set_content(body + (quote_original(original) if original else ""))
    with smtplib.SMTP_SSL(config.get("AR_MAIL_SMTP_HOST", "smtp.gmail.com"), 465, context=ssl.create_default_context()) as smtp:
        smtp.login(sender, config.get("AR_MAIL_APP_PASSWORD", required=True))
        smtp.send_message(msg)
    sent = {"to": recipient, "subject": msg["Subject"], "message_id": msg["Message-ID"], "reply_to": reply_to_key}
    events.log("mail_sent", **sent)
    if original:
        original.setdefault("replies", []).append({"to": recipient, "message_id": msg["Message-ID"], "body": body})
        _save(original)
    return sent


# --- CLI --------------------------------------------------------------------------------------------

def check() -> None:
    box = _imap()
    box.select("INBOX", readonly=True)
    _, data = box.search(None, "UNSEEN")
    box.logout()
    print(f"IMAP ok: {len(data[0].split())} unread in INBOX")
    with smtplib.SMTP_SSL(config.get("AR_MAIL_SMTP_HOST", "smtp.gmail.com"), 465, context=ssl.create_default_context()) as smtp:
        smtp.login(config.get("AR_MAIL_ADDRESS", required=True), config.get("AR_MAIL_APP_PASSWORD", required=True))
    print("SMTP ok")


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m ar.mailbox")
    p.add_argument("cmd", choices=["check", "watch"])
    {"check": check, "watch": watch}[p.parse_args().cmd]()


if __name__ == "__main__":
    main()
