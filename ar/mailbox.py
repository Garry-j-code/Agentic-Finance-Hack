"""The AR desk's mailbox: one IMAP watcher in, SMTP out. Plumbing only: no rules live here.

  python -m ar.mailbox check          log in over IMAP and SMTP, change nothing
  python -m ar.mailbox watch          save each new email to data/mailbox/ and wake the triage agent; the mail
                                      server tells us when mail arrives (IMAP IDLE), no checking every few seconds
  python -m ar.mailbox watch --poll   the old way: check every AR_MAIL_POLL_SECONDS (for Python older than 3.14)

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
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage
from email.utils import make_msgid, parseaddr

from . import config, events

MAILBOX = config.ROOT / "data" / "mailbox"
MAX_BODY_CHARS = 6000
MAX_WAKE_TRIES = 5
WAKE_RETRY_SECONDS = 30
NET_TIMEOUT = 30  # seconds; without it a half-closed Gmail connection can hang the watcher (lifted while idling)
LOOKBACK_DAYS = 2  # how far back each check looks for mail not saved yet
# How often the IDLE wait is renewed, with a catch-up check each time. Gmail's new-mail notice over IDLE
# arrived ~24 s late in tests and sometimes not for minutes, so the catch-up check bounds the delay.
IDLE_RENEW_SECONDS = 60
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
    from . import store
    store.put_email(record)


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
    box = imaplib.IMAP4_SSL(config.get("AR_MAIL_IMAP_HOST", "imap.gmail.com"), timeout=NET_TIMEOUT)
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
        body = r.read()
    try:
        return json.loads(body or b"{}")
    except ValueError:
        return {}  # the doorbell rang; an unreadable reply is not a reason to ring it again


def _try_wake(record: dict) -> bool:
    """Ring the triage webhook for a saved email. If it fails the record stays marked pending so a later cycle retries."""
    try:
        record["task"] = _wake_triage(record).get("taskId")
        record.pop("wake_pending", None)
        _save(record)
        return True
    except (urllib.error.URLError, OSError) as exc:
        record["wake_pending"] = True
        record["wake_tries"] = record.get("wake_tries", 0) + 1
        _save(record)
        events.log("mail_wake_failed", key=record["key"], tries=record["wake_tries"], error=str(exc))
        if record["wake_tries"] >= MAX_WAKE_TRIES:
            events.log("mail_wake_gave_up", key=record["key"], tries=record["wake_tries"])
        return False


def retry_pending_wakes() -> int:
    """Ring again for saved emails whose wake-up failed earlier. Gives up after MAX_WAKE_TRIES. Returns how many succeeded."""
    done = 0
    for path in sorted(MAILBOX.glob("MAIL-*.json")):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("wake_pending") and record.get("wake_tries", 0) < MAX_WAKE_TRIES:
            done += _try_wake(record)
    return done


def _has_pending_wakes() -> bool:
    """True if any saved email still waits for a wake-up retry."""
    for path in MAILBOX.glob("MAIL-*.json"):
        record = json.loads(path.read_text(encoding="utf-8"))
        if record.get("wake_pending") and record.get("wake_tries", 0) < MAX_WAKE_TRIES:
            return True
    return False


def _identity(record: dict) -> str:
    """What makes an email unique: its Message-ID, or sender + date + subject when it has none."""
    return record.get("message_id") or f"{record.get('from')}|{record.get('date')}|{record.get('subject')}"


def poll_once(box: imaplib.IMAP4_SSL) -> int:
    """Save and announce every email of the last LOOKBACK_DAYS not saved before, read or unread, then mark it read.

    New mail is recognised by its Message-ID, not by Gmail's unread flag: anything that marks mail read
    (the inbox open in a browser, a second watcher) would otherwise hide it from the agents for good.
    Returns how many were new.
    """
    own = config.get("AR_MAIL_ADDRESS", required=True).lower()
    known = _known_message_ids() | {_identity(json.loads(p.read_text(encoding="utf-8"))) for p in MAILBOX.glob("MAIL-*.json")}
    box.select("INBOX")
    since = (datetime.now(timezone.utc) - timedelta(days=LOOKBACK_DAYS)).strftime("%d-%b-%Y")
    _, data = box.search(None, f"SINCE {since}")
    new = 0
    for num in data[0].split():
        _, head = box.fetch(num, "(BODY.PEEK[HEADER.FIELDS (MESSAGE-ID FROM DATE SUBJECT)])")
        header = email.message_from_bytes(head[0][1])
        peek = {"message_id": header.get("Message-ID", "").strip(), "from": parseaddr(_decode(header.get("From", "")))[1].lower(),
                "date": header.get("Date", ""), "subject": _decode(header.get("Subject", "")) or "(no subject)"}
        if peek["from"] == own or _identity(peek) in known:
            continue
        _, parts = box.fetch(num, "(BODY.PEEK[])")
        record = parse(parts[0][1])
        record["key"] = _next_key()
        _save(record)
        _try_wake(record)
        box.store(num, "+FLAGS", "\\Seen")
        known.add(_identity(record))
        events.log("mail_received", key=record["key"], sender=record["from"], subject=record["subject"], task=record.get("task"))
        new += 1
    return new


def _require_wake_config() -> None:
    """Stop at startup, with a clear message, if the triage webhook is not set up (not halfway through an email)."""
    missing = [name for name in ("AR_WEBHOOK_URL", "MD_WEBHOOK_SECRET") if not config.get(name)]
    if missing:
        raise SystemExit(
            f"Cannot start the watcher: {', '.join(missing)} not set in .env. Create the webhook trigger in "
            "Munder Difflin (Triggers tab) and copy its URL and secret into .env."
        )


def _wait_for_new_mail(box, seconds: int) -> bool:
    """Wait on IMAP IDLE until the server reports new mail or `seconds` pass. True if it reported mail.
    Gmail drops an idle line after about 30 minutes, so the caller renews well before that.
    The connection's NET_TIMEOUT is lifted while idling (a quiet wait is normal) and restored afterwards."""
    sock = getattr(box, "sock", None)
    previous = sock.gettimeout() if sock is not None else None
    if sock is not None:
        sock.settimeout(None)
    try:
        with box.idle(duration=seconds) as idler:
            for kind, _data in idler:
                if kind in ("EXISTS", "RECENT"):
                    return True
        return False
    finally:
        if sock is not None:
            sock.settimeout(previous)


