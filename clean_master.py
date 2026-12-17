"""
Cleanup utilities for master_data.csv.

Use these to retroactively fix data issues caused by older versions of the
scraper. Each function is idempotent — running it twice is harmless.

Usage from R:
    source_python("clean_master.py")
    clean_dataset()        # master_data.csv -> master_data_clean.csv

clean_dataset() is the full pass. It never modifies master_data.csv; it
rebuilds master_data_clean.csv from it, so re-run it after every scrape.
"""

import re
import shutil
from collections import Counter
from datetime import date, datetime, timezone
from zoneinfo import ZoneInfo

import pandas as pd

# Parsing shared with scraper.py, so new rows and cleaned rows agree.
from parsing import (
    CA_PROVINCES, MOUNTAIN_TZ, STATUS_VALUES, TZ_OFFSET_HOURS, US_STATES,
    clean_title, localize_mountain, normalize_ended_at, parse_location,
    region_code, status_label, to_mountain,
)


# Columns that are blank for the vast majority of auctions (they are only
# populated while a listing is live), so a missing value in these is expected
# and is NOT a reason to discard the row.
OPTIONAL_COLUMNS = ['watching', 'views']


def clean_model_column(csv_path="master_data.csv", inplace=True):
    """
    Strip trailing 'Save' from the `model` column.

    Earlier scrapes accidentally included the screen-reader text from the
    "Save listing" subscribe button next to the model name.
    """
    df = pd.read_csv(csv_path)

    if 'model' not in df.columns:
        print(f"No 'model' column in {csv_path}")
        return df

    mask = df['model'].notna() & df['model'].str.endswith('Save', na=False)
    affected = mask.sum()

    if affected == 0:
        print(f"No rows needed cleaning in {csv_path}")
        return df

    df.loc[mask, 'model'] = df.loc[mask, 'model'].str.replace(r'Save$', '', regex=True).str.strip()

    if inplace:
        df.to_csv(csv_path, index=False)
        print(f"Cleaned 'Save' suffix from {affected} rows in {csv_path}")

    return df


def dedupe_and_drop_incomplete(
    csv_path="master_data.csv",
    out_path="master_data_clean.csv",
    inplace=False,
):
    """
    De-duplicate auctions and drop incomplete rows from the master data.

    Older scrape runs appended the same auctions to master_data.csv many times
    over (some up to 48x, all byte-for-byte identical), which inflated the file
    by ~36%. This fixes that in two steps:

      1. Drop duplicate ``auction_id`` rows, keeping the most recently scraped
         copy of each auction (by ``scraped_at``).
      2. Drop rows missing a real field. The columns in ``OPTIONAL_COLUMNS``
         (``watching``/``views``) are exempt, because they are blank for nearly
         all non-live auctions and their absence does not make a record
         unusable.

    By default the result is written to ``out_path`` and the original file is
    left untouched. Pass ``inplace=True`` to overwrite ``csv_path`` instead; a
    ``<csv_path>.bak`` copy of the original is made first.
    """
    df = pd.read_csv(csv_path)
    start_rows = len(df)

    # 1. De-duplicate on auction_id, keeping the newest scrape. Sort so that
    #    valid timestamps come last (unparseable/blank sort first), then keep
    #    the last row of each auction_id group.
    if 'scraped_at' in df.columns:
        order = pd.to_datetime(df['scraped_at'], errors='coerce', utc=True)
        df = df.assign(_order=order).sort_values(
            '_order', kind='stable', na_position='first'
        )
    df = df.drop_duplicates(subset='auction_id', keep='last')
    after_dedupe = len(df)
    removed_dupes = start_rows - after_dedupe

    # 2. Drop rows missing any required (non-optional) field.
    required = [c for c in df.columns
                if c not in OPTIONAL_COLUMNS and not c.startswith('_')]
    df = df.dropna(subset=required)
    removed_incomplete = after_dedupe - len(df)

    # Tidy up: drop the helper column and reset the index.
    df = df.drop(columns=[c for c in df.columns if c.startswith('_')])
    df = df.reset_index(drop=True)

    # Write the result.
    target = csv_path if inplace else out_path
    if inplace:
        backup = csv_path + '.bak'
        shutil.copy2(csv_path, backup)
        print(f"Backed up original  -> {backup}")
    df.to_csv(target, index=False)

    print(f"Read           {start_rows:>6,} rows from {csv_path}")
    print(f"Removed dupes  {removed_dupes:>6,} duplicate auction_id rows")
    print(f"Removed nulls  {removed_incomplete:>6,} incomplete rows "
          f"(missing a field other than {OPTIONAL_COLUMNS})")
    print(f"Wrote          {len(df):>6,} clean rows to {target}")
    return df


