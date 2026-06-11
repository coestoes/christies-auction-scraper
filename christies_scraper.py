"""
christies_scraper.py  -- Christie's auction-results scraper.

Christie's blocks the useful JSON endpoint (the captured API only serves a
/stories/ feed), but the rendered lot-list page embeds the full lots[] array
inline. So we drive a real browser (Playwright + Chromium) and parse the
embedded blob out of the page HTML instead of sniffing the network.
normalize_lot() is CALIBRATED against that blob. Christie's results are PUBLIC,
so no login is needed.

Two Christie's sale shapes are handled (auto-detected by URL):
    * online-only:  onlineonly.christies.com/s/<slug>/lots/<sale_number>
    * live:         www.christies.com/en/auction/<slug>-<sale_number>/

SETUP:  pip install -r requirements.txt   (then: playwright install chromium)

RUN:
    # Discovery mode -- the "just run it" path. Crawls Christie's results
    # listing for CLOSED sales and scrapes them one by one until --limit lots
    # have been collected. Gentle (delay between sales) and resumable (skips
    # sales already present in the output CSV).
    python christies_scraper.py                       # discover, default lot budget
    python christies_scraper.py --limit 500           # discover until 500 lots

    # URL-per-run -- scrape one specific sale (the original, verified core).
    python christies_scraper.py <SALE_URL>            # whole sale -> review CSV
    python christies_scraper.py <SALE_URL> --limit 20 # just the first 20 lots

    # Utilities.
    python christies_scraper.py commit                # append review CSV to master
    python christies_scraper.py page [file.html]      # re-parse a saved page fixture
"""
import argparse, json, os, re, sys, time
from urllib.parse import urlparse, urlsplit, urlunsplit, parse_qsl, urlencode
import pandas as pd

# Example sale used by `page` mode and as a fallback; discovery needs no URL.
AUCTION_URL = "https://www.christies.com/en/auction/post-war-and-contemporary-art-day-sale-31036/"
MASTER_CSV = "christies_master.csv"       # accumulating Christie's-only output
REVIEW_CSV = "christies_review.csv"       # single-sale output, pre-commit
RAW_PAGE = "christies_page.html"          # rendered page we parse the blob out of
DOMAIN = "https://www.christies.com"
RESULTS_URL = "https://www.christies.com/en/results"   # lists CLOSED sales only
AUCTION_HOUSE = "Christies"
USE_REAL_CHROME = True
SCRAPE_HEADLESS = False
MAX_PAGES = 25
SCROLLS_PER_PAGE = 6
LIVE_LOAD_ATTEMPTS = 60        # live sales: click "Load all remaining lots" up to N times
DEFAULT_DISCOVERY_LIMIT = 200  # lot budget when --limit is omitted in discovery mode
DELAY_BETWEEN_SALES_S = 5      # be gentle: pause between sales in discovery mode
DISCOVERY_SCROLLS = 15         # scrolls/clicks to load more sales on the results page

COLUMNS = [
    "auction_house", "auction_name", "sale_number", "auction_date", "location",
    "lot_number", "artist", "title", "category",
    "estimate_low", "estimate_high", "hammer_price", "sold_price",
    "result_status", "is_sold", "currency", "lot_url",
    # Raw, uninterpreted catalogue text (medium, dimensions, signature, date,
    # FR+EN, with the source's HTML tags intact). Stored verbatim -- NOT parsed
    # into a category. Appended last so the shared-master column order and the
    # Sotheby's rows (which leave this blank) are unaffected.
    "description_raw",
]

def _set_page(url, page):
    parts = urlsplit(url); q = dict(parse_qsl(parts.query)); q["page"] = str(page)
    return urlunsplit(parts._replace(query=urlencode(q)))

def _sale_meta_from_url(url):
    path = urlparse(url).path
    # online-only sales: /s/<slug>/lots/<sale_number>
    m = re.search(r"/s/([^/]+)/lots/(\d+)", path)
    if m:
        return {"auction_name": m.group(1), "sale_number": m.group(2)}
    # live sales on www.christies.com: /en/auction/<slug>-<sale_number>/
    # slug keeps no trailing number (mirrors the online-only auction_name).
    m = re.search(r"/auction/(.+?)-(\d+)/?$", path)
    if m:
        return {"auction_name": m.group(1), "sale_number": m.group(2)}
    return {"auction_name": "", "sale_number": ""}

