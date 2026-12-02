import asyncio
import hashlib
import re
from typing import Any, Dict, Optional

from app.config import settings
from app.database import SessionLocal
from app.enrich import enrich_lead
from app.llm import extract_lead, fallback_extraction, make_event
from app.models import Lead
from app.triage import route
from app.webhook import deliver_webhook

PUBLIC_ENRICHMENT_KEYS = [
    "domain_valid", "is_free_email", "website_live",
    "website_status_code", "website_title", "enrichment_errors",
]

# One lock per unique text, so identical leads arriving at the same moment
# are processed one after the other (and the second becomes a duplicate).
_locks: Dict[str, asyncio.Lock] = {}


def normalize_text(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().lower())


def content_hash(text: str) -> str:
    return hashlib.sha256(normalize_text(text).encode("utf-8")).hexdigest()


def lead_to_response(lead: Lead, duplicate: bool = False) -> Dict[str, Any]:
    """The JSON shape required by the assignment (plus a few extras)."""
    enr = lead.enrichment or {}
    return {
        "lead_id": lead.id,
        "status": lead.status,
        "extracted": lead.extracted,
        "enrichment": {k: enr.get(k) for k in PUBLIC_ENRICHMENT_KEYS},
        "routing_reason": lead.routing_reason,
        "duplicate": duplicate,
        "webhook_status": lead.webhook_status,
    }


async def process_lead(
    source: str,
    raw_text: str,
    external_id: Optional[str] = None,
    channel: str = "ui",
) -> Dict[str, Any]:
    h = content_hash(raw_text)
    lock = _locks.setdefault(h, asyncio.Lock())
    async with lock:
        db = SessionLocal()          # each lead gets its own DB session
        try:
            # ---------- 1. Deduplication ----------
            existing = (
                db.query(Lead)
                .filter(Lead.content_hash == h)
                .order_by(Lead.created_at)
                .first()
            )
            if existing:
                existing.trace = (existing.trace or []) + [
                    make_event(
                        "duplicate", True,
                        f"same text received again via {channel}; not reprocessed",
                    )
                ]
                db.commit()
                db.refresh(existing)
                return lead_to_response(existing, duplicate=True)

            trace = [
                make_event(
                    "received", True,
                    f"channel={channel}, source={source}, {len(raw_text)} chars",
                )
            ]

            # ---------- 2. Extraction (LLM) ----------
            try:
                # extract_lead is slow and blocking, so run it in a thread
                extracted, llm_trace, llm_failed = await asyncio.to_thread(
                    extract_lead, raw_text, source
                )
                trace += llm_trace
            except Exception as err:
                extracted = fallback_extraction(type(err).__name__)
                llm_failed = True
                trace.append(make_event("llm_extraction", False, f"crashed: {type(err).__name__}"))

            # ---------- 3. Enrichment ----------
            enrichment, enrich_trace = await enrich_lead(
                extracted.email, extracted.company_domain
            )
            trace += enrich_trace

            # ---------- 4. Routing ----------
            try:
                status, reason = route(extracted, enrichment, raw_text, llm_failed)
            except Exception as err:
                status, reason = "NEEDS_REVIEW", f"routing error: {type(err).__name__}"
            trace.append(make_event("routing", True, f"{status}: {reason}"))

            # ---------- 5. Save ----------
            lead = Lead(
                source=source,
                raw_text=raw_text,
                external_id=external_id,
                channel=channel,
                content_hash=h,
                extracted=extracted.model_dump(),
                enrichment=enrichment,
                status=status,
                routing_reason=reason,
                confidence_score=extracted.confidence_score,
                trace=trace,
            )
            db.add(lead)
            db.commit()
            db.refresh(lead)

            # ---------- 6. Outbound webhook ----------
            if status == "AUTO_QUALIFIED":
                await deliver_webhook(db, lead)
                db.refresh(lead)

            return lead_to_response(lead)
        finally:
            db.close()