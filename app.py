"""
Web UI for the HVAC company scraper.

Flow:
  1. Pick a Product Area (industry) from the dropdown.
  2. Click "Find Companies" - lists every company name + profile URL for
     that industry (United States only) as they're discovered.
  3. Once listing is done, it automatically announces that it's starting
     to scrape, then visits each company's profile page and fills in
     phone number, website, address, and email live in the table.
  4. Each company is then looked up on Serper (Google Maps) to check
     whether it's still open, and to get its website, phone, and
     opening hours per Google.
  5. Each company's website is then rated for design quality (closed
     businesses are skipped).
  6. Results are appended to a Google Sheet tab named after the Product
     Area (created if it doesn't exist yet).
  7. Each company is then pushed into GoHighLevel as a contact tagged
     "new-lead".

Country is always locked to United States of America.

Run:
    python app.py
Then open http://127.0.0.1:5050
"""

import json
import logging
import os
import platform
import random
import re
import resource
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
import undetected_chromedriver as uc
from bs4 import BeautifulSoup
from dotenv import load_dotenv
from flask import Flask, jsonify, render_template, request
from openai import OpenAI
from selenium.common.exceptions import NoSuchElementException, TimeoutException
from selenium.webdriver.common.by import By
from selenium.webdriver.support import expected_conditions as EC
from selenium.webdriver.support.ui import WebDriverWait

from gspread.utils import rowcol_to_a1
from sheets import get_worksheet

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

load_dotenv()

IS_RAILWAY = bool(os.environ.get("RAILWAY_ENVIRONMENT"))
IS_LINUX = platform.system() == "Linux"

app = Flask(__name__)

openai_client = OpenAI() if os.environ.get("OPENAI_API_KEY") else None

PARALLEL_WORKERS = int(os.environ.get("PARALLEL_WORKERS", "1"))

# (slug, label) pairs - slug is the exact `product_area` value HVACinformed.com expects
INDUSTRIES = [
    ("air-conditioning", "Air Conditioning"),
    ("filtration", "Air Filtration"),
    ("air-handling", "Air Handling"),
    ("alarms-detectors", "Alarms/Detectors"),
    ("analyzers", "Analyzers"),
    ("anti-frost-chemicals", "Anti-Frost Chemicals"),
    ("bearings", "Bearings"),
    ("belts", "Belts"),
    ("blowers", "Blowers"),
    ("boilers", "Boilers"),
    ("brakes", "Brakes"),
    ("building-automation-systems", "Building Automation Systems"),
    ("castings", "Castings"),
    ("central-heating", "Central Heating"),
    ("chillers", "Chillers"),
    ("coatings", "Coatings"),
    ("compressors", "Compressors"),
    ("condensing-units", "Condensing Units"),
    ("dehumidifiers", "Dehumidifiers"),
    ("display-cases", "Display Cases"),
    ("economizers", "Economizers"),
    ("electric-cable", "Electric Cable"),
    ("electric-furnaces", "Electric Furnaces"),
    ("erv-energy-recovery-ventilators", "ERV - Energy Recovery Ventilators"),
    ("evaporative-cooling", "Evaporative Cooling"),
    ("coils", "Evaporator Coils"),
    ("fans", "Fans"),
    ("fresh-air", "Fresh Air Ventilators"),
    ("gas-furnaces", "Gas Furnaces"),
    ("gaskets", "Gaskets"),
    ("gauges", "Gauges"),
    ("geothermal-system", "Geothermal System"),
    ("heat-exchangers", "Heat Exchangers"),
    ("humidifiers", "Humidifiers"),
    ("hvac-software", "HVAC Software"),
    ("hydronic-heating", "Hydronic Heating"),
    ("iaq-indoor-air-quality", "IAQ - Indoor Air Quality"),
    ("oil-furnaces", "Oil Furnaces"),
    ("refrigeration", "Refrigeration"),
    ("room-heating", "Room Heaters"),
    ("space-heating", "Space Heaters"),
    ("thermostats", "Thermostats"),
    ("valves", "Valves"),
    ("ventilation-products", "Ventilation Products"),
    ("ventilation-systems", "Venting Systems"),
    ("vibration-equipment", "Vibration Equipment"),
    ("video-inspection-systems", "Video Inspection Systems"),
    ("water-treatment", "Water Treatment"),
]
INDUSTRY_LABELS = dict(INDUSTRIES)

# (slug, label) pairs - slug is the exact `type` value HVACinformed.com expects
TYPES = [
    ("association-regulatory-body", "Associations/ regulatory bodies"),
    ("consultant", "Consultants"),
    ("contractor", "Contractors"),
    ("distributor", "Distributors"),
    ("installer", "Installers"),
    ("manufacturer", "Manufacturers"),
    ("reseller", "Resellers"),
    ("services", "Services"),
]
TYPE_LABELS = dict(TYPES)
TYPE_SLUG_BY_LABEL = {label.lower(): slug for slug, label in TYPES}

COUNTRY = "united-states-of-america"  # always United States - do not change
BASE_URL = "https://www.hvacinformed.com/companies.html"
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
)

EMAIL_RE = re.compile(
    r"[a-zA-Z0-9._%+-]+@[a-zA-Z0-9.-]+\.(?:com|net|org|co|io|biz|info|us|uk)\b",
    re.IGNORECASE,
)
NON_EMAIL_EXT_RE = re.compile(r"\.(png|jpg|jpeg|gif|svg|webp|css|js|ico)$", re.IGNORECASE)

SITE_LOAD_TIMEOUT = (10, 20)  # (connect, read) seconds — 30s max per site
SITE_RETRY_TIMEOUT = (15, 30)  # longer timeout for retry attempts
BATCH_SIZE = 10  # companies fully processed (scrape, Serper, rate, save) before the next batch
LISTING_LIMIT = None  # None = no limit; set a number to stop listing after that many companies

GHL_BATCH_SIZE = 10  # upsert at most this many contacts per GHL_BATCH_WINDOW_SECONDS
GHL_BATCH_WINDOW_SECONDS = 60

CSV_BASE_FIELDS = ["name", "url", "phone", "address", "website", "email"]
SERPER_FIELDS = ["website_serper", "phone_serper", "opening_hours", "permanently_closed"]
RATING_FIELDS = ["website_rating", "rating_notes"]
AUDIT_FIELDS = [
    "has_videos", "has_reviews", "website_phone", "website_email",
    "website_address", "contact_form_url", "has_cta",
    "social_links", "has_services_page",
]
TRACKING_FIELDS = ["website_audit_status", "website_audit_error", "website_last_attempt", "website_retry_count"]
SCORE_FIELDS = []
AI_FIELDS = ["ai_summary"]
GOOGLE_SHEET_ID = os.environ.get("GOOGLE_SHEET_ID", "1bXLjWYtwcSGPbXgKJO6KpVX33grrwjtNiuVeUzSUIs4")

SERPER_URL = "https://google.serper.dev/maps"
SERPER_API_KEY = os.environ.get("SERPER_API_KEY", "")
SERPER_REQUEST_DELAY = 60.0 / 50  # 50 requests per minute

