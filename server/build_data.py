#!/usr/bin/env python3
"""Builds the data behind the building, neighborhood and violation-code pages (serve.py) from NYC Open Data.

    python3 -I server/build_data.py --data /srv/nycdob-pages/data          (weekly on the server, nycdob-pages-refresh.timer)

Writes pages-<UTC stamp>.sqlite in --data, points current.sqlite at it (relative symlink, swapped atomically, so the web
container picks it up without a restart) and keeps the newest two. Python 3 standard library only.

What it reads (all public, no key or app token):
  DOB Violations (3h2n-5cm9)              open rows only ("... - ACTIVE" categories)
  DOB ECB Violations (6bgk-3dad)          open rows only (ecb_violation_status = ACTIVE), plus per-code penalty and
                                          severity counts for the last five years (aggregated by Open Data, not rows)
  HPD Housing Maintenance Code Violations (wvxf-dwi5)  open counts per building and class (aggregated by Open Data)
  PLUTO (64uk-42ks)                       address, ZIP, census tract, year built, floors, units for each tax lot;
                                          cached for 30 days in pluto.sqlite
  2020 Census Tracts to 2020 NTAs (hm78-6dwm)  census tract -> neighborhood (NTA); cached with PLUTO

Being polite to Open Data: one request at a time, a second apart, 50,000 rows a page, and backing off on 429 and 5xx
(Open Data's firewall also refuses queries containing 1=1, so none are built). About 50 requests a week.
"""
import argparse
import gzip
import json
import os
import re
import sqlite3
import statistics
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path

BASE = "https://data.cityofnewyork.us"
USER_AGENT = "nycdob-pages/1.0 (+https://coderalert0.github.io/nyc-dob-violations-site/)"
PAGE = 50_000
PAUSE = 1.0
BOROUGHS = {"1": "Manhattan", "2": "Bronx", "3": "Brooklyn", "4": "Queens", "5": "Staten Island"}
PLUTO_BORO = {"MN": "1", "BX": "2", "BK": "3", "QN": "4", "SI": "5"}
DATASETS = {
    "dob": ("3h2n-5cm9", "DOB Violations"),
    "ecb": ("6bgk-3dad", "DOB ECB Violations"),
    "hpd": ("wvxf-dwi5", "Housing Maintenance Code Violations"),
    "pluto": ("64uk-42ks", "Primary Land Use Tax Lot Output (PLUTO)"),
    "nta": ("hm78-6dwm", "2020 Census Tracts to 2020 NTAs and CDTAs Equivalency"),
}

SCHEMA = """
CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE dob (bin TEXT, boro TEXT, block TEXT, lot TEXT, house TEXT, street TEXT, issue_date TEXT, type_code TEXT,
                  type_raw TEXT, category TEXT, number TEXT, violation_number TEXT, description TEXT, ecb_number TEXT,
                  device_number TEXT);
CREATE TABLE ecb (number TEXT, dob_number TEXT, bin TEXT, boro TEXT, block TEXT, lot TEXT, issue_date TEXT,
                  hearing_date TEXT, severity TEXT, type TEXT, description TEXT, penalty REAL, paid REAL, balance REAL,
                  code TEXT, law TEXT, aggravated TEXT, hearing_status TEXT, cert_status TEXT);
CREATE TABLE hpd (bin TEXT, building_id TEXT, class TEXT, n INTEGER);
CREATE TABLE ecb_hist (code TEXT, law TEXT, severity TEXT, penalty REAL, n INTEGER);
"""


# ---------- Open Data ----------

def fetch(url, attempts=6):
    """GET with backoff on 429/5xx/timeouts. Returns parsed JSON."""
    delay = 5
    for attempt in range(attempts):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json",
                                                   "Accept-Encoding": "gzip"})
        try:
            with urllib.request.urlopen(req, timeout=180) as r:
                body = r.read()
                if r.headers.get("Content-Encoding") == "gzip":
                    body = gzip.decompress(body)
                return json.loads(body)
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503, 504) or attempt == attempts - 1:
                raise
            retry = e.headers.get("Retry-After")
            wait = int(retry) if retry and retry.isdigit() else delay
            why = f"HTTP {e.code}"
        except (urllib.error.URLError, TimeoutError, ConnectionError) as e:
            if attempt == attempts - 1:
                raise
            wait = delay
            why = type(e).__name__
        log(f"  {why}, retry in {wait}s ({url[:90]}...)")
        time.sleep(wait)
        delay = min(delay * 2, 120)
    raise RuntimeError("unreachable")


