# normalize.py
# Reads all data/*_raw.json → cleans each field → stores in snapshots/listings_YYYY-MM-DD.db
#
# Run:    python -m pipeline.normalize
# Output: snapshots/listings_YYYY-MM-DD.db  (only if data changed vs last snapshot)
#         snapshots/latest.txt              (updated to new date if snapshot was written)

import hashlib
import json
import re
import shutil
import sqlite3
from datetime import date
from pathlib import Path

DATA_DIR      = Path("data")
SNAPSHOTS_DIR = Path("snapshots")
SNAPSHOTS_DIR.mkdir(exist_ok=True)


# ── Helpers ──────────────────────────────────────────────────────────────────

def optional_text(record: dict, field: str) -> str:
    """Treat missing/null optional text as empty, without coercing malformed data."""
    value = record.get(field)
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{field}: expected a string or null")
    return value.strip()


def parse_price_range(value: str) -> tuple[int | None, int | None]:
    """
    Parse a price string into a (low, high) integer pair.

    Single value  → both bounds are the same number:
        "900"       → (900, 900)
        "1650"      → (1650, 1650)

    Range value   → split into low and high:
        "875-900"   → (875, 900)
        "3500-3600" → (3500, 3600)

    Empty / unparseable → (None, None)
    """
    if not value:
        return None, None
    numbers = re.findall(r'\d+', str(value))
    if not numbers:
        return None, None
    low  = int(numbers[0])
    high = int(numbers[-1])
    return low, high


def parse_int(value: str) -> int | None:
    try:
        return int(value) if value else None
    except (ValueError, TypeError):
        return None


def parse_float(value: str) -> float | None:
    try:
        return float(value) if value else None
    except (ValueError, TypeError):
        return None


def format_price_range(low: int | None, high: int | None) -> str:
    if low is None:
        return "unknown"
    if low == high:
        return f"${low}"
    return f"${low}–${high}"


# ── Manual-price policy ──────────────────────────────────────────────────────

# Bankier's true unit prices live only on its per-building microsites, which sit
# behind a Cloudflare bot challenge this project does not bypass (see
# design-docs/ai-pipeline-implementation-phases/phase-9.4-bankier-scraper.md).
# The homepage search widget we do scrape advertises rent numbers that lag those
# microsites badly (July 2026: widget said $720/bed for a 4BR/3BA the microsite
# listed at $900/bed), so its prices are dropped here rather than published
# wrong. price_note carries the user-facing explanation into every surface
# (cards, table, map, chat); the widget's "Pricing unavailable" → Leased
# inference in the scraper is unaffected.
MANUAL_PRICE_NOTES = {
    "Bankier Apartments": (
        "Manual price search required. Scraping prices is not allowed on "
        "Bankier, check the building website for current rates."
    ),
}


# ── Availability window policy ───────────────────────────────────────────────

# Academic-year student companies whose sites publish exact lease-start dates
# ("Available August 21, 2026", "Available July 28, 2026 (8 units left)",
# "Available September 15, 2026") or a transient "Available now". Their whole
# 2026-27 inventory turns over in the fall, so students filtering the August
# 2026 window must see all of it — exact dates fragment the results (a Seven07
# unit whose lease starts July 28 is a fall listing the August filter would
# miss). Collapse every available unit to the shared August 2026 window,
# keeping the immediate-move-in signal (the Now filter still finds those) and
# any "(N units left)" annotation. "Leased" and empty strings pass through.
FALL_2026_WINDOW_COMPANIES = {
    "Smile Student Living",
    "Seven07",
    "JSJ Property Management",
}


def apply_fall_window(company: str, availability: str) -> str:
    if company not in FALL_2026_WINDOW_COMPANIES:
        return availability
    if not availability or "leased" in availability.lower():
        return availability
    note_m = re.search(r"\(([^)]+)\)", availability)
    note   = f" ({note_m.group(1)})" if note_m else ""
    if re.search(r"available\s+now", availability, re.IGNORECASE):
        return f"Available August 2026, Immediate Move-In{note}"
    return f"Available August 2026{note}"


# ── Normalizer ───────────────────────────────────────────────────────────────

def infer_property_type(unit_type: str, raw: str) -> str:
    ut = unit_type.lower()
    if re.search(r"\btownhouse\b", ut):
        return "Townhouse"
    if re.search(r"\bhouse\b", ut):
        return "House"
    m = re.match(r"^(\d+)\s+bed", ut)
    if m and int(m.group(1)) >= 5:
        return "House"
    return raw