OPENAI_MODEL = "gpt-4o-mini"  # cheapest general chat model

GHL_API_BASE = "https://services.leadconnectorhq.com"
GHL_API_VERSION = "2021-07-28"
GHL_PIT = os.environ.get("GHL_PIT")
GHL_LOCATION_ID = os.environ.get("GHL_LOCATION_ID")
GHL_NEW_LEAD_TAG = "scraped-lead"

GHL_LEAD_ASSOCIATION_FIELD_ID = "eBaHUXCJqp1NqaVUS5bw"

GHL_CUSTOM_FIELD_IDS = {
    "name": "9UYkjGQPQJHzP7nxHEul",
    "phone_serper": "AxjDRWeV7Dqc0SJjEFHc",
    "opening_hours": "EioK6TFgEYP1n9d8L5B8",
    "website_rating": "Ymq702qG6cTasjpDtW3X",
    "rating_notes": "OobqjWnmxMGreLxSd5SZ",
    "permanently_closed": "ucIA60MjztPWb5YLRc2a",
}

BOOKING_KEYWORDS = [
    "book now", "book an appointment", "book appointment", "schedule service",
    "schedule now", "schedule an appointment", "request an appointment",
    "request service", "book online", "get a quote", "free estimate",
    "calendly.com", "acuityscheduling.com", "squareup.com/appointments",
    "housecallpro.com", "servicetitan.com", "bookingkoala.com",
]
CURRENT_YEAR = time.localtime().tm_year
OLD_COPYRIGHT_RE = re.compile(r"(?:©|copyright|&copy;)\s*(?:\d{4}\s*[-–]\s*)?(\d{4})", re.IGNORECASE)

VIDEO_PATTERNS = [
    re.compile(r"youtube\.com/embed", re.IGNORECASE),
    re.compile(r"youtube\.com/watch", re.IGNORECASE),
    re.compile(r"youtu\.be/", re.IGNORECASE),
    re.compile(r"vimeo\.com/", re.IGNORECASE),
    re.compile(r"wistia\.(com|net)/", re.IGNORECASE),
    re.compile(r"vidyard\.com/", re.IGNORECASE),
    re.compile(r"loom\.com/", re.IGNORECASE),
    re.compile(r"<video[\s>]", re.IGNORECASE),
]

REVIEW_KEYWORDS = [
    "testimonial", "review", "what our customers say", "what clients say",
    "client feedback", "customer feedback", "customer stories",
]
REVIEW_SCHEMA_RE = re.compile(
    r'"@type"\s*:\s*"(Review|AggregateRating)"', re.IGNORECASE
)
REVIEW_WIDGET_PATTERNS = [
    re.compile(r"trustpilot\.com/", re.IGNORECASE),
    re.compile(r"birdeye\.com/", re.IGNORECASE),
    re.compile(r"podium\.com/", re.IGNORECASE),
    re.compile(r"google\.com/maps/embed", re.IGNORECASE),
    re.compile(r"elfsight\.com/", re.IGNORECASE),
]

CONTACT_FORM_KEYWORDS = [
    "contact us", "contact form", "get in touch", "send us a message",
    "request a callback", "reach out",
]
PHONE_RE = re.compile(r"\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}")

CTA_KEYWORDS = [
    "call now", "call us today", "get started", "request a quote",
    "free quote", "free consultation", "free estimate", "contact us today",
    "get in touch", "schedule now", "book now", "call today",
]

SOCIAL_PATTERNS = {
    "facebook": re.compile(r"facebook\.com/(?!sharer)", re.IGNORECASE),
    "instagram": re.compile(r"instagram\.com/", re.IGNORECASE),
    "twitter": re.compile(r"(twitter\.com/|x\.com/)", re.IGNORECASE),
    "linkedin": re.compile(r"linkedin\.com/", re.IGNORECASE),
    "google_business": re.compile(r"(google\.com/maps/place|business\.google\.com)", re.IGNORECASE),
    "youtube": re.compile(r"youtube\.com/(c/|channel/|@)", re.IGNORECASE),
    "tiktok": re.compile(r"tiktok\.com/@", re.IGNORECASE),
    "nextdoor": re.compile(r"nextdoor\.com/", re.IGNORECASE),
}

SERVICES_KEYWORDS = [
    "our services", "services we offer", "what we do",
    "ac repair", "ac installation", "hvac services", "heating and cooling",
    "air conditioning repair", "furnace repair", "duct cleaning",
    "maintenance plan", "emergency service", "hvac maintenance",
]

sheet_lock = threading.Lock()
serper_lock = threading.Lock()
_last_serper_time = 0.0

_halt_requested = False

job_lock = threading.Lock()
job_state = {
    "phase": "idle",  # idle | listing | listing_done | scraping | done | error
    "industry": None,
    "industry_label": None,
    "companies": [],
    "message": "",
    "error": None,
}


def set_state(**kwargs):
    with job_lock:
        job_state.update(kwargs)


def update_company(index, **fields):
    with job_lock:
        job_state["companies"][index].update(fields)


def page_url(slug, page_num, type_slug=""):
    url = f"{BASE_URL}?product_area={slug}&country={COUNTRY}&type={type_slug}"
    if page_num > 1:
        url += f"&page={page_num}"
    return url


def read_result_count(driver):
    """Parse the '(972 found)' counter from the listing page heading."""
    try:
        text = driver.find_element(By.CSS_SELECTOR, "span.prod-counter").text
        match = re.search(r"([\d,]+)\s*found", text)
        return int(match.group(1).replace(",", "")) if match else None
    except NoSuchElementException:
        return None


def random_sleep(lo, hi):
    time.sleep(random.uniform(lo, hi))


REGION_WORDS = {
    "usa", "global", "north america", "south america", "europe", "asia", "africa",
    "canada", "uk", "australia", "middle east", "oceania", "worldwide",
}


def parse_card_tags(card):
    """A listing card shows tags as [type, product area(s)..., region].
    Returns (type_slug, [product_area_slugs]); the region tag is dropped.
    Uses textContent: Selenium's .text is empty for cards that aren't visible."""
    spans = [
        (sp.get_attribute("textContent") or "").strip()
        for sp in card.find_elements(By.CSS_SELECTOR, ".companies-links.text-uppercase span")
    ]
    spans = [t for t in spans if t]
    if not spans:
        return "", []
    type_label, rest = spans[0], spans[1:]
    if rest and (len(spans) >= 3 or rest[-1].lower() in REGION_WORDS):
        rest = rest[:-1]  # last tag is the region (USA, Global, ...)
    type_slug = TYPE_SLUG_BY_LABEL.get(type_label.lower()) or re.sub(r"[^a-z0-9]+", "-", type_label.lower()).strip("-")
    areas = [re.sub(r"[^a-z0-9]+", "-", a.lower()).strip("-") for a in rest]
    return type_slug, areas


