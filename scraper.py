"""
Cars & Bids Past Auctions Scraper
==================================

Scrapes detailed auction data from carsandbids.com past auctions and maintains
a deduplicated master CSV. Each auction is keyed by its unique URL slug ID.

Key features
------------
- Bypasses Cloudflare via undetected-chromedriver
- Handles lazy-loaded listing cards (scrolls to fetch all)
- Splits Mileage into numeric value + TMU flag
- Splits Location into city / state code / postal_code (US and Canada)
- Stores the auction outcome as a label (Sold, Reserve Not Met...)
- Deduplicates against an existing master CSV; a re-scraped listing
  replaces its old row
- Retries listings that failed in earlier runs
- Saves after every page (atomic write — safe against crashes)
- Tracks last completed page in scraper_progress.json
- All timestamps in Mountain Time (America/Edmonton), including auction end
  times: the browser is pinned to that zone, whatever the machine's clock says
- Optional Excel snapshot export

Public API
----------
scrape_pages(start_page, end_page, master_path, excel_path, skip_existing,
             retry_failed)
get_resume_page(lookback, progress_path)
"""

import copy
import json
import math
import os
import re
import time
from zoneinfo import ZoneInfo

import pandas as pd
from bs4 import BeautifulSoup
import undetected_chromedriver as uc
from selenium.webdriver.common.by import By
from selenium.webdriver.support.ui import WebDriverWait
from selenium.webdriver.support import expected_conditions as EC
from selenium.common.exceptions import TimeoutException

from parsing import (
    clean_title, normalize_ended_at, now_mountain, parse_location, status_label,
)

BASE_URL          = "https://carsandbids.com"
CHROME_VERSION    = None   # None = auto-detect installed Chrome; set an int to pin
REQUEST_DELAY     = 4

# Selector for the listing cards on /past-auctions/. Cars & Bids periodically
# renames its wrapper classes; if the scraper suddenly stops opening auctions,
# this is the first thing to re-check against the live DOM. As of Aug 2026 the
# grid is <ul.cnb-auctions-grid> (was ul.auctions-list) and each card's link is
# a bare <a href="/auctions/..."> (was a.hero).
CARD_SELECTOR     = "ul.cnb-auctions-grid li.auction-item"
LIST_PAGE_TIMEOUT = 300
DETAIL_PAGE_TIMEOUT = 300
# Experience and memorabilia lots have no quick-facts (specs) section, so after
# the auction stats have rendered the scraper waits only this long for it.
QUICK_FACTS_GRACE = 10
LIST_PAGE_RETRIES = 30
LOOKBACK_PAGES    = 5
PROGRESS_FILE     = "scraper_progress.json"

# Listing pages render the end time in the browser's time zone, which follows
# the machine's unless pinned; some past rows came out in UTC or Pacific time.
BROWSER_TIMEZONE  = "America/Edmonton"

NUMERIC_COLUMNS = ['mileage', 'bid_amount', 'bids', 'views', 'watching']

COLUMN_ORDER = [
    'auction_id', 'url', 'title',
    'make', 'model', 'engine', 'drivetrain',
    'mileage', 'mileage_tmu',
    'transmission', 'vin', 'body_style', 'title_status',
    'exterior_color', 'interior_color',
    'city', 'state', 'postal_code',
    'seller_name', 'seller_type',
    'reserve', 'status', 'bid_amount',
    'ended_at', 'bids', 'views', 'watching',
    'scraped_at',
]


# ---------------------------------------------------------------------------
# Time helpers (Mountain Time throughout)
# ---------------------------------------------------------------------------

def _now_mst():
    # Not datetime.now(ZoneInfo("America/Edmonton")): the tzdata package doesn't
    # know Alberta kept UTC-6 from Nov 2026 and would report an hour early.
    return now_mountain()


def _fmt_time(dt=None):
    if dt is None:
        dt = _now_mst()
    return dt.strftime("%b %d, %Y %I:%M:%S %p %Z")


def _elapsed(start):
    secs = int((_now_mst() - start).total_seconds())
    m, s = divmod(secs, 60)
    return f"{m}m {s}s" if m else f"{s}s"


