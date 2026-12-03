import time
import httpx

client = httpx.Client(base_url="http://127.0.0.1:8000", timeout=90)


def check(name, ok, extra=""):
    print(f"{'PASS' if ok else 'FAIL'}  {name}  {extra}")


print("\n--- 1. Bad input to /api/ingest must give 400 + JSON error ---")
bad = [
    ("missing raw_text", dict(json={"source": "email"})),
    ("empty raw_text", dict(json={"raw_text": ""})),
    ("whitespace raw_text", dict(json={"raw_text": "   "})),
    ("number raw_text", dict(json={"raw_text": 12345})),
    ("null raw_text", dict(json={"raw_text": None})),
    ("JSON list body", dict(json=["x"])),
    ("invalid JSON", dict(content=b"{not json", headers={"Content-Type": "application/json"})),
]
for name, kwargs in bad:
    r = client.post("/api/ingest", **kwargs)
    check(name, r.status_code == 400 and "error" in r.json(), f"-> {r.status_code} {r.text[:80]}")

print("\n--- 2. Good ingest + duplicate ---")
text = ("Hey team, I'm Rohan from Acme Logistics (rohan@acmelogistics.io). Looking to "
        "automate our invoice processing ASAP. Budget around $8k, need something live next month.")
r = client.post("/api/ingest", json={"source": "email", "raw_text": text})
body = r.json()
check("first submit is 201 (or 200 if you re-ran)", r.status_code in (200, 201), f"-> {r.status_code}")
needed = {"lead_id", "status", "extracted", "enrichment", "routing_reason"}
check("response has the required fields", needed <= set(body))
print("   status:", body.get("status"), "|", body.get("routing_reason"))
r2 = client.post("/api/ingest", json={"source": "dm", "raw_text": text.upper() + "  "})
check("same text again is a duplicate with the same id",
      r2.status_code == 200 and r2.json()["duplicate"] and r2.json()["lead_id"] == body["lead_id"])

print("\n--- 3. Review flow (free-email lead) ---")
clinic = ("hey do u guys build custom ai agents? we might need one for our clinic soon, "
          "let me know pricing. reach me at doc.rahul99@gmail.com")
r = client.post("/api/leads", json={"source": "form", "raw_text": clinic})
lead_id = r.json()["lead_id"]
detail = client.get(f"/api/leads/{lead_id}").json()
print("   status:", detail["status"], "|", detail["routing_reason"])
check("detail includes a trace", len(detail["trace"]) >= 3)
if detail["status"] == "NEEDS_REVIEW":
    r = client.patch(f"/api/leads/{lead_id}", json={"company_name": "Rahul Clinic"})
    check("edit works", r.status_code == 200 and r.json()["extracted"]["company_name"] == "Rahul Clinic")
    r = client.post(f"/api/leads/{lead_id}/approve")
    check("approve -> APPROVED", r.status_code == 200 and r.json()["status"] == "APPROVED")
    print("   webhook:", r.json()["webhook"])
    r = client.post(f"/api/leads/{lead_id}/approve")
    check("approve again is harmless (200)", r.status_code == 200)
    r = client.post(f"/api/leads/{lead_id}/reject")
    check("reject after approve is refused (409)", r.status_code == 409)
else:
    print("   (skipped: this lead was already reviewed. Delete leads.db to re-test)")

print("\n--- 4. Settings are protected ---")
r = client.put("/api/settings", json={"webhook_url": "http://localhost:9000/hook"})
check("localhost webhook URL refused", r.status_code == 400, r.text[:90])
r = client.put("/api/settings", json={"webhook_url": "http://169.254.169.254/latest"})
check("cloud-metadata URL refused", r.status_code == 400, r.text[:90])

print("\n--- 5. CSV batch ---")
CSV = '''source,raw_text,external_id
email,"Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai",A1
form,"BUY CHEAP FOLLOWERS NOW CLICK HERE!!!",A2
dm,"looking for help with a billing bug on our account, no email attached",A3
fax,"valid text but bad source",A4
form,,A5
form,this row has an unquoted comma, so it is malformed,A6
email,"Hi, I'm Aarav from Northstar Robotics (northstar.ai). Need a custom workflow integration by next month, budget $12k. Reach me at aarav@northstar.ai",A7
'''
r = client.post("/api/batch", files={"file": ("test.csv", CSV, "text/csv")})
check("upload accepted (202)", r.status_code == 202, r.text)
batch_id = r.json()["batch_id"]
for _ in range(60):
    p = client.get(f"/api/batch/{batch_id}").json()
    print(f"   progress {p['done']}/{p['total']}")
    if p["finished"]:
        break
    time.sleep(2)
for row in p["rows"]:
    print(f"   row {row['row']}: {row['state']:10} {row['status'] or '':15} dup={row['duplicate']} {row['error'] or ''}")
print("   summary:", p["summary"])
check("batch finished", p["finished"])
check("3 bad rows isolated (A4, A5, A6)", p["summary"]["invalid_rows"] == 3)

r = client.post("/api/batch", files={"file": ("bad.csv", "name,text\nx,y\n", "text/csv")})
check("wrong header -> 400 with clear message", r.status_code == 400, r.text[:110])

print("\n--- 6. Dashboard filters + export ---")
r = client.get("/api/leads?status=needs_review")
check("filter works", r.status_code == 200, f"-> total {r.json()['total']}, counts {r.json()['counts']}")
check("bad filter -> 400", client.get("/api/leads?status=nonsense").status_code == 400)
r = client.get("/api/export.csv?status=all")
check("export is CSV", r.status_code == 200 and "text/csv" in r.headers["content-type"])
print("   header line:", r.text.lstrip("\ufeff").splitlines()[0][:80], "...")