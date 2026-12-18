#!/usr/bin/env python3
"""Server-rendered building, neighborhood and violation-code pages for NYC DOB Violations.

    python3 -I server/serve.py --data /data --static /app/static --guides /app/guides --port 8080

Reads the SQLite file build_data.py publishes (current.sqlite, a symlink swapped weekly: each request checks where it
points and reopens when it changes). Python 3 standard library only. Lives at https://nycdob.5-78-157-32.sslip.io
behind the Hetzner box's edge Caddy (repo coderalert0/hetzner-edge), which adds HTTPS and gzip.

Pages
  /                                    lookup home: search, boroughs, most common open violation codes
  /building/<BIN>-<address-slug>       open DOB and ECB violations and HPD counts for one building (BIN)
  /neighborhood/<slug>[?page=N]        a 2020 Neighborhood Tabulation Area: totals, common codes, building directory
  /borough/<slug>                      a borough's neighborhoods
  /violation-codes                     every DOB violation type and ECB infraction code with a page
  /dob-violation-type/<code>           one DOB violation type: what's open, where, sample wording
  /ecb-infraction-code/<code>          one ECB infraction code: meaning, penalty amounts over five years, open cases
  /search?q=<address or BIN>           address lookup (noindex)
  /sitemap.xml, /sitemaps/*.xml        sitemap index and its files; robots.txt; llms.txt; /healthz
"""
import argparse
import html
import json
import math
import os
import re
import sqlite3
import sys
import threading
import traceback
import urllib.parse
from datetime import date, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import build_data  # noqa: E402  (street and house search keys, shared with the builder)

HOST = "https://nycdob.5-78-157-32.sslip.io"
SITE = "https://coderalert0.github.io/nyc-dob-violations-site/"
APP = "https://apps.apple.com/us/app/nyc-dob-violations/id6761253317"
APP_ID = "6761253317"
NAME = "NYC DOB Violations"
NOTICE = "Independent app. Not affiliated with or endorsed by the NYC Department of Buildings or the City of New York."
GOOGLE_FILE = "googlebcd67451a2e45ce3.html"
INDEXNOW_KEY = "46e5f2425cc92a9e37d221a6b26acfaa"
BOROUGHS = {"1": "Manhattan", "2": "Bronx", "3": "Brooklyn", "4": "Queens", "5": "Staten Island"}
BORO_SLUG = {v.lower().replace(" ", "-"): k for k, v in BOROUGHS.items()}
DIRECTORY_PAGE = 200
SITEMAP_SIZE = 40_000
TABLE_CAP = 200
OPEN_DATA = {
    "dob": ("https://data.cityofnewyork.us/d/3h2n-5cm9", "DOB Violations"),
    "ecb": ("https://data.cityofnewyork.us/d/6bgk-3dad", "DOB ECB Violations"),
    "hpd": ("https://data.cityofnewyork.us/d/wvxf-dwi5", "HPD Housing Maintenance Code Violations"),
    "pluto": ("https://data.cityofnewyork.us/d/64uk-42ks", "PLUTO (tax lot data)"),
    "nta": ("https://data.cityofnewyork.us/d/hm78-6dwm", "2020 Neighborhood Tabulation Areas"),
}
OFFICIAL = {
    "bis": "https://a810-bisweb.nyc.gov/bisweb/PropertyProfileOverviewServlet?bin={bin}",
    "hpd": "https://hpdonline.nyc.gov/hpdonline/building/{id}/violations",
    "oath": "https://a820-ecbticketfinder.nyc.gov/searchHome.action",
    "coc": "https://www.nyc.gov/site/buildings/property-or-business-owner/certificate-of-correction.page",
    "oath_dob": "https://www.nyc.gov/site/buildings/safety/oath-summonses.page",
    "hpd_clear": "https://www.nyc.gov/site/hpd/services-and-information/clear-violations.page",
}
# Guides on the main site that explain a DOB violation type's underlying filing.
TYPE_GUIDES = {
    "LBLVIO": "boiler-inspection-deadlines", "HBLVIO": "boiler-inspection-deadlines", "LL6291": "boiler-inspection-deadlines",
    "B": "boiler-inspection-deadlines", "E": "elevator-inspection-deadlines", "LL1081": "elevator-inspection-deadlines",
    "LL10/81": "elevator-inspection-deadlines", "EVCAT1": "elevator-inspection-deadlines", "EVCAT5": "elevator-inspection-deadlines",
    "VCAT1": "elevator-inspection-deadlines", "JVIOS": "elevator-inspection-deadlines", "JVCAT5": "elevator-inspection-deadlines",
    "HVIOS": "elevator-inspection-deadlines", "HVCAT5": "elevator-inspection-deadlines",
    "FISP": "facade-inspection-fisp-cycle-10", "FISPNRF": "facade-inspection-fisp-cycle-10",
    "FISPHAZ": "facade-inspection-fisp-cycle-10", "FISPFCS": "facade-inspection-fisp-cycle-10",
    "LL1198": "facade-inspection-fisp-cycle-10", "L1198": "facade-inspection-fisp-cycle-10",
    "LL11/98": "facade-inspection-fisp-cycle-10", "LL1080": "facade-inspection-fisp-cycle-10",
    "LL10/80": "facade-inspection-fisp-cycle-10", "BENCH": "energy-law-deadlines", "EGRADE": "energy-law-deadlines",
    "EARCX": "energy-law-deadlines", "RWNRF": "retaining-wall-inspection-local-law-37",
}

e = html.escape


# ---------- Data ----------

class Data:
    """Read-only connections to the current build, pooled across request threads and reopened when current.sqlite
    points at a new build (the builder swaps the symlink; old files stay readable until their connections close)."""

    POOL = 8

    def __init__(self, path):
        self.path = Path(path)
        self.local = threading.local()
        self.lock = threading.Lock()
        self.pool = []   # [(target, conn, meta)]

    def db(self):
        conn = getattr(self.local, "conn", None)
        if conn is not None:
            return conn
        target = os.path.realpath(self.path)
        with self.lock:
            while self.pool:
                t, c, meta = self.pool.pop()
                if t == target:
                    self.local.conn, self.local.target, self.local.meta = c, t, meta
                    return c
                c.close()
        conn = sqlite3.connect(f"file:{target}?mode=ro&immutable=1", uri=True, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        self.local.conn, self.local.target = conn, target
        self.local.meta = dict(conn.execute("SELECT key, value FROM meta").fetchall())
        return conn

    def meta(self):
        self.db()
        return self.local.meta

    def release(self):
        """End of a request: the thread's connection goes back to the pool (or closes)."""
        conn = getattr(self.local, "conn", None)
        if conn is None:
            return
        item = (self.local.target, conn, self.local.meta)
        self.local.conn = None
        with self.lock:
            if len(self.pool) < self.POOL and item[0] == os.path.realpath(self.path):
                self.pool.append(item)
                return
        conn.close()


# ---------- Formatting ----------

def ymd(s):
    """'20250102' or '2025-01-02...' -> date, else None."""
    s = (s or "").strip()
    try:
        if re.fullmatch(r"\d{8}", s):
            return date(int(s[:4]), int(s[4:6]), int(s[6:]))
        if re.match(r"\d{4}-\d{2}-\d{2}", s):
            return date.fromisoformat(s[:10])
    except ValueError:
        return None
    return None


def day(s, empty=""):
    d = ymd(s)
    return d.strftime("%b %-d, %Y") if d else empty


def long_day(s):
    d = ymd(s)
    return d.strftime("%B %-d, %Y") if d else ""


def money(v):
    if v is None:
        return ""
    v = float(v)
    return f"${v:,.0f}" if v == int(v) else f"${v:,.2f}"


def plural(n, word, words=None):
    return f"{n:,} {word if n == 1 else (words or word + 's')}"


def clip(text, n=160):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text if len(text) <= n else text[: n - 1].rsplit(" ", 1)[0] + "…"


def sentence(text):
    text = re.sub(r"\s+", " ", text or "").strip()
    return text[:1].upper() + text[1:].lower() if text.isupper() else text


def bin_url(b):
    return f"/building/{b['bin']}-{b['slug']}"


def jsonld(data):
    return f'<script type="application/ld+json">{json.dumps(data, ensure_ascii=False).replace("</", "<\\/")}</script>'


def crumbs_ld(items):
    return {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
        {"@type": "ListItem", "position": i + 1, "name": n, "item": HOST + u if u.startswith("/") else u}
        for i, (n, u) in enumerate(items)]}


