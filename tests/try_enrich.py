import asyncio
import json
from app.enrich import enrich_lead

CASES = [
    ("neha@freightpulse.com", "freightpulse.com"),
    ("doc.rahul99@gmail.com", None),
    ("x@example.com", "example.com"),
    ("a@google.com", "google.com"),
    ("a@thisdomaindoesnotexist98765.com", "thisdomaindoesnotexist98765.com"),
    (None, "localhost"),
    (None, "127.0.0.1"),
    (None, "169.254.169.254"),
    (None, "evil.com@127.0.0.1"),
    (None, None),
]


async def main():
    for email, domain in CASES:
        enrichment, trace = await enrich_lead(email, domain)
        print("=" * 70)
        print(f"INPUT  email={email}  domain={domain}")
        print(json.dumps(enrichment, indent=2))


asyncio.run(main())