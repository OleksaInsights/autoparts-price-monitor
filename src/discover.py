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

from common import PRODUCT_URLS_FILE, Robots, load_eans, load_shops, new_session

TAVILY_URL = "https://api.tavily.com/search"
PAUSE_SECONDS = 1.5

# Autodoc-group product addresses: /brembo/1657592 or /1657592-brembo or /brembo-1657592.html
AUTODOC_PATTERNS = [
    re.compile(r"^/(?P<brand>[a-z0-9-]+)/(?P<id>\d{5,})/?$"),
    re.compile(r"^/(?P<id>\d{5,})-(?P<brand>[a-z0-9-]+)/?$"),
    re.compile(r"^/(?P<brand>[a-z0-9-]+)-(?P<id>\d{5,})\.html$"),
]
SEARCH_WORDS = ("search", "suche", "keyword", "catalogsearch", "?q=", "?search=")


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
    eans = load_eans()
    found = load_existing()            # keep earlier finds if a search comes back empty
    session = new_session()
    robots = Robots(session)
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    autodoc = [s for s in shops if s.get("group") == "autodoc"]
    others = [s for s in shops if s.get("group") != "autodoc"]

    for ean in eans:
        # 1. Autodoc group: one search for all 4 shops, because they share article numbers.
        if autodoc:
            try:
                urls = tavily(ean, [domain_of(s) for s in autodoc], key)
            except requests.RequestException as e:
                print(f"{ean}: Tavily error {e}")
                urls = []
            hit = next((autodoc_id(u) for u in urls if autodoc_id(u)), None)
            if hit:
                brand, article_id = hit
                for shop in autodoc:
                    url = shop["url_template"].format(brand=brand, article_id=article_id)
                    if robots.allows(url):
                        found[(shop["name"], ean)] = {"shop": shop["name"], "ean": ean, "url": url,
                                                      "found_via": f"tavily+template (article {article_id})",
                                                      "found_date": today}
                print(f"{ean}: Autodoc article {article_id} ({brand})")
            else:
                print(f"{ean}: no Autodoc product page found")
            time.sleep(PAUSE_SECONDS)

        # 2. Every other shop: its own search, first allowed product address wins.
        for shop in others:
            try:
                urls = tavily(ean, [domain_of(shop)], key)
            except requests.RequestException as e:
                print(f"{ean} {shop['name']}: Tavily error {e}")
                urls = []
            good = [u for u in urls
                    if not any(w in u.lower() for w in SEARCH_WORDS) and robots.allows(u)]
            if good:
                found[(shop["name"], ean)] = {"shop": shop["name"], "ean": ean, "url": good[0],
                                              "found_via": "tavily", "found_date": today}
                print(f"{ean} {shop['name']}: {good[0]}")
            else:
                print(f"{ean} {shop['name']}: nothing allowed found")
            time.sleep(PAUSE_SECONDS)

    with PRODUCT_URLS_FILE.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["shop", "ean", "url", "found_via", "found_date"])
        w.writeheader()
        for k in sorted(found):
            w.writerow(found[k])
    print(f"Saved {len(found)} product addresses to {PRODUCT_URLS_FILE}")


if __name__ == "__main__":
    main()
