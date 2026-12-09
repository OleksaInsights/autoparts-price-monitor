# Auto-parts price monitor (Austria)

Business Programming, Option C – automated market price comparison.
Collects the prices of 18 car parts (by EAN) from 10 Austrian online shops twice a day,
fully automatically, and publishes a dashboard and an Excel file for the pricing manager.

## How it works

| Step | Script | When | What it does |
| --- | --- | --- | --- |
| 1. Find product pages | `src/discover.py` | Mondays 07:07 Vienna + on demand | For shops whose search page is closed to robots, asks the Tavily search API for each EAN on that shop's site and saves the product page address (`config/product_urls.csv`). The 4 Autodoc-group shops share article numbers, so one search gives all 4 addresses. |
| 2. Collect prices | `src/collect.py` | 09:07 and 18:07 Vienna | Open shops: searches the EAN on the shop's own search page; if nothing is found, searches the part number and accepts only a result showing it. Prefers single pieces and stores the price per piece (a "2x" pack price is divided by 2). Other shops: opens the saved product page and reads the standard product data (schema.org JSON-LD: price, name, EAN). Appends to `data/raw_prices.csv`. |
| 2b. Google Shopping | `src/shopping.py` | 09:37 and 18:37 Vienna | For shops that refuse robots: asks the Serper.dev data service for the Google Shopping offers of each EAN (shop, price, link). Keeps only offers whose title shows the part number. All offers are saved in `data/google_shopping.csv`; prices for our blocked competitors go into `data/raw_prices.csv` with mode `google_shopping`. Stops at 2,400 of Serper's 2,500 free queries (17 per run, about 70 days twice a day). Approved by the teacher as an alternative source. |
| 3. Report | `src/report.py` | after every collection | Builds `docs/index.html` (dashboard), `docs/price_index.png` and `output/latest_prices.xlsx`. |

Responsible collection: the robot checks robots.txt before every page, waits 4 seconds
between visits, names itself honestly, collects no personal data, and never works around a
block. A shop that answers 401/403/429/503 is paused for ~24 hours and then retried;
the dashboard shows these gaps.

## Setup (once, about 20 minutes)

1. Upload all files to a GitHub repository.
2. Settings → Actions → General → Workflow permissions → **Read and write** → Save.
3. Create a free Tavily key at https://app.tavily.com (no credit card; 1,000 searches a month,
   we use at most about 180 per weekly run). In the repo: Settings → Secrets and variables → Actions →
   **New repository secret**, name `TAVILY_API_KEY`, paste the key.
4. Actions → **Find product pages** → Run workflow (fills `config/product_urls.csv`).
5. Actions → **Collect prices** → Run workflow (first data + dashboard).
6. Create a free Serper account at https://serper.dev (2,500 free queries, no card) and add its key as the repository secret `SERPER_API_KEY`. Then Actions → **Google Shopping prices** → Run workflow.
7. Settings → Pages → Deploy from a branch → `main` / `docs` → Save. The dashboard appears at
   `https://<username>.github.io/<repo>/`. (Pages from a private repo needs GitHub Pro,
   free with the GitHub Student Developer Pack; otherwise make the repo public.)

From then on everything runs by itself.

## Run on your own computer

```
pip install -r requirements.txt
set TAVILY_API_KEY=your-key        (Mac/Linux: export TAVILY_API_KEY=your-key)
python src/discover.py
python src/collect.py
python src/report.py
```

## Files

- `config/eans.csv` – the 18 EANs with brand and manufacturer part number (used when a shop's EAN search finds nothing)
- `config/shops.json` – the 10 shops: search mode with CSS selectors, or product mode
- `config/product_urls.csv` – product page per shop and EAN (written by discover.py)
- `data/raw_prices.csv` – every observation (status explains missing prices)
- `data/blocked_until.json` – shops paused after a block
- `docs/` – the dashboard (GitHub Pages)
- `output/latest_prices.xlsx` – Excel for the manager

## Status values in raw_prices.csv

`ok` price found · 
`not_found` page opened but no price · 
`wrong_product` the page shows a
different EAN · 
`no_product_page` no product page known for this shop/EAN ·
`robots_disallowed` page closed to robots · 
`blocked` shop refused the robot ·
`paused_after_block` skipped for ~24 h after a block · 
`page_gone` product page removed ·
`http_error` / `error: …` technical problem

More status values: `invalid_ean` the EAN's check digit is wrong and no part number is given, so there is nothing to search. Column `matched_by` says how a price was found (`ean`, `part_number`, `product_page`); `pack_qty` and `price_pack_eur` show the pack, `price_eur` is always per piece.
