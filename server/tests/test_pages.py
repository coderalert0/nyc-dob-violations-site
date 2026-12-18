"""Builder and page tests on fixture rows (no network).

    python3 -m unittest discover -s server/tests -v
"""
import json
import re
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from html.parser import HTMLParser
from http.server import ThreadingHTTPServer
from pathlib import Path

SERVER = Path(__file__).resolve().parent.parent
REPO = SERVER.parent
sys.path.insert(0, str(SERVER))
import build_data  # noqa: E402
import serve  # noqa: E402

DOB = [  # bin, boro, block, lot, house, street, issue_date, type_code, type_raw, category, number, vnum, desc, ecb, device
    ("3012122", "3", "00760", "0036", "1372", "EAST    7 STREET", "20250102", "C", "C-CONSTRUCTION      OTHER", "V-DOB VIOLATION - ACTIVE", "V010225C1", "1", "WORK WITHOUT A PERMIT AT CELLAR", "", ""),
    ("3012122", "3", "00760", "0036", "1372", "EAST 7 STREET", "19990505", "LBLVIO", "LBLVIO-LOW PRESSURE BOILER", "V-DOB VIOLATION - ACTIVE", "V0505LB", "2", "", "", "B1"),
    ("3012123", "3", "00760", "0037", "1374", "EAST 7 STREET", "20240301", "E", "E-ELEVATOR", "V-DOB VIOLATION - ACTIVE", "V0301E", "3", "FAILURE TO FILE CAT 1", "", "1P123"),
    ("2016221", "2", "03271", "00210", "180", "VAN CORTLANDT PARK SOUTH", "20250102", "C", "C-CONSTRUCTION", "V-DOB VIOLATION - ACTIVE", "V010225C2", "4", "PARTIAL VACATE", "", ""),
    ("1000000", "1", "00001", "0001", "1", "BROADWAY", "20250102", "C", "C-CONSTRUCTION", "V-DOB VIOLATION - ACTIVE", "VX", "5", "PLACEHOLDER BIN", "", ""),
]
ECB = [  # number, dob_number, bin, boro, block, lot, issue, hearing, severity, type, desc, penalty, paid, balance, code, law, aggr, hearing_status, cert
    ("39134431Z", "", "3012122", "3", "00760", "0036", "20250102", "20250312", "CLASS - 1", "Construction", "USE OF PROHIBITED DOOR", 1250, 0, 1250, "126", "28-301.1          FAILURE TO MAINTAIN BUILDING IN CODE-COMPLIANT MANNER", "NO", "IN VIOLATION", "NO COMPLIANCE RECORDED"),
    ("39134228N", "", "4000001", "4", "08779", "0057", "20250102", "20260227", "CLASS - 1", "Construction", "PARTIAL VACATE ORDER", 10000, 0, 10000, "109", "BC 3301.2          FAIL TO SAFEGUARD PERS/PROPERTY", "NO", "IN VIOLATION", "NO COMPLIANCE RECORDED"),
]
HIST = [("126", "28-301.1          FAILURE TO MAINTAIN BUILDING IN CODE-COMPLIANT MANNER", "CLASS - 1", 1250, 30),
        ("126", "28-301.1          FAILURE TO MAINTAIN BUILDING IN CODE-COMPLIANT MANNER", "CLASS - 1", 2500, 10),
        ("126", "28-301.1          FAILURE TO MAINTAIN BUILDING IN CODE-COMPLIANT MANNER", "CLASS - 2", 0, 5),
        ("109", "BC 3301.2          FAIL TO SAFEGUARD PERS/PROPERTY", "CLASS - 1", 10000, 25),
        ("ZZ9", "X          RARE CODE", "CLASS - 3", 100, 3)]
