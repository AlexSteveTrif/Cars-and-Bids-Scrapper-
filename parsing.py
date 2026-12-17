"""
Parsing helpers shared by scraper.py and clean_master.py.

Pure functions with no scraping dependencies, so the cleanup script runs
without Selenium installed.
"""

import re
import unicodedata
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo


# ---------------------------------------------------------------------------
# Mountain time
# ---------------------------------------------------------------------------

MOUNTAIN_TZ = ZoneInfo("America/Edmonton")

# Alberta stopped changing its clocks in 2026: it stayed on UTC-6 ("MDT") when
# clocks would have fallen back on 1 Nov 2026. Windows and Chrome know this,
# but the tzdata package (2026.2 at the time of writing) still switches
# Edmonton to MST, so Mountain time after that moment is computed here.
ALBERTA_FIXED_UTC6_FROM = datetime(2026, 11, 1, 8, 0, tzinfo=timezone.utc)
MOUNTAIN_FIXED_UTC6 = timezone(timedelta(hours=-6), 'MDT')

TZ_OFFSET_HOURS = {
    'UTC': 0, 'GMT': 0, 'EDT': -4, 'EST': -5, 'CDT': -5, 'CST': -6,
    'MDT': -6, 'MST': -7, 'PDT': -7, 'PST': -8,
}


def to_mountain(dt):
    """Convert an aware datetime to Alberta local time."""
    if dt >= ALBERTA_FIXED_UTC6_FROM:
        return dt.astimezone(MOUNTAIN_FIXED_UTC6)
    return dt.astimezone(MOUNTAIN_TZ)


def localize_mountain(naive):
    """Attach Alberta's UTC offset to a naive Mountain wall-clock time."""
    fixed = naive.replace(tzinfo=MOUNTAIN_FIXED_UTC6)
    return fixed if fixed >= ALBERTA_FIXED_UTC6_FROM else naive.replace(tzinfo=MOUNTAIN_TZ)


def now_mountain():
    return to_mountain(datetime.now(timezone.utc))


def format_ended_at(dt):
    """'Apr 30, 2026 2:08 PM MDT', the format the site uses."""
    local = to_mountain(dt)
    return (f"{local:%b} {local.day}, {local.year} "
            f"{local.hour % 12 or 12}:{local:%M} {local:%p} {local.tzname()}")


def normalize_ended_at(text, unlabeled_zone=None):
    """
    Re-express a listing's end time in Mountain time.

    Values already labelled MDT or MST are returned as they are. Values with
    another label (UTC, PDT...) are converted. Unlabelled values are read in
    ``unlabeled_zone``; with None they are returned unchanged.
    """
    m = re.fullmatch(r'([A-Z][a-z]{2} \d{1,2}, \d{4} \d{1,2}:\d{2} [AP]M)(?: ([A-Z]{3,4}))?',
                     (text or '').strip())
    if not m:
        return text
    naive = datetime.strptime(m.group(1), '%b %d, %Y %I:%M %p')
    label = m.group(2)
    if label in ('MDT', 'MST'):
        return text
    if label in TZ_OFFSET_HOURS:
        aware = naive.replace(tzinfo=timezone(timedelta(hours=TZ_OFFSET_HOURS[label])))
    elif label is None and unlabeled_zone is not None:
        if getattr(unlabeled_zone, 'key', None) == MOUNTAIN_TZ.key:
            aware = localize_mountain(naive)
        else:
            aware = naive.replace(tzinfo=unlabeled_zone)
    else:
        return text
    return format_ended_at(aware)


# ---------------------------------------------------------------------------
# Title and auction outcome
# ---------------------------------------------------------------------------

# The bid bar reads "Sold for $93,000", "Bid to $51,500 (Sold After)"...;
# bid_amount holds the number, so status keeps only the outcome.
STATUS_LABELS = [
    (r'Sold for\s*\$[\d,]+', 'Sold'),
    (r'Sold After for\s*\$[\d,]+', 'Sold After'),
    # Sold after the auction at an undisclosed price: bid_amount is the high bid.
    (r'Bid to\s*\$[\d,]+\s*\(Sold After\)', 'Sold After (Undisclosed)'),
    (r'Bid to\s*\$[\d,]+', 'Reserve Not Met'),
    (r'Auction Canceled', 'Canceled'),
]
STATUS_VALUES = {label for _, label in STATUS_LABELS}


def status_label(text):
    """Outcome label for the bid-bar text; unrecognised text is returned as is."""
    if not text or text in STATUS_VALUES:
        return text
    for pattern, label in STATUS_LABELS:
        if re.fullmatch(pattern, text.strip()):
            return label
    return text


def clean_title(text):
    """Drop the ' · Reserve' badge text the page renders after the title."""
    if not text:
        return text
    text = re.sub(r'\s*·\s*(?:No\s+)?Reserve\s*$', '', text, flags=re.I)
    return re.sub(r'\s+', ' ', re.sub(r'\s*·\s*$', '', text)).strip()


# ---------------------------------------------------------------------------
# Location
# ---------------------------------------------------------------------------