def _is_live_sale(url):
    """True for live sales on www.christies.com (/en/auction/<slug>-<n>/),
    False for online-only sales (onlineonly.christies.com/s/<slug>/lots/<n>)."""
    return bool(re.search(r"/auction/.+-\d+/?$", urlparse(url).path))

def _launch(p):
    kwargs = {"headless": SCRAPE_HEADLESS}
    if USE_REAL_CHROME:
        kwargs["channel"] = "chrome"
    return p.chromium.launch(**kwargs)

# ---- blob extraction -------------------------------------------------------

def _extract_lots_blob(html):
    """Pull the embedded lots[] array (and total_pages) out of a rendered
    Christie's lot-list page. The page inlines exactly one `"lots":[ ... ]`
    array; we bracket-match it (respecting strings/escapes) and json.loads it."""
    m = html.find('"lots":[')
    if m == -1:
        return [], None
    start = html.find("[", m)
    depth = 0; i = start; instr = False; esc = False
    while i < len(html):
        c = html[i]
        if instr:
            if esc: esc = False
            elif c == "\\": esc = True
            elif c == '"': instr = False
        else:
            if c == '"': instr = True
            elif c == "[": depth += 1
            elif c == "]":
                depth -= 1
                if depth == 0: break
        i += 1
    try:
        lots = json.loads(html[start:i + 1])
    except json.JSONDecodeError as e:
        print("Failed to parse embedded lots[] blob:", e); return [], None
    tp = re.search(r'"total_pages":\s*(\d+)', html)
    return lots, (int(tp.group(1)) if tp else None)

def _harvest_lotlike(obj, out):
    """Recursively pull lot-shaped dicts (those carrying title_primary_txt or
    lot_id_txt) out of an arbitrary JSON structure -- used to mine lots from the
    live-sale lotsearch XHR responses, whatever wrapper they arrive in."""
    if isinstance(obj, dict):
        if "title_primary_txt" in obj or "lot_id_txt" in obj:
            out.append(obj)
        for v in obj.values():
            _harvest_lotlike(v, out)
    elif isinstance(obj, list):
        for v in obj:
            _harvest_lotlike(v, out)

# ---- field helpers ---------------------------------------------------------

def _num(value):
    """Coerce a numeric string to int. Handles English decimals/thousands
    ('15000.00' -> 15000, '40,640' -> 40640) without the old digit-mashing bug."""
    if value in (None, ""): return None
    if isinstance(value, (int, float)): return int(value)
    s = re.sub(r"[^\d.,]", "", str(value)).replace(",", "")
    if not s: return None
    try:
        return int(round(float(s)))
    except ValueError:
        return None

def _currency_from(*texts):
    """Leading 3-letter currency code out of a price string, e.g.
    'EUR 40,640' -> 'EUR', 'EUR 15,000 - 20,000' -> 'EUR'."""
    for t in texts:
        m = re.match(r"\s*([A-Z]{3})\b", str(t or ""))
        if m: return m.group(1)
    return ""

def _abs_url(u):
    u = str(u or "")
    if not u: return ""
    u = u.split("?", 1)[0]                       # drop ?ldp_breadcrumb tracking
    return u if u.startswith("http") else DOMAIN + u

def _result_status(raw, realised):
    """Hardened sold / unsold / withdrawn / unknown for BOTH page types.
      * lot_withdrawn (live sales) marks a withdrawn lot DISTINCTLY from unsold.
        Christie's usually drops withdrawn lots from the listing entirely, so
        this rarely fires -- but we honour the flag whenever it is set.
      * is_unsold is the AUTHORITATIVE flag on online-only sales; trust it when
        present (preserves the original online-only behaviour exactly).
      * Live sales carry no is_unsold, so infer from price presence -- but only
        call a price-less lot 'unsold' once is_auction_over confirms the sale has
        actually finished; before that we cannot tell, hence 'unknown'."""
    if raw.get("lot_withdrawn"):
        return "withdrawn", False
    if "is_unsold" in raw:
        is_sold = (not bool(raw.get("is_unsold"))) and realised is not None
        return ("sold", True) if is_sold else ("unsold", False)
    if realised is not None:
        return "sold", True
    if raw.get("is_auction_over"):
        return "unsold", False
    return "unknown", False

