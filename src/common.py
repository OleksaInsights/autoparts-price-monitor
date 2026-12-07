"""Shared helpers for discover.py, collect.py and report.py."""
import csv
import json
import re
import urllib.robotparser
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests

ROOT = Path(__file__).resolve().parent.parent
SHOPS_FILE = ROOT / "config" / "shops.json"
EANS_FILE = ROOT / "config" / "eans.csv"
PRODUCT_URLS_FILE = ROOT / "config" / "product_urls.csv"
RAW_FILE = ROOT / "data" / "raw_prices.csv"
BLOCK_FILE = ROOT / "data" / "blocked_until.json"

USER_AGENT = "D4B-student-price-study (university course project, non-commercial)"
TIMEOUT_SECONDS = 20


def load_shops():
    return [s for s in json.loads(SHOPS_FILE.read_text(encoding="utf-8")) if s.get("enabled", True)]


def load_products():
    """The products to watch: EAN plus (optional) brand and manufacturer part number."""
    with EANS_FILE.open(encoding="utf-8") as f:
        return [{"ean": r["ean"].strip(),
                 "brand": (r.get("brand") or "").strip(),
                 "part_number": (r.get("part_number") or "").strip()}
                for r in csv.DictReader(f) if r["ean"].strip()]


def load_eans():
    return [p["ean"] for p in load_products()]


def compact(text):
    """'116 050 0079/S' -> '1160500079s', so part numbers match however a shop writes them."""
    return re.sub(r"[^0-9a-z]", "", str(text).lower())


PACK_RE = re.compile(r"(?:^|\s-\s|^\S+\s+\S+\s+-\s)(\d{1,2})\s?[x×]\s+[A-Za-zÄÖÜäöü]")


def pack_quantity(name):
    """'MEYLE 1006100014/HD - 2x Querlenkerlager' -> 2. Anything else -> 1."""
    m = PACK_RE.search(name or "")
    return int(m.group(1)) if m else 1


def new_session():
    s = requests.Session()
    s.headers.update({"User-Agent": USER_AGENT, "Accept-Language": "de-AT,de;q=0.9"})
    return s


class Robots:
    """Reads each shop's robots.txt once and answers 'may we open this URL?'."""

    def __init__(self, session):
        self.session = session
        self.cache = {}

    def allows(self, url):
        host = urlparse(url).scheme + "://" + urlparse(url).netloc
        if host not in self.cache:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = self.session.get(urljoin(host, "/robots.txt"), timeout=TIMEOUT_SECONDS)
                rp.parse(r.text.splitlines() if r.status_code == 200 else [])
            except requests.RequestException:
                rp.parse([])
            self.cache[host] = rp
        return self.cache[host].can_fetch(USER_AGENT, url)


def parse_price(text):
    """Turn '1.234,56 €', '€ 24.90', '52.24' or 51.99 into a number."""
    if text is None or text == "":
        return None
    if isinstance(text, (int, float)):
        return float(text)
    s = re.sub(r"[^\d,.]", "", str(text))
    if "," in s and "." in s:
        if s.rfind(",") > s.rfind("."):
            s = s.replace(".", "").replace(",", ".")
        else:
            s = s.replace(",", "")
    elif "," in s:
        s = s.replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return None


def ean_is_valid(ean):
    """Check the last digit of an EAN-13 (or EAN-8)."""
    if not ean.isdigit() or len(ean) not in (8, 13):
        return False
    digits = [int(d) for d in ean]
    weights = [3, 1] if len(ean) == 8 else [1, 3]
    total = sum(d * weights[i % 2] for i, d in enumerate(digits[:-1]))
    return (10 - total % 10) % 10 == digits[-1]