# ---------------------------------------------------------------------------
# Progress checkpoint
# ---------------------------------------------------------------------------

def _load_progress(progress_path=PROGRESS_FILE):
    if not os.path.exists(progress_path):
        return None
    with open(progress_path) as f:
        return json.load(f)


def _save_progress(page, progress_path=PROGRESS_FILE):
    data = {
        "last_completed_page": page,
        "last_run_mst": _fmt_time(),
    }
    with open(progress_path, 'w') as f:
        json.dump(data, f, indent=2)


def get_resume_page(lookback=LOOKBACK_PAGES, progress_path=PROGRESS_FILE):
    """
    Return the recommended start page based on the last checkpoint.

    Goes back `lookback` pages from the last completed page as a safety
    buffer. Because skip_existing=True deduplicates by auction_id, those
    overlap pages won't produce duplicate rows.
    """
    progress = _load_progress(progress_path)
    if not progress:
        print("No checkpoint found — starting from page 1.")
        return 1
    last = progress["last_completed_page"]
    resume = max(1, last - lookback)
    print(f"Checkpoint: last completed page = {last}")
    print(f"Resuming from page {resume} ({lookback}-page lookback)")
    print(f"Last run: {progress.get('last_run_mst', 'unknown')}\n")
    return resume


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------

def _detect_chrome_major():
    """
    Best-effort detection of the locally installed Chrome major version, so the
    matching ChromeDriver is downloaded. Returns an int, or None to let
    undetected_chromedriver fall back to its own auto-detection.

    Chrome silently auto-updates, so pinning a fixed version (the old behaviour)
    breaks the scraper after every browser update with a SessionNotCreated
    "only supports Chrome version N" error. Detecting it at runtime avoids that.
    """
    # Windows: the installed version is recorded in the registry.
    try:
        import winreg
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            try:
                with winreg.OpenKey(hive, r"Software\Google\Chrome\BLBeacon") as key:
                    version, _ = winreg.QueryValueEx(key, "version")
                    return int(version.split(".")[0])
            except OSError:
                continue
    except Exception:
        pass
    # Fallback: read the chrome.exe product version directly.
    try:
        import subprocess
        for path in (
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe",
        ):
            if os.path.exists(path):
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     f"(Get-Item '{path}').VersionInfo.ProductVersion"],
                    capture_output=True, text=True, timeout=10,
                ).stdout.strip()
                if out:
                    return int(out.split(".")[0])
    except Exception:
        pass
    return None


def _make_driver():
    options = uc.ChromeOptions()
    options.add_argument('--no-sandbox')
    options.add_argument('--disable-dev-shm-usage')
    version_main = CHROME_VERSION or _detect_chrome_major()
    print(f"Launching Chrome (driver version_main={version_main})")
    driver = uc.Chrome(options=options, headless=False, version_main=version_main)
    try:
        driver.execute_cdp_cmd('Emulation.setTimezoneOverride',
                               {'timezoneId': BROWSER_TIMEZONE})
    except Exception as e:
        print(f"Could not pin the browser time zone ({e}); "
              f"end times will be converted from the browser's own zone.")
    return driver


def _browser_zone(driver):
    """The zone the page renders times in (None if it can't be read)."""
    try:
        return ZoneInfo(driver.execute_script(
            "return Intl.DateTimeFormat().resolvedOptions().timeZone"))
    except Exception:
        return None


def _scroll_to_load_all(driver, pause=1.5):
    """Scroll to bottom repeatedly until page height stops growing."""
    prev_height = 0
    while True:
        driver.execute_script("window.scrollTo(0, document.body.scrollHeight);")
        time.sleep(pause)
        new_height = driver.execute_script("return document.body.scrollHeight")
        if new_height == prev_height:
            break
        prev_height = new_height
    driver.execute_script("window.scrollTo(0, 0);")


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------

def _auction_id_from_url(url):
    m = re.search(r'/auctions/([^/?#]+)', url)
    return m.group(1) if m else None


def _parse_location(text):
    """
    (city, state, postal_code) from the free-text Location quick-fact, with
    the state or province as a two-letter code (see parsing.parse_location).
    Text that names no US state or Canadian province is kept whole in city.
    """
    if not text:
        return None, None, None
    return parse_location(text) or (text.strip(), None, None)