# ---------------------------------------------------------------------------
# Full clean-up pass: master_data.csv -> master_data_clean.csv
# ---------------------------------------------------------------------------

AUCTION_URL_PREFIX = "https://carsandbids.com/auctions/"
INTEGER_COLUMNS = ['mileage', 'bid_amount', 'bids', 'views', 'watching']

# Until the scraper parsed the "Seller Type" quick-fact (commit 21fa974), its
# text heuristic labelled every seller "Private". This is the scraped_at of the
# first row written by the fixed scraper; seller_type before it is unreliable.
SELLER_TYPE_RELIABLE_FROM = datetime(2026, 8, 19, 8, 26, 16, tzinfo=MOUNTAIN_TZ)

# ended_at is rendered in the scraping browser's time zone. Most values carry a
# label (MDT, MST, PDT, UTC); rows scraped in these windows carry none. Their
# zones were confirmed against the live listings.
UNLABELED_ENDED_AT_ZONES = [
    (date(2026, 9, 28), date(2026, 10, 13), ZoneInfo("America/Los_Angeles")),
    (date(2026, 10, 14), date(2026, 10, 29), timezone.utc),
]

# Seller-entered title statuses, keyed by lower-cased category.
TITLE_STATUS_CANONICAL = {
    'clean': 'Clean', 'cean': 'Clean', 'clen': 'Clean', 'clea': 'Clean',
    'clear': 'Clean',
    'salvaged': 'Salvage',
    'rebuilt/salvage': 'Rebuilt Salvage', 'salvage/rebuilt': 'Rebuilt Salvage',
    'rebuilt, salvage': 'Rebuilt Salvage', 'salvage rebuilt': 'Rebuilt Salvage',
    'salvage-rebuilt': 'Rebuilt Salvage',
    'bill of sale': 'Bill of Sale',
    'no title': 'No Title',
    'nam': 'Not Actual Mileage', 'not actual miles': 'Not Actual Mileage',
    'not actual mileage': 'Not Actual Mileage',
    'tmu': 'True Mileage Unknown',
    'mileage exceeds mechanical limits': 'Exceeds Mechanical Limits',
    'manufacturer buy-back': 'Manufacturer Buyback',
    'manufacturer certificate of origin': "Manufacturer's Certificate of Origin",
    'specialty constructed vehicle': 'Specially Constructed',
    'specially constructed vehicle': 'Specially Constructed',
    'lemon law repurchase': 'Lemon Law Buyback',
}

# One-off seller typos, applied only while the cell still holds the old value.
MANUAL_CORRECTIONS = [
    # (auction_id, column, old value, new value, reason)
    ('3LvJnZ2X', 'postal_code', '111757', '11757', 'zip_typo'),   # Lindenhurst, NY
    ('rkebpjmL', 'postal_code', '599901', '59901', 'zip_typo'),   # Kalispell, MT
    ('36b5jLBZ', 'postal_code', '9211', '92211', 'zip_typo'),     # Palm Desert, CA
]

# Rules that rewrite most rows in the same mechanical way. They are counted in
# the summary but not written to the row-level change log.
_BULK_RULES = {
    'whitespace', 'title_reserve_suffix', 'status_label', 'ended_at_timezone',
    'scraped_at_offset', 'transmission_format', 'seller_type_unverified',
}


# Greek capitals that sellers' keyboards produced in place of Latin ones ("ΜΤ").
_HOMOGLYPHS = str.maketrans('ΑΒΕΗΙΚΜΝΟΡΤΥΧΖ', 'ABEHIKMNOPTYXZ')


