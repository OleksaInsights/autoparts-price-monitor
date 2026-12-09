"""Build the manager's morning view after every collection run.

Outputs
  docs/index.html            web dashboard (published by GitHub Pages)
  docs/price_index.png       chart: how expensive each shop is vs. the market
  output/latest_prices.xlsx  Excel file: latest prices, changes, coverage, all data

Run:  python src/report.py
"""
import html
from datetime import datetime, timezone

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import pandas as pd

from common import RAW_FILE, ROOT

DOCS = ROOT / "docs"
OUT = ROOT / "output"


def load():
    df = pd.read_csv(RAW_FILE, dtype={"ean": str})
    df["run_time_utc"] = pd.to_datetime(df["run_time_utc"], utc=True)
    df["price_eur"] = pd.to_numeric(df["price_eur"], errors="coerce")
    return df


def latest_two(ok):
    """Latest and previous price per shop and EAN."""
    ok = ok.sort_values("run_time_utc")
    last = ok.groupby(["ean", "shop"]).tail(1).set_index(["ean", "shop"])
    prev = ok.groupby(["ean", "shop"]).nth(-2)
    prev = prev.set_index(["ean", "shop"]) if len(prev) else prev
    return last, prev


def main():
    DOCS.mkdir(exist_ok=True)
    OUT.mkdir(exist_ok=True)
    df = load()
    last_run = df["run_time_utc"].max()
    ok = df[(df["status"] == "ok") & df["price_eur"].notna()]
    last, prev = latest_two(ok)

    # Product names: the most common name seen per EAN
    names = ok.groupby("ean")["product_name"].agg(lambda s: s.dropna().mode().iat[0] if s.dropna().size else "")

    # 1. Latest price table: one row per EAN, one column per shop
    prices = last["price_eur"].unstack("shop")
    summary = pd.DataFrame({
        "Product": names.reindex(prices.index),
        "Cheapest shop": prices.idxmin(axis=1),
        "Lowest €": prices.min(axis=1),
        "Highest €": prices.max(axis=1),
        "Spread %": ((prices.max(axis=1) / prices.min(axis=1) - 1) * 100).round(1),
        "Shops with price": prices.notna().sum(axis=1),
    })
    table = summary.join(prices.round(2))

    # 2. Changes since the previous run
    if len(prev):
        ch = last[["price_eur"]].join(prev[["price_eur"]], rsuffix="_before", how="inner")
        ch = ch[ch["price_eur"] != ch["price_eur_before"]].reset_index()
        ch["change €"] = (ch["price_eur"] - ch["price_eur_before"]).round(2)
        ch["change %"] = (ch["change €"] / ch["price_eur_before"] * 100).round(1)
        ch["Product"] = ch["ean"].map(names)
        changes = ch[["ean", "Product", "shop", "price_eur_before", "price_eur", "change €", "change %"]] \
            .rename(columns={"ean": "EAN", "shop": "Shop", "price_eur_before": "Before €", "price_eur": "Now €"})
    else:
        changes = pd.DataFrame(columns=["EAN", "Product", "Shop", "Before €", "Now €", "change €", "change %"])

    # 3. Coverage: what happened at each shop in the last run
    lr = df[df["run_time_utc"] == last_run]
    coverage = lr.pivot_table(index="shop", columns="status", values="ean", aggfunc="count", fill_value=0)

    # 4. Price index per shop: 100 = average price of that EAN across shops
    idx = (prices.div(prices.mean(axis=1), axis=0) * 100).mean().dropna().sort_values()
    fig, ax = plt.subplots(figsize=(8, 0.45 * max(len(idx), 3) + 1))
    ax.barh(idx.index, idx.values, color=["#2a9d8f" if v < 100 else "#e76f51" for v in idx.values])
    ax.axvline(100, color="grey", linewidth=1)
    ax.set_xlabel("Price index (100 = market average for the same EAN)")
    ax.set_title("Which shop is cheapest? Latest prices")
    for y, v in enumerate(idx.values):
        ax.text(v + 0.3, y, f"{v:.1f}", va="center", fontsize=9)
    ax.set_xlim(min(idx.min() - 5, 90) if len(idx) else 90, max(idx.max() + 5, 110) if len(idx) else 110)
    fig.tight_layout()
    fig.savefig(DOCS / "price_index.png", dpi=120)
    plt.close(fig)

    # 4b. Where each shop's latest prices come from (robot or Google Shopping)
    source = ok.sort_values("run_time_utc").groupby(["shop", "ean"]).tail(1) \
        .pivot_table(index="shop", columns="mode", values="ean", aggfunc="count", fill_value=0)
    source = source.rename(columns={"search": "robot: search page", "product": "robot: product page",
                                    "google_shopping": "Google Shopping"})
    offers_file = ROOT / "data" / "google_shopping.csv"
    offers = pd.read_csv(offers_file, dtype={"ean": str}) if offers_file.exists() else pd.DataFrame()

    # 5. Excel file
    excel = OUT / "latest_prices.xlsx"
    with pd.ExcelWriter(excel) as xl:
        table.reset_index().rename(columns={"ean": "EAN"}).to_excel(xl, sheet_name="Latest prices", index=False)
        changes.to_excel(xl, sheet_name="Changes since last run", index=False)
        coverage.to_excel(xl, sheet_name="Coverage last run")
        source.to_excel(xl, sheet_name="Price source per shop")
        if len(offers):
            offers.to_excel(xl, sheet_name="All Google offers", index=False)
        df.assign(run_time_utc=df["run_time_utc"].dt.tz_localize(None)).to_excel(xl, sheet_name="All data", index=False)

    (DOCS / "latest_prices.xlsx").write_bytes(excel.read_bytes())   # downloadable from the dashboard

    # 6. Web dashboard
    vienna = last_run.tz_convert("Europe/Vienna").strftime("%d.%m.%Y %H:%M")
    fmt = lambda d: d.to_html(na_rep="–", float_format=lambda v: f"{v:,.2f}", border=0, classes="t")
    page = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Auto-parts price monitor</title>