def _parse_mileage(text):
    """
    Returns (numeric_mileage, mileage_tmu).
      mileage_tmu = False → accurate
      mileage_tmu = True  → uncertain (TMU / Not Actual / Miles Shown)
      mileage_tmu = None  → exempt from disclosure
    """
    if not text:
        return None, None
    text_lower = text.lower()
    num_match = re.search(r'[\d,]+', text)
    numeric = int(num_match.group().replace(',', '')) if num_match else None
    if 'exempt' in text_lower:
        tmu = None
    elif any(kw in text_lower for kw in ('tmu', 'not actual', 'miles shown')):
        tmu = True
    else:
        tmu = False
    return numeric, tmu


def _clean_number(text):
    if not text:
        return None
    cleaned = re.sub(r'[$,]', '', text.strip())
    try:
        return int(cleaned)
    except ValueError:
        try:
            return float(cleaned)
        except ValueError:
            return None


def _normalize_seller_type(text):
    """
    Map the site's 'Seller Type' quick-fact onto the Dealer/Private schema used
    throughout the existing master file. Cars & Bids labels private sellers
    'Private Party' and dealers 'Dealer'; substring matching keeps this robust
    to minor wording changes (e.g. 'Licensed Dealer'). Returns None on empty
    input so callers can fall back to the legacy text heuristic.
    """
    if not text:
        return None
    t = text.strip().lower()
    if 'dealer' in t:
        return 'Dealer'
    if 'private' in t:
        return 'Private'
    return text.strip()


# ---------------------------------------------------------------------------
# Page extractors
# ---------------------------------------------------------------------------

def _extract_specs(soup):
    specs = {}
    dl = soup.select_one('div.cnb-details-quick-facts dl')
    if not dl:
        return specs
    for dt, dd in zip(dl.find_all('dt'), dl.find_all('dd')):
        for el in dd.select('button, .sr-only'):
            el.decompose()
        specs[dt.get_text(strip=True)] = dd.get_text(strip=True)
    return specs


def _extract_stats(soup):
    result = {}
    stats_div = soup.select_one('div.cnb-details-stats')
    if not stats_div:
        return result

    nr_tag = stats_div.select_one('span.cnb-nr-tag')
    result['reserve'] = nr_tag.get_text(strip=True) if nr_tag else 'Reserve'

    bid_val = stats_div.select_one('div.current-bid span.bid-value')
    result['bid_amount'] = bid_val.get_text(strip=True) if bid_val else None

    for li in stats_div.select('ul.stats li'):
        th = li.select_one('div.th')
        td = li.select_one('div.td')
        if not th or not td:
            continue
        key = th.get_text(strip=True)
        if key == 'Seller':
            seller_link = td.select_one('a.user')
            result['seller_name'] = seller_link.get_text(strip=True) if seller_link else td.get_text(strip=True)
            dealer_tag  = td.find(class_=re.compile(r'dealer', re.I))
            dealer_text = re.search(r'\bdealer\b', td.get_text(), re.I)
            result['seller_type'] = 'Dealer' if (dealer_tag or dealer_text) else 'Private'
        else:
            result[key] = td.get_text(strip=True)

    return result


def _extract_status(soup):
    """
    Auction outcome: Sold, Sold After, Sold After (Undisclosed),
    Reserve Not Met or Canceled. The bid bar reads e.g. "Sold for $93,000";
    the amount goes to bid_amount. Unrecognised wording is kept as it reads.
    """
    bid_bar = soup.select_one('div.bid-bar')
    if not bid_bar:
        return None
    if 'sold' in bid_bar.get('class', []):
        return 'Sold'
    status_span = bid_bar.select_one('li.ended span.value')
    return status_label(status_span.get_text(strip=True)) if status_span else 'Ended'