def _location_text(city, state, postal):
    """Rebuild the Location text from the scraper's city/state/postal split."""
    if not state:
        return city
    return f"{city}, {state} {postal}".strip()


def _normalize_scraped_at(text):
    """ISO 8601 with the Mountain-time offset; naive values are Mountain time."""
    try:
        dt = datetime.fromisoformat(text.strip())
    except ValueError:
        return text
    if dt.tzinfo is None:
        dt = localize_mountain(dt)
    return to_mountain(dt).isoformat(timespec='seconds')


def _normalize_ended_at(text, scraped_on):
    """
    Re-express ended_at in Mountain time ('Apr 30, 2026 2:08 PM MDT'). Values
    without a zone label are read in the zone the scraper's browser used on
    the day they were scraped, where that is known.
    """
    zone = None
    if scraped_on is not None:
        zone = next((z for first, last, z in UNLABELED_ENDED_AT_ZONES
                     if first <= scraped_on <= last), None)
    return normalize_ended_at(text, zone)


def _normalize_transmission(text):
    """'Manual (6-speed )' -> 'Manual (6-Speed)', 'Automatic (Automatic (CVT))' -> 'Automatic (CVT)'."""
    m = re.fullmatch(r'(Manual|Automatic)\s*(?:\((.*)\))?', text.strip(), flags=re.I)
    if not m:
        return text
    kind, inner = m.group(1).capitalize(), (m.group(2) or '').strip()
    while True:                                         # unwrap nested labels
        nested = re.fullmatch(r'(?:Manual|Automatic)\s*\((.*)\)', inner, flags=re.I)
        if not nested:
            break
        inner = nested.group(1).strip()
    low = inner.lower()
    gears = re.search(r'(\d+)\s*[-–]?\s*s\S*?d\b', low)   # "6-speed", "8 Speed", "4-Spped"
    if re.search(r'1-speed front.*2-speed rear', low):
        inner = '1-Speed Front Axle/2-Speed Rear Axle'
    elif 'cvt' in low or 'continuously variable' in low:
        inner = 'CVT'
    elif gears:
        inner = f"{gears.group(1)}-Speed"
    elif low in ('', 'n/a', 'manual', 'automatic') or re.search(r'\d\.\d\s*l\b', low):
        inner = ''                                      # empty, or an engine typed here
    elif low.startswith('direct'):
        inner = 'Direct Drive'
    return f"{kind} ({inner})" if inner else kind


def _title_region(text):
    """Region code from a title-status suffix: 'Alberta, CA', 'BC Canada', 'ΜΤ', 'M0'."""
    w = text.translate(_HOMOGLYPHS).strip()
    canadian = bool(re.search(r'\b(?:canada|can)\b', w, flags=re.I))
    w = re.sub(r'[\s,]*\b(?:canada|can)\b\.?$', '', w, flags=re.I).strip(' ,.')
    parts = [p.strip() for p in w.split(',') if p.strip()]
    if (len(parts) >= 2 and parts[-1].upper() == 'CA'
            and region_code(parts[-2]) in CA_PROVINCES):
        parts, canadian = parts[:-1], True
    if not parts:
        return None
    last = parts[-1].upper().replace('0', 'O') if len(parts[-1]) == 2 else parts[-1]
    code = region_code(last)
    if canadian and code not in CA_PROVINCES:      # e.g. "AL, Canada": leave it alone
        return None
    return code


def _normalize_title_status(text):
    """
    Fix seller typos in the category and malformed '(ST)' suffixes:
    'CLean(CA)', 'Clean ( NV)', 'Clean (WA', 'Clean (MT))', 'Clean CA)',
    'Clean (Alberta, CA)', 'Clean (Ontario)' and 'VA (Clean)' all become
    'Clean (XX)'.
    """
    s = re.sub(r'\s*\)+', ')', re.sub(r'\(+\s*', '(', text.strip()))
    m = (re.fullmatch(r'([^()]*?)\s*\(([^()]+)\)?(?:\s*Canada)?', s)
         or re.fullmatch(r'([^()]*?)\s+([A-Z]{2})\)', s))
    if not m:
        return TITLE_STATUS_CANONICAL.get(s.lower(), s)
    category, where = m.group(1).strip(), m.group(2).strip()
    if not category:
        return text
    if where.lower() in TITLE_STATUS_CANONICAL and _title_region(category):
        category, where = where, category          # "VA (Clean)"
    where = _title_region(where) or where
    category = TITLE_STATUS_CANONICAL.get(category.lower(), category)
    return f"{category} ({where})"