def crumbs_html(items):
    parts = [f'<a href="{e(u)}">{e(n)}</a>' for n, u in items[:-1]] + [f"<span>{e(items[-1][0])}</span>"]
    return '<nav class="crumbs" aria-label="Breadcrumb">' + ' <span aria-hidden="true">/</span> '.join(parts) + "</nav>"


def table(head, rows, cls=""):
    if not rows:
        return ""
    th = "".join(f'<th scope="col">{h}</th>' for h in head)
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f'<div class="table-wrap"><table class="{cls}"><thead><tr>{th}</tr></thead><tbody>{body}</tbody></table></div>'


def stats(items):
    return '<dl class="stats">' + "".join(f"<div><dt>{e(k)}</dt><dd>{v}</dd></div>" for k, v in items) + "</dl>"


# ---------- Page shell ----------

class Site:
    def __init__(self, data, static, guides_dir):
        self.data = data
        self.static = Path(static)
        self.guides = []
        for p in sorted(Path(guides_dir).glob("*.md")) if guides_dir else []:
            head = p.read_text().split("---\n", 2)[1]
            meta = dict(line.split(": ", 1) for line in head.strip().splitlines() if ": " in line)
            self.guides.append((p.stem, meta.get("nav", p.stem), meta.get("h1", p.stem)))

    def cached(self, key, render):
        """Hub pages add up the whole city: render them once per data build (and keep 404s out of the cache)."""
        self.data.db()
        target = self.data.local.target
        with self.data.lock:
            if getattr(self, "_cache_target", None) != target:
                self._cache, self._cache_target = {}, target
            if key in self._cache:
                return self._cache[key]
        out = render()
        if isinstance(out, str):
            with self.data.lock:
                if self._cache_target == target:
                    self._cache[key] = out
        return out

    def guide_title(self, slug):
        return next((h1 for s, _, h1 in self.guides if s == slug), None)

    def sources_line(self, keys):
        m = self.data.meta()
        items = []
        for k in keys:
            url, name = OPEN_DATA[k]
            when = long_day(m.get(f"{k}_date", ""))
            items.append(f'<li><a href="{url}" rel="noopener">{e(name)}</a>{", updated by the city " + e(when) if when else ""}</li>')
        built = long_day(m.get("built", ""))
        return (f'<section class="sources"><h2>Data source</h2><p>NYC Open Data, read by this site on {e(built)} and refreshed '
                f'weekly. Records can change daily: check the official record before you rely on one.</p><ul>{"".join(items)}</ul></section>')

    def app_cta(self, heading, text):
        return f"""<aside class="app-cta">
  <div><h2>{e(heading)}</h2><p>{e(text)}</p></div>
  <a class="badge" href="{APP}"><img src="/assets/app-store-badge.svg" alt="Download on the App Store" width="135" height="45"></a>
</aside>"""

    def page(self, path, title, description, body, *, schema=(), robots="index,follow,max-snippet:-1,max-image-preview:large"):
        url = HOST + path
        ld = "\n".join(jsonld(x) for x in schema)
        guides = "".join(f'<a href="{SITE}{s}.html">{e(nav)}</a>' for s, nav, _ in self.guides)
        return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{e(title)}</title>
<meta name="description" content="{e(description)}">
<meta name="robots" content="{robots}">
<link rel="canonical" href="{e(url)}">
<meta name="theme-color" content="#ffffff">
<meta name="apple-itunes-app" content="app-id={APP_ID}">
<meta property="og:type" content="website">
<meta property="og:site_name" content="{NAME}">
<meta property="og:title" content="{e(title)}">
<meta property="og:description" content="{e(description)}">
<meta property="og:url" content="{e(url)}">
<meta property="og:image" content="{HOST}/assets/og.png">
<meta name="twitter:card" content="summary_large_image">
<link rel="icon" href="/assets/icon-32.png" sizes="32x32">
<link rel="apple-touch-icon" href="/assets/icon-180.png">
<link rel="stylesheet" href="/assets/site.css">
<link rel="stylesheet" href="/assets/pages.css">
{ld}
</head>
<body>
<a class="skip" href="#main">Skip to content</a>
<p class="notice">{NOTICE}</p>
<header class="site">
  <div class="wrap bar">
    <a class="brand" href="/"><img src="/assets/icon-180.png" alt="" width="32" height="32">{NAME}</a>
    <nav aria-label="Main">
      <a href="/">Buildings</a>
      <a href="/violation-codes">Violation codes</a>
      <a href="{SITE}nyc-building-compliance-deadlines.html">Deadlines</a>
      <a class="cta" href="{APP}">Get the app</a>
    </nav>
  </div>
</header>
<main id="main">
{body}
</main>
<footer class="site">
  <div class="wrap foot">
    <div>
      <p class="foot-name">{NAME}</p>
      <p>{NOTICE}</p>
      <p>Pages summarize public NYC Open Data records and are not legal advice. Confirm with the official record before you act.</p>
    </div>
    <nav aria-label="Guides"><p class="foot-title">Guides</p><div class="foot-links">{guides}</div></nav>
    <nav aria-label="App"><p class="foot-title">App</p><a href="{APP}">App Store</a><a href="{SITE}">About the app</a><a href="{SITE}support.html">Support</a><a href="{SITE}privacy-policy.html">Privacy Policy</a><a href="/violation-codes">Violation codes</a></nav>
  </div>
</footer>
</body>
</html>
"""

    # ---------- Pages ----------

    def home(self):
        db, m = self.data.db(), self.data.meta()
        boros = db.execute("SELECT boro, count(*) n, sum(dob_open) d, sum(ecb_open) c, sum(ecb_balance) bal, sum(hpd_open) h "
                           "FROM buildings GROUP BY boro ORDER BY boro").fetchall()
        total = sum(r["n"] for r in boros)
        rows = [(f'<a href="/borough/{BOROUGHS[r["boro"]].lower().replace(" ", "-")}">{e(BOROUGHS[r["boro"]])}</a>', f'{r["n"]:,}',
                 f'{r["d"]:,}', f'{r["c"]:,}', money(r["bal"])) for r in boros]
        codes = db.execute("SELECT code, slug, description, open FROM ecb_codes ORDER BY open DESC LIMIT 12").fetchall()
        types = db.execute("SELECT code, slug, name, open FROM dob_types ORDER BY open DESC LIMIT 12").fetchall()
        code_list = "".join(f'<li><a href="/ecb-infraction-code/{r["slug"]}">Code {e(r["code"])}: {e(clip(r["description"], 70))}</a> <small>{r["open"]:,} open</small></li>' for r in codes)
        type_list = "".join(f'<li><a href="/dob-violation-type/{r["slug"]}">{e(r["name"])}</a> <small>{r["open"]:,} open</small></li>' for r in types)
        as_of = long_day(m.get("dob_date", ""))
        body = f"""<div class="wrap guide">