def normalize_lot(raw, sale_meta):
    est_low = _num(raw.get("estimate_low"))
    est_high = _num(raw.get("estimate_high"))
    realised = _num(raw.get("price_realised"))
    result_status, is_sold = _result_status(raw, realised)
    return {
        "auction_house": AUCTION_HOUSE,
        "auction_name": sale_meta["auction_name"],
        "sale_number": sale_meta["sale_number"],
        "auction_date": str(raw.get("end_date") or "")[:10],
        "location": "",                          # not present in the blob
        "lot_number": raw.get("lot_number") or raw.get("lot_id_txt") or "",
        # NOTE: Christie's INVERTS these -- title_primary holds the ARTIST,
        # title_secondary holds the work's TITLE. Do not "fix" the swap.
        "artist": raw.get("title_primary_txt") or "",
        "title": raw.get("title_secondary_txt") or "",
        # Left empty intentionally: the blob has no true per-lot art category.
        # event_type ('OnlineSale') is the sale format and the page-level
        # `department` is a sale-wide list -- stuffing either in would break
        # cross-house filtering against the Sotheby's rows. Per-lot medium could
        # be scraped later from each lot_url's detail page if we ever need it.
        "category": "",
        "estimate_low": est_low, "estimate_high": est_high,
        "hammer_price": None, "sold_price": realised,
        "result_status": result_status, "is_sold": is_sold,
        "currency": _currency_from(raw.get("price_realised_txt"), raw.get("estimate_txt")),
        "lot_url": _abs_url(raw.get("url")),
        "description_raw": raw.get("description_txt") or "",
    }

# ---- parsing entry points --------------------------------------------------

def parse_page_html(html, base_url=AUCTION_URL):
    sale_meta = _sale_meta_from_url(base_url)
    lots, total_pages = _extract_lots_blob(html)
    if not lots:
        print("No embedded lots[] blob found in the page HTML."); return []
    if total_pages and total_pages > 1:
        print(f"NOTE: this page holds {len(lots)} lots but total_pages={total_pages}; "
              f"a single saved page is not the full sale -- run a live scrape to paginate.")
    print(f"Parsed {len(lots)} lots from page blob.")
    return [normalize_lot(L, sale_meta) for L in lots]

def _collect_onlineonly(page, base_url, limit=None, interactive=True):
    """Online-only sales (onlineonly.christies.com/s/<slug>/lots/<n>): walk every
    page via ?page=N; each page embeds its OWN lots[] blob carrying total_pages.
    Returns the de-duped raw lots (not yet normalized). When `limit` is set we
    stop paginating once that many lots are in hand -- fewer page loads, gentler.
    `interactive=False` skips the cookie prompt (used by unattended discovery)."""
    page.goto(base_url, wait_until="networkidle", timeout=60000)

    if interactive:
        # PAUSE: let the human accept cookies and confirm the lots are showing.
        print("\nA Chrome window is open on the Christie's auction.")
        print("In THAT window: accept cookies, and make sure you can SEE the lots.")
        input("Then come back here and press Enter to begin parsing... ")

    collected = {}                               # lot_number -> raw lot (de-dups across pages)
    total_pages = MAX_PAGES
    n = 1
    while n <= total_pages and n <= MAX_PAGES:
        page.goto(_set_page(base_url, n), wait_until="networkidle", timeout=60000)
        for _ in range(SCROLLS_PER_PAGE):
            page.mouse.wheel(0, 4000); page.wait_for_timeout(700)
        page.wait_for_timeout(1200)              # let the blob settle
        html = page.content()
        if n == 1:
            with open(RAW_PAGE, "w", encoding="utf-8") as f:
                f.write(html)
        lots, tp = _extract_lots_blob(html)
        if tp:
            total_pages = tp
        new = sum(1 for L in lots if str(L.get("lot_number")) not in collected)
        for L in lots:
            collected[str(L.get("lot_number"))] = L
        print(f"Page {n}/{total_pages}: {len(lots)} lots ({new} new, {len(collected)} total).")
        if not lots or new == 0:
            break
        if limit and len(collected) >= limit:    # enough lots for the budget; stop early
            break
        n += 1
    return list(collected.values())