_VIN_VALUES = {**{str(d): d for d in range(10)},
               **dict(zip('ABCDEFGH', range(1, 9))), **dict(zip('JKLMN', range(1, 6))),
               'P': 7, 'R': 9, **dict(zip('STUVWXYZ', range(2, 10)))}
_VIN_WEIGHTS = [8, 7, 6, 5, 4, 3, 2, 10, 0, 9, 8, 7, 6, 5, 4, 3, 2]


def _vin_check_digit_ok(vin):
    """North American VIN check digit (position 9)."""
    if len(vin) != 17 or any(ch not in _VIN_VALUES for ch in vin):
        return False
    remainder = sum(_VIN_VALUES[ch] * w for ch, w in zip(vin, _VIN_WEIGHTS)) % 11
    return vin[8] == ('X' if remainder == 10 else str(remainder))


def _clean_vin(text):
    """Strip text sellers typed around the VIN and fix unambiguous typos."""
    s = re.sub(r'[￼​﻿]', '', text).strip()
    s = re.sub(r'^VIN(?:\s*[:#]\s*|\s+)', '', s, flags=re.I)        # "VIN: WBS..."
    m = re.fullmatch(r'([A-HJ-NPR-Z0-9]{17})\s*ORIGINAL', s, flags=re.I)
    if m:
        s = m.group(1)
    if len(s) == 17 and s[:3] in ('WPO', 'WFO'):    # letter O for zero in the Porsche/Ford WMI
        s = s[:2] + '0' + s[3:]
    if len(s) == 18:                                # one stray letter at either end
        valid = [vin for vin, extra in ((s[:17], s[17]), (s[1:], s[0]))
                 if extra.isalpha() and _vin_check_digit_ok(vin)]
        if len(valid) == 1:
            s = valid[0]
    return s


class _ChangeLog:
    def __init__(self):
        self.counts = Counter()
        self.rows = []

    def set(self, df, column, new, rule):
        """Assign df[column] = new, recording every cell that changes."""
        old = df[column]
        changed = old.ne(new)
        n = int(changed.sum())
        if n:
            self.counts[rule] += n
            if rule not in _BULK_RULES:
                self.rows += [(a, column, o, v, rule) for a, o, v in
                              zip(df.loc[changed, 'auction_id'], old[changed], new[changed])]
        df[column] = new

    def drop(self, df, mask, rule):
        """Drop rows where mask is True, recording each one."""
        n = int(mask.sum())
        if n:
            self.counts[rule] += n
            self.rows += [(a, '(row dropped)', t, '', rule)
                          for a, t in zip(df.loc[mask, 'auction_id'], df.loc[mask, 'title'])]
        return df[~mask].copy()