<article class="data-page">
<h1>NYC building violations lookup</h1>
<p class="lede-sm">Open DOB violations, ECB violations with their unpaid penalties, and open HPD housing violations for {total:,} New York City buildings, from NYC Open Data (DOB records as of {e(as_of)}).</p>
{self.search_form()}
<h2>Buildings with open violations, by borough</h2>
{table(["Borough", "Buildings", "Open DOB", "Open ECB", "ECB balance due"], rows, "num-cols")}
<div class="two-col">
<section><h2>Most common open ECB codes</h2><ul class="link-list">{code_list}</ul></section>
<section><h2>Most common open DOB violation types</h2><ul class="link-list">{type_list}</ul></section>
</div>
<p><a class="more" href="/violation-codes">Every violation code and type</a></p>
{self.app_cta("Get an alert when your building gets a violation", "The NYC DOB Violations app checks the city's records for your buildings and notifies you about new violations, complaints and inspection deadlines. Free for one building, on iPhone and iPad.")}
<section class="related"><h2>Guides</h2><ul><li><a href="{SITE}how-to-check-dob-violations.html">How to check NYC DOB violations by address</a></li><li><a href="{SITE}nyc-building-compliance-deadlines.html">NYC building compliance calendar</a></li></ul></section>
{self.sources_line(["dob", "ecb", "hpd", "pluto", "nta"])}
</article>
</div>"""
        schema = [{"@context": "https://schema.org", "@type": "WebSite", "name": f"{NAME}: building lookup", "url": HOST + "/",
                   "potentialAction": {"@type": "SearchAction", "target": HOST + "/search?q={query}", "query-input": "required name=query"}}]
        return self.page("/", "NYC Building Violations Lookup: Open DOB, ECB and HPD",
                         f"Look up open DOB and ECB violations, unpaid ECB penalties and open HPD violations for {total:,} NYC buildings, by address or BIN. From NYC Open Data, refreshed weekly.",
                         body, schema=schema)

    def search_form(self, q=""):
        return f"""<form class="lookup" action="/search" method="get" role="search">
<label for="q">Address or BIN</label>
<div><input id="q" name="q" type="search" value="{e(q)}" placeholder="e.g. 180 Van Cortlandt Park South" maxlength="100" autocomplete="street-address" required><button type="submit">Look up</button></div>
</form>"""

    def building(self, bin_, slug):
        db = self.data.db()
        b = db.execute("SELECT * FROM buildings WHERE bin = ?", (bin_,)).fetchone()
        if not b:
            return None
        canonical = bin_url(b)
        if slug != b["slug"]:
            return ("redirect", canonical)
        name = b["address"] or f"BIN {b['bin']}"
        place = f"{name}, {b['borough']}"
        nta = db.execute("SELECT * FROM ntas WHERE code = ?", (b["nta"],)).fetchone() if b["nta"] else None
        dob = db.execute("SELECT * FROM dob WHERE bin = ? ORDER BY issue_date DESC", (bin_,)).fetchall()
        ecb = db.execute("SELECT * FROM ecb WHERE bin = ? ORDER BY issue_date DESC", (bin_,)).fetchall()
        types = {r["code"]: r for r in db.execute("SELECT code, slug, name FROM dob_types")}
        codes = {r["code"]: r["slug"] for r in db.execute("SELECT code, slug FROM ecb_codes")}
        m = self.data.meta()
        as_of = long_day(m.get("dob_date", ""))

        parts = []
        parts.append(plural(len(dob), "open DOB violation"))
        ecb_part = plural(len(ecb), "open ECB violation")
        if b["ecb_balance"]:
            ecb_part += f" with {money(b['ecb_balance'])} in penalties still due"
        parts.append(ecb_part)
        answer = f"As of {as_of}, NYC Open Data lists {parts[0]} and {parts[1]} for {place} (BIN {b['bin']})."
        if b["hpd_open"]:
            answer += f" HPD lists {plural(b['hpd_open'], 'open housing violation')}"
            answer += f", {b['hpd_c']:,} of them class C (immediately hazardous)." if b["hpd_c"] else "."

        facts = [("BIN", e(b["bin"]))]
        if b["bbl"]:
            facts.append(("Borough, block, lot", f'{e(b["bbl"][0])}-{int(b["bbl"][1:6])}-{int(b["bbl"][6:])}'))
        if nta:
            facts.append(("Neighborhood", f'<a href="/neighborhood/{nta["slug"]}">{e(nta["name"])}</a>'))
        facts.append(("Borough", f'<a href="/borough/{b["borough"].lower().replace(" ", "-")}">{e(b["borough"])}</a>'))
        if b["zip"]:
            facts.append(("ZIP code", e(b["zip"])))
        if b["year_built"]:
            facts.append(("Year built", str(b["year_built"])))
        if b["floors"]:
            facts.append(("Floors", f'{b["floors"]:g}'))
        if b["units"]:
            facts.append(("Apartments", f'{b["units"]:,}'))
        if b["landmark"]:
            facts.append(("Landmark", e(b["landmark"].title())))
        if b["histdist"]:
            facts.append(("Historic district", e(b["histdist"])))
        facts_html = '<dl class="facts-list">' + "".join(f"<div><dt>{k}</dt><dd>{v}</dd></div>" for k, v in facts) + "</dl>"

        ecb_rows = []
        for r in ecb[:TABLE_CAP]:
            code = r["code"]
            code_html = f'<a href="/ecb-infraction-code/{codes[code]}">{e(code)}</a>' if code in codes else e(code)
            ecb_rows.append((e(r["number"]), day(r["issue_date"]), code_html, e(clip(sentence(r["description"]), 180)),
                             e(sentence(r["hearing_status"])), money(r["penalty"]) if r["penalty"] else "", money(r["balance"]) if r["balance"] else "$0"))
        dob_rows = []
        for r in dob[:TABLE_CAP]:
            t = types.get(r["type_code"])
            t_html = f'<a href="/dob-violation-type/{t["slug"]}">{e(t["name"])}</a>' if t else e(r["type_code"])
            dob_rows.append((e(r["number"] or r["violation_number"]), day(r["issue_date"]), t_html,
                             e(clip(sentence(r["description"]), 180)) or '<span class="muted">No description in the record</span>'))

        sections = []
        if ecb:
            more = f'<p class="note">Showing the newest {TABLE_CAP} of {len(ecb):,}. BIS lists every one.</p>' if len(ecb) > TABLE_CAP else ""
            sections.append(f"""<h2 id="ecb">Open ECB violations ({len(ecb):,})</h2>
<p>ECB violations are summonses heard by the city's Office of Administrative Trials and Hearings (OATH). DOB keeps one open (active) on the building's record until it is dismissed at the hearing or DOB accepts a Certificate of Correction for the condition. “Still due” is the unpaid penalty in the city's record.</p>
{table(["ECB number", "Issued", "Code", "What it says", "Hearing", "Penalty", "Still due"], ecb_rows, "data")}{more}""")
        if dob:
            more = f'<p class="note">Showing the newest {TABLE_CAP} of {len(dob):,}. BIS lists every one.</p>' if len(dob) > TABLE_CAP else ""
            sections.append(f"""<h2 id="dob">Open DOB violations ({len(dob):,})</h2>
<p>DOB violations stay open on the building's record until DOB dismisses or resolves them; the violation notice says what DOB needs, usually a correction and a filing.</p>
{table(["Violation", "Issued", "Type", "What it says"], dob_rows, "data")}{more}""")
        hpd_html = ""
        if b["hpd_open"]:
            hpd_link = (f' <a href="{OFFICIAL["hpd"].format(id=e(b["hpd_building_id"]))}" rel="noopener">See them on HPD Online</a>.'
                        if b["hpd_building_id"] else f' Search the address on <a href="https://hpdonline.nyc.gov/hpdonline/" rel="noopener">HPD Online</a>.')
            hpd_html = f"""<h2 id="hpd">Open HPD housing violations ({b["hpd_open"]:,})</h2>
