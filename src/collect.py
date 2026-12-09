"""Collect auto-part prices by EAN, twice a day.

Two kinds of shops (see config/shops.json):
  mode "search":  the shop's own search page is open to robots. The robot searches the
                  EAN; if the shop finds nothing, it searches the manufacturer part
                  number and accepts only a result whose name shows that part number.
  mode "product": the search page is closed -> visit the product page found by
                  discover.py (config/product_urls.csv), which robots.txt allows.

Prices are stored per piece: a "2x ..." pack price is divided by 2 (pack_qty column).

Run:  python src/collect.py
Each run appends one row per shop x EAN to data/raw_prices.csv.
"""
import csv
import json
import time
from datetime import datetime, timedelta, timezone
from urllib.parse import quote

import pandas as pd
import requests
from bs4 import BeautifulSoup

from common import (BLOCK_FILE, PRODUCT_URLS_FILE, RAW_FILE, TIMEOUT_SECONDS, Robots,
                    compact, ean_is_valid, load_products, load_shops, new_session,
                    pack_quantity, parse_price)

DELAY_SECONDS = 4        # pause between two visits to the same shop: be polite
BLOCK_PAUSE_HOURS = 23   # after a block, wait ~1 day (23 h so the same-time run next day retries)
BLOCK_CODES = (401, 403, 429, 503)

COLUMNS = ["run_time_utc", "shop", "mode", "ean", "status", "matched_by", "http_status",
           "product_name", "price_text", "pack_qty", "price_pack_eur", "price_eur",
           "delivery_text", "ean_on_page", "product_url"]


class Blocked(Exception):
    pass


# ---------- reading pages ----------

def css(node, selector, attribute=None):
    """Text (or attribute) of the first element matching a CSS selector."""
    if not selector:
        return ""
    el = node.select_one(selector)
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


def fetch(session, url):
    """Open a page. Returns the response, or raises Blocked."""
    r = session.get(url, timeout=TIMEOUT_SECONDS)
    if r.status_code in BLOCK_CODES:
        raise Blocked(r.status_code)
    return r


def set_price(row, price_text, name):
    """Store pack price and price per piece."""
    pack_price = parse_price(price_text)
    qty = pack_quantity(name)
    row["price_text"] = price_text
    row["pack_qty"] = qty
    row["price_pack_eur"] = pack_price if pack_price is not None else ""
    row["price_eur"] = round(pack_price / qty, 2) if pack_price is not None else ""
    return pack_price is not None


# ---------- search-mode shops ----------

def pick_item(shop, soup, product, by):
    """Choose the right result on a search page.

    by == "ean":         the shop matched the EAN itself; prefer a result showing the part
                         number, and a single piece over a multi-pack.
    by == "part_number": accept only results whose name contains the part number.
    """
    items = soup.select(shop["item_selector"]) if shop.get("item_selector") else [soup]
    pn = compact(product["part_number"])
    candidates = []
    for it in items:
        name = css(it, shop.get("name_selector"))
        price_text = css(it, shop.get("price_selector"), shop.get("price_attribute"))
        if not name or parse_price(price_text) is None:
            continue
        shows_pn = bool(pn) and pn in compact(name)
        if by == "part_number" and not shows_pn:
            continue
        brand_ok = not product["brand"] or compact(product["brand"])[:4] in compact(name)
        if by == "part_number" and not brand_ok:
            continue
        candidates.append((not shows_pn, pack_quantity(name) > 1, it, name, price_text))
    if not candidates:
        return None
    candidates.sort(key=lambda c: (c[0], c[1]))      # part number shown first, single pieces first
    _, _, it, name, price_text = candidates[0]
    return it, name, price_text


def collect_search(session, robots, shop, product):
    row = {"shop": shop["name"], "mode": "search", "ean": product["ean"]}
    queries = []
    if ean_is_valid(product["ean"]):
        queries.append(("ean", product["ean"]))
    if product["part_number"]:
        queries.append(("part_number", product["part_number"]))
    if not queries:
        row["status"] = "invalid_ean"          # wrong EAN and no part number: nothing to search
        return row

    for i, (by, q) in enumerate(queries):
        url = shop["search_url"].replace("{q}", quote(q, safe=""))
        if not robots.allows(url):
            row["status"] = "robots_disallowed"
            continue
        if i:
            time.sleep(DELAY_SECONDS)
        try:
            r = fetch(session, url)
        except requests.RequestException as e:
            row.update(status=f"error: {type(e).__name__}", product_url=url)
            return row
        row["http_status"] = r.status_code
        if r.status_code != 200:
            row.update(status="http_error", product_url=url)
            continue
        soup = BeautifulSoup(r.text, "html.parser")
        hit = pick_item(shop, soup, product, by)
        if hit:
            it, name, price_text = hit
            row.update(product_url=r.url, product_name=name, matched_by=by,
                       delivery_text=css(it, shop.get("delivery_selector")),
                       ean_on_page="yes" if product["ean"] in r.text else "no")
            row["status"] = "ok" if set_price(row, price_text, name) else "not_found"
            return row
        row.update(status="not_found", product_url=r.url)
    return row


