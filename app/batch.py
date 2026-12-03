import asyncio
import csv
import io
import uuid
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from app.config import settings
from app.pipeline import process_lead

VALID_SOURCES = {"email", "form", "dm", "transcript"}
REQUIRED_COLUMNS = ["source", "raw_text"]
MAX_CSV_BYTES = 1_000_000
MAX_RAW_TEXT_CHARS = 20_000

# Rate limit: at most one lead STARTS every 2 seconds (about 30 per minute),
# which stays under typical free-tier LLM limits.
START_GAP_SECONDS = 2.0

MAX_STORED_BATCHES = 20
BATCHES: Dict[str, Dict[str, Any]] = {}     # batch progress lives in memory
_tasks = set()                              # keeps background tasks alive


class BatchError(Exception):
    """A problem with the whole file (bad header, too big, not text...)."""


# ---------- 1. Reading and validating the CSV ----------

def check_row(row_no, cells, n_cols, i_source, i_text, i_ext) -> Dict[str, Any]:
    error: Optional[str] = None

    if len(cells) > n_cols:
        error = (f"row has {len(cells)} cells but the header has {n_cols} "
                 f"(unquoted comma inside raw_text?)")

    source = cells[i_source].strip().lower() if i_source < len(cells) else ""
    raw_text = cells[i_text] if i_text < len(cells) else ""
    external_id = None
    if i_ext is not None and i_ext < len(cells):
        external_id = cells[i_ext].strip()[:100] or None

    if not error:
        if source not in VALID_SOURCES:
            error = f"invalid source '{source[:30]}' (use email, form, dm or transcript)"
        elif not raw_text.strip():
            error = "raw_text is empty"
        elif len(raw_text) > MAX_RAW_TEXT_CHARS:
            error = f"raw_text is longer than {MAX_RAW_TEXT_CHARS} characters"

    return {"row": row_no, "source": source, "raw_text": raw_text,
            "external_id": external_id, "error": error}


def parse_csv(content: bytes) -> List[Dict[str, Any]]:
    try:
        text = content.decode("utf-8-sig")     # also removes Excel's hidden BOM
    except UnicodeDecodeError:
        raise BatchError("file is not valid UTF-8; re-save it as 'CSV UTF-8'")

    reader = csv.reader(io.StringIO(text))
    try:
        header = next(reader, None)
    except csv.Error as err:
        raise BatchError(f"could not read the header row: {err}")

    if not header or not any(h.strip() for h in header):
        raise BatchError("CSV is empty or has no header row")

    cols = [h.strip().lower() for h in header]
    missing = [c for c in REQUIRED_COLUMNS if c not in cols]
    if missing:
        raise BatchError(
            f"missing required column(s): {', '.join(missing)}. "
            f"Found: {', '.join(c for c in cols if c) or 'none'}"
        )

    i_source, i_text = cols.index("source"), cols.index("raw_text")
    i_ext = cols.index("external_id") if "external_id" in cols else None

    rows: List[Dict[str, Any]] = []
    row_no = 0
    while True:
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as err:
            row_no += 1
            rows.append({"row": row_no, "source": "", "raw_text": "", "external_id": None,
                         "error": f"unreadable row ({err}); later rows were not read"})
            break

        if not any(c.strip() for c in cells):   # skip fully blank lines
            continue
        row_no += 1
        if row_no > settings.csv_max_rows:
            raise BatchError(f"too many rows (maximum {settings.csv_max_rows} per file)")
        rows.append(check_row(row_no, cells, len(cols), i_source, i_text, i_ext))

    if not rows:
        raise BatchError("CSV has a header but no data rows")
    return rows


# ---------- 2. Processing in the background ----------

async def _run(state: Dict[str, Any], rows: List[Dict[str, Any]], entries: List[Dict[str, Any]]):
    sem = asyncio.Semaphore(settings.csv_concurrency)   # max leads at once
    pace = asyncio.Lock()                               # spaces out the starts

    async def worker(item: Dict[str, Any], entry: Dict[str, Any]):
        async with sem:
            async with pace:
                await asyncio.sleep(START_GAP_SECONDS)
            entry["state"] = "processing"
            try:
                result = await process_lead(
                    item["source"], item["raw_text"], item["external_id"], channel="csv"
                )
                entry.update(state="done", lead_id=result["lead_id"],
                             status=result["status"], duplicate=result["duplicate"])
            except Exception as err:        # one bad row must never stop the others
                entry.update(state="failed", error=f"{type(err).__name__} while processing")
            finally:
                state["done"] += 1

    try:
        pending = [(r, e) for r, e in zip(rows, entries) if not r["error"]]
        await asyncio.gather(*[worker(r, e) for r, e in pending])
    finally:
        state["finished"] = True


def start_batch(rows: List[Dict[str, Any]], filename: str) -> Dict[str, Any]:
    entries = [{
        "row": r["row"],
        "preview": r["raw_text"].strip()[:70],
        "state": "invalid" if r["error"] else "pending",
        "error": r["error"],
        "lead_id": None, "status": None, "duplicate": False,
    } for r in rows]

    batch_id = uuid.uuid4().hex[:12]
    state = {
        "batch_id": batch_id,
        "filename": filename[:100],
        "total": len(rows),
        "done": sum(1 for e in entries if e["state"] == "invalid"),
        "finished": False,
        "created_at": datetime.now(timezone.utc).isoformat(),
        "rows": entries,
    }
    BATCHES[batch_id] = state
    while len(BATCHES) > MAX_STORED_BATCHES:        # forget the oldest batches
        BATCHES.pop(next(iter(BATCHES)))

    task = asyncio.create_task(_run(state, rows, entries))
    _tasks.add(task)
    task.add_done_callback(_tasks.discard)
    return state


def snapshot(state: Dict[str, Any]) -> Dict[str, Any]:
    counts = {"AUTO_QUALIFIED": 0, "NEEDS_REVIEW": 0, "REJECTED": 0}
    duplicates = invalid = failed = 0
    for r in state["rows"]:
        if r["state"] == "done":
            counts[r["status"]] = counts.get(r["status"], 0) + 1
            duplicates += 1 if r["duplicate"] else 0
        elif r["state"] == "invalid":
            invalid += 1
        elif r["state"] == "failed":
            failed += 1
    return {**state, "summary": {**counts, "duplicates": duplicates,
                                 "invalid_rows": invalid, "failed_rows": failed}}