def _collect_live_sale(page, base_url, limit=None, interactive=True):
    """Live sales (www.christies.com/en/auction/<slug>-<n>/): the page server-
    renders only the FIRST chunk of lots into the embedded blob and lazy-loads
    the rest via XHR to /api/.../lotsearch behind a "Load all remaining lots"
    control. So we click that until the page shows every lot, then harvest lots
    from BOTH the embedded blob and the captured lotsearch JSON, and de-dup.
    (Unlike online-only sales the embedded blob never grows past the first chunk
    -- the remainder lives only in the XHR responses / DOM.) Returns raw lots."""
    xhr_lots = []

    def on_response(resp):
        try:
            if "json" not in (resp.headers or {}).get("content-type", "").lower():
                return
            body = resp.text()
            if "title_primary_txt" not in body and "lot_id_txt" not in body:
                return
            _harvest_lotlike(json.loads(body), xhr_lots)
        except Exception:
            return                               # ignore non-JSON / unrelated responses

    page.on("response", on_response)
    page.goto(base_url, wait_until="networkidle", timeout=60000)

    if interactive:
        # PAUSE: let the human accept cookies and confirm the lots are showing.
        print("\nA Chrome window is open on the Christie's LIVE-sale page.")
        print("In THAT window: accept cookies, and make sure you can SEE the lots.")
        input("Then come back here and press Enter to load ALL lots and parse... ")

    def showing():
        m = re.search(r"Showing\s+(\d+)\s+of\s+(\d+)", page.content())
        return (int(m.group(1)), int(m.group(2))) if m else (None, None)

    shown, total = showing()
    print(f"Loading all lots (start: showing {shown} of {total})...")
    for _ in range(LIVE_LOAD_ATTEMPTS):
        shown, total = showing()
        if total and shown and shown >= total:
            break
        if limit and shown and shown >= limit:   # enough loaded for the budget; stop clicking
            break
        clicked = False
        for name in ("Load all remaining lots", "Load all", "Load more"):
            try:
                loc = page.get_by_text(name, exact=False)
                if loc.count():
                    loc.first.click(timeout=2500); clicked = True; break
            except Exception:
                pass
        if not clicked:
            page.mouse.wheel(0, 6000)
        page.wait_for_timeout(1200)
    page.wait_for_timeout(1500)

    html = page.content()
    with open(RAW_PAGE, "w", encoding="utf-8") as f:
        f.write(html)
    blob_lots, _ = _extract_lots_blob(html)

    collected = {}                               # object_id (fallback lot_id) -> raw lot
    for L in blob_lots + xhr_lots:               # blob first, so it wins de-dup
        key = str(L.get("object_id") or L.get("lot_id_txt") or "")
        if key:
            collected.setdefault(key, L)
    shown, total = showing()
    print(f"Live sale: embedded blob {len(blob_lots)} + XHR {len(xhr_lots)} "
          f"-> {len(collected)} unique lots (page shows {shown} of {total}).")
    if total and len(collected) != total:
        print(f"  >> WARNING: collected {len(collected)} but the page total is {total}.")
    return list(collected.values())

def _first_n_lots(rows, limit):
    """Truncate to the first `limit` lots by ascending lot_number (so --limit N
    means 'the first N lots of the sale', not an arbitrary N)."""
    if not limit or len(rows) <= limit:
        return rows
    rows = sorted(rows, key=lambda r: pd.to_numeric(str(r.get("lot_number")), errors="coerce")
                  if str(r.get("lot_number")).strip() else float("inf"))
    return rows[:limit]

def scrape_with_playwright(base_url=AUCTION_URL, limit=None, interactive=True):
    """Route to the right collector by URL shape, then normalize. Live sales on
    www.christies.com paginate differently from online-only sales -- see each
    _collect_* docstring. `limit` caps the result at the first N lots."""
    from playwright.sync_api import sync_playwright
    sale_meta = _sale_meta_from_url(base_url)
    with sync_playwright() as p:
        browser = _launch(p); page = browser.new_page()
        collect = _collect_live_sale if _is_live_sale(base_url) else _collect_onlineonly
        raw_lots = collect(page, base_url, limit=limit, interactive=interactive)
        browser.close()
    print(f"Collected {len(raw_lots)} unique lots.")
    rows = [normalize_lot(L, sale_meta) for L in raw_lots]
    return _first_n_lots(rows, limit)

# ---- validation / reporting ------------------------------------------------

def validate_rows(df):
    w = []
    empties = int(df["lot_number"].isna().sum() + (df["lot_number"] == "").sum())
    if empties: w.append(f"{empties} rows have no lot_number (breaks de-dup)")
    if df["artist"].eq("").all() and df["title"].eq("").all():
        w.append("artist AND title empty for every row -- mapping needs calibrating")
    if df["sold_price"].isna().all() and len(df):
        w.append("NO sold prices parsed -- mapping off or results not published")
    if df["estimate_low"].isna().all():
        w.append("no estimates parsed -- likely a field-name mismatch")
    cur = sorted(c for c in df["currency"].dropna().unique() if c != "")
    if len(cur) > 1: w.append(f"mixed currencies: {cur}")
    return w, {"priced": int(df["sold_price"].notna().sum()), "currencies": cur}