<p>The Department of Housing Preservation and Development (HPD) enforces the Housing Maintenance Code in residential buildings.{hpd_link}</p>
{stats([("Class C, immediately hazardous", f'{b["hpd_c"]:,}'), ("Class B, hazardous", f'{b["hpd_b"]:,}'), ("Class A, non-hazardous", f'{b["hpd_a"]:,}')])}"""

        nearby = db.execute("SELECT bin, slug, address, dob_open, ecb_open FROM buildings WHERE street_key = ? AND boro = ? "
                            "AND bin <> ? ORDER BY abs(CAST(house_key AS INTEGER) - ?) LIMIT 8",
                            (b["street_key"], b["boro"], bin_, int(re.match(r"\d*", b["house_key"] or "").group() or 0))).fetchall() if b["street_key"] else []
        nearby_html = ""
        if nearby:
            items = "".join(f'<li><a href="{bin_url(r)}">{e(r["address"])}</a> <small>{r["dob_open"]:,} DOB, {r["ecb_open"]:,} ECB open</small></li>' for r in nearby)
            nearby_html = f'<section class="related"><h2>Other buildings on {e(build_data.title_case(b["street"]))}</h2><ul class="link-list">{items}</ul></section>'

        official = [f'<li><a href="{OFFICIAL["bis"].format(bin=e(b["bin"]))}" rel="noopener">DOB Building Information System (BIS) profile for BIN {e(b["bin"])}</a></li>',
                    f'<li><a href="{OFFICIAL["oath"]}" rel="noopener">OATH summons finder</a> (hearings and penalties for ECB violations)</li>',
                    f'<li><a href="{OFFICIAL["coc"]}" rel="noopener">DOB: Certificate of Correction</a> (how a corrected violation is closed)</li>']
        trail = [("Buildings", "/"), (b["borough"], f'/borough/{b["borough"].lower().replace(" ", "-")}')]
        if nta:
            trail.append((nta["name"], f'/neighborhood/{nta["slug"]}'))
        trail.append((name, canonical))
        body = f"""<div class="wrap guide">
{crumbs_html(trail)}
<article class="data-page">
<h1>{e(place)}: open DOB and ECB violations</h1>
<p class="updated">NYC Open Data, DOB records as of <time datetime="{e(m.get("dob_date", ""))}">{e(as_of)}</time></p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Open DOB violations", f"{len(dob):,}"), ("Open ECB violations", f"{len(ecb):,}"), ("ECB penalties due", money(b["ecb_balance"]) or "$0"), ("Open HPD violations", f'{b["hpd_open"]:,}')])}
<h2>Building</h2>
{facts_html}
{"".join(sections)}
{hpd_html}
{self.app_cta(f"Get an alert when {name} gets a new violation", "The NYC DOB Violations app follows this building's DOB, ECB and HPD records and notifies you about new violations, complaints and inspection deadlines. Free for one building, on iPhone and iPad.")}
<section class="sources"><h2>Official records</h2><ul>{"".join(official)}</ul></section>
{nearby_html}
{self.sources_line(["dob", "ecb", "hpd", "pluto"])}
</article>
</div>"""
        title = f"{place}: Open DOB Violations"
        if len(title) > 62:
            title = f"{clip(name, 40)}: Open DOB Violations"
        desc = clip(answer, 170)
        schema = [crumbs_ld(trail)]
        place_ld = {"@context": "https://schema.org", "@type": "Place", "name": place,
                    "address": {"@type": "PostalAddress", "streetAddress": name, "addressLocality": b["borough"],
                                "addressRegion": "NY", "postalCode": b["zip"] or None, "addressCountry": "US"},
                    "identifier": {"@type": "PropertyValue", "propertyID": "NYC BIN", "value": b["bin"]}}
        if b["lat"] and b["lon"]:
            place_ld["geo"] = {"@type": "GeoCoordinates", "latitude": b["lat"], "longitude": b["lon"]}
        place_ld["address"] = {k: v for k, v in place_ld["address"].items() if v}
        schema.append(place_ld)
        return self.page(canonical, title, desc, body, schema=schema)

    def directory(self, where, args, page, base):
        db = self.data.db()
        total = db.execute(f"SELECT count(*) FROM buildings WHERE {where}", args).fetchone()[0]
        pages = max(1, math.ceil(total / DIRECTORY_PAGE))
        if page > pages:
            return None, pages
        rows = db.execute(f"SELECT bin, slug, address, dob_open, ecb_open, ecb_balance, hpd_open FROM buildings WHERE {where} "
                          f"ORDER BY street_key, CAST(house_key AS INTEGER), house_key LIMIT ? OFFSET ?",
                          (*args, DIRECTORY_PAGE, (page - 1) * DIRECTORY_PAGE)).fetchall()
        out = table(["Address", "Open DOB", "Open ECB", "ECB due", "Open HPD"],
                    [(f'<a href="{bin_url(r)}">{e(r["address"] or "BIN " + r["bin"])}</a>', f'{r["dob_open"]:,}', f'{r["ecb_open"]:,}',
                      money(r["ecb_balance"]) if r["ecb_balance"] else "", f'{r["hpd_open"]:,}' if r["hpd_open"] else "") for r in rows], "num-cols")
        if pages > 1:
            links = []
            for p in range(1, pages + 1):
                href = base if p == 1 else f"{base}?page={p}"
                links.append(f'<span aria-current="page">{p}</span>' if p == page else f'<a href="{href}">{p}</a>')
            out += f'<nav class="pager" aria-label="Pages">{"".join(links)}</nav>'
        return out, pages

    def top_codes_for(self, where, args, limit=8):
        db = self.data.db()
        ecb = db.execute(f"SELECT c.code, c.slug, c.description, count(*) n FROM ecb JOIN buildings b ON b.bin = ecb.bin "
                         f"JOIN ecb_codes c ON c.code = ecb.code WHERE {where} GROUP BY c.code ORDER BY n DESC LIMIT ?", (*args, limit)).fetchall()
        dob = db.execute(f"SELECT t.code, t.slug, t.name, count(*) n FROM dob JOIN buildings b ON b.bin = dob.bin "
                         f"JOIN dob_types t ON t.code = dob.type_code WHERE {where} GROUP BY t.code ORDER BY n DESC LIMIT ?", (*args, limit)).fetchall()
        a = "".join(f'<li><a href="/ecb-infraction-code/{r["slug"]}">Code {e(r["code"])}: {e(clip(r["description"], 60))}</a> <small>{r["n"]:,} open</small></li>' for r in ecb)
        b = "".join(f'<li><a href="/dob-violation-type/{r["slug"]}">{e(r["name"])}</a> <small>{r["n"]:,} open</small></li>' for r in dob)
        return f"""<div class="two-col">