def soql(dataset, **params):
    """All rows of a SoQL query, 50,000 at a time, in a stable order."""
    params.setdefault("$order", ":id")
    offset = 0
    while True:
        q = dict(params, **{"$limit": PAGE, "$offset": offset})
        rows = fetch(f"{BASE}/resource/{dataset}.json?{urllib.parse.urlencode(q)}")
        yield from rows
        if len(rows) < PAGE:
            return
        offset += PAGE
        time.sleep(PAUSE)


def dataset_date(dataset):
    """The date Open Data last updated the dataset's rows (YYYY-MM-DD, UTC)."""
    info = fetch(f"{BASE}/api/views/{dataset}.json")
    stamp = info.get("rowsUpdatedAt") or info.get("viewLastModified")
    return datetime.fromtimestamp(int(stamp), timezone.utc).strftime("%Y-%m-%d") if stamp else ""


def log(msg):
    print(f"{datetime.now(timezone.utc):%Y-%m-%dT%H:%M:%SZ} {msg}", flush=True)


# ---------- Loading ----------

def num(v):
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


def load_dob(db):
    rows = soql(DATASETS["dob"][0], **{
        "$select": "bin,boro,block,lot,house_number,street,issue_date,violation_type_code,violation_type,"
                   "violation_category,number,violation_number,description,ecb_number,device_number",
        "$where": "violation_category like '%ACTIVE'"})
    n = 0
    for r in rows:
        db.execute("INSERT INTO dob VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            r.get("bin", ""), r.get("boro", ""), r.get("block", ""), r.get("lot", ""), r.get("house_number", ""),
            r.get("street", ""), r.get("issue_date", ""), r.get("violation_type_code", ""), r.get("violation_type", ""),
            r.get("violation_category", ""), r.get("number", ""), r.get("violation_number", ""),
            r.get("description", ""), r.get("ecb_number", ""), r.get("device_number", "")))
        n += 1
    return n


def load_ecb(db):
    rows = soql(DATASETS["ecb"][0], **{
        "$select": "ecb_violation_number,dob_violation_number,bin,boro,block,lot,issue_date,hearing_date,severity,"
                   "violation_type,violation_description,penality_imposed,amount_paid,balance_due,infraction_code1,"
                   "section_law_description1,aggravated_level,hearing_status,certification_status",
        "$where": "ecb_violation_status='ACTIVE'"})
    n = 0
    for r in rows:
        db.execute("INSERT INTO ecb VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            r.get("ecb_violation_number", ""), r.get("dob_violation_number", ""), r.get("bin", ""), r.get("boro", ""),
            r.get("block", ""), r.get("lot", ""), r.get("issue_date", ""), r.get("hearing_date", ""),
            r.get("severity", ""), r.get("violation_type", ""), r.get("violation_description", ""),
            num(r.get("penality_imposed")), num(r.get("amount_paid")), num(r.get("balance_due")),
            (r.get("infraction_code1") or "").strip().upper(), r.get("section_law_description1", ""),
            r.get("aggravated_level", ""), r.get("hearing_status", ""), r.get("certification_status", "")))
        n += 1
    return n


def load_ecb_history(db, since):
    rows = soql(DATASETS["ecb"][0], **{
        "$select": "infraction_code1,section_law_description1,severity,penality_imposed,count(*) as n",
        "$where": f"issue_date >= '{since}' AND infraction_code1 IS NOT NULL",
        "$group": "infraction_code1,section_law_description1,severity,penality_imposed",
        "$order": "infraction_code1,section_law_description1,severity,penality_imposed"})
    n = 0
    for r in rows:
        db.execute("INSERT INTO ecb_hist VALUES (?,?,?,?,?)", ((r.get("infraction_code1") or "").strip().upper(),
                   r.get("section_law_description1", ""), r.get("severity", ""), num(r.get("penality_imposed")),
                   int(r.get("n", 0))))
        n += 1
    return n