def normalize(record: dict) -> dict:
    ppb_low,  ppb_high  = parse_price_range(record.get("price_per_bed", ""))
    ptot_low, ptot_high = parse_price_range(record.get("price_total",   ""))

    company      = record.get("company", "").strip()
    address      = record.get("address", "").strip()
    unit_type    = optional_text(record, "unit_type")
    beds         = record.get("beds", "")
    baths        = record.get("baths", "")
    sqft         = record.get("sqft", "")
    availability = record.get("availability", "").strip()
    area         = optional_text(record, "area")
    roommate     = record.get("roommate_match", False)
    url          = record.get("url", "").strip()
    photo_url            = optional_text(record, "photo_url")
    availability_summary = optional_text(record, "availability_summary")
    # GSR uses "subtitle"; UG uses "tagline" — accept either
    tagline              = optional_text(record, "tagline")
    subtitle             = optional_text(record, "subtitle")
    tagline              = tagline if record.get("tagline") else subtitle
    description          = optional_text(record, "description")
    amenities            = optional_text(record, "amenities")
    lease_dates          = optional_text(record, "lease_dates")
    utility_fees         = optional_text(record, "utility_fees")
    brochure_url         = optional_text(record, "brochure_url")

    availability         = apply_fall_window(company, availability)
    availability_summary = apply_fall_window(company, availability_summary)

    price_note = MANUAL_PRICE_NOTES.get(company, "")
    if price_note:
        ppb_low = ppb_high = ptot_low = ptot_high = None

    text = " ".join(filter(None, [
        f"{address}.",
        f"{unit_type}: {beds} bed, {baths} bath"
        + (f", {sqft} sqft" if sqft else "") + ".",
        (f"Price: {price_note}" if price_note else
         f"Price: {format_price_range(ppb_low, ppb_high)}/bed per month,"
         f" {format_price_range(ptot_low, ptot_high)}/month total."),
        f"Availability: {availability}.",
        f"Area: {area}.",
        "Roommate match available." if roommate else "",
        f"Amenities: {amenities}." if amenities else "",
        f"Lease dates: {lease_dates}." if lease_dates else "",
        f"Utility fee: {utility_fees}." if utility_fees else "",
        f"Company: {company}.",
        f"Link: {url}",
    ]))

    return {
        "company":            company,
        "address":            address,
        "area":               area,
        "property_type":      infer_property_type(unit_type, optional_text(record, "property_type")),
        "roommate_match":     1 if roommate else 0,
        "unit_type":          unit_type,
        "beds":               parse_int(beds),
        "baths":              parse_float(baths),
        "sqft":               parse_int(sqft),
        "price_per_bed_low":  ppb_low,
        "price_per_bed_high": ppb_high,
        "price_total_low":    ptot_low,
        "price_total_high":   ptot_high,
        "price_note":         price_note,
        "availability":       availability,
        "url":                url,
        "photo_url":          photo_url,
        "availability_summary": availability_summary,
        "tagline":            tagline,
        "description":        description,
        "amenities":          amenities,
        "lease_dates":        lease_dates,
        "utility_fees":       utility_fees,
        "brochure_url":       brochure_url,
        # Scraper-provided coordinates (e.g. Smile's AppFolio feed includes exact
        # lat/lng). Rows that arrive with coords are skipped by pipeline/geocode.py,
        # which only processes lat IS NULL.
        "lat":                record.get("lat"),
        "lng":                record.get("lng"),
        "text":               text,
    }


# ── Snapshot helpers ──────────────────────────────────────────────────────────

def write_db(normalized: list[dict], db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TABLE IF EXISTS listings")
    conn.execute("""
        CREATE TABLE listings (
            id                  INTEGER PRIMARY KEY AUTOINCREMENT,
            company             TEXT,
            address             TEXT,
            area                TEXT,
            property_type       TEXT,
            roommate_match      INTEGER,
            unit_type           TEXT,
            beds                INTEGER,
            baths               REAL,
            sqft                INTEGER,
            price_per_bed_low   INTEGER,
            price_per_bed_high  INTEGER,
            price_total_low     INTEGER,
            price_total_high    INTEGER,
            price_note          TEXT,
            availability         TEXT,
            url                  TEXT,
            photo_url            TEXT,
            availability_summary TEXT,
            tagline              TEXT,
            description          TEXT,
            amenities            TEXT,
            lease_dates          TEXT,
            utility_fees         TEXT,
            brochure_url         TEXT,
            lat                  REAL,
            lng                  REAL,
            text                 TEXT
        )
    """)
    conn.executemany("""
        INSERT INTO listings
            (company, address, area, property_type, roommate_match,
             unit_type, beds, baths, sqft,
             price_per_bed_low, price_per_bed_high,
             price_total_low,   price_total_high,
             price_note, availability, url,
             photo_url, availability_summary, tagline,
             description, amenities, lease_dates, utility_fees, brochure_url,
             lat, lng, text)
        VALUES
            (:company, :address, :area, :property_type, :roommate_match,
             :unit_type, :beds, :baths, :sqft,
             :price_per_bed_low, :price_per_bed_high,
             :price_total_low,   :price_total_high,
             :price_note, :availability, :url,
             :photo_url, :availability_summary, :tagline,
             :description, :amenities, :lease_dates, :utility_fees, :brochure_url,
             :lat, :lng, :text)
    """, normalized)
    conn.commit()
    conn.close()


def db_fingerprint(db_path: Path) -> str:
    """MD5 of all content rows, sorted for stable comparison."""
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT address, unit_type, property_type, beds, baths, sqft, "
        "price_per_bed_low, price_per_bed_high, "
        "price_total_low, price_total_high, availability, url "
        "FROM listings ORDER BY address, unit_type"
    ).fetchall()
    conn.close()
    return hashlib.md5(str(rows).encode()).hexdigest()


