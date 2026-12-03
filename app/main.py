import csv
import io
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, File, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import ValidationError
from sqlalchemy import func
from sqlalchemy.orm import Session

from app import batch
from app import models  # noqa: F401  (registers the tables)
from app.database import Base, engine, get_db
from app.enrich import enrich_lead
from app.llm import TRACKED_FIELDS, make_event
from app.models import Lead, now_utc
from app.pipeline import process_lead
from app.schemas import Extracted, ExtractedEdit, SettingsUpdate
from app.webhook import (
    deliver_webhook, get_webhook_url, set_webhook_url, validate_webhook_url,
)

Base.metadata.create_all(bind=engine)

app = FastAPI(title="Lead Intake & Triage Pipeline")

STATIC_DIR = Path(__file__).parent / "static"
MAX_BODY_BYTES = 200_000

STATUS_FILTERS = {
    "all": None,
    "auto_qualified": "AUTO_QUALIFIED",
    "needs_review": "NEEDS_REVIEW",
    "approved": "APPROVED",
    "rejected": "REJECTED",
}


# ---------- Helpers ----------

def fail(status_code: int, message: str, **extra) -> JSONResponse:
    """Every error in this API has the same shape: {"error": "..."}"""
    return JSONResponse(status_code=status_code, content={"error": message, **extra})


def parse_status(value: Optional[str]) -> Optional[str]:
    key = (value or "all").strip().lower()
    if key not in STATUS_FILTERS:
        raise ValueError(f"status must be one of: {', '.join(STATUS_FILTERS)}")
    return STATUS_FILTERS[key]


def filtered_query(db: Session, status: Optional[str], q: Optional[str]):
    query = db.query(Lead)
    wanted = parse_status(status)
    if wanted:
        query = query.filter(Lead.status == wanted)
    if q and q.strip():
        query = query.filter(Lead.raw_text.ilike(f"%{q.strip()[:100]}%"))
    return query


def lead_summary(lead: Lead) -> dict:
    e = lead.extracted or {}
    return {
        "lead_id": lead.id,
        "created_at": lead.created_at.isoformat() if lead.created_at else None,
        "source": lead.source,
        "channel": lead.channel,
        "status": lead.status,
        "contact_name": e.get("contact_name"),
        "email": e.get("email"),
        "company_name": e.get("company_name"),
        "intent": e.get("intent"),
        "urgency": e.get("urgency"),
        "confidence_score": e.get("confidence_score"),
        "summary": e.get("summary"),
        "routing_reason": lead.routing_reason,
        "webhook_status": lead.webhook_status,
    }


def lead_detail(lead: Lead) -> dict:
    return {
        **lead_summary(lead),
        "external_id": lead.external_id,
        "raw_text": lead.raw_text,
        "extracted": lead.extracted,
        "enrichment": lead.enrichment,
        "webhook": {
            "status": lead.webhook_status,
            "http_code": lead.webhook_http_code,
            "response": lead.webhook_response,
            "attempts": lead.webhook_attempts,
        },
        "trace": lead.trace or [],
        "updated_at": lead.updated_at.isoformat() if lead.updated_at else None,
    }


def change_status(db: Session, lead: Lead, new_status: str, note: str) -> bool:
    """Move NEEDS_REVIEW -> new_status in ONE atomic step.
    Returns False if someone else already changed it (so a double-click can't fire twice)."""
    new_trace = (lead.trace or []) + [make_event("review", True, note)]
    changed = (
        db.query(Lead)
        .filter(Lead.id == lead.id, Lead.status == "NEEDS_REVIEW")
        .update({"status": new_status, "trace": new_trace, "updated_at": now_utc()})
    )
    db.commit()
    db.refresh(lead)
    return changed == 1


# ---------- Error handlers (always return JSON) ----------

@app.exception_handler(RequestValidationError)
async def validation_error_handler(request: Request, exc: RequestValidationError):
    details = [f"{'.'.join(str(x) for x in err['loc'])}: {err['msg']}" for err in exc.errors()]
    return fail(400, "invalid request", details=details)


@app.exception_handler(Exception)
async def unexpected_error_handler(request: Request, exc: Exception):
    return fail(500, "internal server error")


# ---------- Ingest ----------