def _extract_title(soup):
    h4 = soup.select_one('h4.details-subheading')
    if h4:
        h4 = copy.copy(h4)      # leave the page intact: _extract_stats reads the tag
        for tag in h4.select('span.cnb-nr-tag'):
            tag.decompose()
        # The heading ends in a "· Reserve" badge; the reserve column has it.
        return clean_title(h4.get_text(' ', strip=True))
    page_title = soup.find('title')
    if page_title:
        # "2005 Lexus SC 430 auction - Cars & Bids"
        text = page_title.get_text().split(' | ')[0].strip()
        return re.sub(r'\s+(?:auction|VIN: .* for Sale)\s+-\s+Cars & Bids$', '', text)
    return None


def _wait_for(driver, css_selector, timeout):
    try:
        WebDriverWait(driver, timeout).until(
            EC.presence_of_element_located((By.CSS_SELECTOR, css_selector))
        )
        return True
    except TimeoutException:
        return False


def _extract_listing(driver, url):
    driver.get(url)
    # Every finished auction shows its stats; vehicles also have quick-facts.
    if not _wait_for(driver, 'div.cnb-details-quick-facts, div.cnb-details-stats ul.stats li',
                     DETAIL_PAGE_TIMEOUT):
        raise TimeoutError(f"listing did not load within {DETAIL_PAGE_TIMEOUT}s")
    _wait_for(driver, 'div.cnb-details-quick-facts', QUICK_FACTS_GRACE)
    time.sleep(1)
    return _parse_listing(driver.page_source, url, _browser_zone(driver))


def _parse_listing(html, url, browser_zone=None):
    """
    One master row from a rendered listing page. ``browser_zone`` is the zone
    the page was rendered in; end times without a zone label are read in it.
    """
    soup = BeautifulSoup(html, 'lxml')

    specs = _extract_specs(soup)
    stats = _extract_stats(soup)

    city, state, postal_code = _parse_location(specs.get('Location', ''))
    mileage, mileage_tmu     = _parse_mileage(specs.get('Mileage', ''))

    return {
        'auction_id':     _auction_id_from_url(url),
        'url':            url,
        'title':          _extract_title(soup),
        'make':           specs.get('Make'),
        'model':          specs.get('Model'),
        'engine':         specs.get('Engine'),
        'drivetrain':     specs.get('Drivetrain'),
        'mileage':        mileage,
        'mileage_tmu':    mileage_tmu,
        'transmission':   specs.get('Transmission'),
        'vin':            specs.get('VIN'),
        'body_style':     specs.get('Body Style'),
        'title_status':   specs.get('Title Status'),
        'exterior_color': specs.get('Exterior Color'),
        'interior_color': specs.get('Interior Color'),
        'city':           city,
        'state':          state,
        'postal_code':    postal_code,
        'seller_name':    stats.get('seller_name'),
        # Prefer the explicit 'Seller Type' quick-fact the site now exposes;
        # fall back to the legacy dealer-text heuristic if it's ever missing.
        'seller_type':    _normalize_seller_type(specs.get('Seller Type')) or stats.get('seller_type'),
        'reserve':        stats.get('reserve'),
        'status':         _extract_status(soup),
        'bid_amount':     _clean_number(stats.get('bid_amount')),
        # "Apr 30, 2026 1:20 PM MDT"; converted to Mountain time if the
        # browser rendered it in another zone.
        'ended_at':       normalize_ended_at(stats.get('Ended'), browser_zone),
        'bids':           _clean_number(stats.get('Bids')),
        'views':          _clean_number(stats.get('Views')),
        'watching':       _clean_number(stats.get('Watching')),
        'scraped_at':     _now_mst().isoformat(timespec='seconds'),
    }


def _get_listing_urls(driver, page):
    """
    Load a past-auctions page and return all listing URLs.
    Retries up to LIST_PAGE_RETRIES times — deeper pages render more slowly.
    Logs the time of each retry in Mountain Time.
    """
    for attempt in range(1, LIST_PAGE_RETRIES + 1):
        driver.get(f"{BASE_URL}/past-auctions/?page={page}")
        appeared = _wait_for(driver, CARD_SELECTOR, LIST_PAGE_TIMEOUT)

        if appeared:
            _scroll_to_load_all(driver)
            soup  = BeautifulSoup(driver.page_source, 'lxml')
            cards = soup.select(CARD_SELECTOR)
            urls  = []
            for c in cards:
                link = c.select_one('a[href*="/auctions/"]')
                if link and link.get('href'):
                    urls.append(BASE_URL + link['href'])
            if urls:
                return urls

        wait_secs = 5 * attempt
        print(f"  [{_fmt_time()}] Attempt {attempt}/{LIST_PAGE_RETRIES}: "
              f"no cards rendered — retrying in {wait_secs}s...")
        time.sleep(wait_secs)

    return []


