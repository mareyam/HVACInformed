"""
Re-check specific companies that are already in the Google Sheet.

For each profile URL: find its row, look the business up again on Serper,
re-check its website, overwrite the old results and make the row bold.
It does not visit hvacinformed.com; name, phone and address come from the row.

Usage:
    python3 reprocess_companies.py              # the companies in DEFAULT_URLS
    python3 reprocess_companies.py --dry-run    # show results, change nothing
    python3 reprocess_companies.py URL [URL...] # other companies

Needs the same .env / service account as app.py, including SERPER_API_KEY.
"""

import argparse
import json
import re
import sys

from dotenv import load_dotenv

load_dotenv()  # must run before `sheets` is imported, which reads env vars

import requests
from gspread.utils import rowcol_to_a1

import app
from sheets import get_client

SPREADSHEET_ID = "1bXLjWYtwcSGPbXgKJO6KpVX33grrwjtNiuVeUzSUIs4"
WORKSHEET_GID = 59061529  # "new changes" tab

DEFAULT_URLS = [
    "https://www.hvacinformed.com/companies/air-rite-heating-and-cooling-inc.html",
    "https://www.hvacinformed.com/companies/airtime-heating-and-air-conditioning.html",
    "https://www.hvacinformed.com/companies/all-brands-corp-ac-inc.html",
    "https://www.hvacinformed.com/companies/apollo-heat-pumps.html",
]

GENERIC_WORDS = {
    "heating", "cooling", "air", "conditioning", "ac", "hvac", "heat", "pump",
    "pumps", "plumbing", "service", "services", "refrigeration", "and", "the",
    "of", "inc", "llc", "corp", "co", "company", "ltd",
}
TOLL_FREE = {"800", "833", "844", "855", "866", "877", "888"}
STATES = dict(zip(
    """alabama alaska arizona arkansas california colorado connecticut delaware florida georgia
    hawaii idaho illinois indiana iowa kansas kentucky louisiana maine maryland massachusetts
    michigan minnesota mississippi missouri montana nebraska nevada new_hampshire new_jersey
    new_mexico new_york north_carolina north_dakota ohio oklahoma oregon pennsylvania
    rhode_island south_carolina south_dakota tennessee texas utah vermont virginia washington
    west_virginia wisconsin wyoming""".replace("_", "~").split(),
    """AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO MT NE NV NH NJ
    NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY""".split(),
))


def phone_key(value):
    return re.sub(r"\D", "", value or "")[-10:]


def city_state(address):
    """'..., Oceanside, California, 92057, United States...' -> (city, state)"""
    parts = [p.strip() for p in (address or "").split(",")]
    for i, part in enumerate(parts):
        if i and part.lower().replace(" ", "~") in STATES:
            return parts[i - 1], part
    return "", ""


def same_name(name, title):
    """True if the distinctive part of the name appears in the result title."""
    words = re.sub(r"[^a-z0-9 ]", "", name.lower()).split()
    distinctive = [w for w in words if w not in GENERIC_WORDS] or words
    squashed = re.sub(r"[^a-z0-9]", "", (title or "").lower())
    return all(w in squashed for w in distinctive)


def pick_place(company, places):
    """Return the result that really is this company, or None."""
    phone = phone_key(company.get("phone"))
    for place in places:
        if len(phone) == 10 and phone_key(place.get("phoneNumber")) == phone:
            return place
    _, state = city_state(company.get("address"))
    code = STATES.get(state.lower().replace(" ", "~"), "")
    for place in places:
        if not same_name(company["name"], place.get("title")):
            continue
        address = place.get("address") or ""
        in_state = code and (re.search(rf"\b{code}\b", address) or state.lower() in address.lower())
        if in_state or phone[:3] in TOLL_FREE:
            return place
    return None


def look_up(company):
    city, state = city_state(company.get("address"))
    queries = [" ".join(x for x in (company["name"], city, state) if x), company["name"]]
    for query in dict.fromkeys(queries):
        app._serper_throttle()
        place = pick_place(company, app.lookup_business_on_serper(query).get("places", []))
        if place:
            hours = place.get("openingHours")
            return {
                "website_serper": place.get("website") or "not listed",
                "phone_serper": place.get("phoneNumber") or "not listed",
                "opening_hours": json.dumps(hours) if hours else "not listed",
                "permanently_closed": "yes" if place.get("permanentlyClosed") else "no",
            }
    return {f: "not found" for f in app.SERPER_FIELDS}


def main():
    parser = argparse.ArgumentParser(description="Re-check companies already in the sheet.")
    parser.add_argument("urls", nargs="*", default=DEFAULT_URLS)
    parser.add_argument("--dry-run", action="store_true", help="show results without changing the sheet")
    args = parser.parse_args()

    if not app.SERPER_API_KEY:
        sys.exit("SERPER_API_KEY is not set. Nothing was changed.")
    if app.openai_client is None:
        print("OPENAI_API_KEY is not set, so no new summaries. Old ones are cleared if the website changed.")

    worksheet = get_client().open_by_key(SPREADSHEET_ID).get_worksheet_by_id(WORKSHEET_GID)
    values = worksheet.get_all_values()
    header = values[0]
    col = {name: i for i, name in enumerate(header)}

    fields = app.SERPER_FIELDS + app.RATING_FIELDS + app.AUDIT_FIELDS + app.TRACKING_FIELDS
    fields = fields + app.AI_FIELDS
    fields = [f for f in fields if f in col]

    problems = 0
    try:
        for url in args.urls:
            row_number = next(
                (n for n, r in enumerate(values[1:], start=2)
                 if len(r) > col["url"] and r[col["url"]].strip() == url.strip()), None)
            if row_number is None:
                print(f"[not in sheet] {url}")
                problems += 1
                continue
            row = values[row_number - 1]
            company = dict(zip(header, row + [""] * (len(header) - len(row))))
            print(f"Row {row_number}: {company['name']}")

            old_website = company.get("website_serper", "")
            old_summary = company.get("ai_summary", "")
            try:
                company.update(look_up(company))
            except requests.exceptions.RequestException as exc:
                print(f"  Serper lookup failed ({type(exc).__name__}); row left unchanged")
                problems += 1
                continue
            company.update(app.rate_company(company))
            if app.openai_client is None and company["website_serper"] == old_website:
                company["ai_summary"] = old_summary
            print(f"  website: {company['website'] or company['website_serper']}")
            print(f"  rating:  {company['website_rating']} | {company['rating_notes']}")

            if args.dry_run:
                continue
            worksheet.batch_update([
                {"range": rowcol_to_a1(row_number, col[f] + 1), "values": [[company.get(f, "")]]}
                for f in fields
            ])
            worksheet.format(
                f"{rowcol_to_a1(row_number, 1)}:{rowcol_to_a1(row_number, len(header))}",
                {"textFormat": {"bold": True}},
            )
            print("  saved and made bold")
    finally:
        app._quit_fallback_driver()
    return 1 if problems else 0


if __name__ == "__main__":
    sys.exit(main())