def _print_report(df, title):
    print(f"\n======== {title} ========")
    print(f"rows: {len(df)}")
    w, stats = validate_rows(df)
    print(f"priced lots: {stats['priced']}/{len(df)} | currencies: {stats['currencies']}")
    if w:
        print("\n  >> CHECK THESE before committing:")
        for x in w: print("     -", x)
    else:
        print("\n  >> No issues flagged.")
    cols = [c for c in ["lot_number","artist","title","category","estimate_low",
                        "estimate_high","sold_price","currency"] if c in df.columns]
    print("\nfirst rows:"); print(df[cols].head(8).to_string(index=False))
    return w

def write_review(rows, review_path=REVIEW_CSV):
    df = pd.DataFrame(rows).reindex(columns=COLUMNS)
    if len(df):
        df = df.sort_values("lot_number", key=lambda s: pd.to_numeric(s, errors="coerce"))
    df.to_csv(review_path, index=False, encoding="utf-8-sig")
    _print_report(df, f"REVIEW (saved to {review_path} -- NOT in master yet)")
    print(f"\nOpen {review_path}. If it looks right:  python christies_scraper.py commit")

def append_to_master(rows, master_path=MASTER_CSV):
    new_df = pd.DataFrame(rows).reindex(columns=COLUMNS)
    combined = pd.concat([pd.read_csv(master_path), new_df], ignore_index=True) \
        if os.path.exists(master_path) else new_df
    def keycol(name):
        return combined[name].astype(str).str.replace(r"\.0$","",regex=True) if name in combined else ""
    combined = combined.assign(_k=keycol("auction_house")+"||"+keycol("sale_number")+"||"+keycol("lot_number"))
    before = len(combined)
    combined = combined.drop_duplicates(subset="_k", keep="last").drop(columns="_k")
    combined = combined.sort_values(["auction_house","sale_number","lot_number"],
        key=lambda s: pd.to_numeric(s, errors="coerce") if s.name == "lot_number" else s)
    # Serialize integer-money columns as nullable Int64 so prices write as plain
    # integers with blanks for unsold lots -- not floats like 40640.0. (A single
    # NaN, e.g. an unsold sold_price, would otherwise coerce the whole column to
    # float on write and tack ".0" onto every value.)
    for col in ("estimate_low", "estimate_high", "hammer_price", "sold_price"):
        if col in combined:
            combined[col] = pd.to_numeric(combined[col], errors="coerce").astype("Int64")
    combined.to_csv(master_path, index=False, encoding="utf-8-sig")
    dupes = before - len(combined)
    print(f"\nCommitted {len(new_df)} {AUCTION_HOUSE} lots to {master_path}. "
          f"Master now holds {len(combined)} rows"
          + (f"; {dupes} existing rows refreshed." if dupes else "."))

def commit_review(review_path=REVIEW_CSV):
    if not os.path.exists(review_path):
        print(f"No review file at {review_path}. Run a scrape first."); return
    df = pd.read_csv(review_path)
    w = _print_report(df, f"COMMIT CHECK ({review_path})")
    if w and input("\nWarnings above. Append anyway? [y/N] ").strip().lower() != "y":
        print("Aborted. Master unchanged."); return
    append_to_master(df.to_dict("records"))

# ---- discovery mode --------------------------------------------------------
# NOTE: the URL-per-run core and `page` mode above are calibrated against saved
# page fixtures. Discovery is the one path NOT pinned to a fixture: it harvests
# sale links from the live results listing by URL SHAPE (the two patterns
# _sale_meta_from_url already understands). If Christie's restructures that
# listing, only _discover_sale_urls below should need adjusting -- the scraping
# core it feeds is unchanged.

# Sale-URL shapes on the results listing: live /en/auction/<slug>-<n>/ and
# online-only /s/<slug>/lots/<n>. Matched against hrefs in the rendered HTML.
_SALE_HREF_RE = re.compile(r'href="([^"]*(?:/en/auction/[^"/]+-\d+/?|/s/[^"/]+/lots/\d+))"')

def _existing_sale_numbers(master_path=MASTER_CSV):
    """Sale numbers already in the output CSV -- so discovery can skip sales it
    has already scraped (resumability: progress IS the accumulated CSV)."""
    if not os.path.exists(master_path):
        return set()
    try:
        df = pd.read_csv(master_path, usecols=["sale_number"])
    except (ValueError, pd.errors.EmptyDataError):
        return set()
    return {str(s).replace(".0", "") for s in df["sale_number"].dropna().unique()}