def load_hpd(db):
    """Open HPD violations counted per building by Open Data, one request per borough and class (A, B, C, then any
    other class). Grouping all ~3 million open rows at once, or a whole borough, runs past Open Data's time limit, and
    paging a grouping re-runs it for every page; one borough's class comes back in one response in seconds."""
    n = 0
    for boro in BOROUGHS:
        for cls in ("A", "B", "C", None):
            where = f"violationstatus='Open' AND boroid='{boro}' AND bin IS NOT NULL AND "
            where += f"class='{cls}'" if cls else "class NOT IN ('A','B','C')"
            q = {"$select": "bin,buildingid,class,count(*) as n", "$where": where, "$group": "bin,buildingid,class",
                 "$limit": 500_000}
            rows = fetch(f"{BASE}/resource/{DATASETS['hpd'][0]}.json?{urllib.parse.urlencode(q)}")
            if len(rows) >= 500_000:
                raise RuntimeError(f"HPD borough {boro} class {cls}: {len(rows)} groups, more than one response holds")
            db.executemany("INSERT INTO hpd VALUES (?,?,?,?)", ((r.get("bin", ""), r.get("buildingid", ""), r.get("class", ""),
                                                                 int(r.get("n", 0))) for r in rows))
            n += len(rows)
            time.sleep(PAUSE)
    return n


def reuse_hpd(db, previous):
    """Copies the HPD counts (and their date) from the previous published build, if there is one."""
    if not previous.exists():
        return "no previous build: pages show no HPD counts this week"
    db.execute("ATTACH DATABASE ? AS prev", (f"file:{previous.resolve()}?mode=ro",))
    db.execute("INSERT INTO hpd SELECT bin, hpd_building_id, 'C', hpd_c FROM prev.buildings WHERE hpd_c > 0")
    db.execute("INSERT INTO hpd SELECT bin, hpd_building_id, 'B', hpd_b FROM prev.buildings WHERE hpd_b > 0")
    db.execute("INSERT INTO hpd SELECT bin, hpd_building_id, 'A', hpd_a FROM prev.buildings WHERE hpd_a > 0")
    db.execute("INSERT INTO hpd SELECT bin, hpd_building_id, 'I', hpd_open - hpd_a - hpd_b - hpd_c FROM prev.buildings "
               "WHERE hpd_open > hpd_a + hpd_b + hpd_c")
    date = db.execute("SELECT value FROM prev.meta WHERE key = 'hpd_date'").fetchone()
    db.execute("INSERT OR REPLACE INTO meta VALUES ('hpd_date', ?)", (date[0] if date else "",))
    db.commit()
    db.execute("DETACH DATABASE prev")
    return f"kept the previous build's HPD counts (city data of {date[0] if date else 'unknown date'})"


def refresh_pluto(path, max_age_days=30):
    """PLUTO and the tract->NTA table change a few times a year: keep a local copy for a month."""
    if path.exists() and time.time() - path.stat().st_mtime < max_age_days * 86400:
        return
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    db = sqlite3.connect(tmp)
    db.executescript("""CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE pluto (bbl TEXT PRIMARY KEY, address TEXT, zip TEXT, bct2020 TEXT, lat REAL, lon REAL,
                            bldgclass TEXT, floors REAL, units INTEGER, year_built INTEGER, landmark TEXT, histdist TEXT);
        CREATE TABLE nta (boroct2020 TEXT PRIMARY KEY, code TEXT, name TEXT, boro TEXT);""")
    for r in soql(DATASETS["pluto"][0], **{"$select": "bbl,address,zipcode,bct2020,latitude,longitude,bldgclass,"
                                                         "numfloors,unitsres,yearbuilt,landmark,histdist", "$order": "bbl"}):
        bbl = (r.get("bbl") or "").split(".")[0]
        if len(bbl) != 10:
            continue
        db.execute("INSERT OR REPLACE INTO pluto VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", (
            bbl, r.get("address", ""), r.get("zipcode", ""), r.get("bct2020", ""), num(r.get("latitude")) or None,
            num(r.get("longitude")) or None, r.get("bldgclass", ""), num(r.get("numfloors")), int(num(r.get("unitsres"))),
            int(num(r.get("yearbuilt"))), r.get("landmark", ""), r.get("histdist", "")))
    time.sleep(PAUSE)
    for r in soql(DATASETS["nta"][0], **{"$select": "boroct2020,ntacode,ntaname,boroname", "$order": "boroct2020"}):
        db.execute("INSERT OR REPLACE INTO nta VALUES (?,?,?,?)", (r.get("boroct2020", ""), r.get("ntacode", ""),
                                                                    r.get("ntaname", ""), r.get("boroname", "")))
    for key in ("pluto", "nta"):
        db.execute("INSERT INTO meta VALUES (?,?)", (f"{key}_date", dataset_date(DATASETS[key][0])))
    db.commit()
    db.close()
    os.replace(tmp, path)