<style>
 body{{font-family:system-ui,Arial,sans-serif;margin:24px;color:#1d2a33;max-width:1400px}}
 h1{{margin-bottom:4px}} .sub{{color:#5b6b75;margin-top:0}}
 .kpis{{display:flex;gap:16px;flex-wrap:wrap;margin:16px 0}}
 .kpi{{border:1px solid #dde3e7;border-radius:8px;padding:12px 16px;min-width:160px}}
 .kpi b{{display:block;font-size:24px}}
 .wrap{{overflow-x:auto}} table.t{{border-collapse:collapse;font-size:13px}}
 .t th,.t td{{padding:6px 10px;border-bottom:1px solid #e6ebee;text-align:right;white-space:nowrap}}
 .t th{{background:#f3f6f8;position:sticky;top:0}} .t td:nth-child(2){{text-align:left}}
 img{{max-width:100%;height:auto}}
</style></head><body>
<h1>Auto-parts price monitor</h1>
<p class="sub">Last update: {html.escape(vienna)} (Vienna time) · {len(prices)} products · {prices.shape[1]} shops with prices · Prices incl. 20% VAT, without shipping</p>
<div class="kpis">
 <div class="kpi">Price changes since last run<b>{len(changes)}</b></div>
 <div class="kpi">Average spread cheapest vs. dearest<b>{summary['Spread %'].mean():.1f}%</b></div>
 <div class="kpi">Cheapest shop most often<b>{html.escape(str(summary['Cheapest shop'].mode().iat[0]) if len(summary) else '–')}</b></div>
</div>
<h2>Price changes since the last run</h2>
<div class="wrap">{fmt(changes) if len(changes) else '<p>No price changes.</p>'}</div>
<h2>Latest prices (€)</h2>
<div class="wrap">{fmt(table.reset_index().rename(columns={'ean': 'EAN'}))}</div>
<h2>Price index by shop</h2>
<img src="price_index.png" alt="Price index by shop">
<h2>Where the prices come from</h2>
<p class="sub">Robot = our program reads the shop's own page. Google Shopping = offers the shop itself sends to Google, read through the SerpApi data service (used for shops that refuse robots).</p>
<div class="wrap">{fmt(source)}</div>
<h2>Data coverage in the last run</h2>
<p class="sub">ok = price found · blocked/paused = shop refused our robot · no_product_page = product not found in that shop · robots_disallowed = page closed to robots</p>
<div class="wrap">{fmt(coverage)}</div>
<p><a href="latest_prices.xlsx">Download the Excel file</a></p>
</body></html>"""
    (DOCS / "index.html").write_text(page, encoding="utf-8")
    print(f"Dashboard and Excel updated for run {last_run}")


if __name__ == "__main__":
    main()