# ---------------------------------------------------------------------------
# Master file I/O
# ---------------------------------------------------------------------------

def _load_master(master_path):
    """
    Read the master as text, so every value is written back exactly as it was
    (ZIP codes keep their leading zeros; numbers aren't re-typed as floats).

    Returns the frame and the IDs of listings already scraped successfully.
    Rows holding only an ID and URL (failed scrapes) don't count as scraped.
    """
    if not os.path.exists(master_path):
        return pd.DataFrame(columns=COLUMN_ORDER, dtype=str), set()
    df = pd.read_csv(master_path, dtype=str, keep_default_na=False)
    df = df.reindex(columns=COLUMN_ORDER, fill_value='')

    junk = ~(df['auction_id'].str.fullmatch(r'[A-Za-z0-9]+')
             & df['url'].str.startswith(f"{BASE_URL}/auctions/"))
    if junk.any():
        print(f"Dropping {int(junk.sum())} rows that are not listings "
              f"(e.g. git merge-conflict markers)")
        df = df[~junk].reset_index(drop=True)

    # Earlier versions re-read the file with type inference, so any blank in a
    # numeric column turned the whole column into floats ("76300.0").
    for col in NUMERIC_COLUMNS:
        df[col] = df[col].str.replace(r'^(-?\d+)\.0+$', r'\1', regex=True)

    seen = set(df.loc[df['title'] != '', 'auction_id'])
    return df, seen


def _as_text(value):
    """A scraped value as it is stored in the CSV: 76300, not 76300.0."""
    if value is None or (isinstance(value, float) and math.isnan(value)):
        return ''
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value)


def _merge_rows(master_df, rows):
    """Add scraped rows to the master; each replaces any earlier row for its auction."""
    new = pd.DataFrame([[_as_text(row.get(col)) for col in COLUMN_ORDER] for row in rows],
                       columns=COLUMN_ORDER, dtype=str)
    new = new.drop_duplicates('auction_id', keep='last')
    keep = ~master_df['auction_id'].isin(new['auction_id'])
    return pd.concat([master_df[keep], new], ignore_index=True)


def _typed(df):
    """The master with numbers as numbers and blanks as missing, for R and Excel."""
    out = df.where(df != '')
    for col in NUMERIC_COLUMNS:
        out[col] = pd.to_numeric(df[col], errors='coerce')
    # Nullable boolean, so R gets a logical vector (TRUE/FALSE/NA), not a list.
    out['mileage_tmu'] = df['mileage_tmu'].map({'True': True, 'False': False}).astype('boolean')
    return out


def _save_master(df, master_path):
    """Atomic write: write to .tmp then rename — crash-safe."""
    df  = df.reindex(columns=COLUMN_ORDER)
    tmp = master_path + '.tmp'
    df.to_csv(tmp, index=False)
    os.replace(tmp, master_path)


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------

def _scrape_urls(driver, urls, seen_ids):
    """
    Scrape each listing. A listing that errors becomes an ID-only row, which
    the next run retries -- unless the master already has a good row for it,
    which is then kept.
    """
    rows = []
    for i, url in enumerate(urls, 1):
        try:
            print(f"  [{i}/{len(urls)}] {url}")
            row = _extract_listing(driver, url)
            rows.append(row)
            seen_ids.add(row['auction_id'])
            print(f"    -> {row.get('title')} | {row.get('status')} | ${row.get('bid_amount')}")
        except Exception as e:
            print(f"    ERROR at {_fmt_time()}: {e}")
            if _auction_id_from_url(url) not in seen_ids:
                rows.append({
                    'auction_id': _auction_id_from_url(url),
                    'url':        url,
                    'scraped_at': _now_mst().isoformat(timespec='seconds'),
                })

        time.sleep(REQUEST_DELAY)
    return rows


