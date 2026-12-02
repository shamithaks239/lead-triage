import re
from typing import Any, Dict, Tuple

from app.schemas import Extracted

AUTO_QUALIFY_MIN_CONFIDENCE = 0.75
GIBBERISH_MAX_CONFIDENCE = 0.3

# Phrases that try to give orders to the AI instead of describing a business need
INJECTION_RE = re.compile(
    r"(ignore|disregard|forget)\s+(all\s+|any\s+|the\s+)?(previous|prior|above|earlier)\s+"
    r"(instructions|prompts?|rules)"
    r"|system\s+prompt|you\s+are\s+now|mark\s+(this|me|it)\s+as"
    r"|set\s+(the\s+)?(status|intent|confidence)",
    re.IGNORECASE,
)


def route(
    e: Extracted, enr: Dict[str, Any], raw_text: str, llm_failed: bool
) -> Tuple[str, str]:
    """Pure function: same inputs always give the same (status, reason)."""

    # 1) If extraction broke, a human must look. Never auto-reject a lead
    #    just because our tools failed.
    if llm_failed:
        return "NEEDS_REVIEW", "automatic extraction failed; a human must review"

    # 2) REJECTED rules
    if e.intent == "SPAM":
        return "REJECTED", "classified as SPAM"
    if e.intent == "UNKNOWN" and e.confidence_score < GIBBERISH_MAX_CONFIDENCE:
        return "REJECTED", (
            f"no actionable business request (intent UNKNOWN, "
            f"confidence {e.confidence_score:.2f})"
        )

    # 3) Instruction-like text can never be auto-qualified
    if INJECTION_RE.search(raw_text):
        return "NEEDS_REVIEW", (
            "text contains instruction-like phrases (possible prompt injection); "
            "human review required"
        )

    # 4) Check every AUTO_QUALIFIED condition and collect what fails
    problems = []

    if e.intent not in ("SALES", "PARTNERSHIP"):
        problems.append(f"intent is {e.intent}, which needs a human")
    if e.confidence_score < AUTO_QUALIFY_MIN_CONFIDENCE:
        problems.append(
            f"confidence {e.confidence_score:.2f} is below {AUTO_QUALIFY_MIN_CONFIDENCE}"
        )

    is_free = bool(enr.get("is_free_email"))
    email_verified = bool(
        e.email and not is_free and enr.get("domain_valid") and enr.get("has_mx")
    )
    website_verified = bool(e.email and not is_free and enr.get("website_live"))

    if not e.email:
        problems.append("no contact email")
    elif is_free:
        problems.append("sender uses a free email provider")
    elif not (email_verified or website_verified):
        problems.append("could not verify the email domain or the company website")

    if problems:
        return "NEEDS_REVIEW", "; ".join(problems)

    how = "email domain has MX records" if email_verified else "company website is live"
    return "AUTO_QUALIFIED", (
        f"intent {e.intent}, confidence {e.confidence_score:.2f}, "
        f"business email present, {how}"
    )
