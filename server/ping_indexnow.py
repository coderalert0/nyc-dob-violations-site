#!/usr/bin/env python3
"""Tells IndexNow (Bing, Yandex, Seznam, Naver; Bing's index feeds ChatGPT search) about the site's pages after a
publish: the GitHub Pages site's sitemap, and the lookup's hub pages (home, boroughs, neighborhoods, violation codes).
Building pages are left to the sitemaps the lookup's robots.txt names. Google has no ping: it reads the sitemaps.

    python3 server/ping_indexnow.py
"""
import json
import re
import sys
import urllib.request

KEY = "46e5f2425cc92a9e37d221a6b26acfaa"
TARGETS = [("coderalert0.github.io", "https://coderalert0.github.io/nyc-dob-violations-site/sitemap.xml",
            f"https://coderalert0.github.io/nyc-dob-violations-site/{KEY}.txt"),
           ("nycdob.5-78-157-32.sslip.io", "https://nycdob.5-78-157-32.sslip.io/sitemaps/hubs.xml",
            f"https://nycdob.5-78-157-32.sslip.io/{KEY}.txt")]
ok = True
for host, sitemap, key_url in TARGETS:
    urls = re.findall(r"<loc>(.*?)</loc>", urllib.request.urlopen(sitemap, timeout=60).read().decode())[:10_000]
    body = json.dumps({"host": host, "key": KEY, "keyLocation": key_url, "urlList": urls}).encode()
    req = urllib.request.Request("https://api.indexnow.org/indexnow", data=body,
                                 headers={"Content-Type": "application/json; charset=utf-8"})
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            print(r.status, host, len(urls), "urls")
    except urllib.error.HTTPError as e:
        ok = False
        print(e.code, host, e.read()[:200])
sys.exit(0 if ok else 1)