<section><h2>Most common open ECB codes here</h2><ul class="link-list">{a}</ul></section>
<section><h2>Most common open DOB violation types here</h2><ul class="link-list">{b}</ul></section>
</div>"""

    def neighborhood(self, slug, page):
        db = self.data.db()
        n = db.execute("SELECT * FROM ntas WHERE slug = ?", (slug,)).fetchone()
        if not n:
            return None
        path = f"/neighborhood/{slug}"
        listing, pages = self.directory("nta = ?", (n["code"],), page, path)
        if listing is None:
            return None
        boro_slug = n["borough"].lower().replace(" ", "-")
        others = db.execute("SELECT slug, name, buildings FROM ntas WHERE boro = ? AND code <> ? ORDER BY name", (n["boro"], n["code"])).fetchall()
        other_html = "".join(f'<li><a href="/neighborhood/{r["slug"]}">{e(r["name"])}</a> <small>{r["buildings"]:,}</small></li>' for r in others)
        place = f'{n["name"]}, {n["borough"]}'
        m = self.data.meta()
        answer = (f'{plural(n["buildings"], "building")} in {place} have open DOB or ECB violations in NYC Open Data: '
                  f'{plural(n["dob_open"], "open DOB violation")} and {plural(n["ecb_open"], "open ECB violation")} '
                  f'with {money(n["ecb_balance"])} in ECB penalties still due.')
        suffix = f" (page {page} of {pages})" if page > 1 else ""
        trail = [("Buildings", "/"), (n["borough"], f"/borough/{boro_slug}"), (n["name"], path)]
        body = f"""<div class="wrap guide">
{crumbs_html(trail)}
<article class="data-page">
<h1>{e(place)}: buildings with open DOB violations{e(suffix)}</h1>
<p class="updated">NYC Open Data, DOB records as of {e(long_day(m.get("dob_date", "")))}. Neighborhood = the city's 2020 Neighborhood Tabulation Area.</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Buildings", f'{n["buildings"]:,}'), ("Open DOB", f'{n["dob_open"]:,}'), ("Open ECB", f'{n["ecb_open"]:,}'), ("ECB penalties due", money(n["ecb_balance"])), ("Open HPD", f'{n["hpd_open"]:,}')])}
{self.top_codes_for("b.nta = ?", (n["code"],)) if page == 1 else ""}
<h2>Every building with an open violation{e(suffix)}</h2>
{self.search_form()}
{listing}
{self.app_cta(f"Watch your {n['name']} buildings", "The NYC DOB Violations app notifies you about new violations, complaints and inspection deadlines for the buildings you follow. Free for one building, on iPhone and iPad.")}
<section class="related"><h2>Other {e(n["borough"])} neighborhoods</h2><ul class="link-list cols">{other_html}</ul></section>
{self.sources_line(["dob", "ecb", "hpd", "pluto", "nta"])}
</article>
</div>"""
        title = f"{place}: Buildings With Open DOB Violations"
        if page > 1:
            title = f"{clip(n['name'], 38)}: Open DOB Violations, page {page}"
        elif len(title) > 68:
            title = f"{clip(n['name'], 38)}: Open DOB Violations"
        robots = "index,follow" if page == 1 else "noindex,follow"
        return self.page(path if page == 1 else f"{path}?page={page}", title, clip(answer, 170), body,
                         schema=[crumbs_ld(trail)], robots=robots)

    def borough(self, slug, page):
        boro = BORO_SLUG.get(slug)
        if not boro:
            return None
        db, m = self.data.db(), self.data.meta()
        name = BOROUGHS[boro]
        ntas = db.execute("SELECT * FROM ntas WHERE boro = ? ORDER BY name", (boro,)).fetchall()
        tot = db.execute("SELECT count(*) n, total(dob_open) d, total(ecb_open) c, total(ecb_balance) bal, total(hpd_open) h, "
                         "total(nta IS NULL) loose FROM buildings WHERE boro = ?", (boro,)).fetchone()
        if not tot["n"]:
            return None
        tot = {k: (int(tot[k]) if k != "bal" else tot[k]) for k in tot.keys()}
        rows = [(f'<a href="/neighborhood/{r["slug"]}">{e(r["name"])}</a>', f'{r["buildings"]:,}', f'{r["dob_open"]:,}',
                 f'{r["ecb_open"]:,}', money(r["ecb_balance"])) for r in ntas]
        path = f"/borough/{slug}"
        loose = ""
        if tot["loose"]:
            listing, pages = self.directory("boro = ? AND nta IS NULL", (boro,), page, path)
            if listing is None:
                return None
            loose = f'<h2>Buildings without a neighborhood match</h2><p class="note">These buildings\' tax lots are not in PLUTO\'s census tracts (often new or condo lots).</p>{listing}'
        elif page > 1:
            return None
        answer = (f'{plural(tot["n"], "building")} in {name} have open DOB or ECB violations in NYC Open Data: '
                  f'{plural(tot["d"], "open DOB violation")} and {plural(tot["c"], "open ECB violation")} with {money(tot["bal"])} in ECB penalties still due.')
        trail = [("Buildings", "/"), (name, path)]
        suffix = f" (page {page})" if page > 1 else ""
        body = f"""<div class="wrap guide">
{crumbs_html(trail)}
<article class="data-page">
<h1>{e(name)} buildings with open DOB violations{e(suffix)}</h1>
<p class="updated">NYC Open Data, DOB records as of {e(long_day(m.get("dob_date", "")))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Buildings", f'{tot["n"]:,}'), ("Open DOB", f'{tot["d"]:,}'), ("Open ECB", f'{tot["c"]:,}'), ("ECB penalties due", money(tot["bal"])), ("Open HPD", f'{tot["h"]:,}')])}
{self.search_form()}
<h2>Neighborhoods</h2>
{table(["Neighborhood", "Buildings", "Open DOB", "Open ECB", "ECB due"], rows, "num-cols")}
{self.top_codes_for("b.boro = ?", (boro,)) if page == 1 else ""}
{loose}
{self.app_cta("Get an alert when your building gets a violation", "The NYC DOB Violations app checks the city's records for your buildings and notifies you about new violations, complaints and inspection deadlines. Free for one building.")}
{self.sources_line(["dob", "ecb", "hpd", "pluto", "nta"])}
</article>
</div>"""
        return self.page(path if page == 1 else f"{path}?page={page}", f"{name} Buildings With Open DOB Violations{suffix}",
                         clip(answer, 170), body, schema=[crumbs_ld(trail)], robots="index,follow" if page == 1 else "noindex,follow")

    def codes_index(self):
        db, m = self.data.db(), self.data.meta()
        types = db.execute("SELECT * FROM dob_types ORDER BY open DESC").fetchall()
        codes = db.execute("SELECT * FROM ecb_codes ORDER BY issued_5y + open DESC").fetchall()
        t_rows = [(f'<a href="/dob-violation-type/{r["slug"]}">{e(r["name"])}</a>', e(r["code"]), f'{r["open"]:,}', f'{r["buildings"]:,}') for r in types]
        c_rows = [(f'<a href="/ecb-infraction-code/{r["slug"]}">{e(r["code"])}</a>', e(clip(r["description"], 90)), f'{r["issued_5y"]:,}',
                   money(r["median"]) if r["median"] else "", f'{r["open"]:,}') for r in codes]
        trail = [("Buildings", "/"), ("Violation codes", "/violation-codes")]
        body = f"""<div class="wrap guide">
{crumbs_html(trail)}
<article class="data-page">
<h1>NYC DOB and ECB violation codes</h1>
<p class="updated">NYC Open Data, DOB records as of {e(long_day(m.get("dob_date", "")))}</p>
<div class="answer"><h2>Short answer</h2><p>DOB violations are grouped by type (boiler, elevator, construction and so on). ECB violations carry an infraction code that names the rule broken; each code below links to its wording, the penalty amounts in the city's records over the last five years, and the buildings where it is open now.</p></div>
<h2 id="ecb">ECB infraction codes ({len(codes):,})</h2>
<p class="note">Issued = ECB violations issued since {e(long_day(m.get("ecb_history_since", "")))}. Median penalty counts only those with a penalty amount in the city's record.</p>
{table(["Code", "What it covers", "Issued, 5 years", "Median penalty", "Open now"], c_rows, "num-cols")}
<h2 id="dob">DOB violation types ({len(types):,})</h2>
{table(["Type", "Code", "Open now", "Buildings"], t_rows, "num-cols")}
{self.app_cta("Know the day a violation is issued", "The NYC DOB Violations app checks the city's records for your buildings and notifies you about new violations. Free for one building, on iPhone and iPad.")}
{self.sources_line(["dob", "ecb"])}
</article>
</div>"""
        return self.page("/violation-codes", "NYC DOB and ECB Violation Codes: Meaning and Penalties",
                         f"Every NYC ECB infraction code and DOB violation type with open cases: what each covers, penalty amounts over the last five years and where they are open now.",
                         body, schema=[crumbs_ld(trail)])

    def recent_list(self, rows, kind):
        out = []
        for r in rows:
            addr = f'<a href="{bin_url(r)}">{e(r["address"] or "BIN " + r["bin"])}</a>, {e(r["borough"])}'
            if kind == "ecb":
                out.append((addr, day(r["issue_date"]), e(sentence(r["hearing_status"])), money(r["penalty"]) if r["penalty"] else "",
                            money(r["balance"]) if r["balance"] else "$0"))
            else:
                out.append((addr, day(r["issue_date"]), e(clip(sentence(r["description"]), 140))))
        return out

    def ecb_code(self, slug):
        db, m = self.data.db(), self.data.meta()
        c = db.execute("SELECT * FROM ecb_codes WHERE slug = ?", (slug,)).fetchone()
        if not c:
            return None
        path = f"/ecb-infraction-code/{slug}"
        since = long_day(m.get("ecb_history_since", ""))
        desc = c["description"]
        answer = f'ECB infraction code {c["code"]} is cited'
        answer += f' under {c["law"]}' if c["law"] else ""
        answer += f' for: “{desc}”. Since {since}, DOB issued {plural(c["issued_5y"], "ECB violation")} with this code'
        if c["penalized"]:
            answer += (f'; {c["penalized"]:,} have a penalty amount in the record, with a median of {money(c["median"])} '
                       f'(most common {money(c["common"])}, range {money(c["low"])} to {money(c["high"])})')
        answer += f'. {c["open"]:,} {"is" if c["open"] == 1 else "are"} open now at {plural(c["buildings"], "building")}.'
        sev = json.loads(c["severity"] or "[]")
        sev_rows = [(e(s), f"{n:,}") for s, n in sev]
        boro = json.loads(c["by_boro"] or "{}")
        boro_rows = [(e(BOROUGHS.get(k, k)), f"{v:,}") for k, v in sorted(boro.items()) if k in BOROUGHS]
        others = json.loads(c["other_text"] or "[]")
        recent = db.execute("SELECT ecb.*, b.slug, b.address, b.borough FROM ecb JOIN buildings b ON b.bin = ecb.bin "
                            "WHERE ecb.code = ? ORDER BY ecb.issue_date DESC LIMIT 25", (c["code"],)).fetchall()
        trail = [("Buildings", "/"), ("Violation codes", "/violation-codes"), (f'ECB code {c["code"]}', path)]
        others_html = ("<h2>Other wording on the same code</h2><ul>" + "".join(f"<li>{e(o)}</li>" for o in others) + "</ul>") if others else ""
        body = f"""<div class="wrap guide">
{crumbs_html(trail)}
<article class="data-page">
<h1>ECB violation code {e(c["code"])}: {e(clip(desc, 90))}</h1>
<p class="updated">NYC Open Data, ECB records as of {e(long_day(m.get("ecb_date", "")))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Issued since " + day(m.get("ecb_history_since", "")), f'{c["issued_5y"]:,}'), ("Median penalty", money(c["median"]) if c["median"] else "None recorded"), ("Open now", f'{c["open"]:,}'), ("Still due on open ones", money(c["open_balance"]))])}
<h2>What the code covers</h2>
<p>The city's record for code {e(c["code"])} reads: “{e(desc)}”{(" and cites " + e(c["law"])) if c["law"] else ""}. The summons itself names the exact condition, the hearing date and what the respondent must do.</p>
{others_html}
<h2>Penalties on code {e(c["code"])} since {e(since)}</h2>
<p>OATH decides the penalty at the hearing, from the city's penalty schedule, which varies with the violation's class and is higher for defaults and repeat violations. These are the amounts in the city's ECB records (its “penalty imposed” field) for code {e(c["code"])} violations issued since {e(since)}, counting those with an amount; a summons still waiting for its hearing can carry one already.</p>
{stats([("Violations with an amount", f'{c["penalized"]:,}'), ("Median", money(c["median"]) or "–"), ("Most common", money(c["common"]) or "–"), ("Range", (money(c["low"]) + " to " + money(c["high"])) if c["low"] is not None else "–")])}
{("<h2>Severity on the summons</h2>" + table(["Severity", "Violations since " + day(m.get("ecb_history_since", ""))], sev_rows)) if sev_rows else ""}
<h2>How an ECB violation is closed</h2>
<p>DOB keeps a summons open (active) on the property's record until it is dismissed at the OATH hearing or DOB accepts a Certificate of Correction showing the condition was corrected. Class 1 (immediately hazardous) conditions must be corrected immediately. A penalty imposed at the hearing is owed on its own; the “still due” amounts here are the unpaid penalties in the city's record. Look up a summons and its hearing in the <a href="{OFFICIAL["oath"]}" rel="noopener">OATH summons finder</a>, and read <a href="{OFFICIAL["oath_dob"]}" rel="noopener">DOB's guide to OATH summonses</a> and <a href="{OFFICIAL["coc"]}" rel="noopener">its Certificate of Correction page</a>.</p>
{("<h2>Open now, by borough</h2>" + table(["Borough", "Open"], boro_rows)) if boro_rows else ""}
{("<h2>Newest open code " + e(c["code"]) + " violations</h2>" + table(["Building", "Issued", "Hearing", "Penalty", "Still due"], self.recent_list(recent, "ecb"), "num-cols")) if recent else ""}
{self.app_cta("Know the day a summons is issued", "The NYC DOB Violations app notifies you when a new ECB or DOB violation appears for your buildings. Free for one building, on iPhone and iPad.")}
<section class="related"><h2>Related</h2><ul><li><a href="/violation-codes">Every DOB and ECB code</a></li><li><a href="{SITE}how-to-check-dob-violations.html">How to check NYC DOB violations by address</a></li></ul></section>
{self.sources_line(["ecb"])}
</article>
</div>"""
        title = f'ECB Violation Code {c["code"]}: Meaning, Penalty, Open Cases'
        description = clip(f'ECB infraction code {c["code"]}: {desc}. Median penalty {money(c["median"]) or "n/a"} over five years; {c["open"]:,} open now. From NYC Open Data.', 170)
        return self.page(path, title, description, body, schema=[crumbs_ld(trail)])

    def dob_type(self, slug):
        db, m = self.data.db(), self.data.meta()
        t = db.execute("SELECT * FROM dob_types WHERE slug = ?", (slug,)).fetchone()
        if not t:
            return None
        path = f"/dob-violation-type/{slug}"
        boro = json.loads(t["by_boro"] or "{}")
        boro_rows = [(e(BOROUGHS.get(k, k)), f"{v:,}") for k, v in sorted(boro.items()) if k in BOROUGHS]
        samples = json.loads(t["samples"] or "[]")
        recent = db.execute("SELECT dob.*, b.slug, b.address, b.borough FROM dob JOIN buildings b ON b.bin = dob.bin "
                            "WHERE dob.type_code = ? ORDER BY dob.issue_date DESC LIMIT 25", (t["code"],)).fetchall()
        guide = TYPE_GUIDES.get(t["code"])
        guide_title = self.guide_title(guide) if guide else None
        answer = (f'NYC Open Data lists {plural(t["open"], "open DOB violation")} of type “{t["name"]}” (code {t["code"]}) '
                  f'at {plural(t["buildings"], "building")}. The oldest still open was issued {day(t["oldest"], "on an unrecorded date")}, '
                  f'the newest {day(t["newest"], "on an unrecorded date")}.')
        trail = [("Buildings", "/"), ("Violation codes", "/violation-codes"), (t["name"], path)]
        guide_html = f'<p>For the filing behind these violations, see <a href="{SITE}{guide}.html">{e(guide_title)}</a>.</p>' if guide_title else ""
        body = f"""<div class="wrap guide">
{crumbs_html(trail)}
<article class="data-page">
<h1>Open DOB {e(t["name"].lower() if t["name"][0].isupper() and not t["name"].split()[0].isupper() and not t["name"].startswith("Local") else t["name"])} violations ({e(t["code"])})</h1>
<p class="updated">NYC Open Data, DOB records as of {e(long_day(m.get("dob_date", "")))}</p>
<div class="answer"><h2>Short answer</h2><p>{e(answer)}</p></div>
{stats([("Open now", f'{t["open"]:,}'), ("Buildings", f'{t["buildings"]:,}'), ("Oldest open", day(t["oldest"], "–")), ("Newest", day(t["newest"], "–"))])}
<h2>How these violations are closed</h2>
<p>A DOB violation stays open on the building's record until DOB dismisses or resolves it. For most types that means correcting the condition and filing proof with DOB, such as a <a href="{OFFICIAL["coc"]}" rel="noopener">Certificate of Correction</a> or the missing inspection report; the violation notice states what is required.</p>
{guide_html}
{("<h2>Common wording on open violations</h2><ul>" + "".join(f"<li>{e(clip(sentence(s), 220))}</li>" for s in samples) + "</ul>") if samples else ""}
{("<h2>Open now, by borough</h2>" + table(["Borough", "Open"], boro_rows)) if boro_rows else ""}
{("<h2>Newest open " + e(t["name"].lower()) + " violations</h2>" + table(["Building", "Issued", "What it says"], self.recent_list(recent, "dob"))) if recent else ""}
{self.app_cta("Get an alert when a violation is issued", "The NYC DOB Violations app notifies you about new DOB, ECB and HPD violations and upcoming inspection deadlines for your buildings. Free for one building, on iPhone and iPad.")}
<section class="related"><h2>Related</h2><ul><li><a href="/violation-codes">Every DOB and ECB code</a></li><li><a href="{SITE}nyc-building-compliance-deadlines.html">NYC building compliance calendar</a></li></ul></section>
{self.sources_line(["dob"])}
</article>
</div>"""
        title = f'Open DOB {t["name"]} Violations in NYC ({t["code"]})'
        if len(title) > 70:
            title = clip(f'DOB {t["name"]} Violations ({t["code"]})', 70)
        return self.page(path, title, clip(answer, 170), body, schema=[crumbs_ld(trail)])

    def search(self, q, boro):
        db = self.data.db()
        q = (q or "").strip()[:100]
        results, note = [], ""
        if re.fullmatch(r"\d{7}", q):
            b = db.execute("SELECT bin, slug FROM buildings WHERE bin = ?", (q,)).fetchone()
            if b:
                return ("redirect", bin_url(b))
            note = f"No building with BIN {q} has an open DOB or ECB violation in our copy of the city's records."
        elif q:
            m = re.match(r"^\s*([0-9][0-9A-Za-z-]*)\s+(.+)$", q)
            house, street = (m.group(1), m.group(2)) if m else ("", q)
            street = re.sub(r",.*$", "", street)
            sk, hk = build_data.street_key(street), build_data.house_key(house)
            where, args = "street_key = ?", [sk]
            if boro in BOROUGHS:
                where += " AND boro = ?"
                args.append(boro)
            if hk:
                results = db.execute(f"SELECT * FROM buildings WHERE {where} AND house_key = ? LIMIT 20", (*args, hk)).fetchall()
            if not results:
                results = db.execute(f"SELECT * FROM buildings WHERE {where} ORDER BY CAST(house_key AS INTEGER) LIMIT 60", args).fetchall()
                if not results and len(sk) >= 3:
                    results = db.execute(f"SELECT * FROM buildings WHERE street_key LIKE ? {'AND boro = ?' if boro in BOROUGHS else ''} "
                                         "ORDER BY street_key, CAST(house_key AS INTEGER) LIMIT 60", (f"%{sk}%", *args[1:])).fetchall()
                if results and hk:
                    note = f"No building at {q} has an open DOB or ECB violation in our copy. These are on the same street:"
            if len(results) == 1 and hk and results[0]["house_key"] == hk:
                return ("redirect", bin_url(results[0]))
            if not results:
                note = ("No building matching that address has an open DOB or ECB violation in our copy of the city's records. "
                        "Check the official record in BIS, which also lists closed violations.")
        rows = [(f'<a href="{bin_url(r)}">{e(r["address"] or "BIN " + r["bin"])}</a>', e(r["borough"]), f'{r["dob_open"]:,}', f'{r["ecb_open"]:,}', f'{r["hpd_open"]:,}') for r in results]
        body = f"""<div class="wrap guide">
<article class="data-page">
<h1>Look up a NYC building</h1>
{self.search_form(q)}
{f'<p>{e(note)}</p>' if note else ''}
{table(["Address", "Borough", "Open DOB", "Open ECB", "Open HPD"], rows, "num-cols")}
<p class="note">Only buildings with at least one open DOB or ECB violation have a page here. <a href="https://a810-bisweb.nyc.gov/bisweb/bispi00.jsp" rel="noopener">BIS</a> searches every NYC building.</p>
{self.app_cta("Follow your building", "The NYC DOB Violations app tracks any NYC building, violations or not, and notifies you when something changes. Free for one building.")}
</article>
</div>"""
        return self.page("/search", "Look Up a NYC Building's Open Violations", "Search NYC buildings with open DOB and ECB violations by address or BIN.",
                         body, robots="noindex,follow")

    def not_found(self):
        body = f"""<div class="wrap reading"><h1>Page not found</h1><p>That building or code has no page here. Only buildings with an open DOB or ECB violation have one.</p>
{self.search_form()}<p><a href="/">Building lookup</a> · <a href="/violation-codes">Violation codes</a> · <a href="{SITE}how-to-check-dob-violations.html">How to check DOB violations</a></p></div>"""
        return self.page("/404", f"Page not found - {NAME}", "This page could not be found.", body, robots="noindex")

    # ---------- Sitemaps, robots, llms ----------

    def sitemap_index(self):
        db, m = self.data.db(), self.data.meta()
        n = db.execute("SELECT count(*) FROM buildings").fetchone()[0]
        lastmod = m.get("built", "")[:10]
        files = ["/sitemaps/hubs.xml"] + [f"/sitemaps/buildings-{i + 1}.xml" for i in range(math.ceil(n / SITEMAP_SIZE))]
        items = "".join(f"<sitemap><loc>{HOST}{f}</loc><lastmod>{lastmod}</lastmod></sitemap>" for f in files)
        return f'<?xml version="1.0" encoding="UTF-8"?>\n<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">{items}</sitemapindex>\n'

    def sitemap(self, name):
        db, m = self.data.db(), self.data.meta()
        lastmod = m.get("built", "")[:10]
        if name == "hubs":
            boros = {r[0] for r in db.execute("SELECT DISTINCT boro FROM buildings")}
            urls = ["/", "/violation-codes"] + [f"/borough/{s}" for s, k in BORO_SLUG.items() if k in boros]
            urls += [f"/neighborhood/{r[0]}" for r in db.execute("SELECT slug FROM ntas ORDER BY slug")]
            urls += [f"/dob-violation-type/{r[0]}" for r in db.execute("SELECT slug FROM dob_types ORDER BY slug")]
            urls += [f"/ecb-infraction-code/{r[0]}" for r in db.execute("SELECT slug FROM ecb_codes ORDER BY slug")]
        else:
            mm = re.fullmatch(r"buildings-(\d+)", name)
            if not mm or int(mm.group(1)) < 1:
                return None
            i = int(mm.group(1)) - 1
            urls = [f"/building/{b}-{s}" for b, s in db.execute("SELECT bin, slug FROM buildings ORDER BY bin LIMIT ? OFFSET ?", (SITEMAP_SIZE, i * SITEMAP_SIZE))]
            if not urls:
                return None
        items = "".join(f"<url><loc>{HOST}{e(u)}</loc><lastmod>{lastmod}</lastmod></url>\n" for u in urls)
        return f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{items}</urlset>\n'

    def robots(self):
        return f"User-agent: *\nAllow: /\nDisallow: /search\n\nSitemap: {HOST}/sitemap.xml\n"

    def llms(self):
        db, m = self.data.db(), self.data.meta()
        n = db.execute("SELECT count(*) FROM buildings").fetchone()[0]
        return f"""# {NAME}: NYC building violations lookup

> Open DOB violations, open ECB violations with unpaid penalties, and open HPD violation counts for {n:,} New York City buildings (every building with at least one open DOB or ECB violation), plus pages for each DOB violation type and ECB infraction code, built weekly from NYC Open Data. Published by the {NAME} app (iPhone and iPad), which notifies owners and managers about new violations. {NOTICE}

Data read {long_day(m.get("built", ""))}; DOB records as of {long_day(m.get("dob_date", ""))}. Not legal advice: link the page or the official record when citing.

## Pages

- [Building lookup]({HOST}/): search by address or BIN; boroughs and neighborhoods
- [Violation codes]({HOST}/violation-codes): every DOB violation type and ECB infraction code, with the penalty amounts in the city's records over the last five years
- Building pages: {HOST}/building/<BIN>-<address>
- [Sitemap]({HOST}/sitemap.xml)

## App

- [App Store]({APP}): {NAME}, free for one building
- [About the app and guides]({SITE})
"""


# ---------- HTTP ----------

STATIC_TYPES = {".css": "text/css; charset=utf-8", ".png": "image/png", ".svg": "image/svg+xml", ".webp": "image/webp",
                ".txt": "text/plain; charset=utf-8", ".html": "text/html; charset=utf-8"}
SITE_OBJ = None


class Handler(BaseHTTPRequestHandler):
    server_version = "nycdob-pages"
    sys_version = ""

    def log_message(self, fmt, *args):
        pass   # no access logs (privacy), like the edge

    def do_HEAD(self):
        self.do_GET(head=True)

    def send(self, code, body, ctype="text/html; charset=utf-8", cache=3600, extra=None):
        data = body.encode() if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", f"public, max-age={cache}" if cache else "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if not self.head:
            self.wfile.write(data)

    def do_GET(self, head=False):
        self.head = head
        try:
            self.route()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except sqlite3.OperationalError as err:   # no data build published yet (first install), or it can't be opened
            print(f"data unavailable: {err}", file=sys.stderr, flush=True)
            try:
                self.send(503, "<!DOCTYPE html><title>Updating</title><p>These pages are being updated. Try again in a few minutes.</p>", cache=0)
            except Exception:
                pass
        except Exception:
            traceback.print_exc(file=sys.stderr)
            try:
                self.send(500, "<!DOCTYPE html><title>Error</title><p>Something went wrong. Try again in a minute.</p>", cache=0)
            except Exception:
                pass
        finally:
            SITE_OBJ.data.release()

    def route(self):
        s = SITE_OBJ
        url = urllib.parse.urlsplit(self.path)
        path = urllib.parse.unquote(url.path)
        qs = urllib.parse.parse_qs(url.query)
        page = qs.get("page", ["1"])[0]
        page = int(page) if page.isdigit() and 0 < int(page) < 10_000 else 0
        if path == "/healthz":
            s.data.db()
            return self.send(200, "ok\n", "text/plain; charset=utf-8", cache=0)
        if path == f"/{GOOGLE_FILE}":
            return self.send(200, f"google-site-verification: {GOOGLE_FILE}", "text/html; charset=utf-8")
        if path == f"/{INDEXNOW_KEY}.txt":
            return self.send(200, INDEXNOW_KEY, "text/plain; charset=utf-8")
        if path.startswith("/assets/"):
            name = path[len("/assets/"):]
            if re.fullmatch(r"[a-z0-9-]+\.(css|png|svg|webp)", name):
                # The deploy copies the site's assets next to pages.css; in the repo they sit in ../assets.
                for folder in (s.static, Path(__file__).resolve().parent.parent / "assets"):
                    if (folder / name).is_file():
                        return self.send(200, (folder / name).read_bytes(), STATIC_TYPES[(folder / name).suffix], cache=86400)
            return self.send(404, "not found", "text/plain; charset=utf-8")
        if path == "/robots.txt":
            return self.send(200, s.robots(), "text/plain; charset=utf-8")
        if path == "/llms.txt":
            return self.send(200, s.llms(), "text/plain; charset=utf-8")
        if path == "/sitemap.xml":
            return self.send(200, s.sitemap_index(), "application/xml; charset=utf-8")
        m = re.fullmatch(r"/sitemaps/([a-z0-9-]+)\.xml", path)
        if m:
            out = s.sitemap(m.group(1))
            return self.send(200, out, "application/xml; charset=utf-8") if out else self.send(404, s.not_found())
        if path != "/" and path.endswith("/"):
            return self.redirect(path.rstrip("/") + (f"?{url.query}" if url.query else ""))
        if page == 0:
            return self.send(404, s.not_found())
        out = None
        if path in ("/", "/violation-codes") or (path.startswith("/borough/") and page == 1):
            out = s.cached(path, lambda: s.home() if path == "/" else s.codes_index() if path == "/violation-codes"
                           else s.borough(path.rsplit("/", 1)[1], 1))
        elif path == "/search":
            out = s.search(qs.get("q", [""])[0], qs.get("boro", [""])[0])
            if isinstance(out, tuple):
                return self.redirect(out[1], 302)
            return self.send(200, out, cache=0)
        elif m := re.fullmatch(r"/building/(\d{7})(?:-([a-z0-9-]*))?", path):
            out = s.building(m.group(1), m.group(2) or "")
        elif m := re.fullmatch(r"/neighborhood/([a-z0-9-]+)", path):
            out = s.neighborhood(m.group(1), page)
        elif out is None and (m := re.fullmatch(r"/borough/([a-z-]+)", path)) and page > 1:
            out = s.borough(m.group(1), page)
        elif m := re.fullmatch(r"/ecb-infraction-code/([a-z0-9-]+)", path):
            out = s.ecb_code(m.group(1))
        elif m := re.fullmatch(r"/dob-violation-type/([a-z0-9-]+)", path):
            out = s.dob_type(m.group(1))
        if isinstance(out, tuple):
            return self.redirect(out[1])
        if out is None:
            return self.send(404, s.not_found(), cache=600)
        self.send(200, out)

    def redirect(self, location, code=301):
        self.send_response(code)
        self.send_header("Location", location)
        self.send_header("Content-Length", "0")
        self.send_header("Cache-Control", "public, max-age=3600" if code == 301 else "no-store")
        self.end_headers()


def make_site(data, static, guides):
    global SITE_OBJ
    SITE_OBJ = Site(Data(data), static, guides)
    return SITE_OBJ


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default="/data/current.sqlite")
    ap.add_argument("--static", default=str(Path(__file__).parent / "static"))
    ap.add_argument("--guides", default=str(Path(__file__).parent / "guides"))
    ap.add_argument("--port", type=int, default=8080)
    ap.add_argument("--bind", default="0.0.0.0")
    args = ap.parse_args()
    make_site(args.data, args.static, args.guides)
    httpd = ThreadingHTTPServer((args.bind, args.port), Handler)
    httpd.daemon_threads = True
    print(f"serving {args.data} on {args.bind}:{args.port}", flush=True)
    httpd.serve_forever()


if __name__ == "__main__":
    main()