# ---------- Shaping ----------

ORDINAL = re.compile(r"^(\d+)(ST|ND|RD|TH)$")


def title_case(text):
    """'EAST    7 STREET' -> 'East 7 Street'; '83-28 268TH ST' -> '83-28 268th St'."""
    out = []
    for word in re.split(r"\s+", (text or "").strip()):
        if not word:
            continue
        m = ORDINAL.match(word)
        if m:
            out.append(m.group(1) + m.group(2).lower())
        elif word[0].isdigit():
            out.append(word.lower())
        else:
            out.append("-".join(p[:1].upper() + p[1:].lower() for p in word.split("-")))
    return " ".join(out)


def slugify(text):
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


STREET_WORDS = {"ST": "STREET", "STR": "STREET", "AVE": "AVENUE", "AV": "AVENUE", "AVNUE": "AVENUE", "RD": "ROAD",
                "BLVD": "BOULEVARD", "PL": "PLACE", "PKWY": "PARKWAY", "DR": "DRIVE", "LN": "LANE", "TER": "TERRACE",
                "CT": "COURT", "HWY": "HIGHWAY", "SQ": "SQUARE", "TPKE": "TURNPIKE", "EXPY": "EXPRESSWAY",
                "E": "EAST", "W": "WEST", "N": "NORTH", "S": "SOUTH", "BCH": "BEACH", "FT": "FORT", "MT": "MOUNT"}


def street_key(street):
    """A search key that matches '7th Ave' to 'SEVENTH AVENUE'-style variants well enough: upper, abbreviations spelled
    out, ordinal suffixes dropped, single spaces. Not a geocoder."""
    words = re.sub(r"[^A-Z0-9 ]", " ", (street or "").upper()).split()
    out = []
    for w in words:
        m = ORDINAL.match(w)
        out.append(m.group(1) if m else STREET_WORDS.get(w, w))
    return " ".join(out)


def house_key(house):
    return re.sub(r"\s+", "", (house or "").upper())


def valid_bin(b):
    """Real building numbers: 7 digits, boro 1-5, and not the x000000 placeholders DOB uses for lots without one."""
    return bool(b) and len(b) == 7 and b.isdigit() and b[0] in "12345" and b[1:] != "000000"


def bbl_of(boro, block, lot):
    try:
        return f"{int(boro)}{int(block):05d}{int(lot):04d}" if boro and block and lot else ""
    except ValueError:
        return ""


def split_law(text):
    """'BC 3301.2,27-1009(A)        FAIL TO SAFEGUARD ...' -> ('BC 3301.2,27-1009(A)', 'Fail to safeguard ...')."""
    parts = re.split(r"\s{2,}", (text or "").strip(), maxsplit=1)
    if len(parts) == 2:
        law, desc = parts
    else:
        law, desc = "", parts[0]
    desc = re.sub(r"\s+", " ", desc).strip()
    return law.strip(), (desc[:1].upper() + desc[1:].lower()) if desc else ""


def clean_text(text):
    return re.sub(r"\s+", " ", text or "").strip()