def extract_companies_from_driver(driver):
    results = []
    seen_local = set()
    icons = driver.find_elements(By.CSS_SELECTOR, "a.contact_company")
    for icon in icons:
        try:
            name = icon.get_attribute("data-companyname")
            if not name:
                continue
            card = None
            for xp in [
                "./ancestor::div[contains(@class,'white-bg') and contains(@class,'border')][1]",
                "./ancestor::div[contains(@class,'row')][1]",
            ]:
                try:
                    card = icon.find_element(By.XPATH, xp)
                    break
                except NoSuchElementException:
                    continue
            if card is None:
                continue
            url = None
            for a in card.find_elements(By.TAG_NAME, "a"):
                href = a.get_attribute("href")
                if href and "/companies/" in href and "/directory.html" not in href:
                    url = href
                    break
            if not url or url in seen_local:
                continue
            seen_local.add(url)
            type_text, areas = parse_card_tags(card)
            results.append({"name": name.strip(), "url": url, "type": type_text, "product_areas": areas})
        except Exception:
            continue
    return results


def extract_details_from_html(html):
    soup = BeautifulSoup(html, "html.parser")
    details = {"phone": "", "address": "", "website": "", "email": ""}

    area = soup.select_one(".address-area")
    if area:
        addr_el = area.select_one("li.address-icon")
        if addr_el:
            details["address"] = addr_el.get_text(strip=True)
        phone_el = area.select_one("li.contact-icon")
        if phone_el:
            details["phone"] = phone_el.get_text(strip=True)
        web_el = area.select_one("li.web-icon a")
        if web_el:
            details["website"] = web_el.get("href") or web_el.get_text(strip=True)

    mailto = soup.select_one("a[href^='mailto:']")
    if mailto:
        details["email"] = mailto["href"].replace("mailto:", "").strip()
    else:
        for match in EMAIL_RE.finditer(html):
            candidate = match.group(0)
            if NON_EMAIL_EXT_RE.search(candidate):
                continue
            details["email"] = candidate
            break

    return details


def lookup_business_on_serper(name):
    last_error = None
    for attempt in range(2):
        try:
            response = requests.post(
                SERPER_URL,
                headers={
                    "X-API-KEY": SERPER_API_KEY,
                    "Content-Type": "application/json",
                },
                json={"q": name},
                timeout=10,
            )
            response.raise_for_status()
            return response.json()
        except requests.exceptions.RequestException as exc:
            last_error = exc
            time.sleep(1)
    raise last_error


def _serper_throttle():
    global _last_serper_time
    with serper_lock:
        now = time.monotonic()
        wait = SERPER_REQUEST_DELAY - (now - _last_serper_time)
        if wait > 0:
            time.sleep(wait)
        _last_serper_time = time.monotonic()


GENERIC_WORDS = {
    "heating", "cooling", "air", "conditioning", "ac", "hvac", "heat", "pump",
    "pumps", "plumbing", "service", "services", "refrigeration", "and", "the",
    "of", "inc", "llc", "corp", "co", "company", "ltd",
}
TOLL_FREE_PREFIXES = {"800", "833", "844", "855", "866", "877", "888"}
US_STATES = dict(zip(
    """alabama alaska arizona arkansas california colorado connecticut delaware florida georgia
    hawaii idaho illinois indiana iowa kansas kentucky louisiana maine maryland massachusetts
    michigan minnesota mississippi missouri montana nebraska nevada new_hampshire new_jersey
    new_mexico new_york north_carolina north_dakota ohio oklahoma oregon pennsylvania
    rhode_island south_carolina south_dakota tennessee texas utah vermont virginia washington
    west_virginia wisconsin wyoming""".replace("_", "~").split(),
    """AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ
    NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY""".split(),
))


def _phone_key(value):
    return re.sub(r"\D", "", value or "")[-10:]


def _city_state(address):
    parts = [p.strip() for p in (address or "").split(",")]
    for i, part in enumerate(parts):
        if i and part.lower().replace(" ", "~") in US_STATES:
            return parts[i - 1], part
    return "", ""


def _same_name(name, title):
    words = re.sub(r"[^a-z0-9 ]", "", name.lower()).split()
    distinctive = [w for w in words if w not in GENERIC_WORDS] or words
    squashed = re.sub(r"[^a-z0-9]", "", (title or "").lower())
    return all(w in squashed for w in distinctive)


def _pick_place(company, places):
    phone = _phone_key(company.get("phone"))
    for place in places:
        if len(phone) == 10 and _phone_key(place.get("phoneNumber")) == phone:
            return place
    _, state = _city_state(company.get("address"))
    code = US_STATES.get(state.lower().replace(" ", "~"), "")
    for place in places:
        if not _same_name(company["name"], place.get("title")):
            continue
        address = place.get("address") or ""
        in_state = code and (re.search(rf"\b{code}\b", address) or state.lower() in address.lower())
        if in_state or _phone_key(company.get("phone"))[:3] in TOLL_FREE_PREFIXES:
            return place
    return None


def enrich_with_serper(company):
    """Look up a company on Serper, verifying by phone or name+state."""
    not_found = {f: "not found" for f in SERPER_FIELDS}
    error_result = {f: "error" for f in SERPER_FIELDS}

    city, state = _city_state(company.get("address"))
    queries = [" ".join(x for x in (company["name"], city, state) if x), company["name"]]

    for query in dict.fromkeys(queries):
        _serper_throttle()
        try:
            result = lookup_business_on_serper(query)
        except requests.exceptions.RequestException:
            return error_result

        place = _pick_place(company, result.get("places", []))
        if place:
            hours = place.get("openingHours")
            return {
                "website_serper": place.get("website") or "not listed",
                "phone_serper": place.get("phoneNumber") or "not listed",
                "opening_hours": json.dumps(hours) if hours else "not listed",
                "permanently_closed": "yes" if place.get("permanentlyClosed") else "no",
            }
    return not_found


def audit_site(html):
    """Scan HTML for videos, reviews, contact info, CTAs, social links, services."""
    html_lower = html.lower()
    soup = BeautifulSoup(html, "html.parser")
    findings = {}

    # Videos
    video_found = any(p.search(html) for p in VIDEO_PATTERNS)
    findings["has_videos"] = "yes" if video_found else "no"

    # Reviews / testimonials
    has_review_keywords = any(kw in html_lower for kw in REVIEW_KEYWORDS)
    has_review_schema = bool(REVIEW_SCHEMA_RE.search(html))
    has_review_widget = any(p.search(html) for p in REVIEW_WIDGET_PATTERNS)
    if has_review_keywords or has_review_schema or has_review_widget:
        parts = []
        if has_review_keywords:
            parts.append("testimonial section")
        if has_review_schema:
            parts.append("schema markup")
        if has_review_widget:
            parts.append("review widget")
        findings["has_reviews"] = "yes: " + ", ".join(parts)
    else:
        findings["has_reviews"] = "no"

    # Website phone numbers
    phones = list(set(PHONE_RE.findall(html)))
    findings["website_phone"] = ", ".join(phones[:3]) if phones else ""

    # Website emails
    raw_emails = list(set(EMAIL_RE.findall(html)))
    emails = [e for e in raw_emails if not NON_EMAIL_EXT_RE.search(e)]
    findings["website_email"] = ", ".join(emails[:3]) if emails else ""

    # Website address
    addr_match = re.search(
        r"\d+\s+[\w\s]+(?:street|st|avenue|ave|road|rd|boulevard|blvd|drive|dr|lane|ln|way|court|ct|circle|cir|place|pl)\b[^<]{0,60}",
        html, re.IGNORECASE,
    )
    findings["website_address"] = addr_match.group(0).strip() if addr_match else ""

    # Contact form URL
    contact_form_url = ""
    if "<form" in html_lower and any(kw in html_lower for kw in CONTACT_FORM_KEYWORDS):
        for form_tag in soup.find_all("form"):
            action = (form_tag.get("action") or "").strip()
            if action and action != "#":
                contact_form_url = action
                break
        if not contact_form_url:
            contact_form_url = "yes (embedded form)"
    findings["contact_form_url"] = contact_form_url

    # CTAs
    cta_found = [kw for kw in CTA_KEYWORDS if kw in html_lower]
    findings["has_cta"] = "yes" if cta_found else "no"

    # Social media links — extract actual URLs
    social_urls = []
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        for name, pattern in SOCIAL_PATTERNS.items():
            if pattern.search(href):
                social_urls.append(href.strip())
                break
    findings["social_links"] = ", ".join(list(dict.fromkeys(social_urls))[:6]) if social_urls else ""

    # Services page
    services_found = any(kw in html_lower for kw in SERVICES_KEYWORDS)
    findings["has_services_page"] = "yes" if services_found else "no"

    return findings