HPD = [("3012122", "375411", "C", 2), ("3012122", "375411", "B", 5), ("9999999", "1", "A", 1)]
PLUTO = [("3007600036", "1372 EAST 7 STREET", "11230", "3026400", 40.62, -73.96, "C0", 4.0, 12, 1931, "", ""),
         ("3007600037", "1374 EAST 7 STREET", "11230", "3026400", 40.621, -73.961, "C0", 3.0, 6, 1930, "", ""),
         ("2032710210", "180 VAN CORTLANDT PARK SOUTH", "10463", "2028700", 40.88, -73.89, "D4", 6.0, 60, 1928, "", ""),
         ("4087790057", "83-28 268 STREET", "11004", "4157901", 40.74, -73.70, "A1", 2.0, 1, 1950, "", "")]
NTA = [("3026400", "BK1403", "Midwood", "Brooklyn"), ("2028700", "BX0801", "Kingsbridge Heights-Van Cortlandt Village", "Bronx"),
       ("4157901", "QN1302", "Glen Oaks-Floral Park-New Hyde Park", "Queens")]


def build_fixture(folder):
    pluto = Path(folder) / "pluto.sqlite"
    p = sqlite3.connect(pluto)
    p.executescript("""CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE pluto (bbl TEXT PRIMARY KEY, address TEXT, zip TEXT, bct2020 TEXT, lat REAL, lon REAL, bldgclass TEXT,
                            floors REAL, units INTEGER, year_built INTEGER, landmark TEXT, histdist TEXT);
        CREATE TABLE nta (boroct2020 TEXT PRIMARY KEY, code TEXT, name TEXT, boro TEXT);""")
    p.executemany("INSERT INTO pluto VALUES (?,?,?,?,?,?,?,?,?,?,?,?)", PLUTO)
    p.executemany("INSERT INTO nta VALUES (?,?,?,?)", NTA)
    p.executemany("INSERT INTO meta VALUES (?,?)", [("pluto_date", "2026-12-01"), ("nta_date", "2023-05-01")])
    p.commit()
    p.close()
    path = Path(folder) / "pages-test.sqlite"
    db = sqlite3.connect(path)
    db.executescript(build_data.SCHEMA)
    db.executemany("INSERT INTO dob VALUES (" + ",".join("?" * 15) + ")", DOB)
    db.executemany("INSERT INTO ecb VALUES (" + ",".join("?" * 19) + ")", ECB)
    db.executemany("INSERT INTO ecb_hist VALUES (?,?,?,?,?)", HIST)
    db.executemany("INSERT INTO hpd VALUES (?,?,?,?)", HPD)
    db.executemany("INSERT INTO meta VALUES (?,?)", [("dob_date", "2026-12-18"), ("ecb_date", "2026-12-18"), ("hpd_date", "2026-12-17")])
    db.commit()
    build_data.assemble(db, pluto, "2026-12-18T18:00:00Z", "20211218")
    db.close()
    link = Path(folder) / "current.sqlite"
    link.symlink_to(path.name)
    return link


