from typing import Any, Dict, Optional
from urllib.parse import urlparse

import httpx
from sqlalchemy.orm import Session

from app.enrich import UnsafeUrlError, assert_safe_url
from app.llm import make_event
from app.models import Lead, Setting

WEBHOOK_KEY = "outbound_webhook_url"
WEBHOOK_TIMEOUT_SECONDS = 8


# ---------- Storing the URL ----------

def get_webhook_url(db: Session) -> Optional[str]:
    row = db.get(Setting, WEBHOOK_KEY)
    return row.value if row and row.value else None


def set_webhook_url(db: Session, url: Optional[str]) -> None:
    row = db.get(Setting, WEBHOOK_KEY)
    if row is None:
        db.add(Setting(key=WEBHOOK_KEY, value=url))
    else:
        row.value = url
    db.commit()


async def validate_webhook_url(url: str) -> Optional[str]:
    """Returns an error message, or None if the URL is acceptable."""
    if len(url) > 2000:
        return "URL is too long"
    try:
        await assert_safe_url(url)   # same SSRF guard as the website check
    except UnsafeUrlError as err:
        return f"URL not allowed: {err}"
    except Exception as err:
        return f"could not resolve URL: {type(err).__name__}"
    return None


# ---------- Building what we send ----------

def build_payload(lead: Lead) -> Dict[str, Any]:
    return {
        "event": "lead.qualified",
        "lead_id": lead.id,
        "status": lead.status,
        "source": lead.source,
        "channel": lead.channel,
        "extracted": lead.extracted,
        "enrichment": lead.enrichment,
        "routing_reason": lead.routing_reason,
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
    }


def format_for_destination(url: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Discord and Slack reject arbitrary JSON, so give them a text message."""
    e = payload.get("extracted") or {}
    text = (
        f"New {payload['status']} lead: {e.get('contact_name') or 'Unknown'} "
        f"({e.get('email') or 'no email'}) at {e.get('company_name') or 'unknown company'} "
        f"- {e.get('intent')}, urgency {e.get('urgency')}. {e.get('summary', '')}"
    )
    host = urlparse(url).hostname or ""
    if host.endswith("discord.com") or host.endswith("discordapp.com"):
        return {"content": text[:1900]}
    if host == "hooks.slack.com":
        return {"text": text}
    return payload


# ---------- Sending ----------

async def deliver_webhook(db: Session, lead: Lead) -> None:
    """Send the lead to the configured URL and record what happened. Never raises."""
    url = get_webhook_url(db)
    if not url:
        lead.trace = (lead.trace or []) + [
            make_event("webhook", False, "no outbound webhook URL configured; not sent")
        ]
        db.commit()
        return

    ok, code, body = False, None, ""
    try:
        await assert_safe_url(url)
        body_to_send = format_for_destination(url, build_payload(lead))
        async with httpx.AsyncClient(
            timeout=WEBHOOK_TIMEOUT_SECONDS, follow_redirects=False
        ) as client:
            resp = await client.post(url, json=body_to_send)
        code = resp.status_code
        body = resp.text[:500]
        ok = 200 <= code < 300
        if not ok:
            body = f"HTTP {code}: {body}"
    except UnsafeUrlError as err:
        body = f"blocked unsafe URL: {err}"
    except httpx.TimeoutException:
        body = "timed out"
    except Exception as err:
        body = f"{type(err).__name__}"

    lead.webhook_status = "SENT" if ok else "FAILED"
    lead.webhook_http_code = code
    lead.webhook_response = body
    lead.webhook_attempts = (lead.webhook_attempts or 0) + 1
    lead.trace = (lead.trace or []) + [
        make_event(
            "webhook", ok,
            f"attempt {lead.webhook_attempts}: {'delivered' if ok else 'FAILED'} "
            f"(http={code}) {body[:120]}",
        )
    ]
    db.commit()