def normalize_url(url):
    """Strip UTM params and ensure a scheme."""
    if not url:
        return url
    from urllib.parse import urlparse, urlunparse, parse_qs, urlencode
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    parsed = urlparse(url)
    params = parse_qs(parsed.query, keep_blank_values=False)
    clean_params = {k: v for k, v in params.items() if not k.startswith("utm_")}
    clean_query = urlencode(clean_params, doselist=True) if clean_params else ""
    return urlunparse(parsed._replace(query=clean_query))


def _url_variations(url):
    """Return alternate URL forms to try: http↔https, with/without www."""
    from urllib.parse import urlparse, urlunparse
    parsed = urlparse(url)
    variations = []
    if parsed.scheme == "https":
        variations.append(urlunparse(parsed._replace(scheme="http")))
    else:
        variations.append(urlunparse(parsed._replace(scheme="https")))
    host = parsed.hostname or ""
    if host.startswith("www."):
        variations.append(urlunparse(parsed._replace(netloc=parsed.netloc.replace("www.", "", 1))))
    elif not host.startswith("www."):
        variations.append(urlunparse(parsed._replace(netloc="www." + parsed.netloc)))
    return variations


def _classify_error(exc):
    """Classify a request exception into an error type."""
    exc_str = str(exc).lower()
    exc_type = type(exc).__name__.lower()
    if "timeout" in exc_str or "timed out" in exc_str:
        return "TIMEOUT"
    if "name or service not known" in exc_str or "nodename nor servname" in exc_str or "getaddrinfo" in exc_str:
        return "DNS_ERROR"
    if "ssl" in exc_type or "ssl" in exc_str or "certificate" in exc_str:
        return "SSL_ERROR"
    if "connectionrefused" in exc_type or "connection refused" in exc_str:
        return "UNREACHABLE"
    if "connectionreset" in exc_type or "connection reset" in exc_str:
        return "UNREACHABLE"
    if hasattr(exc, "response") and exc.response is not None:
        code = exc.response.status_code
        if code in (401, 403, 429):
            return "BLOCKED"
        return "HTTP_ERROR"
    return "OTHER_ERROR"


_fallback_driver = None
_fallback_uses = 0


def _get_fallback_driver():
    """Get or create a headless Chrome for website fallback loading."""
    global _fallback_driver, _fallback_uses
    if _fallback_driver is not None and _fallback_uses >= 50:
        try:
            _fallback_driver.quit()
        except Exception:
            pass
        _fallback_driver = None
        _fallback_uses = 0
    if _fallback_driver is None:
        options = uc.ChromeOptions()
        options.add_argument(f"--user-agent={USER_AGENT}")
        options.add_argument("--headless=new")
        options.add_argument("--no-sandbox")
        options.add_argument("--disable-dev-shm-usage")
        options.add_argument("--disable-gpu")
        options.add_argument("--disable-extensions")
        options.add_argument("--disable-background-networking")
        options.add_argument("--disable-default-apps")
        options.add_argument("--disable-sync")
        options.add_argument("--disable-translate")
        options.add_argument("--mute-audio")
        options.add_argument("--no-first-run")
        options.add_argument("--disable-software-rasterizer")
        if not IS_LINUX:
            options.add_argument("--window-size=1366,900")
        _fallback_driver = uc.Chrome(options=options)
        _fallback_uses = 0
    return _fallback_driver


def _quit_fallback_driver():
    global _fallback_driver, _fallback_uses
    if _fallback_driver is not None:
        try:
            _fallback_driver.quit()
        except Exception:
            pass
        _fallback_driver = None
        _fallback_uses = 0


def load_website(url):
    """Load a website with retries, URL variations, and Chrome fallback.

    Returns (html, elapsed, final_url, error_type).
    html is the page source or empty string on failure.
    error_type is None on success, or a classification string on failure.
    """
    global _fallback_uses
    url = normalize_url(url)
    last_exc = None

    # Attempt 1: requests with normal timeout
    try:
        start = time.monotonic()
        resp = requests.get(url, timeout=SITE_LOAD_TIMEOUT, headers={"User-Agent": USER_AGENT}, allow_redirects=True)
        elapsed = time.monotonic() - start
        resp.raise_for_status()
        return resp.text, elapsed, resp.url, None
    except requests.exceptions.RequestException as exc:
        last_exc = exc
        logging.debug("load_website attempt 1 failed for %s: %s", url, exc)

    time.sleep(2)

    # Attempt 2: requests with longer timeout
    try:
        start = time.monotonic()
        resp = requests.get(url, timeout=SITE_RETRY_TIMEOUT, headers={"User-Agent": USER_AGENT}, allow_redirects=True)
        elapsed = time.monotonic() - start
        resp.raise_for_status()
        return resp.text, elapsed, resp.url, None
    except requests.exceptions.RequestException as exc:
        last_exc = exc
        logging.debug("load_website attempt 2 failed for %s: %s", url, exc)

    # Attempt 3: try URL variations
    for variation in _url_variations(url):
        try:
            start = time.monotonic()
            resp = requests.get(variation, timeout=SITE_RETRY_TIMEOUT, headers={"User-Agent": USER_AGENT}, allow_redirects=True)
            elapsed = time.monotonic() - start
            resp.raise_for_status()
            return resp.text, elapsed, resp.url, None
        except requests.exceptions.RequestException as exc:
            last_exc = exc
            logging.debug("load_website variation %s failed: %s", variation, exc)

    # Attempt 4: headless Chrome fallback
    try:
        driver = _get_fallback_driver()
        driver.set_page_load_timeout(25)
        start = time.monotonic()
        driver.get(url)
        elapsed = time.monotonic() - start
        _fallback_uses += 1
        html = driver.page_source
        if html and len(html) > 200:
            return html, elapsed, driver.current_url, None
    except Exception as exc:
        last_exc = exc
        logging.debug("load_website Chrome fallback failed for %s: %s", url, exc)

    error_type = _classify_error(last_exc) if last_exc else "OTHER_ERROR"
    return "", 0.0, url, error_type


