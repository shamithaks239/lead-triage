from typing import List, Literal, Optional
from pydantic import BaseModel, Field, field_validator
Intent = Literal["SALES", "PARTNERSHIP", "SUPPORT", "SPAM", "UNKNOWN"]
Urgency = Literal["HIGH", "MEDIUM", "LOW"]
class Extracted(BaseModel):
    """What the LLM must return. Anything else gets rejected or fixed."""
    contact_name: Optional[str] = None
    email: Optional[str] = None
    company_name: Optional[str] = None
    company_domain: Optional[str] = None
    intent: Intent = "UNKNOWN"
    urgency: Urgency = "LOW"
    budget: Optional[str] = None
    summary: str = ""
    confidence_score: float = Field(default=0.0, ge=0.0, le=1.0)
    missing_fields: List[str] = Field(default_factory=list)
    # Turn empty strings / "null" / "N/A" into real None (LLMs do this a lot)
    @field_validator(
        "contact_name", "email", "company_name", "company_domain", "budget",
        mode="before",
    )
    @classmethod
    def blank_to_none(cls, v):
        if v is None:
            return None
        if not isinstance(v, str):
            return str(v)
        v = v.strip()
        if v.lower() in {"", "null", "none", "n/a", "na", "unknown", "not provided"}:
            return None
        return v
    @field_validator("email", mode="after")
    @classmethod
    def lowercase_email(cls, v):
        return v.lower() if v else v
    @field_validator("company_domain", mode="after")
    @classmethod
    def clean_domain(cls, v):
        if not v:
            return v
        v = v.lower().strip()
        for prefix in ("https://", "http://"):
            if v.startswith(prefix):
                v = v[len(prefix):]
        if v.startswith("www."):
            v = v[4:]
        return v.split("/")[0]

class IngestRequest(BaseModel):
    source: Literal["email", "form", "dm", "transcript"] = "form"
    raw_text: str
    external_id: Optional[str] = None
class SettingsUpdate(BaseModel):
    webhook_url: Optional[str] = None
class ExtractedEdit(BaseModel):
    """Fields a reviewer is allowed to edit before approving."""
    contact_name: Optional[str] = None
    email: Optional[str] = None
    company_name: Optional[str] = None
    company_domain: Optional[str] = None
    intent: Optional[Intent] = None
    urgency: Optional[Urgency] = None
    budget: Optional[str] = None
    summary: Optional[str] = None