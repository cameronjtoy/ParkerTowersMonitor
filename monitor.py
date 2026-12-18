#!/usr/bin/env python3
import json
import logging
import os
import random
import re
import smtplib
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import datetime, timezone
from email.mime.text import MIMEText
from html import unescape
from pathlib import Path
from zoneinfo import ZoneInfo

BASE_DIR = Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "config.json"
LOG_PATH = BASE_DIR / "monitor.log"


# The endpoint paginates and silently defaults to itemsOnPage=21 -- with no
# page-size param it was only ever returning the cheapest 21 units across the
# *entire* portfolio (Stuy Town/PCV/Parker Towers/Kips Bay/8 Spruce combined),
# not "all currently available units". That caused real, still-listed units
# to drop off the page whenever pricing shuffled them out of the global top
# 21 and get falsely marked delisted. Full portfolio inventory is ~238 units;
# itemsOnPage is set well above that so every property's full inventory
# always comes back in one page.
API_URL = "https://units.stuytown.com/api/units?page=0&itemsOnPage=500"

# DWTN Brooklyn is a single-building site (not part of the Stuy Town feed)
# that renders its availability table server-side via WordPress's own REST
# API -- fetching wp-json/wp/v2/pages/<id> returns the same rendered HTML as
# the page itself, without needing a JS-executing browser, so a plain
# urllib GET + regex is enough (the table markup isn't present in the raw
# page HTML at all -- it's injected client-side -- but the REST endpoint
# returns the server-rendered version of the same block).
DWTNBK_API_URL = "https://dwtnbk.com/wp-json/wp/v2/pages/268"
DWTNBK_ADDRESS = "67 Prince Street, Brooklyn, NY 11201"

# LeFrak City (Corona, Queens) is a huge multi-building complex with its own
# unauthenticated AJAX endpoint that returns an HTML fragment per available
# unit -- no JS execution needed, verified with a plain POST. Each unit
# names its own sub-building (Brisbane, London, Singapore, etc, listed on
# the site's own building filter), which becomes part of the property name
# below so the site's existing per-property filter can distinguish them.
LEFRAK_API_URL = "https://www.lefrakcity.com/ajax/getunitlist.asp"
LEFRAK_PAGE_URL = "https://www.lefrakcity.com/apartments-for-rent-queens-nyc/"
LEFRAK_CITY_STATE_ZIP = "Corona, NY 11373"

# Rose Associates buildings embed a server-rendered availability widget
# (availability.rosenyc.com/availability/<code>/): a plain GET returns an HTML
# table with one row per unit, no JS needed. Each building has its own code
# (the iframe src on its "check availability" page), so adding another Rose
# building is one entry here.
ROSE_AVAILABILITY_URL = "https://availability.rosenyc.com/availability/{code}/"
ROSE_PROPERTIES = [
    {
        "code": "mgpgqlij",
        "name": "The Alexander",
        "address": "61-55 Junction Boulevard, Rego Park, NY 11374",
        "page": "https://alexanderregopark.com/check-availability/",
    },
]

USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)
LOCAL_TZ = ZoneInfo("America/New_York")
ACTIVE_START_HOUR = 6
ACTIVE_END_HOUR = 10  # exclusive

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
    handlers=[logging.FileHandler(LOG_PATH), logging.StreamHandler(sys.stdout)],
)


def load_config():
    # Prefer environment variables (set as GitHub Actions secrets when run in CI);
    # fall back to a local config.json for running on a personal machine.
    if os.environ.get("GMAIL_ADDRESS"):
        config = {
            "gmail_address": os.environ["GMAIL_ADDRESS"],
            "gmail_app_password": os.environ["GMAIL_APP_PASSWORD"],
        }
    else:
        with open(CONFIG_PATH) as f:
            config = json.load(f)

    config["supabase_url"] = os.environ.get("SUPABASE_URL", config.get("supabase_url"))
    config["supabase_service_key"] = os.environ.get("SUPABASE_SERVICE_KEY", config.get("supabase_service_key"))
    return config