def rate_site(url):
    """Quick heuristic design rating (1-5) based on speed, HTTPS, mobile
    viewport, old copyright year, Flash/frameset use, and booking links."""
    html, elapsed, final_url, error_type = load_website(url)
    if not html:
        err = error_type or "UNKNOWN"
        return "NOT AUDITED", f"{err}: could not load site", "", error_type

    html_lower = html.lower()
    notes = []
    score = 5

    if elapsed > 30:
        score -= 2
        notes.append(f"slow ({elapsed:.1f}s)")
    elif elapsed > 20:
        score -= 1
        notes.append(f"sluggish ({elapsed:.1f}s)")
    else:
        notes.append(f"fast ({elapsed:.1f}s)")

    if not final_url.startswith("https://"):
        score -= 1
        notes.append("no https")

    if "viewport" not in html_lower:
        score -= 1
        notes.append("no mobile viewport")
    else:
        notes.append("responsive meta present")

    if "<frameset" in html_lower or "<frame " in html_lower:
        score -= 2
        notes.append("uses framesets (very outdated)")

    match = OLD_COPYRIGHT_RE.search(html)
    if match:
        year = int(match.group(1))
        if CURRENT_YEAR - year >= 5:
            score -= 1
            notes.append(f"stale copyright ({year})")

    if "application/x-shockwave-flash" in html_lower or ".swf" in html_lower:
        score -= 2
        notes.append("uses Flash")

    if any(keyword in html_lower for keyword in BOOKING_KEYWORDS):
        notes.append("has booking link")
    else:
        score -= 1
        notes.append("no booking link found")

    score = max(1, min(5, score))
    return str(score), "; ".join(notes), html, None


OLD_HTML_TAG_RE = re.compile(r"<(font|center|marquee|blink)\b", re.IGNORECASE)
OLD_JQUERY_RE = re.compile(r"jquery[-.\w/]*?[-/.](1|2)\.\d+(?:\.\d+)?", re.IGNORECASE)


def outdated_signals(html, notes):
    """Return (strong, weak) lists of reasons the site looks outdated."""
    html_lower = html.lower()
    strong, weak = [], []
    if "no mobile viewport" in notes:
        strong.append("no mobile layout")
    if "framesets" in notes:
        strong.append("uses framesets")
    if "Flash" in notes:
        strong.append("uses Flash")
    if OLD_HTML_TAG_RE.search(html):
        strong.append("old HTML tags (font/center/marquee)")
    if html_lower.count("<table") >= 5 and html_lower.count("<div") < 10:
        strong.append("table-based layout")
    if "stale copyright" in notes:
        weak.append(re.search(r"stale copyright \(\d+\)", notes).group(0))
    if OLD_JQUERY_RE.search(html):
        weak.append("old jQuery version")
    if "no https" in notes:
        weak.append("no https")
    if "slow (" in notes:
        weak.append("very slow to load")
    return strong, weak


def summarize_site(name, html, notes="", audit=None):
    """Generate a one-line plain text audit summary."""
    if openai_client is None or not html:
        return {"ai_summary": ""}
    strong, weak = outdated_signals(html, notes)
    soup = BeautifulSoup(html, "html.parser")
    for tag in soup(["script", "style"]):
        tag.decompose()
    text = soup.get_text(" ", strip=True)[:4000]
    if not text:
        return {"ai_summary": ""}
    signals = ", ".join(strong + weak) or "none"
    audit_str = json.dumps(audit) if audit else "{}"
    try:
        response = openai_client.chat.completions.create(
            model=OPENAI_MODEL,
            timeout=30,
            messages=[
                {
                    "role": "user",
                    "content": (
                        f"You are auditing an HVAC company's website for a sales team. "
                        f"Based on the page text and audit findings below, write ONE sentence: "
                        f"what the website does well and what needs improvement.\n\n"
                        f"Reply with ONLY the sentence, no JSON, no markdown, no formatting.\n"
                        f"Example: Good: Modern design with strong reviews. Improve: No online booking or social links.\n\n"
                        f"Company: {name}\n"
                        f"Technical signals: {signals}\n"
                        f"Audit findings: {audit_str}\n"
                        f"Rater notes: {notes}\n\n"
                        f"Page text:\n{text}"
                    ),
                }
            ],
            max_tokens=150,
        )
        raw = response.choices[0].message.content.strip()
        if raw.startswith("```"):
            raw = re.sub(r"^```(?:json)?\s*", "", raw)
            raw = re.sub(r"\s*```$", "", raw)
        raw = raw.strip('"').strip("'").strip()
        return {"ai_summary": raw}
    except Exception as exc:
        return {"ai_summary": f"summary error: {exc}"}