DOB_TYPES = {
    "LBLVIO": "Low-pressure boiler violation", "HBLVIO": "High-pressure boiler violation",
    "LL6291": "Local Law 62/91 boiler violation", "C": "Construction", "E": "Elevator",
    "AEUHAZ1": "Asbestos hazardous condition", "BENCH": "Energy benchmarking", "ACC1": "Construction accident",
    "LL1081": "Local Law 10/81 elevator safety test", "EVCAT1": "Elevator Category 1 test", "EGRADE": "Energy grade",
    "FISPNRF": "Facade inspection (FISP): no report filed", "LANDMK": "Landmark", "LANDMRK": "Landmark", "P": "Plumbing",
    "EARCX": "Energy audit and retro-commissioning", "JVIOS": "Private residence elevator inspection",
    "ES": "Electrical sign", "IMEGNCY": "Immediate emergency", "EVCAT5": "Elevator Category 5 test", "Z": "Zoning",
    "UB": "Unsafe building", "FISPHAZ": "Facade inspection (FISP): hazardous condition", "B": "Boiler",
    "FISP": "Facade inspection (FISP)", "VCAT1": "Elevator Category 1 test", "LL1198": "Local Law 11/98 facade",
    "L1198": "Local Law 11/98 facade", "LL11/98": "Local Law 11/98 facade",
    "FISPFCS": "Facade inspection (FISP): facade condition", "EGNCY": "Emergency declaration",
    "JVCAT5": "Private residence elevator Category 5 test", "LL1080": "Local Law 10/80 facade",
    "LL10/80": "Local Law 10/80 facade", "ACJ1": "Construction: major injury", "PA": "Place of assembly",
    "RWNRF": "Retaining wall: no report filed", "COMPBLD": "Compromised building", "LL2604S": "Local Law 26/04 sprinklers",
    "LL2604E": "Local Law 26/04 electrical", "LL2604": "Local Law 26/04", "LL16": "Local Law 16/84",
    "LL1684": "Local Law 16/84", "CMQ": "Construction material quality", "CS": "Construction safety",
    "CLOS": "Order of closure", "LL5": "Local Law 5/73 fire safety", "LL573": "Local Law 5/73 fire safety",
    "HVIOS": "Hydraulic elevator inspection", "HVCAT5": "Hydraulic elevator Category 5 test", "A": "Alteration",
    "LL10/81": "Local Law 10/81 elevator safety test", "ACH1": "Crane or hoist accident", "IMD": "Immediate emergency",
    "LL41": "Local Law 41/12 crane safety", "S": "Sign",
}


def dob_type_name(code, raw):
    if code in DOB_TYPES:
        return DOB_TYPES[code]
    text = re.split(r"\s{2,}", (raw or "").strip())[0]
    text = text.split("-", 1)[1] if "-" in text else text
    return title_case(text) or code


