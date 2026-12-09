"""Find the product page of every EAN in shops whose search page is closed to robots.

How: we never open a shop's search page. We ask the Tavily search API (a search
engine for programs) for the EAN on that shop's website, check robots.txt for the
address we get back, and save it in config/product_urls.csv.

Run:  TAVILY_API_KEY=... python src/discover.py
GitHub runs it once a week (and on demand) with the key stored as a secret.
"""
import csv
import os
import re
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

import requests

from common import (PRODUCT_URLS_FILE, TIMEOUT_SECONDS, Robots, compact, ean_is_valid,
                    load_products, load_shops, new_session)

TAVILY_URL = "https://api.tavily.com/search"
PAUSE_SECONDS = 1.0

# Autodoc-group product addresses: /brembo/1657592 or /1657592-brembo or /brembo-1657592.html
AUTODOC_PATTERNS = [
    re.compile(r"^/(?P<brand>[a-z0-9-]+)/(?P<id>\d{5,})/?$"),
    re.compile(r"^/(?P<id>\d{5,})-(?P<brand>[a-z0-9-]+)/?$"),
    re.compile(r"^/(?P<brand>[a-z0-9-]+)-(?P<id>\d{5,})\.html$"),
]
SEARCH_WORDS = ("search", "suche", "keyword", "catalogsearch", "?q=", "?search=")


def queries_for(product):
    """Search the EAN first; if that finds nothing, the brand + part number."""
    q = []
    if ean_is_valid(product["ean"]):
        q.append(product["ean"])
    if product["part_number"]:
        q.append(f'{product["brand"]} {product["part_number"]}'.strip())
    return q


TAVILY_STATS = {"ok": 0, "errors": 0}


def search_first(queries, domains, key, accept):
    """Try each query until one returns an acceptable URL."""
    for query in queries:
        try:
            urls = tavily(query, domains, key)
            TAVILY_STATS["ok"] += 1
        except requests.RequestException as e:
            print(f"   Tavily error for '{query}': {e}")
            TAVILY_STATS["errors"] += 1
            urls = []
        time.sleep(PAUSE_SECONDS)
        hit = next((accept(u) for u in urls if accept(u)), None)
        if hit:
            return hit, query
    return None, None


def verify(session, url, product):
    """Is this really the product page of our EAN?

    Accept when the address contains the part number, or when the page itself shows the
    EAN (or the long part number). If the shop refuses the check, accept as 'unverified':
    collect.py checks the EAN again on every visit and rejects wrong pages.
    """
    pn = compact(product["part_number"])
    if len(pn) >= 5 and pn in compact(url):
        return "verified (part number in address)"
    try:
        time.sleep(2)
        r = session.get(url, timeout=TIMEOUT_SECONDS)
    except requests.RequestException:
        return "unverified (page not reachable)"
    if r.status_code in (401, 403, 429, 503):
        return "unverified (shop refused the check)"
    if r.status_code != 200:
        return None
    if product["ean"] in r.text:
        return "verified (EAN on page)"
    if len(pn) >= 6 and pn in compact(r.text):
        return "verified (part number on page)"
    return None


def tavily(query, domains, key):
    """Ask Tavily for pages about `query` on the given websites. Returns a list of URLs."""
    r = requests.post(TAVILY_URL, timeout=30,
                      headers={"Authorization": f"Bearer {key}"},
                      json={"query": query, "include_domains": domains,
                            "search_depth": "basic", "max_results": 5})
    r.raise_for_status()
    return [res["url"] for res in r.json().get("results", [])]


def domain_of(shop):
    return urlparse(shop["base_url"]).netloc.replace("www.", "")


def autodoc_id(url):
    path = urlparse(url).path.lower()
    for pat in AUTODOC_PATTERNS:
        m = pat.match(path)
        if m and m.group("brand") != "p":       # /p/... pages are closed to robots
            return m.group("brand"), m.group("id")
    return None


def load_existing():
    if not PRODUCT_URLS_FILE.exists():
        return {}
    with PRODUCT_URLS_FILE.open(encoding="utf-8") as f:
        return {(r["shop"], r["ean"]): r for r in csv.DictReader(f)}


def main():
    key = os.environ.get("TAVILY_API_KEY")
    if not key:
        raise SystemExit("TAVILY_API_KEY is missing (add it as a GitHub secret)")
    shops = [s for s in load_shops() if s.get("mode") == "product"]
    products = load_products()
    found = {}                         # rebuilt every week from verified finds only
    session = new_session()
    robots = Robots(session)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    autodoc = [s for s in shops if s.get("group") == "autodoc"]
    others = [s for s in shops if s.get("group") != "autodoc"]

    for product in products:
        ean, queries = product["ean"], queries_for(product)
        if not queries:
            print(f"{ean}: invalid EAN and no part number - skipped")
            continue

        # 1. Autodoc group: one search for all 4 shops, because they share article numbers.
        if autodoc:
            hit, query = search_first(queries, [domain_of(s) for s in autodoc], key, autodoc_id)
            check = None
            if hit:
                brand, article_id = hit
                for shop in autodoc:            # check on one shop; all 4 share the article
                    url = shop["url_template"].format(brand=brand, article_id=article_id)
                    if robots.allows(url):
                        check = verify(session, url, product)
                        if check and check.startswith("verified"):
                            break
            if hit and check:
                for shop in autodoc:
                    url = shop["url_template"].format(brand=brand, article_id=article_id)
                    if robots.allows(url):
                        found[(shop["name"], ean)] = {"shop": shop["name"], "ean": ean, "url": url,
                                                      "found_via": f"tavily '{query}' + template (article {article_id}); {check}",
                                                      "found_date": today}
                print(f"{ean}: Autodoc article {article_id} ({brand}) via '{query}' - {check}")
            elif hit:
                print(f"{ean}: Autodoc article {hit[1]} rejected - page does not show this product")
            else:
                print(f"{ean}: no Autodoc product page found")

        # 2. Every other shop: its own search, first allowed product address wins.
        for shop in others:
            checks = {}

            def ok(u, product=product):
                if any(w in u.lower() for w in SEARCH_WORDS) or not robots.allows(u):
                    return None
                if u not in checks:
                    checks[u] = verify(session, u, product)
                # Outside the Autodoc group nothing re-checks the page later, so only
                # verified addresses count (9 Dec: unverified ones were category pages).
                return u if (checks[u] or "").startswith("verified") else None

            url, query = search_first(queries, [domain_of(shop)], key, ok)
            if url:
                found[(shop["name"], ean)] = {"shop": shop["name"], "ean": ean, "url": url,
                                              "found_via": f"tavily '{query}'; {checks[url]}",
                                              "found_date": today}
                print(f"{ean} {shop['name']}: {url}")
            else:
                print(f"{ean} {shop['name']}: nothing allowed found")

    if TAVILY_STATS["ok"] == 0:
        raise SystemExit("Tavily answered no search (key or credits?) - product_urls.csv left unchanged")
    with PRODUCT_URLS_FILE.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["shop", "ean", "url", "found_via", "found_date"])
        w.writeheader()
        for k in sorted(found):
            w.writerow(found[k])
    print(f"Saved {len(found)} product addresses to {PRODUCT_URLS_FILE}")


if __name__ == "__main__":
    main()
