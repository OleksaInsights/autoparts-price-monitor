"""Layer 2: prices from Google Shopping (via the Serper.dev data service), twice a day.

Why: several shops refuse our robot (403 / bot check). Most shops send their prices to
Google Shopping themselves. A data service returns, for one EAN, the offers Google shows
(shop, price, link). Our robot never visits the shops that said no. Approved by the
teacher as an alternative data source.

Writes
  data/google_shopping.csv  every offer Google shows (all sellers, for cross-checks)
  data/raw_prices.csv       one row per (our shop, EAN) for shops we cannot read directly
  data/serper_usage.json    searches used in total (Serper's 2,500 free queries are one-off)

Run:  SERPER_API_KEY=... python src/shopping.py
"""
import csv
import json
import os
import re
import time
from datetime import datetime, timezone

import requests

from common import (RAW_FILE, ROOT, compact, ean_is_valid, load_products, load_shops,
                    pack_quantity, parse_price)

SERPER_URL = "https://google.serper.dev/shopping"
OFFERS_FILE = ROOT / "data" / "google_shopping.csv"
USAGE_FILE = ROOT / "data" / "serper_usage.json"
TOTAL_LIMIT = 2400           # 2,500 free queries in total; keep a reserve for tests
PAUSE_SECONDS = 2

# How Google names our competitors -> our shop name. Matched on the seller name, lower case.
SELLER_NAMES = {
    "auto-doc.at": ["autodoc", "auto-doc"],
    "pkwteile.at": ["pkwteile"],
    "teile-direkt.at": ["teile-direkt", "teile direkt"],
    "autoersatzteile24.at": ["autoersatzteile24"],
    "motointegrator.at": ["motointegrator"],
    "tarostrade.at": ["taros"],
    "kfzteile24.at": ["kfzteile24"],
    "atp-autoteile.at": ["atp-autoteile", "atp autoteile"],
    "autoteile-direkt.at": ["autoteile-direkt", "autoteile direkt"],
    "autoteile-store.at": ["autoteile-store", "autoteile store"],
    # market reference sellers (not in the Top-10 list, added 9 Dec on request)
    "W+S Autoteile": ["w+s autoteile"],
    "daparto.at": ["daparto"],
    "amazon.de": ["amazon"],
}
OFFER_COLUMNS = ["run_time_utc", "ean", "query", "seller", "our_shop", "title", "price_text",
                 "price_eur", "matches_part_number", "delivery", "link"]


def our_shop(seller):
    s = (seller or "").lower()
    if s.startswith("ebay"):
        return ""          # eBay stores are not the shop's own price
    # check longer names first, so "autoteile-direkt" is not mistaken for "teile-direkt"
    for shop, names in sorted(SELLER_NAMES.items(), key=lambda kv: -max(len(n) for n in kv[1])):
        if any(n in s for n in names):
            return shop
    return ""


def load_usage():
    return json.loads(USAGE_FILE.read_text(encoding="utf-8")) if USAGE_FILE.exists() else {"total": 0}


def google_shopping(query, key):
    """Google Shopping results for Austria (German), via Serper.dev."""
    r = requests.post(SERPER_URL, timeout=60, headers={"X-API-KEY": key},
                      json={"q": query, "gl": "at", "hl": "de"})
    r.raise_for_status()
    return r.json().get("shopping", [])


def main():
    key = os.environ.get("SERPER_API_KEY")
    if not key:
        raise SystemExit("SERPER_API_KEY is missing (add it as a GitHub secret)")
    usage = load_usage()
    products = [p for p in load_products() if ean_is_valid(p["ean"]) or p["part_number"]]
    if usage["total"] + len(products) > TOTAL_LIMIT:
        print(f"Free queries used up ({usage['total']} of {TOTAL_LIMIT}) - no searches")
        return

    # Only shops we cannot read directly get their Google price into raw_prices.csv.
    direct = {s["name"] for s in load_shops() if s.get("mode") == "search"}
    # Read from their own product pages by the browser task (more accurate than Google):
    direct |= {"auto-doc.at", "pkwteile.at", "teile-direkt.at", "autoersatzteile24.at", "kfzteile24.at",
               "motointegrator.at"}
    run_time = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    offers, rows = [], []

    for p in products:
        # Tested 9 Dec in Google Shopping Austria: brand + part number finds far more shops
        # than the EAN (Gates KP25649XS-1: 1 seller by EAN, 9 by part number).
        query = f'{p["brand"]} {p["part_number"]}'.strip() if p["part_number"] else p["ean"]
        try:
            results = google_shopping(query, key)
        except requests.RequestException as e:
            print(f"{p['ean']}: Serper error {e}")
            results = []
        usage["total"] += 1
        pn = compact(p["part_number"])
        best = {}                                   # cheapest matching offer per our shop
        for res in results:
            seller = res.get("source") or res.get("seller") or ""
            title = res.get("title", "")
            price = parse_price(res.get("price"))
            brand_ok = compact(p["brand"])[:4] in compact(title) if p["brand"] else False
            if pn and pn in compact(title):
                matches = "yes"                     # title shows our part number
            elif brand_ok and not re.search(r"\d{3,}", title):
                # Autodoc-style titles name the brand and the cars, but no part number.
                # Any other 3+ digit number (e.g. 09.D570.11, HU 7008) = a different part.
                matches = "brand_only"
            else:
                matches = "no"
            shop = our_shop(seller)
            offers.append({"run_time_utc": run_time, "ean": p["ean"], "query": query, "seller": seller,
                           "our_shop": shop, "title": title, "price_text": res.get("price", ""),
                           "price_eur": price if price is not None else "", "matches_part_number": matches,
                           "delivery": res.get("delivery", ""),
                           "link": res.get("product_link") or res.get("link", "")})
            # Only titles that show our part number count. "brand_only" titles turned out to be
            # other products (brake sets, suspension kits) in the first real run, 9 Dec.
            if shop and shop not in direct and price is not None and matches == "yes":
                status = "ok"
                # a verified offer always beats an unverified one; then the cheaper one wins
                rank = (status != "ok", price)
                if shop not in best or rank < best[shop]["_rank"]:
                    best[shop] = {"run_time_utc": run_time, "shop": shop, "mode": "google_shopping",
                                  "ean": p["ean"], "status": status, "matched_by": "google_shopping",
                                  "_rank": rank,
                                  "product_name": title, "price_text": res.get("price", ""),
                                  "pack_qty": pack_quantity(title), "price_pack_eur": price,
                                  "price_eur": round(price / pack_quantity(title), 2),
                                  "delivery_text": res.get("delivery", ""),
                                  "product_url": res.get("product_link") or res.get("link", "")}
        rows += best.values()
        print(f"{p['ean']}: {len(results)} offers, our shops: {', '.join(sorted(best)) or '-'}")
        time.sleep(PAUSE_SECONDS)

    USAGE_FILE.write_text(json.dumps(usage, indent=2), encoding="utf-8")
    new = not OFFERS_FILE.exists()
    with OFFERS_FILE.open("a", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=OFFER_COLUMNS)
        if new:
            w.writeheader()
        w.writerows(offers)
    if rows:
        from collect import save_rows                # same file format as the robot
        save_rows(rows)
    print(f"Saved {len(offers)} offers; {len(rows)} prices for shops we cannot read directly. "
          f"Serper queries used so far: {usage['total']} of {TOTAL_LIMIT}")


if __name__ == "__main__":
    main()