async def handle_ingest(request: Request, channel: str):
    length = request.headers.get("content-length")
    if length and length.isdigit() and int(length) > MAX_BODY_BYTES:
        return fail(413, "request body too large")

    try:
        body = await request.json()
    except Exception:
        return fail(400, "request body must be valid JSON")
    if not isinstance(body, dict):
        return fail(400, "request body must be a JSON object")

    raw_text = body.get("raw_text")
    if not isinstance(raw_text, str) or not raw_text.strip():
        return fail(400, "raw_text is required and must be a non-empty string", field="raw_text")
    if len(raw_text) > batch.MAX_RAW_TEXT_CHARS:
        return fail(400, f"raw_text is longer than {batch.MAX_RAW_TEXT_CHARS} characters",
                    field="raw_text")

    source = body.get("source")
    source = source.strip().lower() if isinstance(source, str) else ""
    if source not in batch.VALID_SOURCES:
        source = "form"                     # be forgiving about the source label

    ext = body.get("external_id")
    external_id = str(ext)[:100] if ext not in (None, "") else None

    result = await process_lead(source, raw_text, external_id, channel=channel)
    return JSONResponse(result, status_code=200 if result["duplicate"] else 201)


@app.post("/api/ingest")
async def ingest(request: Request):
    return await handle_ingest(request, "webhook")


@app.post("/api/leads")
async def submit_from_ui(request: Request):
    return await handle_ingest(request, "ui")


# ---------- CSV batch ----------

@app.post("/api/batch")
async def upload_batch(file: UploadFile = File(...)):
    content = await file.read(batch.MAX_CSV_BYTES + 1)
    if len(content) > batch.MAX_CSV_BYTES:
        return fail(413, f"file is larger than {batch.MAX_CSV_BYTES // 1000} KB")
    try:
        rows = batch.parse_csv(content)
    except batch.BatchError as err:
        return fail(400, str(err))

    state = batch.start_batch(rows, file.filename or "upload.csv")
    snap = batch.snapshot(state)
    return JSONResponse(
        {"batch_id": state["batch_id"], "total": state["total"],
         "invalid_rows": snap["summary"]["invalid_rows"]},
        status_code=202,
    )


@app.get("/api/batch/{batch_id}")
def batch_progress(batch_id: str):
    state = batch.BATCHES.get(batch_id)
    if not state:
        return fail(404, "batch not found (the server may have restarted); "
                         "leads that were processed are saved in the dashboard")
    return batch.snapshot(state)


# ---------- Dashboard ----------

@app.get("/api/leads")
def list_leads(status: str = "all", q: Optional[str] = None,
               limit: int = 100, offset: int = 0, db: Session = Depends(get_db)):
    try:
        query = filtered_query(db, status, q)
    except ValueError as err:
        return fail(400, str(err))

    limit = max(1, min(limit, 500))
    offset = max(0, offset)
    total = query.count()
    rows = query.order_by(Lead.created_at.desc()).offset(offset).limit(limit).all()

    counts = {"ALL": 0, "AUTO_QUALIFIED": 0, "NEEDS_REVIEW": 0, "APPROVED": 0, "REJECTED": 0}
    for st, n in db.query(Lead.status, func.count(Lead.id)).group_by(Lead.status).all():
        counts[st] = n
        counts["ALL"] += n

    return {"total": total, "counts": counts, "leads": [lead_summary(r) for r in rows]}


@app.get("/api/leads/{lead_id}")
def get_lead(lead_id: str, db: Session = Depends(get_db)):
    lead = db.get(Lead, lead_id)
    if not lead:
        return fail(404, "lead not found")
    return lead_detail(lead)


# ---------- Review actions ----------

@app.patch("/api/leads/{lead_id}")
async def edit_lead(lead_id: str, body: ExtractedEdit, db: Session = Depends(get_db)):
    lead = db.get(Lead, lead_id)
    if not lead:
        return fail(404, "lead not found")
    if lead.status != "NEEDS_REVIEW":
        return fail(409, f"only NEEDS_REVIEW leads can be edited (current: {lead.status})")

    edits = body.model_dump(exclude_unset=True)
    if not edits:
        return fail(400, "no fields to edit")

    merged = {**(lead.extracted or {}), **edits}
    try:
        new = Extracted.model_validate(merged)       # same cleaning rules as the LLM output
    except ValidationError:
        return fail(400, "one or more edited values are invalid")
    new.missing_fields = [f for f in TRACKED_FIELDS if getattr(new, f) in (None, "")]

    # The email or domain may have changed, so re-run the live checks
    enrichment, enrich_trace = await enrich_lead(new.email, new.company_domain)

    lead.extracted = new.model_dump()
    lead.enrichment = enrichment
    lead.trace = (lead.trace or []) + [
        make_event("review_edit", True, f"reviewer edited: {', '.join(edits.keys())}")
    ] + enrich_trace
    db.commit()
    db.refresh(lead)
    return lead_detail(lead)


@app.post("/api/leads/{lead_id}/approve")
async def approve_lead(lead_id: str, db: Session = Depends(get_db)):
    lead = db.get(Lead, lead_id)
    if not lead:
        return fail(404, "lead not found")
    if lead.status == "APPROVED":
        return lead_detail(lead)                    # already approved: do nothing again
    if lead.status != "NEEDS_REVIEW":
        return fail(409, f"only NEEDS_REVIEW leads can be approved (current: {lead.status})")

    if not change_status(db, lead, "APPROVED", "approved by reviewer"):
        return fail(409, "lead was already reviewed by someone else")

    await deliver_webhook(db, lead)
    db.refresh(lead)
    return lead_detail(lead)