def scrape_pages(
    start_page    = None,
    end_page      = None,
    master_path   = "master_data.csv",
    excel_path    = None,
    skip_existing = True,
    lookback      = LOOKBACK_PAGES,
    progress_path = PROGRESS_FILE,
    retry_failed  = True,
):
    """
    Scrape past-auction pages and add new rows to master_data.csv.

    Parameters
    ----------
    start_page    : int | None  First page (inclusive). None = auto from checkpoint.
    end_page      : int | None  Last page (inclusive).  None = run until empty page.
    master_path   : str         Persistent CSV — created if missing.
    excel_path    : str | None  Also export master as .xlsx after the run.
    skip_existing : bool        Skip listings already scraped successfully. With
                                False, listings are scraped again and the new
                                row replaces the old one.
    lookback      : int         Pages to rewind from checkpoint when auto-resuming.
    progress_path : str         Path to the JSON checkpoint file.
    retry_failed  : bool        First re-scrape listings that failed in earlier
                                runs (rows holding only an ID and URL).
    """
    if start_page is None:
        start_page = get_resume_page(lookback, progress_path)

    master_df, seen_ids = _load_master(master_path)
    retry_urls = master_df.loc[master_df['title'] == '', 'url'].tolist() if retry_failed else []
    run_start = _now_mst()

    print(f"Run started:  {_fmt_time(run_start)}")
    print(f"Master:       {len(master_df)} existing rows ({len(seen_ids)} scraped listings)")
    end_label = str(end_page) if end_page is not None else "until empty page"
    print(f"Pages:        {start_page} -> {end_label}\n")

    driver   = _make_driver()
    total_scraped = total_failed = 0
    page_range = (
        range(start_page, end_page + 1)
        if end_page is not None
        else _infinite_range(start_page)
    )

    try:
        if retry_urls:
            print(f"=== RETRY | {len(retry_urls)} listings that failed in earlier runs ===")
            rows = _scrape_urls(driver, retry_urls, seen_ids)
            master_df = _merge_rows(master_df, rows)
            _save_master(master_df, master_path)
            recovered = sum(1 for row in rows if row.get('title'))
            total_scraped += recovered
            total_failed += len(retry_urls) - recovered
            print(f"  Recovered {recovered} / {len(retry_urls)}\n")

        for page in page_range:
            page_start = _now_mst()
            print(f"=== PAGE {page} | {_fmt_time(page_start)} ===")

            urls = _get_listing_urls(driver, page)
            print(f"  Cards found: {len(urls)}")

            if not urls:
                print("  Page is empty — stopping.")
                break

            if skip_existing:
                fresh = [u for u in urls if _auction_id_from_url(u) not in seen_ids]
                print(f"  New (not in master): {len(fresh)} / {len(urls)}")
                urls = fresh

            # Per-page buffer — must be reset each page. Rows already merged
            # into master_df below must NOT be carried over and re-appended on
            # the next page (that was the duplication bug).
            page_rows = _scrape_urls(driver, urls, seen_ids)
            scraped = sum(1 for row in page_rows if row.get('title'))
            total_scraped += scraped
            total_failed += len(urls) - scraped

            # Merge only THIS page's rows into master, then save + checkpoint.
            if page_rows:
                master_df = _merge_rows(master_df, page_rows)
                _save_master(master_df, master_path)

            _save_progress(page, progress_path)

            print(f"  Page {page} done | {_fmt_time()} | elapsed: {_elapsed(page_start)} "
                  f"| master total: {len(master_df)} rows\n")

    finally:
        driver.quit()

    typed = _typed(master_df)
    if excel_path:
        typed.to_excel(excel_path, index=False)
        print(f"Excel snapshot -> {excel_path}")

    print(f"\nRun finished: {_fmt_time()}")
    print(f"Total elapsed: {_elapsed(run_start)}")
    print(f"Scraped this run: {total_scraped} listings | Failed: {total_failed} "
          f"| Master total: {len(master_df)} rows")
    return typed


def _infinite_range(start):
    """Generator that counts up from start indefinitely."""
    n = start
    while True:
        yield n
        n += 1