def watch(poll: bool = False, *, connect=None, sleep=time.sleep, max_cycles: int | None = None) -> None:
    """Save and announce new emails as they arrive. Uses IMAP IDLE (the server tells us) when Python has it,
    otherwise, or with poll=True, checks every AR_MAIL_POLL_SECONDS. `connect`, `sleep` and `max_cycles` are test hooks."""
    _require_wake_config()
    connect = connect or _imap
    renew = int(config.get("AR_MAIL_IDLE_RENEW_SECONDS", str(IDLE_RENEW_SECONDS)))
    interval = int(config.get("AR_MAIL_POLL_SECONDS", "15"))
    use_idle = not poll and hasattr(imaplib.IMAP4, "idle")
    mode = f"waiting for new mail (IDLE, renewed every {renew}s)" if use_idle else f"checking every {interval}s"
    print(f"Watching {config.get('AR_MAIL_ADDRESS', required=True)}, {mode} (Ctrl+C to stop)")
    box, delay, cycles = None, 0, 0
    while max_cycles is None or cycles < max_cycles:
        cycles += 1
        try:
            box = box or connect()
            retry_pending_wakes()
            n = poll_once(box)  # also the catch-up check after every renewal and reconnect
            delay = 0
            if n:
                print(f"{n} new email(s)")
            if use_idle:
                # While a wake-up is waiting to be retried, come back soon instead of after a full renewal.
                _wait_for_new_mail(box, min(renew, WAKE_RETRY_SECONDS) if _has_pending_wakes() else renew)
            else:
                sleep(interval)
        except (imaplib.IMAP4.error, OSError) as exc:
            events.log("mail_poll_failed", error=str(exc))
            delay = min(max(delay * 2, 5), 60)
            print(f"connection problem, reconnecting in {delay}s: {exc}")
            box = None
            sleep(delay)


# --- outbound ---------------------------------------------------------------------------------------

def reply_subject(original: dict) -> str:
    """'Re: ' + the original subject. Gmail threads a reply only when the subject matches (ignoring 'Re:')."""
    subject = (original.get("subject") or "").strip()
    return subject if re.match(r"(?i)^re\s*:", subject) else f"Re: {subject}"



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
    msg.set_content(body)
    with smtplib.SMTP_SSL(config.get("AR_MAIL_SMTP_HOST", "smtp.gmail.com"), 465, context=ssl.create_default_context(), timeout=NET_TIMEOUT) as smtp:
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
    with smtplib.SMTP_SSL(config.get("AR_MAIL_SMTP_HOST", "smtp.gmail.com"), 465, context=ssl.create_default_context(), timeout=NET_TIMEOUT) as smtp:
        smtp.login(config.get("AR_MAIL_ADDRESS", required=True), config.get("AR_MAIL_APP_PASSWORD", required=True))
    print("SMTP ok")


def main() -> None:
    p = argparse.ArgumentParser(prog="python -m ar.mailbox")
    p.add_argument("cmd", choices=["check", "watch"])
    p.add_argument("--poll", action="store_true", help="watch by checking every AR_MAIL_POLL_SECONDS instead of using IDLE")
    args = p.parse_args()
    check() if args.cmd == "check" else watch(poll=args.poll)


if __name__ == "__main__":
    main()