@app.post("/api/leads/{lead_id}/reject")
def reject_lead(lead_id: str, db: Session = Depends(get_db)):
    lead = db.get(Lead, lead_id)
    if not lead:
        return fail(404, "lead not found")
    if lead.status == "REJECTED":
        return lead_detail(lead)
    if lead.status != "NEEDS_REVIEW":
        return fail(409, f"only NEEDS_REVIEW leads can be rejected (current: {lead.status})")

    if not change_status(db, lead, "REJECTED", "rejected by reviewer"):
        return fail(409, "lead was already reviewed by someone else")
    return lead_detail(lead)


@app.post("/api/leads/{lead_id}/retry-webhook")
async def retry_webhook(lead_id: str, db: Session = Depends(get_db)):
    lead = db.get(Lead, lead_id)
    if not lead:
        return fail(404, "lead not found")
    if lead.status not in ("AUTO_QUALIFIED", "APPROVED"):
        return fail(409, "only AUTO_QUALIFIED or APPROVED leads are sent to the webhook")
    if lead.webhook_status == "SENT":
        return fail(409, "this lead was already delivered successfully")

    await deliver_webhook(db, lead)
    db.refresh(lead)
    return lead_detail(lead)


# ---------- Settings ----------

@app.get("/api/settings")
def read_settings(db: Session = Depends(get_db)):
    return {"webhook_url": get_webhook_url(db)}


@app.put("/api/settings")
async def update_settings(body: SettingsUpdate, db: Session = Depends(get_db)):
    url = (body.webhook_url or "").strip()
    if not url:
        set_webhook_url(db, None)
        return {"webhook_url": None}
    problem = await validate_webhook_url(url)
    if problem:
        return fail(400, problem)
    set_webhook_url(db, url)
    return {"webhook_url": url}


# ---------- Export ----------

EXPORT_COLUMNS = [
    "lead_id", "created_at", "status", "source", "channel", "contact_name", "email",
    "company_name", "company_domain", "intent", "urgency", "budget", "summary",
    "confidence_score", "missing_fields", "domain_valid", "is_free_email",
    "website_live", "website_status_code", "website_title", "routing_reason",
    "webhook_status", "webhook_http_code", "raw_text",
]


def safe_cell(value) -> str:
    """Stops spreadsheet formula injection (cells starting with = + - @)."""
    if value is None:
        return ""
    text = str(value)
    if text and text[0] in "=+-@\t\r":
        return "'" + text
    return text


@app.get("/api/export.csv")
def export_csv(status: str = "all", q: Optional[str] = None, db: Session = Depends(get_db)):
    try:
        query = filtered_query(db, status, q)
    except ValueError as err:
        return fail(400, str(err))

    out = io.StringIO()
    writer = csv.writer(out)
    writer.writerow(EXPORT_COLUMNS)
    for lead in query.order_by(Lead.created_at.desc()).limit(5000).all():
        e, enr = lead.extracted or {}, lead.enrichment or {}
        row = {
            "lead_id": lead.id,
            "created_at": lead.created_at.isoformat() if lead.created_at else "",
            "status": lead.status, "source": lead.source, "channel": lead.channel,
            "contact_name": e.get("contact_name"), "email": e.get("email"),
            "company_name": e.get("company_name"), "company_domain": e.get("company_domain"),
            "intent": e.get("intent"), "urgency": e.get("urgency"), "budget": e.get("budget"),
            "summary": e.get("summary"), "confidence_score": e.get("confidence_score"),
            "missing_fields": "|".join(e.get("missing_fields") or []),
            "domain_valid": enr.get("domain_valid"), "is_free_email": enr.get("is_free_email"),
            "website_live": enr.get("website_live"),
            "website_status_code": enr.get("website_status_code"),
            "website_title": enr.get("website_title"),
            "routing_reason": lead.routing_reason,
            "webhook_status": lead.webhook_status, "webhook_http_code": lead.webhook_http_code,
            "raw_text": lead.raw_text,
        }
        writer.writerow([safe_cell(row[c]) for c in EXPORT_COLUMNS])

    name = (status or "all").strip().lower()
    return Response(
        content="\ufeff" + out.getvalue(),          # BOM so Excel reads UTF-8 correctly
        media_type="text/csv",
        headers={"Content-Disposition": f'attachment; filename="leads_{name}.csv"'},
    )


# ---------- Frontend ----------

@app.get("/api/health")
def health():
    return {"ok": True}


app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


@app.get("/")
def home():
    return FileResponse(STATIC_DIR / "index.html")