def push_contact_to_ghl(company, product_area_slug="", type_slug=""):
    tags = [GHL_NEW_LEAD_TAG]
    if product_area_slug:
        tags.append(product_area_slug)
    else:
        tags.extend(company.get("product_areas") or [])
    if type_slug:
        tags.append(type_slug)
    if company.get("email"):
        tags.append("email-found")

    payload = {
        "locationId": GHL_LOCATION_ID,
        "name": company.get("name") or "",
        "source": "HVACInformed Scraper",
        "tags": tags,
    }
    phone = company.get("phone") or company.get("phone_serper")
    if phone and phone not in ("not found", "not listed", "error"):
        payload["phone"] = phone
    if company.get("email"):
        payload["email"] = company["email"]
    website = company.get("website") or company.get("website_serper")
    if website and website not in ("not found", "not listed", "error"):
        payload["website"] = website
    if company.get("address"):
        payload["address1"] = company["address"]

    custom_fields = []
    for field_key, field_id in GHL_CUSTOM_FIELD_IDS.items():
        value = company.get(field_key)
        if value and value not in ("not found", "not listed", "error"):
            custom_fields.append({"id": field_id, "field_value": value})
    if type_slug:
        custom_fields.append(
            {"id": GHL_LEAD_ASSOCIATION_FIELD_ID, "field_value": type_slug}
        )
    if custom_fields:
        payload["customFields"] = custom_fields

    # Upsert: GHL finds an existing contact by phone/email itself and
    # updates it, or creates a new one if none matches.
    # https://marketplace.gohighlevel.com/docs/ghl/contacts/upsert-contact
    response = requests.post(
        f"{GHL_API_BASE}/contacts/upsert",
        json=payload,
        headers={
            "Authorization": f"Bearer {GHL_PIT}",
            "Version": GHL_API_VERSION,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        timeout=30,
    )
    response.raise_for_status()
    result = response.json()
    result["_is_new"] = bool(result.get("new"))
    return result



SHEET_TAB = "new changes"
SHEET_FIELDS = CSV_BASE_FIELDS + SERPER_FIELDS + RATING_FIELDS + AUDIT_FIELDS + SCORE_FIELDS + AI_FIELDS + TRACKING_FIELDS + ["product_area", "type"]
SHEET_UPDATE_FIELDS = SERPER_FIELDS + ["website", "email", "website_rating", "rating_notes"] + AUDIT_FIELDS + ["ai_summary"] + TRACKING_FIELDS


def slugify(text):
    """'Air Conditioning' -> 'air-conditioning'"""
    return re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")


def _name_key(name):
    return re.sub(r"\s+", " ", (name or "").strip().lower())


def append_companies_to_sheet(companies):
    """Write every company to the one 'All product areas' tab.

    New business name -> appended as a new row.
    Same business name already in the tab -> website_rating, rating_notes and
    ai_summary are updated in place (and any new product areas are merged in).
    Returns (added, updated).
    """
    worksheet = get_worksheet(SHEET_TAB, SHEET_FIELDS, sheet_id=GOOGLE_SHEET_ID)
    values = worksheet.get_all_values()

    # The tab may have been created without a header row, or without newer columns.
    if values and "url" not in values[0]:
        worksheet.insert_row(SHEET_FIELDS, index=1)
        values.insert(0, list(SHEET_FIELDS))
    header = list(values[0]) if values else list(SHEET_FIELDS)
    missing = [f for f in SHEET_FIELDS if f not in header]
    if missing:
        header += missing
        worksheet.update(values=[header], range_name="A1")

    col = {name: i for i, name in enumerate(header)}
    row_by_name = {}
    for r, row in enumerate(values[1:], start=2):
        key = _name_key(row[col["name"]] if len(row) > col["name"] else "")
        if key:
            row_by_name.setdefault(key, (r, row))

    new_rows, cell_updates, updated = [], [], 0
    bold_ranges = []
    seen_new = set()
    for c in companies:
        key = _name_key(c.get("name"))
        if key in row_by_name:
            r, row = row_by_name[key]
            updated += 1
            # bold = cells redone on an existing row (rating..summary, product area, type)
            if "website_rating" in col and "ai_summary" in col:
                bold_ranges.append(rowcol_to_a1(r, col["website_rating"] + 1) + ":" + rowcol_to_a1(r, col["ai_summary"] + 1))
            bold_ranges.append(rowcol_to_a1(r, col["product_area"] + 1))
            if c.get("type"):
                bold_ranges.append(rowcol_to_a1(r, col["type"] + 1))
            for field in SHEET_UPDATE_FIELDS:
                cell_updates.append({
                    "range": rowcol_to_a1(r, col[field] + 1),
                    "values": [[c.get(field, "")]],
                })
            old_areas = row[col["product_area"]] if len(row) > col["product_area"] else ""
            merged = [a.strip() for a in old_areas.split(",") if a.strip()]
            for a in (c.get("product_area") or "").split(","):
                if a.strip() and a.strip() not in merged:
                    merged.append(a.strip())
            cell_updates.append({
                "range": rowcol_to_a1(r, col["product_area"] + 1),
                "values": [[", ".join(merged)]],
            })
            if c.get("type"):
                cell_updates.append({
                    "range": rowcol_to_a1(r, col["type"] + 1),
                    "values": [[c["type"]]],
                })
        elif key not in seen_new:
            seen_new.add(key)
            new_rows.append([c.get(field, "") for field in header])

    if cell_updates:
        worksheet.batch_update(cell_updates)
        worksheet.batch_format(
            [{"range": rng, "format": {"textFormat": {"bold": True}}} for rng in bold_ranges]
        )
    if new_rows:
        worksheet.append_rows(new_rows, table_range="A1")
    return len(new_rows), updated


def _empty_audit():
    """Return a dict with all audit/score fields set to empty strings."""
    return {f: "" for f in AUDIT_FIELDS + SCORE_FIELDS + ["ai_summary"]}


def rate_company(company):
    """Return a dict of rating, audit, tracking and score fields for one company."""
    from datetime import datetime, timezone
    now_str = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S")
    prev_retries = int(company.get("website_retry_count") or "0")

    if company.get("permanently_closed") == "yes":
        return {
            "website_rating": "closed", "rating_notes": "business permanently closed",
            "website_audit_status": "closed", "website_audit_error": "",
            "website_last_attempt": now_str, "website_retry_count": str(prev_retries),
            **_empty_audit(),
        }
    website = (company.get("website") or "").strip()
    if not website:
        website_serper = (company.get("website_serper") or "").strip()
        if website_serper not in ("", "not found", "not listed", "error"):
            website = website_serper
    if not website:
        return {
            "website_rating": "no website", "rating_notes": "no website to rate",
            "website_audit_status": "no website", "website_audit_error": "",
            "website_last_attempt": now_str, "website_retry_count": str(prev_retries),
            **_empty_audit(),
        }
    if not website.startswith(("http://", "https://")):
        website = "https://" + website
    score, notes, html_or_empty, error_type = rate_site(website)
    new_retries = prev_retries + 1
    if error_type or not html_or_empty:
        return {
            "website_rating": "NOT AUDITED", "rating_notes": notes,
            "website_audit_status": "NOT AUDITED", "website_audit_error": error_type or "UNKNOWN",
            "website_last_attempt": now_str, "website_retry_count": str(new_retries),
            **_empty_audit(),
        }
    audit = audit_site(html_or_empty)
    summary_data = summarize_site(company["name"], html_or_empty, notes, audit)
    return {
        "website_rating": score, "rating_notes": notes,
        "website_audit_status": "audited", "website_audit_error": "",
        "website_last_attempt": now_str, "website_retry_count": str(new_retries),
        **audit, **summary_data,
    }


def load_existing_serper_details():
    """Serper results already saved in the sheet tab, keyed by business name.

    Rows whose Serper lookup failed ('error') or is empty are left out so they
    get looked up again; 'not found' / 'not listed' count as real results."""
    worksheet = get_worksheet(SHEET_TAB, SHEET_FIELDS, sheet_id=GOOGLE_SHEET_ID)
    values = worksheet.get_all_values()
    if not values or "name" not in values[0]:
        return {}
    header = values[0]
    if not all(f in header for f in SERPER_FIELDS):
        return {}
    idx = {f: header.index(f) for f in ["name"] + SERPER_FIELDS}
    existing = {}
    for row in values[1:]:
        row = row + [""] * (len(header) - len(row))
        details = {f: row[idx[f]] for f in SERPER_FIELDS}
        if all(v in ("", "error") for v in details.values()):
            continue
        if details["website_serper"] == "error":
            continue
        existing.setdefault(_name_key(row[idx["name"]]), details)
    return existing


def load_all_existing_data():
    """Load enriched company data from ALL tabs in the spreadsheet.

    Returns a dict keyed by normalised company name.  Each value is a dict
    of all fields found in that row.  Only rows that have at least some
    Serper data (not all blank/error) are included."""
    from sheets import get_client
    client = get_client()
    spreadsheet = client.open_by_key(GOOGLE_SHEET_ID)
    all_data = {}
    for ws in spreadsheet.worksheets():
        values = ws.get_all_values()
        if not values or len(values) < 2:
            continue
        header = values[0]
        if "name" not in header:
            continue
        name_idx = header.index("name")
        for row in values[1:]:
            row = row + [""] * (len(header) - len(row))
            name = _name_key(row[name_idx])
            if not name:
                continue
            if name in all_data:
                continue
            row_dict = {header[c]: row[c] for c in range(len(header))}
            has_serper = any(row_dict.get(f) not in ("", "error") for f in SERPER_FIELDS if f in row_dict)
            has_scores = any(row_dict.get(f) not in ("",) for f in SCORE_FIELDS if f in row_dict)
            if has_serper or has_scores:
                all_data[name] = row_dict
    return all_data


def run_job(slug, label, type_slug=""):
    global _halt_requested
    _halt_requested = False
    driver = None
    try:
        set_state(
            phase="listing",
            industry=slug,
            industry_label=label,
            companies=[],
            message=f"Looking up companies in '{label}' (United States)...",
            error=None,
        )

        options = uc.ChromeOptions()
        options.add_argument(f"--user-agent={USER_AGENT}")
        options.add_argument("--window-size=1366,900")
        if IS_LINUX:
            options.add_argument("--headless=new")
            options.add_argument("--no-sandbox")
            options.add_argument("--disable-dev-shm-usage")
            options.add_argument("--disable-gpu")
            options.add_argument("--disable-extensions")
            options.add_argument("--disable-background-networking")
            options.add_argument("--disable-default-apps")
            options.add_argument("--disable-sync")
            options.add_argument("--disable-translate")
            options.add_argument("--metrics-recording-only")
            options.add_argument("--mute-audio")
            options.add_argument("--no-first-run")
            options.add_argument("--disable-software-rasterizer")
        driver = uc.Chrome(options=options)

        collected = {}
        areas_by_url = {}
        type_by_url = {}
        page_num = 1
        driver.get(page_url(slug, page_num, type_slug))
        random_sleep(1.5, 2.5)

        total_found = read_result_count(driver)
        if total_found is not None:
            set_state(
                message=(
                    f"{total_found} results found for '{label}' (United States). "
                    f"Scraping {'all of them' if LISTING_LIMIT is None else f'the first {min(LISTING_LIMIT, total_found)}'}..."
                )
            )
            time.sleep(1.5)

        while True:
            try:
                WebDriverWait(driver, 15).until(
                    EC.presence_of_element_located((By.CSS_SELECTOR, "a.contact_company"))
                )
            except TimeoutException:
                break

            found = extract_companies_from_driver(driver)
            new = 0
            for item in found:
                if item["url"] not in collected:
                    collected[item["url"]] = item["name"]
                    areas_by_url[item["url"]] = item.get("product_areas", [])
                    type_by_url[item["url"]] = item.get("type", "")
                    new += 1
                if LISTING_LIMIT is not None and len(collected) >= LISTING_LIMIT:
                    break

            with job_lock:
                job_state["companies"] = [
                    {
                        "name": n,
                        "url": u,
                        "phone": "",
                        "address": "",
                        "website": "",
                        "email": "",
                        "product_areas": areas_by_url.get(u, []),
                        "product_area": slug if slug else ", ".join(areas_by_url.get(u, [])),
                        "type": type_slug or type_by_url.get(u, ""),
                        "status": "pending",
                    }
                    for u, n in collected.items()
                ]
                job_state["message"] = f"Found {len(collected)} companies so far (page {page_num})..."

            if LISTING_LIMIT is not None and len(collected) >= LISTING_LIMIT:
                break

            if _halt_requested:
                break

            if not found or new == 0:
                break

            page_num += 1
            random_sleep(1, 2)
            driver.get(page_url(slug, page_num, type_slug))
            random_sleep(1, 2)

        with job_lock:
            total = len(job_state["companies"])
            job_state["phase"] = "listing_done"
            job_state["message"] = (
                f"{total_found if total_found is not None else 'Unknown'} results on the site; "
                f"scraping {total} companies in '{label}' (United States). "
                "Now we are starting to scrape phone numbers and websites..."
            )

        time.sleep(0.8)  # give the UI a moment to show the "found" message

        # Phase 1: Scrape all profile details with Chrome (sequential).
        with job_lock:
            total_companies = len(job_state["companies"])
        total_added = total_updated = 0
        sheet_errors = []

        # Load existing data from ALL tabs before scraping/enriching.
        set_state(phase="scraping", message="Loading existing data from all sheet tabs...")
        try:
            all_existing = load_all_existing_data()
            logging.info("Loaded %d existing companies from all sheet tabs", len(all_existing))
        except Exception as exc:
            logging.warning("Could not load cross-sheet data: %s", exc)
            all_existing = {}

        # Separate companies into already-known vs truly-new (no halt check here).
        skip_indices = []
        new_indices = []
        for i in range(total_companies):
            with job_lock:
                company = dict(job_state["companies"][i])
            key = _name_key(company["name"])
            if key in all_existing:
                existing_row = all_existing[key]
                copy_fields = SERPER_FIELDS + RATING_FIELDS + AUDIT_FIELDS + SCORE_FIELDS + AI_FIELDS
                updates = {f: existing_row.get(f, "") for f in copy_fields if existing_row.get(f)}
                if existing_row.get("phone"):
                    updates["phone"] = existing_row["phone"]
                if existing_row.get("website"):
                    updates["website"] = existing_row["website"]
                if existing_row.get("email"):
                    updates["email"] = existing_row["email"]
                if existing_row.get("address"):
                    updates["address"] = existing_row["address"]
                update_company(i, status="done", **updates)
                skip_indices.append(i)
            else:
                new_indices.append(i)

        skipped_count = len(skip_indices)
        new_count = len(new_indices)
        logging.info("Cross-sheet check: %d already exist, %d are new", skipped_count, new_count)

        # Save already-known companies to "new changes" immediately.
        if skip_indices:
            set_state(message=f"Copying {skipped_count} existing companies to sheet...")
            for i in skip_indices:
                with job_lock:
                    company_row = dict(job_state["companies"][i])
                with sheet_lock:
                    added, updated = append_companies_to_sheet([company_row])
                    total_added += added
                    total_updated += updated

        # Chrome-scrape new companies in batches of 15, saving each batch to sheets.
        SCRAPE_BATCH = 15
        scraped_indices = []
        if new_indices and not _halt_requested:
            total_batches = (new_count + SCRAPE_BATCH - 1) // SCRAPE_BATCH
            for batch_num in range(total_batches):
                if _halt_requested:
                    break
                batch_start = batch_num * SCRAPE_BATCH
                batch_end = min(batch_start + SCRAPE_BATCH, new_count)
                batch = new_indices[batch_start:batch_end]
                set_state(message=f"Batch {batch_num+1}/{total_batches}: scraping companies {batch_start+1}-{batch_end} of {new_count} new...")

                for idx, i in enumerate(batch):
                    if _halt_requested:
                        break
                    with job_lock:
                        company = dict(job_state["companies"][i])
                        job_state["message"] = f"[{batch_start+idx+1}/{new_count}] Scraping {company['name']}..."
                    try:
                        driver.get(company["url"])
                        random_sleep(0.5, 1)
                        details = extract_details_from_html(driver.page_source)
                        update_company(i, status="done", **details)
                        scraped_indices.append(i)
                    except Exception as exc:
                        logging.warning("Chrome scrape failed for %s: %s", company["name"], exc)
                        update_company(i, status="error")
                        scraped_indices.append(i)

                # Save this batch to Google Sheets immediately.
                set_state(message=f"Batch {batch_num+1}/{total_batches}: saving to Google Sheets...")
                for i in batch:
                    if _halt_requested:
                        break
                    with job_lock:
                        company_row = dict(job_state["companies"][i])
                    with sheet_lock:
                        added, updated = append_companies_to_sheet([company_row])
                        total_added += added
                        total_updated += updated

                logging.info("Batch %d/%d done — scraped and saved %d companies", batch_num+1, total_batches, len(batch))

        driver.quit()
        driver = None
        mem_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        logging.info("Chrome done — scraped %d new profiles, peak memory %.0f MB", len(scraped_indices), mem_mb)

        if _halt_requested:
            set_state(phase="done", message=f"Halted. Copied {skipped_count} existing, scraped {len(scraped_indices)} partially.")
            return

        # Phase 2: Serper enrichment on ALL scraped companies (after all scraping is done).
        try:
            existing_serper = load_existing_serper_details()
        except Exception:
            existing_serper = {}

        enrich_indices = scraped_indices

        def _enrich_one(i):
            if _halt_requested:
                return 0, 0
            t0 = time.monotonic()
            with job_lock:
                company = dict(job_state["companies"][i])
                job_state["message"] = f"Enriching {company['name']}..."

            saved = existing_serper.get(_name_key(company["name"]))
            if saved:
                update_company(i, **saved)
            else:
                update_company(i, **enrich_with_serper(company))

            with job_lock:
                company = dict(job_state["companies"][i])
            audit = rate_company(company)
            update_company(i, **audit)

            with job_lock:
                company_row = dict(job_state["companies"][i])
            with sheet_lock:
                added, updated = append_companies_to_sheet([company_row])

            elapsed = time.monotonic() - t0
            mem_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
            logging.info("Enriched %s in %.1fs (mem %.0f MB)", company_row["name"], elapsed, mem_mb)
            return added, updated

        set_state(message=f"Enriching {len(enrich_indices)} scraped companies ({PARALLEL_WORKERS} at a time)... Skipped {skipped_count} already known.")
        with ThreadPoolExecutor(max_workers=PARALLEL_WORKERS) as pool:
            futures = {pool.submit(_enrich_one, i): i for i in enrich_indices}
            for future in as_completed(futures):
                idx = futures[future]
                try:
                    added, updated = future.result()
                    total_added += added
                    total_updated += updated
                except Exception as exc:
                    with job_lock:
                        name = job_state["companies"][idx].get("name", "?")
                    logging.error("Enrich failed for %s: %s", name, exc)
                    sheet_errors.append(f"{name}: {exc}")

        with job_lock:
            companies_snapshot = list(job_state["companies"])
        sheet_message = (
            f"Google Sheet '{SHEET_TAB}': added {total_added} new row(s), "
            f"updated {total_updated} existing row(s)."
        )
        if sheet_errors:
            sheet_message += " Sheet save failed for " + "; ".join(sheet_errors)

        # GHL push disabled for now (uncomment this block to re-enable).
        # ghl_pushed, ghl_failed = 0, 0
        # if GHL_PIT and GHL_LOCATION_ID:
        #     ghl_skipped = 0
        #     batch_calls = 0
        #     batch_start = time.monotonic()
        #     set_state(phase="pushing_ghl", message="Adding contacts to GoHighLevel...")
        #     for i, company in enumerate(final_snapshot):
        #         if not (company.get("phone") or company.get("email") or company.get("phone_serper")):
        #             ghl_skipped += 1
        #         else:
        #             if batch_calls >= GHL_BATCH_SIZE:
        #                 elapsed = time.monotonic() - batch_start
        #                 if elapsed < GHL_BATCH_WINDOW_SECONDS:
        #                     time.sleep(GHL_BATCH_WINDOW_SECONDS - elapsed)
        #                 batch_calls = 0
        #                 batch_start = time.monotonic()
        #             try:
        #                 result = push_contact_to_ghl(company, slug, type_slug)
        #                 if result.get("_is_new"):
        #                     ghl_pushed += 1
        #                 else:
        #                     ghl_skipped += 1
        #             except requests.exceptions.RequestException:
        #                 ghl_failed += 1
        #             batch_calls += 1
        #         with job_lock:
        #             job_state["message"] = (
        #                 f"Adding contacts to GoHighLevel... {i + 1}/{len(final_snapshot)}"
        #             )
        #     ghl_message = f" Pushed {ghl_pushed} contact(s) to GoHighLevel (tag: {GHL_NEW_LEAD_TAG})."
        #     if ghl_failed:
        #         ghl_message += f" {ghl_failed} failed."
        #     if ghl_skipped:
        #         ghl_message += f" {ghl_skipped} skipped (no phone/email, or already existed)."
        # else:
        #     ghl_message = " Skipped GoHighLevel push (GHL_PIT/GHL_LOCATION_ID not set)."

        ghl_message = " GoHighLevel push is disabled."

        set_state(
            phase="done",
            message=(
                f"Done! Scraped {len(companies_snapshot)} companies in '{label}'. "
                f"{sheet_message}{ghl_message}"
            ),
        )

    except Exception as exc:
        mem_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
        logging.error("Job failed (mem %.0f MB): %s", mem_mb, exc, exc_info=True)
        set_state(phase="error", error=str(exc), message=f"Failed: {exc}")
    finally:
        if driver is not None:
            driver.quit()
        _quit_fallback_driver()


@app.route("/")
def index():
    return render_template("index.html", industries=INDUSTRIES, types=TYPES)


@app.route("/api/scrape", methods=["POST"])
def start_scrape():
    data = request.get_json(force=True)
    slug = data.get("industry")
    slug = slug or ""
    label = INDUSTRY_LABELS.get(slug) if slug else "All product areas"
    if not label:
        return jsonify({"error": "invalid industry"}), 400

    type_slug = data.get("type") or ""
    if type_slug and type_slug not in TYPE_LABELS:
        return jsonify({"error": "invalid type"}), 400

    with job_lock:
        if job_state["phase"] in ("listing", "scraping"):
            return jsonify({"error": "a job is already running"}), 409

    thread = threading.Thread(target=run_job, args=(slug, label, type_slug), daemon=True)
    thread.start()
    return jsonify({"status": "started"})


@app.route("/api/halt", methods=["POST"])
def halt_job():
    global _halt_requested
    with job_lock:
        if job_state["phase"] in ("scraping",):
            _halt_requested = True
            job_state["message"] = "Halt requested — stopping after the current company..."
            return jsonify({"status": "halting"})
    return jsonify({"status": "no job running"}), 400


@app.route("/api/status")
def status():
    with job_lock:
        return jsonify(job_state)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5050))
    debug = not IS_RAILWAY
    app.run(debug=debug, port=port)