def get_latest_date() -> str | None:
    latest_file = SNAPSHOTS_DIR / "latest.txt"
    return latest_file.read_text().strip() if latest_file.exists() else None


def print_summary(db_path: Path) -> None:
    conn = sqlite3.connect(db_path)
    total      = conn.execute("SELECT COUNT(*) FROM listings").fetchone()[0]
    available  = conn.execute("SELECT COUNT(*) FROM listings WHERE availability != 'Leased'").fetchone()[0]
    leased     = conn.execute("SELECT COUNT(*) FROM listings WHERE availability  = 'Leased'").fetchone()[0]
    with_price = conn.execute("SELECT COUNT(*) FROM listings WHERE price_per_bed_low IS NOT NULL").fetchone()[0]
    null_price = conn.execute("SELECT COUNT(*) FROM listings WHERE price_per_bed_low IS NULL").fetchone()[0]

    # Per-company breakdown
    companies = conn.execute(
        "SELECT company, COUNT(*) FROM listings GROUP BY company ORDER BY company"
    ).fetchall()
    conn.close()

    print(f"   Total     : {total}  |  Available : {available}  |  Leased : {leased}")
    print(f"   Has price : {with_price}  |  No price  : {null_price}")
    for company, count in companies:
        print(f"   {company}: {count}")


# ── Geocode preservation ─────────────────────────────────────────────────────

def read_geocoded_coords(db_path: Path) -> dict[str, tuple[float, float]]:
    """Read all geocoded addresses from an existing snapshot DB."""
    if not db_path.exists():
        return {}
    conn = sqlite3.connect(db_path)
    rows = conn.execute(
        "SELECT DISTINCT address, lat, lng FROM listings WHERE lat IS NOT NULL"
    ).fetchall()
    conn.close()
    return {addr: (lat, lng) for addr, lat, lng in rows}


def restore_geocoded_coords(db_path: Path, coords: dict[str, tuple[float, float]]) -> int:
    """Write previously geocoded lat/lng back into the new snapshot. Returns row count updated."""
    if not coords:
        return 0
    conn = sqlite3.connect(db_path)
    updated = 0
    for address, (lat, lng) in coords.items():
        cur = conn.execute(
            "UPDATE listings SET lat=?, lng=? WHERE address=? AND lat IS NULL",
            (lat, lng, address),
        )
        updated += cur.rowcount
    conn.commit()
    conn.close()
    return updated


# ── Main ─────────────────────────────────────────────────────────────────────

def main():
    today       = date.today().isoformat()
    new_db      = SNAPSHOTS_DIR / f"listings_{today}.db"
    latest_date = get_latest_date()

    # Load all raw JSON files from data/
    raw_files = sorted(DATA_DIR.glob("*_raw.json"))
    if not raw_files:
        print(f"No *_raw.json files found in {DATA_DIR}/")
        return

    raw: list[dict] = []
    for f in raw_files:
        records = json.loads(f.read_text())
        print(f"Loaded {len(records):>4} records from {f}")
        raw.extend(records)
    print(f"Total: {len(raw)} records\n")

    normalized = [normalize(r) for r in raw]

    # Snapshot geocoded coords BEFORE write_db — handles same-day re-runs where
    # new_db and the existing snapshot are the same file (write_db drops the table).
    prev_coords: dict[str, tuple[float, float]] = {}
    if latest_date:
        src = SNAPSHOTS_DIR / f"listings_{latest_date}.db"
        prev_coords = read_geocoded_coords(src)
        if prev_coords:
            print(f"   (preserved {len(prev_coords)} geocoded addresses from {latest_date} snapshot)")

    # Write candidate DB
    write_db(normalized, new_db)

    # Restore geocoded coords so geocode.py only hits new addresses
    restored = restore_geocoded_coords(new_db, prev_coords)
    if restored:
        print(f"   ↳ Restored {restored} geocoded rows — geocode.py will skip these")

    new_fp = db_fingerprint(new_db)

    # Compare with previous snapshot
    if latest_date and latest_date != today:
        prev_db = SNAPSHOTS_DIR / f"listings_{latest_date}.db"
        if prev_db.exists() and db_fingerprint(prev_db) == new_fp:
            new_db.unlink()
            print(f"✅ No changes vs snapshot {latest_date} — nothing written.")
            return

    # Data changed (or first ever run): commit this snapshot
    for f in raw_files:
        shutil.copy(f, SNAPSHOTS_DIR / f"raw_{today}_{f.name}")
    (SNAPSHOTS_DIR / "latest.txt").write_text(today)

    if latest_date and latest_date != today:
        print(f"📸 New snapshot: {new_db}  (previous: {latest_date})")
    else:
        print(f"📸 Snapshot written: {new_db}")

    print_summary(new_db)
    print(f"\nRun next:  python -m pipeline.geocode")


if __name__ == "__main__":
    main()