def assemble(db, pluto_path, built, since):
    """Everything the pages read, from the loaded rows. No network: tests call this on fixture rows."""
    db.execute(f"ATTACH DATABASE '{pluto_path}' AS p")
    db.executescript("""
    CREATE TABLE buildings (bin TEXT PRIMARY KEY, slug TEXT, address TEXT, house TEXT, street TEXT, boro TEXT,
        borough TEXT, zip TEXT, bbl TEXT, nta TEXT, lat REAL, lon REAL, year_built INTEGER, floors REAL, units INTEGER,
        bldgclass TEXT, landmark TEXT, histdist TEXT, dob_open INTEGER, ecb_open INTEGER, ecb_balance REAL,
        ecb_penalty REAL, hpd_open INTEGER, hpd_a INTEGER, hpd_b INTEGER, hpd_c INTEGER, hpd_building_id TEXT,
        latest TEXT, oldest TEXT, street_key TEXT, house_key TEXT);
    CREATE TABLE ntas (code TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, boro TEXT, borough TEXT, buildings INTEGER,
        dob_open INTEGER, ecb_open INTEGER, ecb_balance REAL, hpd_open INTEGER);
    CREATE TABLE dob_types (code TEXT PRIMARY KEY, slug TEXT UNIQUE, name TEXT, open INTEGER, buildings INTEGER,
        by_boro TEXT, newest TEXT, oldest TEXT, samples TEXT);
    CREATE TABLE ecb_codes (code TEXT PRIMARY KEY, slug TEXT UNIQUE, law TEXT, description TEXT, open INTEGER,
        buildings INTEGER, open_balance REAL, by_boro TEXT, issued_5y INTEGER, penalized INTEGER, median REAL,
        common REAL, low REAL, high REAL, severity TEXT, other_text TEXT);
    """)

    # Addresses: the most common house/street on the building's DOB rows; else PLUTO's lot address.
    addr = defaultdict(Counter)
    lots = defaultdict(Counter)
    for b, boro, block, lot, house, street in db.execute("SELECT bin, boro, block, lot, house, street FROM dob"):
        if valid_bin(b):
            if house and street:
                addr[b][(house.strip(), street.strip())] += 1
            lots[b][(boro, bbl_of(boro, block, lot))] += 1
    for b, boro, block, lot in db.execute("SELECT bin, boro, block, lot FROM ecb"):
        if valid_bin(b):
            lots[b][(boro, bbl_of(boro, block, lot))] += 1

    dob_counts = dict(db.execute("SELECT bin, count(*) FROM dob GROUP BY bin"))
    dob_dates = {b: (mx, mn) for b, mx, mn in db.execute("SELECT bin, max(issue_date), min(issue_date) FROM dob GROUP BY bin")}
    ecb_stats = {b: rest for b, *rest in db.execute(
        "SELECT bin, count(*), sum(balance), sum(penalty), max(issue_date), min(issue_date) FROM ecb GROUP BY bin")}
    hpd = defaultdict(lambda: {"A": 0, "B": 0, "C": 0, "I": 0, "id": ""})
    for b, bid, cls, n in db.execute("SELECT bin, building_id, class, n FROM hpd"):
        h = hpd[b]
        h[cls if cls in ("A", "B", "C") else "I"] += n
        h["id"] = h["id"] or bid
    nta_of = dict(db.execute("SELECT boroct2020, code FROM p.nta"))
    nta_info = {code: (name, boro) for code, name, boro in db.execute("SELECT code, name, boro FROM p.nta")}

    slugs = Counter()
    rows = []
    for b in sorted(lots):
        (boro, bbl), _ = lots[b].most_common(1)[0]
        boro = boro if boro in BOROUGHS else b[0]
        pl = db.execute("SELECT address, zip, bct2020, lat, lon, year_built, floors, units, bldgclass, landmark, histdist "
                        "FROM p.pluto WHERE bbl = ?", (bbl,)).fetchone() if bbl else None
        if addr[b]:
            (house, street), _ = addr[b].most_common(1)[0]
        elif pl and pl[0]:
            m = re.match(r"^([0-9][0-9A-Z-]*)\s+(.*)$", pl[0].strip())
            house, street = (m.group(1), m.group(2)) if m else ("", pl[0].strip())
        else:
            house, street = "", ""
        borough = BOROUGHS[boro]
        address = f"{title_case(house)} {title_case(street)}".strip()
        slug = slugify(f"{address} {borough}") if address else slugify(f"bin {b} {borough}")
        dc = dob_counts.get(b, 0)
        ec, bal, pen, emax, emin = ecb_stats.get(b, (0, 0.0, 0.0, "", ""))
        dmax, dmin = dob_dates.get(b, ("", ""))
        h = hpd.get(b)
        latest = max(x for x in (dmax, emax, "") if x is not None)
        oldest = min((x for x in (dmin, emin) if x), default="")
        nta = nta_of.get(pl[2]) if pl and pl[2] else None
        rows.append((b, slug, address, house.strip(), street.strip(), boro, borough, (pl[1] if pl else "") or "", bbl,
                     nta, pl[3] if pl else None, pl[4] if pl else None, (pl[5] if pl else 0) or None,
                     (pl[6] if pl else 0) or None, (pl[7] if pl else 0) or None, (pl[8] if pl else "") or "",
                     (pl[9] if pl else "") or "", (pl[10] if pl else "") or "", dc, ec or 0, bal or 0.0, pen or 0.0,
                     sum(h[k] for k in "ABCI") if h else 0, h["A"] if h else 0, h["B"] if h else 0, h["C"] if h else 0,
                     h["id"] if h else "", latest, oldest, street_key(street), house_key(house)))
    db.executemany("INSERT INTO buildings VALUES (" + ",".join("?" * 31) + ")", rows)
    db.executescript("""
    CREATE INDEX b_nta ON buildings(nta, street_key, house_key);
    CREATE INDEX b_street ON buildings(street_key, house_key);
    CREATE INDEX b_boro ON buildings(boro, nta);
    CREATE INDEX dob_bin ON dob(bin, issue_date);
    CREATE INDEX dob_type ON dob(type_code, issue_date);
    CREATE INDEX ecb_bin ON ecb(bin, issue_date);
    CREATE INDEX ecb_code ON ecb(code, issue_date);
    """)

    # Neighborhoods (2020 NTAs) with at least one building.
    nta_slugs = set()
    for code, n, dob_open, ecb_open, bal, hpd_open in db.execute(
            "SELECT nta, count(*), sum(dob_open), sum(ecb_open), sum(ecb_balance), sum(hpd_open) FROM buildings "
            "WHERE nta IS NOT NULL GROUP BY nta").fetchall():
        name, boro_name = nta_info.get(code, (code, ""))
        boro = next((k for k, v in BOROUGHS.items() if v == boro_name), code[:2])
        slug = slugify(f"{name} {boro_name}")
        while slug in nta_slugs:
            slug += "-" + code.lower()
        nta_slugs.add(slug)
        db.execute("INSERT INTO ntas VALUES (?,?,?,?,?,?,?,?,?,?)", (code, slug, name, boro, boro_name, n, dob_open,
                                                                     ecb_open, bal, hpd_open))

    # DOB violation types.
    raw_names = dict(db.execute("SELECT type_code, max(type_raw) FROM dob GROUP BY type_code"))
    for code, n, nb, newest, oldest in db.execute(
            "SELECT type_code, count(*), count(DISTINCT bin), max(issue_date), min(issue_date) FROM dob "
            "WHERE type_code <> '' GROUP BY type_code").fetchall():
        by_boro = dict(db.execute("SELECT boro, count(*) FROM dob WHERE type_code = ? GROUP BY boro", (code,)))
        samples = [clean_text(d) for d, _ in db.execute(
            "SELECT description, count(*) c FROM dob WHERE type_code = ? AND description <> '' GROUP BY description "
            "ORDER BY c DESC LIMIT 5", (code,))]
        db.execute("INSERT INTO dob_types VALUES (?,?,?,?,?,?,?,?,?)", (
            code, slugify(code), dob_type_name(code, raw_names.get(code)), n, nb, json.dumps(by_boro), newest, oldest,
            json.dumps(samples)))

    # ECB infraction codes: issued in the last five years (penalties, severity, wording) and open now.
    hist = defaultdict(list)
    for code, law, sev, pen, n in db.execute("SELECT code, law, severity, penalty, n FROM ecb_hist"):
        hist[code].append((law, sev, pen, n))
    open_codes = {c: rest for c, *rest in db.execute(
        "SELECT code, count(*), count(DISTINCT bin), sum(balance), max(law) FROM ecb WHERE code <> '' GROUP BY code")}
    code_slugs = set()
    for code in sorted(set(hist) | set(open_codes)):
        if not re.fullmatch(r"[A-Z0-9]{1,6}", code):
            continue
        h = hist.get(code, [])
        issued = sum(n for *_, n in h)
        n_open, b_open, bal_open, open_law = open_codes.get(code, (0, 0, 0.0, ""))
        if issued < 20 and n_open < 10:
            continue   # too few records to say anything useful about the code
        texts = Counter()
        sev = Counter()
        pens = Counter()
        for law, s, pen, n in h:
            texts[law] += n
            sev[clean_text(s) or "Not stated"] += n
            if pen > 0:
                pens[pen] += n
        text = texts.most_common(1)[0][0] if texts else open_law
        law, desc = split_law(text)
        if not desc:
            continue
        others = [split_law(t)[1] for t, _ in texts.most_common(4)[1:] if split_law(t)[1] and split_law(t)[1] != desc]
        values = sorted(pens.elements())
        median = statistics.median(values) if values else None
        common = pens.most_common(1)[0][0] if pens else None
        by_boro = dict(db.execute("SELECT boro, count(*) FROM ecb WHERE code = ? GROUP BY boro", (code,)))
        slug = slugify(code)
        if slug in code_slugs:
            continue
        code_slugs.add(slug)
        db.execute("INSERT INTO ecb_codes VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", (
            code, slug, law, desc, n_open, b_open, bal_open or 0.0, json.dumps(by_boro), issued, len(values), median,
            common, values[0] if values else None, values[-1] if values else None, json.dumps(sev.most_common()),
            json.dumps(list(dict.fromkeys(others)))))

    meta = {"built": built, "ecb_history_since": since,
            "buildings": db.execute("SELECT count(*) FROM buildings").fetchone()[0]}
    for k, v in meta.items():
        db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, str(v)))
    for k, v in db.execute("SELECT key, value FROM p.meta").fetchall():
        db.execute("INSERT OR REPLACE INTO meta VALUES (?,?)", (k, v))
    db.commit()
    db.execute("DETACH DATABASE p")