US_STATES = {
    'AL': 'Alabama', 'AK': 'Alaska', 'AZ': 'Arizona', 'AR': 'Arkansas',
    'CA': 'California', 'CO': 'Colorado', 'CT': 'Connecticut', 'DE': 'Delaware',
    'DC': 'District of Columbia', 'FL': 'Florida', 'GA': 'Georgia', 'HI': 'Hawaii',
    'ID': 'Idaho', 'IL': 'Illinois', 'IN': 'Indiana', 'IA': 'Iowa', 'KS': 'Kansas',
    'KY': 'Kentucky', 'LA': 'Louisiana', 'ME': 'Maine', 'MD': 'Maryland',
    'MA': 'Massachusetts', 'MI': 'Michigan', 'MN': 'Minnesota', 'MS': 'Mississippi',
    'MO': 'Missouri', 'MT': 'Montana', 'NE': 'Nebraska', 'NV': 'Nevada',
    'NH': 'New Hampshire', 'NJ': 'New Jersey', 'NM': 'New Mexico', 'NY': 'New York',
    'NC': 'North Carolina', 'ND': 'North Dakota', 'OH': 'Ohio', 'OK': 'Oklahoma',
    'OR': 'Oregon', 'PA': 'Pennsylvania', 'RI': 'Rhode Island',
    'SC': 'South Carolina', 'SD': 'South Dakota', 'TN': 'Tennessee', 'TX': 'Texas',
    'UT': 'Utah', 'VT': 'Vermont', 'VA': 'Virginia', 'WA': 'Washington',
    'WV': 'West Virginia', 'WI': 'Wisconsin', 'WY': 'Wyoming', 'PR': 'Puerto Rico',
}
CA_PROVINCES = {
    'AB': 'Alberta', 'BC': 'British Columbia', 'MB': 'Manitoba',
    'NB': 'New Brunswick', 'NL': 'Newfoundland and Labrador', 'NS': 'Nova Scotia',
    'NT': 'Northwest Territories', 'NU': 'Nunavut', 'ON': 'Ontario',
    'PE': 'Prince Edward Island', 'QC': 'Quebec', 'SK': 'Saskatchewan', 'YT': 'Yukon',
}


def _region_key(text):
    """Lower-case letters only, accents stripped: 'Québec,' -> 'quebec'."""
    text = unicodedata.normalize('NFKD', text)
    text = ''.join(ch for ch in text if not unicodedata.combining(ch))
    return re.sub(r'[^a-z]', '', text.lower())


_REGION_BY_NAME = {_region_key(name): code
                   for code, name in {**US_STATES, **CA_PROVINCES}.items()}
_REGION_BY_NAME.update({'dc': 'DC', 'washingtondc': 'DC', 'bc': 'BC', 'sakatchewan': 'SK',
                        'newfoundland': 'NL', 'pei': 'PE'})


def region_code(token):
    """Two-letter code for a state/province code or name, else None."""
    token = token.strip(' .,')
    if token in US_STATES or token in CA_PROVINCES:   # codes must be upper case
        return token
    return _REGION_BY_NAME.get(_region_key(token))


def parse_location(text):
    """
    Split the listing's free-text Location into (city, state, postal_code).

    Handles the forms sellers actually type, e.g. "Folly Beach, SC 29439",
    "Ottawa, ON, Canada", "Kelowna, British Columbia, Canada",
    "Buckingham VA, 23921", "Richmond Hill (Ontario, CA)" and
    "Nassau County, New York 11552". States and provinces come back as
    two-letter codes. Returns None if no US state or Canadian province can be
    identified.
    """
    s = re.sub(r'\s+', ' ', re.sub(r'[()]', ',', text or '')).strip(' ,')
    s = re.sub(r'[\s,]*\b(?:canada|cananda)\b[\s,.]*$', '', s, flags=re.I)
    s = re.sub(r'[\s,]*\b(?:usa|united states)\b[\s,.]*$', '', s, flags=re.I)

    postal = ''
    m = re.search(r'[\s,]*\b([A-Za-z]\d[A-Za-z])\s?(\d[A-Za-z]\d)[\s,.]*$', s)
    if m:
        postal = f"{m.group(1)} {m.group(2)}".upper()
        s = s[:m.start()]
    else:
        m = re.search(r'[\s,]*\b(\d{4,6}(?:-\d{4})?)[\s,.]*$', s)
        if m:
            postal = m.group(1)
            s = s[:m.start()]

    parts = [p.strip() for p in s.strip(' ,.').split(',') if p.strip()]
    if not parts:
        return None
    # A trailing "CA" means Canada when what precedes it is a province
    # ("Milton, Ontario, CA") -- but never next to a US ZIP ("Ontario, CA 91762").
    if (len(parts) >= 2 and parts[-1].strip(' .').upper() == 'CA'
            and not re.fullmatch(r'\d{4,6}(?:-\d{4})?', postal)):
        found = _match_region(parts[:-1])
        if found and found[1] in CA_PROVINCES:
            return found[0], found[1], postal
    found = _match_region(parts)
    return (found[0], found[1], postal) if found else None


def _match_region(parts):
    """Find the state/province among comma-separated parts -> (city, code)."""
    code = region_code(parts[-1])                       # "..., Ontario"
    if code:
        return ', '.join(parts[:-1]), code
    words = parts[-1].split()                           # "Markham Ontario"
    for n in (3, 2, 1):
        if len(words) > n:
            code = region_code(' '.join(words[-n:]))
            if code:
                return ', '.join(parts[:-1] + [' '.join(words[:-n])]), code
    for i, part in enumerate(parts[:-1]):               # "Quebec, Montreal"
        code = region_code(part)
        if code:
            return ', '.join(parts[:i] + parts[i + 1:]), code
    return None
