"""Web check of a sender's company and domain, using the You.com search API.

Only the tool server calls this (a new check_sender tool in ar/mcp_server.py); agents never hold the key.
Only the company name and the sender's domain leave the machine, never the email body, amounts or invoice ids.
Reads: domain and company from the tool call, YDC_API_KEY. Writes: one web_check line in logs/events.jsonl.
"""

import json
import re
import urllib.error
import urllib.parse
import urllib.request

from . import config, events

ENDPOINT = "https://ydc-index.io/v1/search"
DOMAIN = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,24}$")
MAX_RESULTS = 5
FREE_MAIL = {"gmail.com", "googlemail.com", "yahoo.com", "outlook.com", "hotmail.com", "icloud.com", "proton.me", "protonmail.com", "aol.com"}


class WebSearchError(Exception):
    pass


def _search(query: str, count: int = MAX_RESULTS) -> list[dict]:
    """One You.com search. Returns title, url and description for each web result."""
    key = config.get("YDC_API_KEY")
    if not key:
        raise WebSearchError("YDC_API_KEY is not set, so web checks are unavailable")
    req = urllib.request.Request(
        ENDPOINT, data=json.dumps({"query": query, "count": count}).encode(),
        headers={"X-API-Key": key, "Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            body = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as exc:
        raise WebSearchError(f"You.com answered HTTP {exc.code}") from None
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise WebSearchError(f"You.com is unreachable: {exc}") from None
    rows = ((body.get("results") or {}).get("web")) or []
    return [{"title": str(r.get("title", ""))[:160], "url": str(r.get("url", ""))[:300],
             "description": str(r.get("description", ""))[:300]} for r in rows[:count]]


def _is_on_domain(url: str, domain: str) -> bool:
    host = (urllib.parse.urlparse(url).hostname or "").lower()
    return host == domain or host.endswith("." + domain)


def check_sender(domain: str, company: str = "") -> dict:
    """Search for the sender's company and domain. Returns the facts we can state; the agent judges them."""
    domain = (domain or "").strip().lower().lstrip("@")
    company = " ".join((company or "").split())[:80]
    if not DOMAIN.match(domain):
        raise WebSearchError(f"{domain!r} is not a domain name")
    if domain in FREE_MAIL:
        return {"domain": domain, "free_mail_domain": True, "results": [],
                "note": "A free mail address says nothing about a company. Check ERPNext's contact list instead."}
    results = _search(f'"{company}" {domain}' if company else domain)
    on_site = any(_is_on_domain(r["url"], domain) for r in results)
    events.log("web_check", domain=domain, company=company, results=len(results), domain_site_found=on_site)
    return {"domain": domain, "company": company, "free_mail_domain": False, "domain_site_found": on_site, "results": results}