def clean_dataset(
    csv_path="master_data.csv",
    out_path="master_data_clean.csv",
    log_path="cleaning_log.csv",
    blank_unverified_seller_type=True,
):
    """
    Build an analysis-ready copy of the master data.

    Never modifies ``csv_path``. Writes the cleaned rows (same 28 columns) to
    ``out_path`` and, if ``log_path`` is set, every individual correction to
    ``log_path``. Mechanical rewrites that touch most rows (time zones, status
    labels, whitespace...) are only counted in the printed summary.

    What it does:
      - drops rows that are not auctions: git conflict markers, failed scrapes
        (URL only) and non-vehicle lots (experiences, memorabilia)
      - de-duplicates on auction_id, keeping the most recent scrape
      - title: removes the " ·Reserve" badge text (the reserve column has it)
      - status: 'Sold', 'Sold After', 'Sold After (Undisclosed)',
        'Reserve Not Met' or 'Canceled' instead of the raw bid-bar text
      - ended_at: every value in Mountain time (the scraping browser's zone
        varied: UTC, Pacific, unlabelled); scraped_at: ISO 8601 with offset
      - city/state/postal_code: re-parsed from the original Location text;
        states and provinces as two-letter codes, no "Canada" in postal_code
      - transmission, title_status, VIN, colours: normalises seller typos
      - drivetrain: 4WD/AWD where the title says xDrive, 4Matic, 4x4...
      - seller_type: before the Aug 2026 scraper fix every seller was labelled
        Private. Labels are recovered from the same seller's later listings;
        the rest are blanked (``blank_unverified_seller_type=False`` keeps them)
      - mileage, bid_amount, bids, views, watching written as integers
    """
    raw = pd.read_csv(csv_path, dtype=str, keep_default_na=False)
    df = raw.copy()
    log = _ChangeLog()

    # 1. Rows that are not auctions.
    is_listing = (df['auction_id'].str.fullmatch(r'[A-Za-z0-9]+')
                  & df['url'].str.startswith(AUCTION_URL_PREFIX))
    df = log.drop(df, ~is_listing, 'not_a_listing')
    order = pd.to_datetime(df['scraped_at'].map(_normalize_scraped_at),
                           errors='coerce', utc=True)
    df = df.assign(_order=order).sort_values('_order', kind='stable', na_position='first')
    df = log.drop(df, df['auction_id'].duplicated(keep='last'), 'duplicate_auction_id')
    df = df.drop(columns='_order').sort_index()
    df = log.drop(df, df['title'].str.strip() == '', 'failed_scrape')
    df = log.drop(df, df['make'].str.strip() == '', 'non_vehicle_lot')

    # 2. Whitespace and invisible characters in every text column.
    for col in df.columns:
        tidy = (df[col].str.replace('￼', '', regex=False)
                .str.replace(r'\s+', ' ', regex=True).str.strip())
        log.set(df, col, tidy, 'whitespace')

    # 3. Title and model artefacts from the page markup.
    log.set(df, 'title', df['title'].map(clean_title), 'title_reserve_suffix')
    log.set(df, 'model', df['model'].str.replace(r'\s*Save$', '', regex=True),
            'model_save_suffix')

    # 4. Auction outcome and timestamps.
    log.set(df, 'status', df['status'].map(status_label), 'status_label')
    log.set(df, 'scraped_at', df['scraped_at'].map(_normalize_scraped_at), 'scraped_at_offset')
    scraped = pd.to_datetime(df['scraped_at'], errors='coerce', utc=True)
    scraped_on = pd.to_datetime(df['scraped_at'].str[:10], errors='coerce').dt.date
    ended = [_normalize_ended_at(t, d if pd.notna(d) else None)
             for t, d in zip(df['ended_at'], scraped_on)]
    log.set(df, 'ended_at', pd.Series(ended, index=df.index, dtype=df['ended_at'].dtype),
            'ended_at_timezone')

    # 5. Location: re-parse the original text.
    parsed = [parse_location(_location_text(c, s, p)) or (c, s, p)
              for c, s, p in zip(df['city'], df['state'], df['postal_code'])]
    for i, col in enumerate(('city', 'state', 'postal_code')):
        values = pd.Series([row[i] for row in parsed], index=df.index, dtype=df[col].dtype)
        log.set(df, col, values, 'location_parse')

    # 6. Seller-typed vehicle fields.
    log.set(df, 'transmission', df['transmission'].map(_normalize_transmission),
            'transmission_format')
    log.set(df, 'vin', df['vin'].map(_clean_vin), 'vin_cleanup')
    log.set(df, 'title_status', df['title_status'].map(_normalize_title_status),
            'title_status_typo')
    status_like = r'(?:Clean|Salvage|Rebuilt|Not Actual Mileage|Bill of Sale)\b.*\([A-Z]{2}\)'
    swapped = (df['interior_color'].str.fullmatch(status_like, case=False)
               & ~df['title_status'].str.fullmatch(status_like, case=False))
    title_status, interior = df['title_status'].copy(), df['interior_color'].copy()
    log.set(df, 'title_status', title_status.mask(swapped, interior), 'title_status_swap')
    log.set(df, 'interior_color', interior.mask(swapped, title_status), 'title_status_swap')
    not_a_status = ((df['title_status'] == df['vin']) & (df['vin'] != '')
                    | df['title_status'].isin(['Automatic', 'Manual']))
    log.set(df, 'title_status', df['title_status'].mask(not_a_status, ''), 'title_status_junk')
    for col in ('exterior_color', 'interior_color'):
        no_letters = (df[col] != '') & ~df[col].str.contains(r'[A-Za-z]')
        log.set(df, col, df[col].mask(no_letters, ''), 'colour_junk')
    awd_title = df['title'].str.contains(
        r'\b(?:4x4|4wd|awd|xdrive|4matic|quattro|4motion|all-wheel drive)\b', case=False)
    two_wheel = df['drivetrain'].isin(['Rear-wheel drive', 'Front-wheel drive'])
    log.set(df, 'drivetrain', df['drivetrain'].mask(awd_title & two_wheel, '4WD/AWD'),
            'drivetrain_from_title')

    # 7. Seller type: recover pre-fix labels from the seller's later listings.
    reliable = scraped >= pd.Timestamp(SELLER_TYPE_RELIABLE_FROM)
    labelled = df[reliable & df['seller_type'].isin(['Dealer', 'Private'])]
    by_seller = labelled.groupby('seller_name')['seller_type'].agg(
        lambda s: s.iloc[0] if s.nunique() == 1 else '')
    recovered = df['seller_name'].map(by_seller).fillna('')
    unverified = ~reliable & (recovered == '')
    fixed = df['seller_type'].mask(~reliable & (recovered != ''), recovered)
    log.set(df, 'seller_type', fixed, 'seller_type_recovered')
    if blank_unverified_seller_type:
        log.set(df, 'seller_type', df['seller_type'].mask(unverified, ''),
                'seller_type_unverified')

    # 8. Hand-checked one-off corrections.
    for auction_id, col, old, new, rule in MANUAL_CORRECTIONS:
        hit = (df['auction_id'] == auction_id) & (df[col] == old)
        log.set(df, col, df[col].mask(hit, new), rule)

    # 9. Whole numbers as integers ("76300", not "76300.0").
    for col in INTEGER_COLUMNS:
        df[col] = pd.to_numeric(df[col], errors='coerce').round().astype('Int64')

    df = df[raw.columns].reset_index(drop=True)
    df.to_csv(out_path, index=False)
    if log_path:
        pd.DataFrame(log.rows, columns=['auction_id', 'column', 'old_value',
                                        'new_value', 'rule']).to_csv(log_path, index=False)

    # Summary, plus anything that still needs a human look.
    print(f"Read   {len(raw):>7,} rows from {csv_path}")
    print(f"Wrote  {len(df):>7,} rows to {out_path}")
    print("\nRows dropped / cells changed, by rule:")
    for rule, n in log.counts.most_common():
        print(f"  {rule:<26}{n:>8,}")
    if log_path:
        print(f"\nRow-level corrections -> {log_path}")

    us = df['state'].isin(list(US_STATES))
    ended_utc = (pd.to_datetime(df['ended_at'].str[:-4], format='%b %d, %Y %I:%M %p',
                                errors='coerce')
                 - pd.to_timedelta(df['ended_at'].str[-3:].map(TZ_OFFSET_HOURS), unit='h'))
    scraped_utc = pd.to_datetime(df['scraped_at'], utc=True).dt.tz_localize(None)
    checks = {
        'state not a US/Canadian code': ~df['state'].isin(list(US_STATES) + list(CA_PROVINCES)),
        'US ZIP missing or not 5 digits': us & ~df['postal_code'].str.fullmatch(r'\d{5}'),
        'status not a known outcome': ~df['status'].isin(list(STATUS_VALUES)),
        'ended_at not in Mountain time': ~df['ended_at'].str.endswith((' MDT', ' MST')),
        'ended_at after scraped_at': ended_utc > scraped_utc,
        'bid_amount missing on a finished auction':
            df['bid_amount'].isna() & (df['status'] != 'Canceled'),
        'seller_type unknown': df['seller_type'] == '',
    }
    print("\nRemaining flags:")
    for name, mask in checks.items():
        print(f"  {name:<42}{int(mask.sum()):>7,}")
    return df


if __name__ == '__main__':
    clean_dataset()
