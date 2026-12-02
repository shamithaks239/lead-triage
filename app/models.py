import uuid
from datetime import datetime, timezone
from sqlalchemy import Column, String, Text, DateTime, Float, JSON, Boolean, Integer
from app.database import Base
def now_utc():
    return datetime.now(timezone.utc)
def new_id():
    return str(uuid.uuid4())
class Lead(Base):
    __tablename__ = "leads"
    id = Column(String, primary_key=True, default=new_id)
    # --- Input --
    source = Column(String, nullable=False)          # email | form | dm | transcript
    raw_text = Column(Text, nullable=False)
    external_id = Column(String, nullable=True)      # optional id from CSV
    channel = Column(String, default="ui")           # ui | csv | webhook
    content_hash = Column(String, index=True)        # used for deduplication
    # --- Results of each pipeline stage (stored as JSON) --
    extracted = Column(JSON, nullable=True)
    enrichment = Column(JSON, nullable=True)
    # --- Routing --
    status = Column(String, default="NEEDS_REVIEW", index=True)
    routing_reason = Column(Text, default="")
    confidence_score = Column(Float, nullable=True)
    # --- Outbound webhook delivery --
    webhook_status = Column(String, default="NOT_SENT")   # NOT_SENT | SENT | FAILED
    webhook_http_code = Column(Integer, nullable=True)
    webhook_response = Column(Text, nullable=True)
    webhook_attempts = Column(Integer, default=0)
    # --- Audit trail --
    trace = Column(JSON, default=list)               # list of step-by-step events
    is_duplicate_of = Column(String, nullable=True)
    created_at = Column(DateTime(timezone=True), default=now_utc)
    updated_at = Column(DateTime(timezone=True), default=now_utc, onupdate=now_utc)

class Setting(Base):
    """Tiny key-value table. We use it to store the outbound webhook URL."""
    __tablename__ = "settings"
    key = Column(String, primary_key=True)
    value = Column(Text, nullable=True)