class Page(HTMLParser):
    void = {"meta", "link", "img", "br", "hr", "input"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.stack, self.links, self.h1, self.title, self.ld = [], [], 0, "", []
        self.in_title = self.in_ld = False
        self.meta, self.canonical, self.errors = {}, None, []

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag not in self.void:
            self.stack.append(tag)
        if tag == "a" and a.get("href"):
            self.links.append(a["href"])
        if tag in ("link", "img", "script") and (a.get("href") or a.get("src")):
            self.links.append(a.get("href") or a.get("src"))
        if tag == "img" and "alt" not in a:
            self.errors.append("img without alt")
        self.h1 += tag == "h1"
        self.in_title = tag == "title"
        self.in_ld = tag == "script" and a.get("type") == "application/ld+json"
        if tag == "meta" and a.get("name"):
            self.meta[a["name"]] = a.get("content", "")
        if tag == "link" and a.get("rel") == "canonical":
            self.canonical = a.get("href")

    def handle_endtag(self, tag):
        if tag in self.void:
            return
        if not self.stack or self.stack.pop() != tag:
            self.errors.append(f"mismatched </{tag}>")
        self.in_title = self.in_ld = False

    def handle_data(self, data):
        if self.in_title:
            self.title += data
        if self.in_ld:
            self.ld.append(data)


def check_page(testcase, url, body, indexable=True):
    p = Page()
    p.feed(body)
    testcase.assertEqual(p.errors, [], url)
    testcase.assertEqual(p.stack, [], f"{url}: unclosed {p.stack}")
    testcase.assertEqual(p.h1, 1, url)
    testcase.assertTrue(20 <= len(p.title) <= 72, f"{url}: title {len(p.title)} chars: {p.title}")
    testcase.assertTrue(50 <= len(p.meta.get("description", "")) <= 175, f"{url}: description {p.meta.get('description')!r}")
    testcase.assertIn("not affiliated", body.lower())
    testcase.assertIn(serve.APP, body)
    testcase.assertTrue(p.canonical and p.canonical.startswith(serve.HOST), url)
    testcase.assertEqual(p.meta["robots"].startswith("index"), indexable, f"{url}: robots {p.meta['robots']}")
    for block in p.ld:
        json.loads(block)
    return p


class Unit(unittest.TestCase):
    def test_title_case(self):
        self.assertEqual(build_data.title_case("EAST    7 STREET"), "East 7 Street")
        self.assertEqual(build_data.title_case("83-28 268TH ST"), "83-28 268th St")
        self.assertEqual(build_data.title_case("ST. MARK'S-PLACE"), "St. Mark's-Place")

    def test_street_key(self):
        self.assertEqual(build_data.street_key("E 7th St"), "EAST 7 STREET")
        self.assertEqual(build_data.street_key("EAST    7 STREET"), "EAST 7 STREET")
        self.assertEqual(build_data.street_key("Van Cortlandt Pk S"), "VAN CORTLANDT PK SOUTH")

    def test_valid_bin(self):
        self.assertTrue(build_data.valid_bin("3012122"))
        for bad in ("1000000", "3000000", "6012122", "301212", "", "30121a2"):
            self.assertFalse(build_data.valid_bin(bad), bad)

    def test_bbl_and_law(self):
        self.assertEqual(build_data.bbl_of("3", "00760", "0036"), "3007600036")
        self.assertEqual(build_data.bbl_of("", "1", "1"), "")
        self.assertEqual(build_data.split_law("BC 3301.2,27-1009(A)       FAIL TO SAFEGUARD PERS"),
                         ("BC 3301.2,27-1009(A)", "Fail to safeguard pers"))
        self.assertEqual(build_data.split_law("ONLY WORDS"), ("", "Only words"))


class Pages(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.link = build_fixture(cls.tmp.name)
        cls.db = sqlite3.connect(cls.link)
        cls.site = serve.make_site(str(cls.link), str(SERVER / "static"), str(REPO / "src" / "pages"))
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), serve.Handler)
        cls.base = f"http://127.0.0.1:{cls.httpd.server_address[1]}"
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.db.close()
        cls.tmp.cleanup()

    def get(self, path, follow=False):
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener() if follow else urllib.request.build_opener(NoRedirect)
        try:
            r = opener.open(self.base + path)
            return r.status, r.read().decode(errors="replace"), r.headers
        except urllib.error.HTTPError as err:
            return err.code, err.read().decode(errors="replace"), err.headers

    def test_assembled_data(self):
        db = self.db
        bins = {r[0] for r in db.execute("SELECT bin FROM buildings")}
        self.assertEqual(bins, {"3012122", "3012123", "2016221", "4000001"})   # no placeholder BIN, no HPD-only BIN
        b = db.execute("SELECT address, borough, nta, dob_open, ecb_open, ecb_balance, hpd_open, hpd_c, zip, year_built, slug "
                       "FROM buildings WHERE bin='3012122'").fetchone()
        self.assertEqual(b, ("1372 East 7 Street", "Brooklyn", "BK1403", 2, 1, 1250.0, 7, 2, "11230", 1931, "1372-east-7-street-brooklyn"))
        # An ECB-only building takes its address from PLUTO.
        self.assertEqual(db.execute("SELECT address FROM buildings WHERE bin='4000001'").fetchone()[0], "83-28 268 Street")
        # Codes need 20 issued in five years or 10 open: ZZ9 (3 issued, 0 open) gets no page.
        codes = {r[0]: r[1:] for r in db.execute("SELECT code, issued_5y, penalized, median, common, open FROM ecb_codes")}
        self.assertEqual(set(codes), {"126", "109"})
        self.assertEqual(codes["126"], (45, 40, 1250.0, 1250.0, 1))
        self.assertEqual(db.execute("SELECT name, slug FROM ntas WHERE code='BK1403'").fetchone(), ("Midwood", "midwood-brooklyn"))
        self.assertEqual(db.execute("SELECT name, open FROM dob_types WHERE code='LBLVIO'").fetchone(), ("Low-pressure boiler violation", 1))

    def test_every_page_renders_and_links_resolve(self):
        seen, queue, checked = set(), ["/"], 0
        while queue:
            path = queue.pop()
            if path in seen:
                continue
            seen.add(path)
            code, body, _ = self.get(path)
            self.assertEqual(code, 200, path)
            indexable = not ("?page=" in path or path.startswith("/search"))
            p = check_page(self, path, body, indexable)
            checked += 1
            for link in p.links:
                if link.startswith("/") and not link.startswith("/assets/") and not link.startswith("/search"):
                    queue.append(link)
                elif link.startswith("/assets/"):
                    self.assertEqual(self.get(link)[0], 200, link)
                elif link.startswith("http"):
                    self.assertTrue(link.startswith(("https://", )), link)
                    self.assertNotIn("nycdobviolations.com", link)
        self.assertGreaterEqual(checked, 12)
        for must in ("/building/3012122-1372-east-7-street-brooklyn", "/neighborhood/midwood-brooklyn", "/borough/brooklyn",
                     "/ecb-infraction-code/126", "/dob-violation-type/lblvio", "/violation-codes"):
            self.assertIn(must, seen)

    def test_building_page_content(self):
        code, body, _ = self.get("/building/3012122-1372-east-7-street-brooklyn")
        self.assertEqual(code, 200)
        for text in ("1372 East 7 Street, Brooklyn: open DOB and ECB violations", "2 open DOB violations",
                     "1 open ECB violation with $1,250 in penalties still due", "7 open housing violations, 2 of them class C",
                     "BIN=3012122".lower(), "hpdonline.nyc.gov/hpdonline/building/375411", "Midwood", "1374 East 7 Street",
                     "Get an alert when 1372 East 7 Street gets a new violation", "Low-pressure boiler violation"):
            self.assertIn(text.lower(), body.lower(), text)

    def test_redirects_and_404s(self):
        code, _, h = self.get("/building/3012122-wrong-slug")
        self.assertEqual((code, h["Location"]), (301, "/building/3012122-1372-east-7-street-brooklyn"))
        self.assertEqual(self.get("/building/3012122")[0], 301)
        self.assertEqual(self.get("/building/1000000-x")[0], 404)
        self.assertEqual(self.get("/neighborhood/nowhere")[0], 404)
        self.assertEqual(self.get("/neighborhood/midwood-brooklyn?page=9")[0], 404)
        self.assertEqual(self.get("/ecb-infraction-code/zz9")[0], 404)
        self.assertEqual(self.get("/borough/jersey")[0], 404)
        self.assertEqual(self.get("/../etc/passwd")[0], 404)
        self.assertEqual(self.get("/assets/../serve.py")[0], 404)
        self.assertEqual(self.get("/violation-codes/")[0], 301)

    def test_search(self):
        code, _, h = self.get("/search?q=1372+E+7th+St")
        self.assertEqual((code, h["Location"]), (302, "/building/3012122-1372-east-7-street-brooklyn"))
        code, _, h = self.get("/search?q=2016221")
        self.assertEqual((code, h["Location"]), (302, "/building/2016221-180-van-cortlandt-park-south-bronx"))
        code, body, _ = self.get("/search?q=1380+East+7+Street")
        self.assertEqual(code, 200)
        self.assertIn("same street", body)
        self.assertIn("1374 East 7 Street", body)
        code, body, _ = self.get("/search?q=" + "x" * 500)
        self.assertEqual(code, 200)
        self.assertIn("noindex", body)
        code, body, _ = self.get("/search?q=%3Cscript%3E")
        self.assertNotIn("<script>", body)

    def test_sitemaps_robots_and_verification(self):
        code, body, _ = self.get("/sitemap.xml")
        self.assertEqual(code, 200)
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        files = [x.text for x in ET.fromstring(body).iter(ns + "loc")]
        self.assertEqual(files, [serve.HOST + "/sitemaps/hubs.xml", serve.HOST + "/sitemaps/buildings-1.xml"])
        urls = []
        for f in files:
            code, xml, _ = self.get(f[len(serve.HOST):])
            self.assertEqual(code, 200)
            urls += [x.text for x in ET.fromstring(xml).iter(ns + "loc")]
        self.assertEqual(len(urls), len(set(urls)))
        for u in urls:
            self.assertEqual(self.get(u[len(serve.HOST):])[0], 200, u)
        self.assertIn(serve.HOST + "/building/4000001-83-28-268-street-queens", urls)
        self.assertEqual(self.get("/sitemaps/buildings-2.xml")[0], 404)
        self.assertIn("Sitemap: " + serve.HOST + "/sitemap.xml", self.get("/robots.txt")[1])
        self.assertEqual(self.get("/" + serve.INDEXNOW_KEY + ".txt")[1], serve.INDEXNOW_KEY)
        self.assertIn(serve.GOOGLE_FILE, self.get("/" + serve.GOOGLE_FILE)[1])
        self.assertEqual(self.get("/healthz")[0], 200)
        self.assertIn("NYC building violations lookup", self.get("/llms.txt")[1])

    def test_reopens_new_build(self):
        target = self.link.resolve()
        copy = target.with_name("pages-test2.sqlite")
        src = sqlite3.connect(target)
        dst = sqlite3.connect(copy)
        src.backup(dst)
        dst.execute("UPDATE meta SET value='2026-12-25' WHERE key='dob_date'")
        dst.commit()
        dst.close()
        src.close()
        tmp = self.link.with_name("swap")
        tmp.symlink_to(copy.name)
        tmp.replace(self.link)
        try:
            self.assertIn("December 25, 2026", self.get("/")[1])
        finally:
            tmp = self.link.with_name("swap")
            tmp.symlink_to(target.name)
            tmp.replace(self.link)
        self.assertIn("December 18, 2026", self.get("/")[1])

    def test_no_data_yet_is_503(self):
        real = serve.SITE_OBJ.data
        serve.SITE_OBJ.data = serve.Data(Path(self.tmp.name) / "missing.sqlite")
        try:
            code, body, _ = self.get("/")
            self.assertEqual(code, 503)
            self.assertIn("being updated", body)
        finally:
            serve.SITE_OBJ.data = real
        self.assertEqual(self.get("/")[0], 200)
    def test_hpd_falls_back_to_previous_build(self):
        work = Path(self.tmp.name) / "next.sqlite"
        db = sqlite3.connect(work)
        db.executescript(build_data.SCHEMA)
        db.execute("INSERT INTO meta VALUES ('hpd_date', '2026-12-25')")
        note = build_data.reuse_hpd(db, self.link)
        self.assertIn("2026-12-17", note)
        rows = sorted(db.execute("SELECT bin, building_id, class, n FROM hpd").fetchall())
        self.assertEqual(rows, [("3012122", "375411", "B", 5), ("3012122", "375411", "C", 2)])
        self.assertEqual(db.execute("SELECT value FROM meta WHERE key='hpd_date'").fetchone()[0], "2026-12-17")
        self.assertIn("no previous build", build_data.reuse_hpd(db, Path(self.tmp.name) / "none.sqlite"))
        db.close()

if __name__ == "__main__":
    unittest.main()
