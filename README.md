# Cars & Bids Scraper

A scraper for past auction listings on [carsandbids.com](https://carsandbids.com). It pulls the vehicle specs, seller info, and final auction stats for every completed listing, then writes them to a deduplicated CSV master file. Built to run inside RStudio via reticulate, since the rest of my analysis lives in R.

## What it collects

For each listing, one row in `master_data.csv` with these fields:

**Vehicle**

`make`, `model`, `engine`, `drivetrain`, `transmission`, `body_style`, `vin`, `title_status`, `exterior_color`, `interior_color`

`mileage` is split into two columns: a numeric value, and `mileage_tmu` which flags whether the reading is uncertain. `True` for "TMU" or "Not Actual" or "Miles Shown" listings, `False` for accurate odometers, and `None` for vehicles old enough to be exempt from disclosure.

`location` gets parsed into `city`, `state`, and `postal_code`. Sellers type their location freely ("Ottawa, ON, Canada", "Kelowna, British Columbia", "Nassau County, New York 11552"), so `state` is normalized to a two-letter US state or Canadian province code, and the postal code column handles both US ZIPs (`30519`) and Canadian formats (`M5V 2T6`). A location that names neither is kept whole in `city`.

**Seller**

`seller_name` and `seller_type`. Seller type is a Dealer/Private label, read directly from the listing's "Seller Type" field.

**Auction**

`status` is one of `Sold`, `Sold After`, `Sold After (Undisclosed)`, `Reserve Not Met` or `Canceled`. `bid_amount` is a number: the sale price for `Sold` and `Sold After`, but only the high bid for `Reserve Not Met` and `Sold After (Undisclosed)`. Plus `reserve` (Reserve / No Reserve), `bids`, `views`, `watching`, and `ended_at` as a full timestamp in Mountain time, like `Apr 30, 2026 1:20 PM MDT`.

**Bookkeeping**

`auction_id` is extracted from the URL path and used as the dedup key. Plus `url`, `title` (the listing heading, without the "· Reserve" badge), and `scraped_at` (ISO 8601 with its UTC offset).

## Setup

I run this inside RStudio with reticulate pointing at a project-local `.venv` managed by [`uv`](https://github.com/astral-sh/uv). The project root has an `.Rprofile` that locks the Python path so it survives session restarts.

If you're starting fresh, from the project root in a terminal:

```bash
uv venv .venv
uv pip install --python .venv/Scripts/python.exe -r requirements.txt
```

Then add this to `.Rprofile` (use your own absolute path):

```r
Sys.setenv(RETICULATE_PYTHON = "<absolute path>/.venv/Scripts/python.exe")
```

Restart R, confirm with `reticulate::py_config()`, and you're good.

## Usage

```r
library(reticulate)
source_python("scraper.py")

df <- scrape_pages(
  start_page    = 1L,
  end_page      = 5L,
  master_path   = "master_data.csv",
  excel_path    = "cars_and_bids.xlsx",
  skip_existing = TRUE
)
```

`skip_existing = TRUE` means previously-scraped listings won't be hit again. Useful for incremental updates: run the same command tomorrow and it'll only fetch what's actually new. With `skip_existing = FALSE` every listing is scraped again and the new row replaces the old one, so the master never holds two rows for one auction.

The scraper writes `master_data.csv` after every page, so if Chrome dies on page 4 of a 10-page run you keep pages 1–3. A listing that errors is saved with just its ID and URL, and the next run retries it before anything else (`retry_failed = FALSE` turns that off).

### Cleaning for analysis

`master_data.csv` is the raw scrape. Older scraper versions wrote some columns differently (raw bid-bar text in `status`, end times in whatever zone the browser was in, mis-split locations), so for analysis build a cleaned copy:

```r
source_python("clean_master.py")
clean_dataset()   # master_data.csv -> master_data_clean.csv + cleaning_log.csv
```

It never modifies `master_data.csv`, so re-run it after every scrape. `cleaning_log.csv` lists every individual correction and the rule that made it.

## Things that surprised me

A few things took longer than they should have. Writing them down here in case anyone runs into the same problems.

**Cloudflare blocks vanilla Selenium immediately.** First page load returned a "Just a moment..." challenge page no matter what stealth flags I added. `undetected-chromedriver` patches the WebDriver fingerprint at the binary level and gets through cleanly. It does need a visible Chrome window though, headless mode trips the check.

**Python 3.12 removed `distutils`** from the standard library, but undetected-chromedriver still imports it. The fix is `pip install setuptools` even though you're not using setuptools directly. The error message doesn't make this obvious.

**ChromeDriver version pinning.** undetected-chromedriver auto-downloads a ChromeDriver, but it doesn't always match your installed Chrome. I had to pin `version_main=147` in the `_make_driver()` call to match my local Chrome, and then Chrome auto-updated and broke it again. The scraper now reads the installed version from the registry; set the `CHROME_VERSION` constant in `scraper.py` only to override that.

**The past-auctions list is lazy-loaded.** First few runs returned wildly different counts (85, 30, 15) because not all the cards had rendered before BeautifulSoup parsed the page. The fix is to scroll to the bottom in a loop until the page height stops increasing, then capture the HTML.

**Mileage isn't always a number.** Listings on older cars show things like "209,100 Miles Shown - TMU" or "Exempt". Splitting mileage into a numeric column plus a `mileage_tmu` flag means I can still filter and aggregate cleanly downstream.

**End times come out in the browser's time zone.** The listing page formats "Ended" in whatever zone the machine is set to, so rows scraped while it was on UTC or Pacific time came out in those zones, some with no zone label at all. The scraper now pins Chrome to `America/Edmonton` through the DevTools protocol, and converts anything that still isn't Mountain time.

**Alberta stopped changing its clocks in November 2026**, and Python's `tzdata` package hasn't caught up: it still says Edmonton falls back to MST (UTC−7), which would make every timestamp an hour early. Chrome and Windows already have the new rule. `parsing.py` applies it by hand from 1 Nov 2026.

## Limitations

Things I'd want to fix if I keep building on this:

- Seller type now comes from the explicit "Seller Type" quick-fact the listing exposes (`Private Party` → `Private`, `Dealer` → `Dealer`), which is far more reliable than the old text heuristic. The heuristic is kept only as a fallback if that field is ever missing. Rows scraped before that fix (before Aug 19, 2026) all say `Private`; `clean_master.py` recovers what it can from the same seller's later listings and blanks the rest. Re-scraping them with `skip_existing = FALSE` would fix them properly.
- Only handles the past-auctions section. Doesn't touch active auctions, which would need a different parser since the bid/status fields are live.

## Files

```
scraper.py             # main scraper: browser, page extraction, master file I/O
parsing.py             # location, status, title and time-zone parsing (shared)
clean_master.py        # builds master_data_clean.csv for analysis
scraper.R              # R wrapper that calls scrape_pages via reticulate
requirements.txt       # Python dependencies
master_data.csv        # the raw output (committed so you can see the schema)
master_data_clean.csv  # analysis-ready copy built by clean_master.py
cleaning_log.csv       # every correction clean_master.py made
scraper_progress.json  # last completed page, for auto-resume
.Rprofile              # locks RETICULATE_PYTHON to the project venv (gitignored)
```

## Disclaimer

Personal project, not affiliated with Cars & Bids. Scrape at a reasonable rate (the default `REQUEST_DELAY = 4` seconds is intentional) and don't be a jerk about it.
