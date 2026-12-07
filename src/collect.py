"""Collect auto-part prices by EAN, twice a day.

Two kinds of shops (see config/shops.json):
  mode "search":  the shop's own search page is open to robots -> search by EAN.
  mode "product": the search page is closed -> visit the product page found by
                  discover.py (config/product_urls.csv), which robots.txt allows.

Run:  python src/collect.py
Each run appends one row per shop x EAN to data/raw_prices.csv.
"""
import csv
import json
import time
from datetime import datetime, timedelta, timezone

import requests
from bs4 import BeautifulSoup

from common import (BLOCK_FILE, PRODUCT_URLS_FILE, RAW_FILE, TIMEOUT_SECONDS, Robots,
                    load_eans, load_shops, new_session, parse_price)

DELAY_SECONDS = 4        # pause between two visits to the same shop: be polite
BLOCK_PAUSE_HOURS = 23   # after a block, wait ~1 day (23 h so the same-time run next day retries)
BLOCK_CODES = (401, 403, 429, 503)

COLUMNS = ["run_time_utc", "shop", "mode", "ean", "status", "http_status", "product_name",
           "price_text", "price_eur", "delivery_text", "ean_on_page", "product_url"]


# ---------- reading a page ----------

def css(soup, selector, attribute=None):
    """Text (or attribute) of the first element matching a CSS selector."""
    if not selector:
        return ""
    el = soup.select_one(selector)
    if el is None:
        return ""
    if attribute:
        return (el.get(attribute) or "").strip()
    return el.get_text(" ", strip=True)


def product_data(soup):
    """Read the schema.org 'Product' block that shops add for Google (JSON-LD)."""
    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for item in items:
            if not isinstance(item, dict):
                continue
            kind = item.get("@type")
            if kind == "Product" or (isinstance(kind, list) and "Product" in kind):
                offers = item.get("offers") or {}
                if isinstance(offers, list):
                    offers = offers[0] if offers else {}
                brand = item.get("brand")
                if isinstance(brand, dict):
                    brand = brand.get("name", "")
                return {
                    "name": " ".join(x for x in [brand or "", item.get("name", "")] if x).strip(),
                    "gtin": str(item.get("gtin13") or item.get("gtin") or ""),
                    "price": offers.get("price", offers.get("lowPrice")),
                    "availability": str(offers.get("availability", "")).split("/")[-1],
                }
    return None


# ---------- visiting one page ----------

def visit(session, shop, ean, url):
    """Open one page and read price, name, delivery. Returns (row, blocked)."""
    row = {"shop": shop["name"], "mode": shop["mode"], "ean": ean, "product_url": url}
    try:
        r = session.get(url, timeout=TIMEOUT_SECONDS)
    except requests.RequestException as e:
        row["status"] = f"error: {type(e).__name__}"
        return row, False
    row["http_status"] = r.status_code
    if r.status_code in BLOCK_CODES:
        row["status"] = "blocked"
        return row, True
    if r.status_code == 404:
        row["status"] = "page_gone"          # product page removed: discover.py will look again
        return row, False
    if r.status_code != 200:
        row["status"] = "http_error"
        return row, False

    soup = BeautifulSoup(r.text, "html.parser")
    row["product_url"] = r.url
    row["ean_on_page"] = "yes" if ean in r.text else "no"

    if shop["mode"] == "search":
        row["product_name"] = css(soup, shop.get("name_selector"))
        row["price_text"] = css(soup, shop.get("price_selector"), shop.get("price_attribute"))
        row["delivery_text"] = css(soup, shop.get("delivery_selector"))
    else:
        data = product_data(soup) or {}
        row["product_name"] = data.get("name", "") or css(soup, "h1")
        row["price_text"] = data.get("price", "") or css(soup, shop.get("price_selector"))
        row["delivery_text"] = data.get("availability", "")
        if data.get("gtin"):
            row["ean_on_page"] = "yes" if data["gtin"] == ean else "no"
        if data.get("gtin") and data["gtin"] != ean:
            row["status"] = "wrong_product"
            return row, False

    price = parse_price(row.get("price_text"))
    row["price_eur"] = price if price is not None else ""
    row["status"] = "ok" if price is not None else "not_found"
    return row, False


# ---------- the run ----------

def load_product_urls():
    if not PRODUCT_URLS_FILE.exists():
        return {}
    with PRODUCT_URLS_FILE.open(encoding="utf-8") as f:
        return {(r["shop"], r["ean"]): r["url"] for r in csv.DictReader(f)}


def main():
    shops, eans = load_shops(), load_eans()
    product_urls = load_product_urls()
    now = datetime.now(timezone.utc)
    run_time = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    blocks = json.loads(BLOCK_FILE.read_text(encoding="utf-8")) if BLOCK_FILE.exists() else {}
    session = new_session()
    robots = Robots(session)

    rows = []
    for shop in shops:
        name = shop["name"]
        mark = lambda status, ean: {"shop": name, "mode": shop["mode"], "ean": ean, "status": status}

        # 1. Did this shop block us in the last 23 hours? Leave it alone this run.
        until = blocks.get(name)
        if until and now < datetime.fromisoformat(until):
            print(f"{name}: paused after a block until {until}")
            rows += [mark("paused_after_block", e) for e in eans]
            continue
        blocks.pop(name, None)

        # 2. Which page do we open for each EAN?
        for i, ean in enumerate(eans):
            if shop["mode"] == "search":
                url = shop["search_url"].replace("{ean}", ean)
            else:
                url = product_urls.get((name, ean))
                if not url:
                    rows.append(mark("no_product_page", ean))   # not sold there, or not found yet
                    continue
            if not robots.allows(url):
                rows.append(mark("robots_disallowed", ean))
                continue

            row, blocked = visit(session, shop, ean, url)
            rows.append(row)
            print(f"{name:22} {ean:14} {row['status']:16} {row.get('price_eur', '')}")
            if blocked:
                blocks[name] = (now + timedelta(hours=BLOCK_PAUSE_HOURS)).isoformat(timespec="minutes")
                print(f"{name}: blocked - paused until {blocks[name]} UTC")
                rows += [mark("paused_after_block", e) for e in eans[i + 1:]]
                break
            time.sleep(DELAY_SECONDS)

    BLOCK_FILE.parent.mkdir(exist_ok=True)
    BLOCK_FILE.write_text(json.dumps(blocks, indent=2), encoding="utf-8")
    new_file = not RAW_FILE.exists()
    with RAW_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        for row in rows:
            row["run_time_utc"] = run_time
            w.writerow(row)
    ok = sum(1 for r in rows if r.get("status") == "ok")
    print(f"Saved {len(rows)} rows ({ok} with a price) to {RAW_FILE}")


if __name__ == "__main__":
    main()