def publish(data_dir, new_file, keep=2):
    link = data_dir / "current.sqlite"
    tmp = data_dir / "current.sqlite.tmp"
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(new_file.name)
    os.replace(tmp, link)
    builds = sorted(data_dir.glob("pages-*.sqlite"))
    for old in builds[:-keep]:
        old.unlink()


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="/srv/nycdob-pages/data")
    args = ap.parse_args()
    data = Path(args.data)
    data.mkdir(parents=True, exist_ok=True)
    now = datetime.now(timezone.utc)
    stamp = now.strftime("%Y%m%dT%H%M%SZ")
    since = (now - timedelta(days=5 * 365)).strftime("%Y%m%d")
    out = data / f"pages-{stamp}.sqlite"
    work = out.with_suffix(".building")
    for stale in data.glob("pages-*.building"):   # left by a run that was stopped part way (written without a journal)
        stale.unlink()
    log("PLUTO and neighborhoods (cached 30 days)")
    refresh_pluto(data / "pluto.sqlite")
    db = sqlite3.connect(work)
    db.execute("PRAGMA journal_mode=OFF")
    db.execute("PRAGMA synchronous=OFF")
    db.executescript(SCHEMA)
    for key in ("dob", "ecb", "hpd"):
        db.execute("INSERT INTO meta VALUES (?,?)", (f"{key}_date", dataset_date(DATASETS[key][0])))
        time.sleep(PAUSE)
    db.commit()
    for label, load in (("DOB open", load_dob), ("ECB open", load_ecb),
                        (f"ECB codes since {since}", lambda d: load_ecb_history(d, since))):
        log(f"{label}: {load(db):,}")
        db.commit()   # no journal: commit between datasets so the file is whole at each step
        time.sleep(PAUSE)
    try:
        log(f"HPD open counts: {load_hpd(db):,}")
    except Exception as err:   # Open Data's grouping queries time out on bad days: keep last week's HPD counts
        db.execute("DELETE FROM hpd")   # (no ROLLBACK without a journal: drop whatever part of HPD loaded)
        log(f"HPD failed ({err!r}); {reuse_hpd(db, data / 'current.sqlite')}")
    db.commit()
    assemble(db, data / "pluto.sqlite", now.strftime("%Y-%m-%dT%H:%M:%SZ"), since)
    counts = {t: db.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("buildings", "ntas", "dob_types", "ecb_codes")}
    db.execute("VACUUM")
    db.close()
    if counts["buildings"] < 1000 or counts["ntas"] < 50:
        log(f"refusing to publish: too little data {counts}")
        work.unlink()
        sys.exit(2)
    os.replace(work, out)
    publish(data, out)
    log(f"published {out.name}: {counts}")


if __name__ == "__main__":
    main()