# ---------- product-mode shops ----------

def collect_product(session, shop, product, url):
    ean = product["ean"]
    row = {"shop": shop["name"], "mode": "product", "ean": ean, "product_url": url,
           "matched_by": "product_page"}
    try:
        r = fetch(session, url)
    except requests.RequestException as e:
        row["status"] = f"error: {type(e).__name__}"
        return row
    row["http_status"] = r.status_code
    if r.status_code == 404:
        row["status"] = "page_gone"          # product page removed: discover.py will look again
        return row
    if r.status_code != 200:
        row["status"] = "http_error"
        return row
    soup = BeautifulSoup(r.text, "html.parser")
    data = product_data(soup) or {}
    name = data.get("name", "") or css(soup, "h1")
    row.update(product_url=r.url, product_name=name, delivery_text=data.get("availability", ""),
               ean_on_page="yes" if ean in r.text else "no")
    if data.get("gtin"):
        row["ean_on_page"] = "yes" if data["gtin"] == ean else "no"
        if data["gtin"] != ean:
            row["status"] = "wrong_product"
            return row
    elif row["ean_on_page"] == "no":
        # No EAN anywhere on the page: accept only if the name shows our part number.
        pn = compact(product["part_number"])
        if not (len(pn) >= 4 and pn in compact(name)):
            row["status"] = "wrong_product"
            return row
    row["status"] = "ok" if set_price(row, data.get("price", ""), name) else "not_found"
    return row


# ---------- the run ----------

def load_product_urls():
    if not PRODUCT_URLS_FILE.exists():
        return {}
    with PRODUCT_URLS_FILE.open(encoding="utf-8") as f:
        return {(r["shop"], r["ean"]): r["url"] for r in csv.DictReader(f)}


def save_rows(rows):
    """Append rows; if the file has older columns, rewrite it with the new ones first."""
    RAW_FILE.parent.mkdir(exist_ok=True)
    if RAW_FILE.exists():
        with RAW_FILE.open(encoding="utf-8") as f:
            header = next(csv.reader(f), [])
        if header != COLUMNS:
            old = pd.read_csv(RAW_FILE, dtype=str)
            old.reindex(columns=COLUMNS).to_csv(RAW_FILE, index=False)
    new_file = not RAW_FILE.exists()
    with RAW_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=COLUMNS, extrasaction="ignore")
        if new_file:
            w.writeheader()
        w.writerows(rows)


def main():
    shops, products = load_shops(), load_products()
    product_urls = load_product_urls()
    now = datetime.now(timezone.utc)
    run_time = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    blocks = json.loads(BLOCK_FILE.read_text(encoding="utf-8")) if BLOCK_FILE.exists() else {}
    session = new_session()
    robots = Robots(session)

    rows = []
    for shop in shops:
        name = shop["name"]
        mark = lambda status, p: {"shop": name, "mode": shop["mode"], "ean": p["ean"], "status": status}

        # 1. Did this shop block us in the last 23 hours? Leave it alone this run.
        until = blocks.get(name)
        if until and now < datetime.fromisoformat(until):
            print(f"{name}: paused after a block until {until}")
            rows += [mark("paused_after_block", p) for p in products]
            continue
        blocks.pop(name, None)

        for i, product in enumerate(products):
            try:
                if shop["mode"] == "search":
                    row = collect_search(session, robots, shop, product)
                else:
                    url = product_urls.get((name, product["ean"]))
                    if not url:
                        rows.append(mark("no_product_page", product))
                        continue
                    if not robots.allows(url):
                        rows.append(mark("robots_disallowed", product))
                        continue
                    row = collect_product(session, shop, product, url)
            except Blocked as code:
                rows.append({**mark("blocked", product), "http_status": str(code)})
                blocks[name] = (now + timedelta(hours=BLOCK_PAUSE_HOURS)).isoformat(timespec="minutes")
                print(f"{name}: blocked ({code}) - paused until {blocks[name]} UTC")
                rows += [mark("paused_after_block", p) for p in products[i + 1:]]
                break
            rows.append(row)
            print(f"{name:22} {product['ean']:14} {row['status']:16} {row.get('matched_by', ''):12} {row.get('price_eur', '')}")
            time.sleep(DELAY_SECONDS)

    BLOCK_FILE.parent.mkdir(exist_ok=True)
    BLOCK_FILE.write_text(json.dumps(blocks, indent=2), encoding="utf-8")
    for row in rows:
        row["run_time_utc"] = run_time
    save_rows(rows)
    ok = sum(1 for r in rows if r.get("status") == "ok")
    print(f"Saved {len(rows)} rows ({ok} with a price) to {RAW_FILE}")


if __name__ == "__main__":
    main()
