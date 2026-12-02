from fastapi import FastAPI
from app.database import Base, engine
from app import models  # noqa: F401  (importing registers the tables)
# Create tables if they don't exist yet
Base.metadata.create_all(bind=engine)
app = FastAPI(title="Lead Intake & Triage Pipeline")
@app.get("/api/health")
def health():
    return {"ok": True}