def _discover_sale_urls(page):
    """Load Christie's results listing (CLOSED sales only -- it never lists
    upcoming sales) and return absolute sale URLs in listed order, de-duped by
    sale_number. Scrolls / clicks 'Load more' to surface additional sales."""
    page.goto(RESULTS_URL, wait_until="networkidle", timeout=60000)
    print("\nA Chrome window is open on Christie's RESULTS listing (closed sales).")
    print("In THAT window: accept cookies and confirm sales are visible.")
    input("Then come back here and press Enter to discover sales... ")

    for _ in range(DISCOVERY_SCROLLS):
        clicked = False
        for name in ("Load more", "Show more", "View more"):
            try:
                loc = page.get_by_text(name, exact=False)
                if loc.count():
                    loc.first.click(timeout=2500); clicked = True; break
            except Exception:
                pass
        if not clicked:
            page.mouse.wheel(0, 6000)
        page.wait_for_timeout(1000)

    html = page.content()
    seen, urls = set(), []
    for href in _SALE_HREF_RE.findall(html):
        url = _abs_url(href) if href.startswith("/") else href.split("?", 1)[0]
        if not _is_live_sale(url) and "/s/" not in url:
            continue
        sn = _sale_meta_from_url(url).get("sale_number")
        if sn and sn not in seen:
            seen.add(sn); urls.append(url)
    print(f"Discovered {len(urls)} unique closed sales on the results listing.")
    return urls

def run_discovery(limit=DEFAULT_DISCOVERY_LIMIT, master_path=MASTER_CSV):
    """The 'just run it' path: crawl the results listing for CLOSED sales and
    scrape them one by one until `limit` NEW lots have been collected. Gentle
    (DELAY_BETWEEN_SALES_S between sales) and resumable (skips sales already in
    the output CSV; each sale is appended immediately so progress survives a
    stop). The URL-per-run core does the actual per-sale scraping unchanged."""
    from playwright.sync_api import sync_playwright
    done = _existing_sale_numbers(master_path)
    if done:
        print(f"Resuming: {len(done)} sales already in {master_path} will be skipped.")

    with sync_playwright() as p:
        browser = _launch(p); page = browser.new_page()
        sale_urls = _discover_sale_urls(page)
        browser.close()

    collected = 0
    for url in sale_urls:
        if collected >= limit:
            break
        sn = _sale_meta_from_url(url).get("sale_number")
        if sn in done:
            print(f"  skip sale {sn} (already scraped).")
            continue
        remaining = limit - collected
        print(f"\n>> Scraping sale {sn} (budget: {remaining} more lots) -- {url}")
        try:
            rows = scrape_with_playwright(url, limit=remaining, interactive=False)
        except Exception as e:
            print(f"  !! sale {sn} failed ({e}); moving on."); continue
        if rows:
            append_to_master(rows, master_path)   # save progress after each sale
            done.add(sn); collected += len(rows)
        print(f"   running total this run: {collected}/{limit} lots.")
        if collected < limit:
            time.sleep(DELAY_BETWEEN_SALES_S)     # be gentle between sales
    print(f"\nDiscovery done: collected {collected} new lots into {master_path}.")

# ---- CLI -------------------------------------------------------------------

def parse_saved_page(path=RAW_PAGE):
    with open(path, "r", encoding="utf-8") as f:
        write_review(parse_page_html(f.read(), AUCTION_URL))

def _build_parser():
    ap = argparse.ArgumentParser(
        description="Scrape Christie's auction results (public data; drives a real browser).")
    ap.add_argument("url", nargs="?", default=None,
                    help="A specific Christie's sale URL. Omit to use discovery mode.")
    ap.add_argument("--limit", type=int, default=None,
                    help="Cap lots: first N of a single sale, or total lot budget in discovery.")
    ap.add_argument("--discover", action="store_true",
                    help="Force discovery mode even if a URL is given (URL is then ignored).")
    return ap

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd in ("page", "capture"):              # 'capture' kept as an alias
        parse_saved_page(sys.argv[2] if len(sys.argv) > 2 else RAW_PAGE)
    elif cmd == "commit":
        commit_review()
    else:
        args = _build_parser().parse_args()
        if args.url and not args.discover:      # URL-per-run core (verified path)
            write_review(scrape_with_playwright(args.url, limit=args.limit))
        else:                                   # discovery: the "just run it" default
            run_discovery(limit=args.limit or DEFAULT_DISCOVERY_LIMIT)