def fetch_units():
    req = urllib.request.Request(API_URL, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError(f"unexpected status {resp.status}")
        return json.load(resp)


def fetch_wp_page_html(api_url):
    req = urllib.request.Request(api_url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError(f"unexpected status {resp.status}")
        data = json.load(resp)
        return data["content"]["rendered"]


def fetch_dwtnbk_units():
    html = fetch_wp_page_html(DWTNBK_API_URL)
    # This site's builder renders each unit as "Label: \n value" blocks
    # rather than a class-per-cell table, so each unit is split out first
    # and its fields pulled independently rather than one combined regex.
    blocks = re.split(r"(?=Residence:\s*\n)", html)
    units = []
    for block in blocks[1:]:
        m_num = re.search(r"Residence:\s*\n\s*(\S+)", block)
        m_rent = re.search(r"Monthly Rent\*:\s*\n\s*\$([\d,]+)", block)
        m_bed = re.search(r"Bedroom\(s\):\s*\n\s*(\d+)", block)
        m_bath = re.search(r"Bathroom\(s\):\s*\n\s*(\d+)", block)
        if not (m_num and m_rent and m_bed and m_bath):
            continue
        unit_number = m_num.group(1)
        units.append({
            "unitSpk": f"dwtnbk-{unit_number}",
            "property": {"name": "DWTN Brooklyn"},
            "unitNumber": unit_number,
            "price": int(m_rent.group(1).replace(",", "")),
            "bedrooms": int(m_bed.group(1)),
            "bathrooms": int(m_bath.group(1)),
            "sqft": None,
            "building": {"address": DWTNBK_ADDRESS},
            "availableDate": None,
        })
    if not units:
        raise RuntimeError("dwtnbk: parsed 0 units, page structure likely changed")
    return units


def fetch_lefrak_units():
    body = urllib.parse.urlencode({
        "bedrooms": "", "priceMin": "0", "isDefaultMinPrice": "true",
        "priceMax": "99999", "isDefaultMaxPrice": "true", "buildings": "",
        "moveInDate": "", "availableNowOnly": "0", "page": "1", "lastNum": "",
        "sort": "", "numberPerPage": "",
    }).encode()
    req = urllib.request.Request(
        LEFRAK_API_URL, data=body, method="POST",
        headers={
            "User-Agent": USER_AGENT,
            "Content-Type": "application/x-www-form-urlencoded",
            "X-Requested-With": "XMLHttpRequest",
            "Referer": LEFRAK_PAGE_URL,
        },
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        if resp.status != 200:
            raise RuntimeError(f"lefrak: unexpected status {resp.status}")
        html = resp.read().decode()

    blocks = re.split(r'(?=<div class="unit-list-item )', html)
    units = []
    for block in blocks[1:]:
        m_uid = re.search(r'data-uid="([^"]+)"', block)
        m_price = re.search(r'data-total-price="([^"]+)"', block)
        m_building = re.search(r'data-building-name="([^"]+)"', block)
        m_addr = re.search(r"<nobr>([^<]+)</nobr>", block)
        m_aria = re.search(r'aria-label="Residence ([^"]+) in ', block)
        m_beds = re.search(r"(Studio|\d+ Bedrooms?)", block)
        m_baths = re.search(r"(\d+) Bathrooms?", block)
        if not (m_uid and m_price and m_building and m_addr and m_aria and m_beds and m_baths):
            continue
        beds = 0 if m_beds.group(1) == "Studio" else int(m_beds.group(1).split()[0])
        units.append({
            "unitSpk": f"lefrak-{m_uid.group(1)}",
            "property": {"name": f"LeFrak City ({m_building.group(1)})"},
            "unitNumber": m_aria.group(1),
            "price": int(m_price.group(1).replace(",", "")),
            "bedrooms": beds,
            "bathrooms": int(m_baths.group(1)),
            "sqft": None,
            "building": {"address": f"{m_addr.group(1)}, {LEFRAK_CITY_STATE_ZIP}"},
            "availableDate": None,
        })
    # Unlike DWTN, an empty result here is plausible on any given
    # day (current availability runs a handful of units across a huge
    # complex, and a prior check confirmed page 2 legitimately returns
    # nothing) -- so this doesn't raise on zero the way those two do.
    return units


def _rose_cell(row, label):
    m = re.search(rf'<td[^>]*data-label="{label}"[^>]*>(.*?)</td>', row, re.S)
    return re.sub(r"\s+", " ", unescape(re.sub(r"<[^>]+>", " ", m.group(1)))).strip() if m else ""


def fetch_rose_units():
    units = []
    for prop in ROSE_PROPERTIES:
        req = urllib.request.Request(
            ROSE_AVAILABILITY_URL.format(code=prop["code"]),
            headers={"User-Agent": USER_AGENT, "Referer": prop["page"]},
        )
        with urllib.request.urlopen(req, timeout=20) as resp:
            if resp.status != 200:
                raise RuntimeError(f"rose {prop['code']}: unexpected status {resp.status}")
            page = resp.read().decode("utf-8", "replace")
        # A building with nothing available still renders the units table, so
        # a missing table means the page changed, not that it's fully leased.
        if '<table class="units"' not in page:
            raise RuntimeError(f"rose {prop['code']}: units table not found, page structure likely changed")
        for row in re.findall(r"<tr[^>]*>(.*?)</tr>", page, re.S):
            m_id = re.search(r'href="#unit(\d+)"', row)
            if not m_id:
                continue  # header rows and the per-unit detail popups
            unit = _rose_cell(row, "Unit")
            m_price = re.search(r"\$([\d,]+)", _rose_cell(row, "Rent"))
            beds_text = _rose_cell(row, "Bedroom")
            m_beds = re.match(r"(\d+)", beds_text)
            if not (unit and m_price and (beds_text == "Studio" or m_beds)):
                continue
            m_baths = re.match(r"([\d.]+)", _rose_cell(row, "Bathroom"))
            m_sqft = re.match(r"([\d,]+)", _rose_cell(row, "SqFt"))
            avail = None
            m_date = re.match(r"(\d{1,2})/(\d{1,2})/(\d{4})$", _rose_cell(row, "Availability"))
            if m_date:
                avail = f"{m_date.group(3)}-{int(m_date.group(1)):02d}-{int(m_date.group(2)):02d}"
            units.append({
                "unitSpk": f"rose-{m_id.group(1)}",
                "property": {"name": prop["name"]},
                "unitNumber": unit,
                "price": int(m_price.group(1).replace(",", "")),
                "bedrooms": 0 if beds_text == "Studio" else int(m_beds.group(1)),
                "bathrooms": (lambda b: int(b) if b.is_integer() else b)(float(m_baths.group(1))) if m_baths else None,
                "sqft": int(m_sqft.group(1).replace(",", "")) if m_sqft else None,
                "building": {"address": prop["address"]},
                "availableDate": avail,
            })
    return units


# Prefixes used for unitSpk on units from the scraped single-building sites
# (as opposed to numeric-only unitSpk values from the Stuy Town feed) -- used
# to scope delisting checks per-source, see sync_to_supabase.
SCRAPED_SOURCE_PREFIXES = {
    "dwtnbk": "dwtnbk-",
    "lefrak": "lefrak-",
    "rose": "rose-",
}


@contextmanager
def timed(label):
    """Log how long the wrapped block took as `timing <label>=<seconds>s`.

    One greppable line per section (e.g. `grep "timing "` over a run's log) so
    p50/p99 can be computed per section across runs.
    """
    t0 = time.perf_counter()
    try:
        yield
    finally:
        logging.info("timing %s=%.2fs", label, time.perf_counter() - t0)


def open_smtp(config):
    server = smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=20)
    server.login(config["gmail_address"], config["gmail_app_password"])
    return server


def send_sms(config, body, recipients, server=None, subject=""):
    """Send an alert email: to a carrier gateway (a text) or a normal inbox.

    Carrier gateways need an empty subject; email alerts pass one.

    Pass an already-logged-in `server` to reuse one SMTP connection across many
    messages (logging in per message was a notable share of notification
    latency). Without one, a connection is opened and closed just for this send.
    """
    msg = MIMEText(body)
    msg["Subject"] = subject
    msg["From"] = config["gmail_address"]
    msg["To"] = ", ".join(recipients)
    if server is not None:
        server.sendmail(config["gmail_address"], recipients, msg.as_string())
        return
    with open_smtp(config) as one_off:
        one_off.sendmail(config["gmail_address"], recipients, msg.as_string())


def unit_to_row(u):
    return {
        "id": u["unitSpk"],
        "property": (u.get("property") or {}).get("name", ""),
        "unit_number": u.get("unitNumber"),
        "price": u.get("price"),
        "beds": u.get("bedrooms"),
        "baths": u.get("bathrooms"),
        "sqft": u.get("sqft"),
        "address": (u.get("building") or {}).get("address", ""),
        "available_date": u.get("availableDate"),
        "last_seen": datetime.now(timezone.utc).isoformat(),
        "active": True,
        "missed_count": 0,
    }


def supabase_request(config, method, path, body=None, extra_headers=None):
    url = config["supabase_url"].rstrip("/") + path
    headers = {
        "apikey": config["supabase_service_key"],
        "Authorization": f"Bearer {config['supabase_service_key']}",
        "Content-Type": "application/json",
    }
    if extra_headers:
        headers.update(extra_headers)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, timeout=20) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


# Listings page linked from each text, by property name. A key matches the
# name exactly or as "<key> (<building>)", so "LeFrak City" covers
# "LeFrak City (Singapore)" and the other LeFrak buildings.
# Only pages known to be right are listed: a property with no entry gets a
# text without a link rather than a link to the wrong building's site.
LISTING_PAGE_URLS = {
    "Parker Towers": "https://www.parkertowers.com/nyc-apartments-for-rent",
    "DWTN Brooklyn": "https://dwtnbk.com",
    "LeFrak City": LEFRAK_PAGE_URL,
    **{p["name"]: p["page"] for p in ROSE_PROPERTIES},
}


def listing_page_url(property_name):
    for key, url in LISTING_PAGE_URLS.items():
        if property_name == key or property_name.startswith(key + " ("):
            return url
    return None


def format_sms(u):
    """e.g. 'Parker Towers 12F: 2BD, 850sqft, $2450/mo https://www.parkertowers.com/nyc-apartments-for-rent'

    Bedroom count and size are omitted when the source doesn't provide them
    (e.g. sqft is None for the scraped single-building sites). Kept pure ASCII:
    a non-ASCII character would make MIMEText send UTF-8/base64, which SMS
    gateways handle poorly and which shrinks the per-text length limit.
    """
    property_name = (u.get("property") or {}).get("name", "Apartment")
    beds = u.get("bedrooms")
    details = []
    if beds is not None:
        details.append("Studio" if int(beds) == 0 else f"{int(beds)}BD")
    if u.get("sqft"):
        details.append(f"{u['sqft']}sqft")
    details.append(f"${u.get('price')}/mo")
    text = f"{property_name} {u.get('unitNumber')}: {', '.join(details)}"
    url = listing_page_url(property_name)
    return f"{text} {url}" if url else text


def email_subject(u):
    property_name = (u.get("property") or {}).get("name", "Apartment")
    return f"New listing: {property_name} {u.get('unitNumber')}"


def deliverable(sub):
    """Email subscribers always; text (carrier gateway) rows only when the owner
    flagged them sms_allowed -- see supabase/email_alerts.sql."""
    return sub.get("carrier") == "Email" or bool(sub.get("sms_allowed"))


def alert_subject(sub, u):
    return email_subject(u) if sub.get("carrier") == "Email" else ""


def threshold_bed_key(bedrooms):
    # "0" = studio, "3" covers 3+ bedrooms (matches the docs/index.html signup form).
    if bedrooms is None:
        return None
    return str(min(int(bedrooms), 3))


def notify_subscribers_per_threshold(config, units):
    if not config.get("supabase_url") or not config.get("supabase_service_key"):
        return

    try:
        with timed("notify.load_subscribers"):
            subscribers = supabase_request(
                config, "GET",
                "/rest/v1/subscribers?select=id,gateway_email,thresholds,carrier,sms_allowed&active=eq.true",
            ) or []
    except Exception as e:
        logging.error("fetching subscribers failed: %s", e)
        return

    # A subscriber with no thresholds set hasn't configured any bed count yet --
    # nothing to alert them on.
    subscribers = [s for s in subscribers if s.get("thresholds") and deliverable(s)]
    if not subscribers:
        return

    subscriber_ids = ",".join(s["id"] for s in subscribers)
    try:
        with timed("notify.load_already_sent"):
            existing = supabase_request(
                config, "GET",
                f"/rest/v1/subscriber_notifications?select=subscriber_id,unit_id&subscriber_id=in.({subscriber_ids})",
            ) or []
    except Exception as e:
        logging.error("fetching subscriber_notifications failed: %s", e)
        return
    already_notified = {(r["subscriber_id"], r["unit_id"]) for r in existing}

    # One SMTP connection for the whole run, opened lazily on the first send
    # and reopened if Gmail drops it. Successful sends are recorded in a single
    # batched write at the end (in `finally`, so a crash mid-loop still records
    # what already went out and the next run doesn't re-text it).
    server = None
    sent_pairs = []
    send_times = []
    loop_t0 = time.perf_counter()
    try:
        for u in units:
            price = u.get("price")
            bed_key = threshold_bed_key(u.get("bedrooms"))
            if price is None or bed_key is None:
                continue
            unit_id = u["unitSpk"]

            for s in subscribers:
                threshold = s["thresholds"].get(bed_key)
                if threshold is None or price >= threshold:
                    continue
                if (s["id"], unit_id) in already_notified:
                    continue
                body = format_sms(u)
                send_t0 = time.perf_counter()
                try:
                    if server is None:
                        server = open_smtp(config)
                    try:
                        send_sms(config, body, recipients=[s["gateway_email"]], server=server, subject=alert_subject(s, u))
                    except smtplib.SMTPServerDisconnected:
                        server = open_smtp(config)
                        send_sms(config, body, recipients=[s["gateway_email"]], server=server, subject=alert_subject(s, u))
                except Exception as e:
                    logging.error(
                        "sms send failed for subscriber %s, unit %s: %s", s["id"], unit_id, e
                    )
                    continue
                send_times.append(time.perf_counter() - send_t0)
                already_notified.add((s["id"], unit_id))
                sent_pairs.append({"subscriber_id": s["id"], "unit_id": unit_id})
    finally:
        # Per-text latency includes the one-time SMTP connect+login on the first send.
        logging.info(
            "timing notify.match_and_send=%.2fs sends=%d send_avg=%.2fs send_max=%.2fs",
            time.perf_counter() - loop_t0, len(send_times),
            sum(send_times) / len(send_times) if send_times else 0.0,
            max(send_times) if send_times else 0.0,
        )
        if server is not None:
            try:
                server.quit()
            except Exception:
                pass
        if sent_pairs:
            try:
                with timed("notify.record_sent"):
                    supabase_request(
                        config, "POST", "/rest/v1/subscriber_notifications?on_conflict=subscriber_id,unit_id",
                        body=sent_pairs,
                        extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
                    )
            except Exception as e:
                logging.error("recording %d subscriber_notifications failed: %s", len(sent_pairs), e)
            logging.info("sent %d per-threshold subscriber notification(s)", len(sent_pairs))


# The Stuy Town feed alone normally returns ~230-240 units; combined with
# DWTN Brooklyn and LeFrak City the merged list is normally a bit more. If a run comes
# back with suspiciously few (e.g. the main feed failed and only the small
# scraped sites came through), treat it as a likely transient/partial
# response rather than trusting it enough to count misses against everything
# absent. Per-source scrape failures are additionally guarded against in
# sync_to_supabase via failed_sources, regardless of this floor.
MIN_EXPECTED_UNITS_FOR_DELISTING = 150

# A unit has to be missing from this many *consecutive* fetches before it's
# actually marked delisted. Observed in practice: the upstream feed
# occasionally omits a unit for a single run (transient/flaky response) even
# though it's still genuinely listed -- delisting on the first miss caused a
# real unit to incorrectly disappear from the site. This grace period filters
# that out while still delisting units that are actually gone.
MISS_THRESHOLD = 2


def sync_to_supabase(config, units, failed_sources=frozenset()):
    if not config.get("supabase_url") or not config.get("supabase_service_key"):
        return

    try:
        rows = [unit_to_row(u) for u in units]
        with timed("sync.upsert_listings"):
            supabase_request(
                config, "POST", "/rest/v1/listings", body=rows,
                extra_headers={"Prefer": "resolution=merge-duplicates,return=minimal"},
            )

        newly_delisted = 0
        if len(units) >= MIN_EXPECTED_UNITS_FOR_DELISTING:
            current_ids = {r["id"] for r in rows}
            with timed("sync.load_active"):
                active_rows = supabase_request(
                    config, "GET", "/rest/v1/listings?select=id,missed_count&active=eq.true"
                ) or []
            missing_rows = [r for r in active_rows if r["id"] not in current_ids]

            # A source that failed to fetch this run contributes zero rows,
            # which would otherwise make every one of its previously-active
            # units look "missing" and start counting toward delisting --
            # exclude them so a scrape failure can't falsely delist a whole
            # building. (The Stuy Town feed doesn't need this: its own units
            # have no prefix, and MIN_EXPECTED_UNITS_FOR_DELISTING already
            # skips this whole block if it fails to return its ~230+ units.)
            for source in failed_sources:
                prefix = SCRAPED_SOURCE_PREFIXES.get(source)
                if prefix:
                    missing_rows = [r for r in missing_rows if not r["id"].startswith(prefix)]

            with timed("sync.delisting_patches"):
                for r in missing_rows:
                    new_missed = (r.get("missed_count") or 0) + 1
                    body = {"missed_count": new_missed}
                    if new_missed >= MISS_THRESHOLD:
                        body["active"] = False
                        newly_delisted += 1
                    supabase_request(
                        config, "PATCH", f"/rest/v1/listings?id=eq.{urllib.parse.quote(str(r['id']), safe='')}",
                        body=body, extra_headers={"Prefer": "return=minimal"},
                    )
        else:
            logging.warning(
                "fetch returned only %d units (below sanity floor of %d) -- skipping delisting checks this run",
                len(units), MIN_EXPECTED_UNITS_FOR_DELISTING,
            )

        logging.info(
            "supabase sync: %d rows upserted, %d newly marked delisted",
            len(rows), newly_delisted,
        )
    except Exception as e:
        logging.error("supabase sync failed: %s", e)


def fetch_all_units():
    """Fetch every source concurrently. Returns (units, failed_sources, n_sources).

    Results are merged in the fixed order below so unit ordering is stable.
    """
    fetchers = [
        ("stuytown", lambda: fetch_units().get("unitModels", [])),
        ("dwtnbk", fetch_dwtnbk_units),
        ("lefrak", fetch_lefrak_units),
        ("rose", fetch_rose_units),
    ]

    def timed_fetch(name, fn):
        with timed(f"fetch.{name}"):
            return fn()

    failed_sources = set()
    units = []
    with timed("fetch.total"), ThreadPoolExecutor(max_workers=len(fetchers)) as pool:
        futures = [(name, pool.submit(timed_fetch, name, fn)) for name, fn in fetchers]
        for name, fut in futures:
            try:
                units += fut.result()
            except Exception as e:
                logging.error("%s fetch failed: %s", name, e)
                failed_sources.add(name)
    return units, failed_sources, len(fetchers)


TEST_SMS_COUNT = 3


def mask_phone(phone):
    # Actions logs on this public repo are readable by anyone: last 4 digits only.
    return "***-***-" + phone[-4:]


def mask_email(email):
    local, _, domain = email.partition("@")
    return (local[:1] + "***@" + domain) if domain else "***"


def send_test_alerts(config, recipient):
    """Send a few "TEST:" alerts to one existing subscriber, built from current
    listings, through the same SMTP path as real alerts.

    `recipient` is a subscriber's email address or (for a text row) their
    10-digit phone number. Used from the workflow's manual `test_recipient`
    input. Writes nothing: no subscriber_notifications rows, no listings sync,
    so real alerts are unaffected. Only sends to rows already in `subscribers`
    that real alerts would go to.
    """
    recipient = recipient.strip()
    if re.fullmatch(r"\d{10}", recipient):
        masked = mask_phone(recipient)
        query = f"phone_number=eq.{recipient}"
    elif re.fullmatch(r"[^@\s]+@[^@\s]+\.[^@\s]+", recipient):
        recipient = recipient.lower()
        masked = mask_email(recipient)
        query = f"gateway_email=eq.{urllib.parse.quote(recipient, safe='@')}"
    else:
        logging.error("test alerts: recipient must be a 10-digit phone or an email address")
        return 0
    if not config.get("supabase_url") or not config.get("supabase_service_key"):
        logging.error("test alerts: Supabase is not configured")
        return 0
    rows = supabase_request(
        config, "GET",
        f"/rest/v1/subscribers?select=gateway_email,thresholds,active,carrier,sms_allowed&{query}",
    ) or []
    rows = [r for r in rows if deliverable(r)]
    if not rows:
        logging.error("test alerts: no subscriber %s that alerts are sent to", masked)
        return 0
    sub = rows[0]
    if not sub.get("active"):
        logging.warning("test alerts: subscriber %s is inactive; sending the test anyway", masked)

    units, failed_sources, _ = fetch_all_units()
    priced = [u for u in units if u.get("price") is not None]
    if not priced:
        logging.error("test alerts: no listings available to build a test from")
        return 0
    thresholds = sub.get("thresholds") or {}

    def qualifies(u):
        key = threshold_bed_key(u.get("bedrooms"))
        limit = thresholds.get(key) if key is not None else None
        return limit is not None and u["price"] < limit

    # Prefer listings this subscriber would really be alerted about; fall back
    # to the cheapest overall so the test still runs if nothing qualifies today.
    picks = sorted((u for u in priced if qualifies(u)), key=lambda u: u["price"])[:TEST_SMS_COUNT]
    if not picks:
        logging.info("test alerts: nothing under this subscriber's ceilings today, using cheapest listings")
        picks = sorted(priced, key=lambda u: u["price"])[:TEST_SMS_COUNT]

    sent = 0
    with timed("test.send"):
        server = open_smtp(config)
        try:
            for u in picks:
                subject = alert_subject(sub, u)
                send_sms(config, "TEST: " + format_sms(u), recipients=[sub["gateway_email"]], server=server,
                         subject=("TEST: " + subject) if subject else "")
                sent += 1
        finally:
            try:
                server.quit()
            except Exception:
                pass
    logging.info("sent %d test alert(s) to %s", sent, masked)
    return sent


def main():
    # TEST_SMS_PHONE is the input's old name, still honored.
    test_recipient = (os.environ.get("TEST_RECIPIENT") or os.environ.get("TEST_SMS_PHONE") or "").strip()
    if test_recipient:
        send_test_alerts(load_config(), test_recipient)
        return

    now_local = datetime.now(LOCAL_TZ)
    force_run = os.environ.get("FORCE_RUN", "").lower() == "true"
    if not force_run and not (ACTIVE_START_HOUR <= now_local.hour < ACTIVE_END_HOUR):
        logging.info("outside active window (%s local), skipping", now_local.strftime("%H:%M %Z"))
        return

    # Small startup jitter so runs aren't all on the exact same second; kept
    # short because this delay sits directly in front of every notification.
    run_t0 = time.perf_counter()
    jitter = random.uniform(0, float(os.environ.get("JITTER_MAX_SECONDS", "5")))
    time.sleep(jitter)
    logging.info("timing jitter=%.2fs", jitter)

    config = load_config()

    units, failed_sources, n_sources = fetch_all_units()
    if len(failed_sources) == n_sources:
        logging.error("all sources failed, nothing to do this run")
        return

    # Notify first: it only needs the fetched units, and the Supabase sync
    # (including per-unit delisting PATCHes) can take a while. Neither step may
    # prevent the other from running.
    try:
        with timed("notify.total"):
            notify_subscribers_per_threshold(config, units)
    except Exception as e:
        logging.error("notify failed: %s", e)
    with timed("sync.total"):
        sync_to_supabase(config, units, failed_sources=failed_sources)

    logging.info("timing run_total=%.2fs", time.perf_counter() - run_t0)
    logging.info("run complete: %d total units", len(units))


if __name__ == "__main__":
    main()
