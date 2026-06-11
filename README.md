# Christie's Auction Scraper

A small Python tool that collects **public** auction results from
[Christie's](https://www.christies.com) into a tidy CSV — one row per lot, with
estimates, realised prices, and the verbatim catalogue text.

Christie's blocks its own useful JSON endpoints, but every rendered lot-list
page embeds the full `lots[]` array inline. So this scraper drives a **real
browser** (Playwright + Chromium), lets the page render, and parses that
embedded blob. No login is required — these results are already public.

## What it handles

Two Christie's sale shapes, auto-detected from the URL:

| Sale type   | URL shape                                                     | How it paginates |
|-------------|--------------------------------------------------------------|------------------|
| Online-only | `onlineonly.christies.com/s/<slug>/lots/<sale_number>`       | Walks `?page=N`; each page embeds its own lots. |
| Live        | `www.christies.com/en/auction/<slug>-<sale_number>/`         | Clicks "Load all remaining lots", harvests the embedded blob + lazy-loaded XHR. |

## Setup

Requires **Python 3.14** (older 3.x likely works but is untested).

```bash
pip install -r requirements.txt
playwright install chromium
```

The scraper opens a visible Chrome window and **pauses** so you can accept the
cookie banner and confirm lots are showing, then you press Enter to continue.

## Usage

### Discovery mode — the "just run it" path

Crawls Christie's [results listing](https://www.christies.com/en/results)
(which lists **closed** sales only) and scrapes sales one by one until it has
collected your target number of lots. No URLs needed from you.

```bash
python christies_scraper.py                # discover, default budget (200 lots)
python christies_scraper.py --limit 500    # discover until 500 lots are collected
```

It is **gentle** (a delay between sales, and it stops as soon as the budget is
met) and **resumable**: every sale is appended to the output the moment it
finishes, and sales already present in the output CSV are skipped on the next
run. Stop it any time with Ctrl-C and re-run to pick up where it left off.

> ⚠️ Discovery is the one path not pinned to a saved test fixture — it finds
> sales by matching the two sale-URL shapes on the live results page. If
> Christie's restructures that listing, `_discover_sale_urls()` is the only
> function that should need adjusting; the per-sale scraping core is unchanged.

### URL-per-run — scrape one specific sale

The original, fixture-verified core. Give it a single sale URL:

```bash
python christies_scraper.py "https://www.christies.com/en/auction/<slug>-<n>/"
python christies_scraper.py "https://onlineonly.christies.com/s/<slug>/lots/<n>"

# Just the first 20 lots of a sale (fast sampling / testing):
python christies_scraper.py "<SALE_URL>" --limit 20
```

A single-sale run writes **`christies_review.csv`** and prints a validation
report. If it looks right, fold it into the master output:

```bash
python christies_scraper.py commit         # append christies_review.csv -> christies_master.csv
```

### Re-parse a saved page (no network)

```bash
python christies_scraper.py page                  # re-parse christies_page.html
python christies_scraper.py page some_page.html   # re-parse any saved page
```

This runs entirely offline against the bundled `christies_page.html` fixture —
the quickest way to confirm the parser works after a change.

## Output

| Path | What it is |
|------|------------|
| `christies_master.csv` | Accumulating Christie's-only results. Discovery appends here; `commit` folds reviewed single-sale runs in. **Git-ignored** — it's your data. |
| `christies_review.csv` | A single sale's output, pre-commit. **Git-ignored.** |
| `example_output.csv`   | A handful of sample rows, committed so you can see the format before running anything. |

The repo ships **no scraped data** — you generate a fresh CSV by running it.

### CSV column schema

18 columns, in order:

| # | Column | Description |
|---|--------|-------------|
| 1  | `auction_house`   | Always `Christies`. |
| 2  | `auction_name`    | Sale slug from the URL, e.g. `post-war-and-contemporary-art-day-sale`. |
| 3  | `sale_number`     | Christie's numeric sale id, e.g. `31036`. |
| 4  | `auction_date`    | Sale end date, `YYYY-MM-DD`. |
| 5  | `location`        | Sale location — left blank (not present in the embedded blob). |
| 6  | `lot_number`      | Lot number within the sale. |
| 7  | `artist`          | The maker. (Christie's stores this in `title_primary`; the scraper accounts for that swap.) |
| 8  | `title`           | The work's title. (Christie's stores this in `title_secondary`.) |
| 9  | `category`        | Left blank — the blob carries no reliable per-lot art category. |
| 10 | `estimate_low`    | Low pre-sale estimate, integer, in `currency`. |
| 11 | `estimate_high`   | High pre-sale estimate, integer. |
| 12 | `hammer_price`    | Hammer price — currently always blank (the blob exposes the realised price, not the hammer). |
| 13 | `sold_price`      | Realised price including premium, integer; blank if unsold. |
| 14 | `result_status`   | One of `sold`, `unsold`, `withdrawn`, `unknown`. |
| 15 | `is_sold`         | Boolean `True`/`False`. |
| 16 | `currency`        | 3-letter ISO code, e.g. `USD`, `EUR`, `GBP`. |
| 17 | `lot_url`         | Absolute URL of the lot's detail page. |
| 18 | `description_raw` | Verbatim catalogue text (artist, title, medium, dimensions, date — FR+EN) with the source's `<br>`/`<i>` HTML tags intact. **Not** parsed. |

See `example_output.csv` for real rows.

## Responsible use

This tool is for collecting **publicly available** auction results for personal
research. Use it accordingly:

- **Respect Christie's Terms of Service.** Review their ToS and `robots.txt`
  and stay within them. You are responsible for how you use this.
- **Scrape gently.** It has built-in delays (per-page settle waits, a pause
  between sales in discovery mode) and `--limit` so you only fetch what you
  need. Don't remove the delays or hammer the site. If you hit a cookie wall or
  rate limiting, stop.
- **Public data only.** It reads results that Christie's already publishes
  publicly. No login, no paywalled or private data, no personal information.
- **A real browser, with no evasion.** It drives an actual Chrome window via
  Playwright. It does **not** include — and will not be extended to include —
  any bot-detection-evasion: no CAPTCHA solving, no fingerprint spoofing, no
  proxy/IP rotation, no headless-detection bypass. If the site doesn't want to
  serve you, that's your signal to stop, not to work around it.

## License

[MIT](LICENSE).
