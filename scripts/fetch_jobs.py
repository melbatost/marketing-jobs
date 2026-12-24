#!/usr/bin/env python3
"""Check company job boards and public internship lists for paid marketing
internships in the US, and write docs/jobs.json. Every link goes to the employer's own posting.

Uses only the Python standard library, so GitHub Actions can run it with no installs.
Companies come from companies.json, plus a Notion database if NOTION_TOKEN and
NOTION_COMPANIES_DB are set. Extra roles come from SimplifyJobs/Summer2027-Internships,
coawp-com/US-Business-Internships-2027, notify-careers/summer-2027-marketing-internships-us
and zapplyjobs/Internships-2027 (credited on the board). List roles are only kept when
the list gives the employer's own link.
"""

import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import describe  # noqa: E402
import feedback  # noqa: E402
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ROOT = Path(__file__).resolve().parent.parent
COMPANIES_FILE = ROOT / "companies.json"
OUT_FILE = ROOT / "docs" / "jobs.json"
LINKEDIN_FILE = ROOT / "data" / "linkedin.json"  # LinkedIn alert roles matched by hand to the employer's own posting
WORKDAY_MAX = 600  # NVIDIA alone has more than 200 "intern" results
FEEDBACK_FILE = ROOT / "data" / "feedback.json"  # Maia's Not interested choices, saved by the board
DESC_FILE = ROOT / "data" / "descriptions.json"  # cached posting text, so each posting is fetched once
DESC_RETRY_HOURS = 20  # try a failed description again after this long
DESC_BUDGET_SECONDS = 360  # stop fetching new descriptions after this long; the rest wait for the next run

PAY_FLOOR = 20  # dollars per hour
HOURS_PER_YEAR = 2080
USER_AGENT = "marketing-jobs-feed/1.0 (+https://github.com/melbatost/marketing-jobs)"

INTERN_RE = re.compile(r"\b(intern|interns|internship|internships|co-?op)\b", re.I)
MARKETING_RE = re.compile(
    r"\b(marketing|marketer|brand|branding|growth|content|creative|social|"
    r"communications?|comms|community|partnerships?|influencer|creators?|"
    r"public relations|pr|campaigns?|go-to-market|gtm|lifecycle|"
    r"consumer insights?|editorial|editors?|copywrit\w*|merchandising|events?|media|journalis\w*|"
    r"writers?|writing|storytell\w*|newsroom|press|publicity|employer brand)\b",
    re.I,
)
MARKETING_DEPT_RE = re.compile(
    r"marketing|brand|communications|comms|growth|creative|content|social|community|partnerships|"
    r"editorial|newsroom|media relations|public relations|people & culture comms",
    re.I,
)
TECH_RE = re.compile(
    r"\b(engineer\w*|software|developer|scientist|science|machine learning|ml|"
    r"security|hardware|firmware|infrastructure|data)\b",
    re.I,
)
SEASON_RE = re.compile(r"\b(summer|fall|autumn|spring|winter)\s*'?(20\d\d|\d\d)\b", re.I)
REMOTE_ONLY_TOKENS = {
    "remote", "anywhere", "united states", "usa", "us", "u.s.", "north america",
    "remote - us", "remote, us", "remote (us)", "remote (united states)",
}
NON_US_RE = re.compile(
    r"\b(france|paris|united kingdom|uk|england|scotland|wales|london|manchester|ireland|dublin|"
    r"germany|berlin|munich|hamburg|spain|madrid|barcelona|italy|milan|rome|netherlands|amsterdam|"
    r"belgium|brussels|switzerland|zurich|geneva|austria|vienna|denmark|copenhagen|norway|oslo|"
    r"sweden|stockholm|finland|helsinki|poland|warsaw|portugal|lisbon|czech|prague|romania|greece|"
    r"canada|toronto|vancouver|montreal|ontario|quebec|british columbia|alberta|calgary|ottawa|"
    r"mexico|brazil|sao paulo|argentina|buenos aires|chile|colombia|bogota|peru|latam|"
    r"singapore|japan|tokyo|india|bangalore|bengaluru|hyderabad|mumbai|delhi|pune|chennai|"
    r"australia|sydney|melbourne|new zealand|auckland|korea|seoul|china|beijing|shanghai|shenzhen|"
    r"hong kong|taiwan|taipei|philippines|manila|vietnam|indonesia|jakarta|thailand|bangkok|malaysia|"
    r"israel|tel aviv|uae|dubai|abu dhabi|saudi|riyadh|qatar|doha|egypt|cairo|nigeria|lagos|kenya|"
    r"nairobi|south africa|emea|apac|europe)\b",
    re.I,
)
US_STATE_NAMES = (
    "alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|hawaii|"
    "idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|"
    "minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|new jersey|new mexico|"
    "new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
    "south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|"
    "wisconsin|wyoming|district of columbia"
)
US_RE = re.compile(
    r"\b(united states|usa|u\.s\.a?\.?|" + US_STATE_NAMES +
    r"|nyc|san francisco|bay area|silicon valley|los angeles|seattle|boston|chicago|austin)\b",
    re.I,
)
US_CODE_RE = re.compile(
    r"(?:^|[\s,(])(US|AL|AK|AZ|AR|CA|CO|CT|DE|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|"
    r"NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY|DC|SF)(?=$|[\s,)\-])"
)
# Design roles (product, graphic, UX) aren't marketing roles, unless the title also says marketing.
DESIGN_ONLY_RE = re.compile(r"\bdesign(er|ers)?\b", re.I)
DESIGN_OK_RE = re.compile(r"marketing|communications|social|content|campaign", re.I)
GRAD_RE = re.compile(r"\b(mba|phd|ph\.d|master'?s|graduate student)\b", re.I)
SYMBOLS = {"USD": "$", "EUR": "€", "GBP": "£", "CAD": "CA$", "AUD": "A$", "SGD": "S$", "JPY": "¥", "INR": "₹"}
HOURLY_RE = re.compile(
    r"\$\s?(\d{1,3}(?:\.\d{1,2})?)\s*(?:(?:-|–|—|to)\s*\$?\s?(\d{1,3}(?:\.\d{1,2})?))?\s*"
    r"(?:/\s*(?:hr|hour)|per\s+hour|an\s+hour|hourly)",
    re.I,
)


# ---------- helpers ----------

def now_iso():
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def fetch_json(url, data=None, headers=None):
    req_headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}
    if headers:
        req_headers.update(headers)
    body = json.dumps(data).encode() if data is not None else None
    req = Request(url, data=body, headers=req_headers, method="POST" if body else "GET")
    with urlopen(req, timeout=45) as resp:
        return json.loads(resp.read().decode("utf-8"))


def strip_html(text):
    if not text:
        return ""
    text = html.unescape(text)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def to_iso(value):
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(value / 1000, tz=timezone.utc).replace(microsecond=0).isoformat()
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).astimezone(timezone.utc).replace(microsecond=0).isoformat()
    except ValueError:
        return None


def is_marketing(title, departments):
    if not INTERN_RE.search(title):
        return False
    title_says_marketing = bool(MARKETING_RE.search(title))
    dept_says_marketing = any(MARKETING_DEPT_RE.search(d or "") for d in departments)
    if TECH_RE.search(title) and not re.search(r"marketing", title, re.I):
        return False
    if re.search(r"technical writ|grant writ|medical writ", title, re.I):
        return False
    if DESIGN_ONLY_RE.search(title) and not DESIGN_OK_RE.search(title):
        return False
    return title_says_marketing or dept_says_marketing


def described_as_marketing(title, text):
    """An internship whose title doesn't say marketing, but whose duties do. Engineering and
    design titles stay out."""
    if not INTERN_RE.search(title) or TECH_RE.search(title) or DESIGN_ONLY_RE.search(title):
        return False
    return describe.marketing_evidence(text, describe.duties_from(text))


def is_us(location):
    """True unless every location listed for the role is outside the US.

    A role with no location, or only "Remote", is kept.
    """
    parts = [p.strip() for p in re.split(r"[•;|]| / | or ", location or "") if p.strip()]
    if not parts:
        return True
    saw_non_us = False
    for part in parts:
        if NON_US_RE.search(part):
            saw_non_us = True
        elif US_RE.search(part) or US_CODE_RE.search(part):
            return True
    return not saw_non_us


def remote_only_from_location(location):
    if not location:
        return False
    if "remote" not in location.lower():
        return False
    parts = [p.strip().lower() for p in re.split(r"[,•;/|]| or ", location) if p.strip()]
    return all(p in REMOTE_ONLY_TOKENS or p.startswith("remote") for p in parts)


def season_of(*texts):
    for text in texts:
        m = SEASON_RE.search(text or "")
        if m:
            year = m.group(2)
            year = year if len(year) == 4 else "20" + year
            return f"{m.group(1).capitalize()} {year}"
    return None


def pay_from_range(lo, hi, interval, currency="USD"):
    """Return (min_hourly, max_hourly, label, currency) from a numeric range and an interval word."""
    if not lo and not hi:
        return None
    lo = lo if lo is not None else hi
    hi = hi if hi is not None else lo
    interval = (interval or "").lower()
    if "hour" in interval:
        factor, unit = 1, "hr"
    elif "week" in interval:
        factor, unit = 1 / 40, "wk"
    elif "month" in interval:
        factor, unit = 12 / HOURS_PER_YEAR, "mo"
    elif "year" in interval or "annual" in interval or "salary" in interval:
        factor, unit = 1 / HOURS_PER_YEAR, "yr"
    else:
        factor, unit = (1, "hr") if hi < 300 else (1 / HOURS_PER_YEAR, "yr")
    currency = (currency or "USD").upper()
    sym = SYMBOLS.get(currency, currency + " ")
    lo_h, hi_h = round(lo * factor, 2), round(hi * factor, 2)
    if unit == "yr":
        label = f"{sym}{lo / 1000:.0f}k–{sym}{hi / 1000:.0f}k/yr" if lo != hi else f"{sym}{lo / 1000:.0f}k/yr"
    elif unit == "hr":
        label = f"{sym}{lo:g}–{sym}{hi:g}/hr" if lo != hi else f"{sym}{lo:g}/hr"
    else:
        label = f"{sym}{lo:,.0f}–{sym}{hi:,.0f}/{unit}" if lo != hi else f"{sym}{lo:,.0f}/{unit}"
    return lo_h, hi_h, label, currency


def pay_from_text(text):
    m = HOURLY_RE.search(text or "")
    if not m:
        return None
    lo = float(m.group(1))
    hi = float(m.group(2)) if m.group(2) else lo
    if lo < 5 or hi > 300:
        return None
    return pay_from_range(lo, hi, "hour")


def make_job(company, board, job_id, title, url, location, remote_only, posted, pay, season):
    job = {
        "id": f"{board}:{company['slug']}:{job_id}",
        "company": company["name"],
        "title": title.strip(),
        "url": url,
        "location": location or "",
        "remote_only": bool(remote_only),
        "posted_at": posted,
        "season": season,
        "tags": company.get("tags", []),
        "grad_only": bool(GRAD_RE.search(title)),
        "pay": None,
        "pay_currency": None,
        "pay_min_hourly": None,
        "pay_max_hourly": None,
        "under_floor": False,
    }
    if pay:
        job["pay_min_hourly"], job["pay_max_hourly"], job["pay"], job["pay_currency"] = pay
        # Some boards label non-US pay as USD, so only flag US roles.
        job["under_floor"] = pay[3] == "USD" and pay[1] < PAY_FLOOR and not NON_US_RE.search(location or "")
    return job


# ---------- job boards ----------

def from_greenhouse(company):
    url = f"https://boards-api.greenhouse.io/v1/boards/{company['slug']}/jobs?content=true&pay_transparency=true"
    data = fetch_json(url)
    jobs = []
    for j in data.get("jobs", []):
        title = j.get("title") or ""
        depts = [d.get("name", "") for d in j.get("departments") or []]
        text = describe.text_from_html(j.get("content"))
        by_title = is_marketing(title, depts)
        if not by_title and not described_as_marketing(title, text):
            continue
        content = strip_html(j.get("content"))
        pay = None
        for r in j.get("pay_input_ranges") or []:
            lo, hi = r.get("min_cents"), r.get("max_cents")
            if lo is None and hi is None:
                continue
            interval = (r.get("title") or "") + " " + strip_html(r.get("blurb"))[:200]
            pay = pay_from_range(lo / 100 if lo is not None else None, hi / 100 if hi is not None else None, interval, r.get("currency_type"))
            break
        pay = pay or pay_from_text(content)
        location = (j.get("location") or {}).get("name", "")
        jobs.append(make_job(
            company, "greenhouse", j.get("id"), title, j.get("absolute_url"), location,
            remote_only_from_location(location),
            to_iso(j.get("first_published") or j.get("updated_at")),
            pay, season_of(title, content[:2000]),
        ))
        jobs[-1]["_desc"], jobs[-1]["found_by"] = text, "title" if by_title else "description"
    return jobs


def from_lever(company):
    url = f"https://api.lever.co/v0/postings/{company['slug']}?mode=json"
    data = fetch_json(url)
    jobs = []
    for j in data if isinstance(data, list) else []:
        title = j.get("text") or ""
        cats = j.get("categories") or {}
        commitment = cats.get("commitment") or ""
        depts = [cats.get("team") or "", cats.get("department") or ""]
        check_title = title if INTERN_RE.search(title) or not re.search(r"intern", commitment, re.I) else f"{title} intern"
        text = describe.lever_text(j)
        by_title = is_marketing(check_title, depts)
        if not by_title and not described_as_marketing(check_title, text):
            continue
        sr = j.get("salaryRange") or {}
        pay = pay_from_range(sr.get("min"), sr.get("max"), sr.get("interval"), sr.get("currency")) if sr else None
        pay = pay or pay_from_text(j.get("salaryDescriptionPlain") or "") or pay_from_text(j.get("descriptionPlain") or "")
        location = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        workplace = (j.get("workplaceType") or "").lower()
        remote_only = workplace == "remote" if workplace else remote_only_from_location(location)
        jobs.append(make_job(
            company, "lever", j.get("id"), title, j.get("hostedUrl"), location, remote_only,
            to_iso(j.get("createdAt")), pay, season_of(title, (j.get("descriptionPlain") or "")[:2000]),
        ))
        jobs[-1]["_desc"], jobs[-1]["found_by"] = text, "title" if by_title else "description"
    return jobs


def from_ashby(company):
    url = f"https://api.ashbyhq.com/posting-api/job-board/{company['slug']}?includeCompensation=true"
    data = fetch_json(url)
    jobs = []
    for j in data.get("jobs", []):
        if j.get("isListed") is False:
            continue
        title = j.get("title") or ""
        depts = [j.get("department") or "", j.get("team") or ""]
        check_title = title if INTERN_RE.search(title) or j.get("employmentType") != "Intern" else f"{title} intern"
        text = describe.text_from_html(j.get("descriptionHtml")) or (j.get("descriptionPlain") or "")
        by_title = is_marketing(check_title, depts)
        if not by_title and not described_as_marketing(check_title, text):
            continue
        comp = j.get("compensation") or {}
        pay = None
        for c in comp.get("summaryComponents") or []:
            if c.get("minValue") is None and c.get("maxValue") is None:
                continue
            if (c.get("compensationType") or "").lower() in ("salary", "hourly", ""):
                pay = pay_from_range(c.get("minValue"), c.get("maxValue"), c.get("interval"), c.get("currencyCode"))
                break
        pay = pay or pay_from_text(comp.get("compensationTierSummary") or "") or pay_from_text(comp.get("scrapeableCompensationSalarySummary") or "")
        pay = pay or pay_from_text(j.get("descriptionPlain") or "")
        locations = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        location = " • ".join(l for l in locations if l)
        workplace = (j.get("workplaceType") or "").lower()
        remote_only = workplace == "remote" if workplace else bool(j.get("isRemote")) and remote_only_from_location(location)
        jobs.append(make_job(
            company, "ashby", j.get("id"), title, j.get("jobUrl"), location, remote_only,
            to_iso(j.get("publishedAt")), pay, season_of(title, (j.get("descriptionPlain") or "")[:2000]),
        ))
        jobs[-1]["_desc"], jobs[-1]["found_by"] = text, "title" if by_title else "description"
    return jobs


def from_page(company):
    """A startup careers page with no job board (like heyclicky.com/careers).

    The slug is the page URL. Every internship on the page is kept, marketing or not,
    since these are companies picked by hand. The link goes to the careers page itself.
    """
    text = fetch_text(company["slug"])
    titles = re.findall(r'class="[^"]*job[-_]?title[^"]*"[^>]*>\s*([^<]{2,120}?)\s*<', text, re.I)
    if not titles:  # no job-title markup, so fall back to short text blocks that say intern
        blocks = [html.unescape(b).strip() for b in re.findall(r">([^<>]{2,90})<", text)]
        titles = [b for b in blocks if INTERN_RE.search(b) and not re.search(r"[.!?]$", b)]
    jobs, seen = [], set()
    for title in (html.unescape(t).strip() for t in titles):
        title = title[:1].upper() + title[1:]
        if not INTERN_RE.search(title) or title.lower() in seen:
            continue
        seen.add(title.lower())
        after = text[text.lower().find(title.lower()):][:1500]
        meta = [html.unescape(m).strip() for m in re.findall(r'class="[^"]*job[-_]?meta[^"]*"[^>]*>(.*?)</div>', after, re.S)]
        location = ""
        if meta:
            parts = [p.strip() for p in re.findall(r">([^<>]+)<", ">" + meta[0] + "<") if p.strip()]
            location = parts[0] if parts else ""
        jobs.append(make_job(company, "page", slugify(title), title, company["slug"], location,
                             False, None, None, season_of(title)))
    return jobs


def from_workable(company):
    url = f"https://apply.workable.com/api/v1/widget/accounts/{company['slug']}"
    data = fetch_json(url)
    jobs = []
    for j in data.get("jobs", []):
        title = j.get("title") or ""
        check_title = title if INTERN_RE.search(title) or "intern" not in (j.get("employment_type") or "").lower() else f"{title} intern"
        if not is_marketing(check_title, [j.get("department") or "", j.get("function") or ""]):
            continue
        location = ", ".join(x for x in (j.get("city"), j.get("state"), j.get("country")) if x)
        jobs.append(make_job(
            company, "workable", j.get("shortcode"), title, j.get("url") or j.get("application_url"), location,
            bool(j.get("telecommuting")) and not j.get("city"),
            to_iso(j.get("published_on") or j.get("created_at")), None, season_of(title),
        ))
    return jobs


def from_smartrecruiters(company):
    slug = company["slug"]
    jobs, offset = [], 0
    while True:
        data = fetch_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?q=intern&limit=100&offset={offset}")
        page = data.get("content", [])
        for j in page:
            title = j.get("name") or ""
            kind = ((j.get("typeOfEmployment") or {}).get("label") or "") + " " + ((j.get("experienceLevel") or {}).get("label") or "")
            check_title = title if INTERN_RE.search(title) or not INTERN_RE.search(kind) else f"{title} intern"
            if not is_marketing(check_title, [(j.get("department") or {}).get("label") or "", (j.get("function") or {}).get("label") or ""]):
                continue
            loc = j.get("location") or {}
            location = loc.get("fullLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region"), loc.get("country")) if x)
            if (loc.get("country") or "").lower() not in ("", "us", "usa"):
                location = f"{location} ({loc.get('country').upper()})"
            jobs.append(make_job(
                company, "smartrecruiters", j.get("id"), title,
                f"https://jobs.smartrecruiters.com/{(j.get('company') or {}).get('identifier') or slug}/{j.get('id')}",
                location, bool(loc.get("remote")) and not loc.get("city"), to_iso(j.get("releasedDate")), None, season_of(title),
            ))
        offset += len(page)
        if not page or offset >= min(data.get("totalFound", 0), 500):
            break
    return jobs


def from_teamtailor(company):
    """Teamtailor career sites publish an RSS feed at /jobs.rss. The slug is the site's host."""
    import xml.etree.ElementTree as ET
    root = ET.fromstring(fetch_text(f"https://{company['slug']}/jobs.rss"))
    jobs = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        dept = " ".join(e.text or "" for e in item if e.tag.endswith("department"))
        text = describe.text_from_html(item.findtext("description") or "")
        by_title = is_marketing(title, [dept])
        if not by_title and not described_as_marketing(title, text):
            continue
        cities = [e.text for e in item.iter() if e.tag.endswith("city") and e.text]
        countries = [e.text for e in item.iter() if e.tag.endswith("country") and e.text]
        location = " • ".join(f"{c}, {k}" for c, k in zip(cities, countries)) or " • ".join(countries)
        remote = " ".join(e.text or "" for e in item.iter() if e.tag.lower().endswith("remotestatus")).lower()
        posted = None
        if item.findtext("pubDate"):
            try:
                posted = parsedate_to_datetime(item.findtext("pubDate")).astimezone(timezone.utc).replace(microsecond=0).isoformat()
            except (TypeError, ValueError):
                posted = None
        link = item.findtext("link") or ""
        jobs.append(make_job(company, "teamtailor", link.rstrip("/").rsplit("/", 1)[-1], title, link, location,
                             remote == "fully" and not cities, posted, pay_from_text(strip_html(item.findtext("description"))),
                             season_of(title, strip_html(item.findtext("description"))[:2000])))
        jobs[-1]["_desc"], jobs[-1]["found_by"] = text, "title" if by_title else "description"
    return jobs


def from_workday(company):
    """A Workday career site. The slug is "host/site", like adobe.wd5.myworkdayjobs.com/external_experienced.
    Workday rate-limits fast callers, so this shares describe.py's one-at-a-time lock."""
    host, site = company["slug"].split("/", 1)
    tenant = host.split(".")[0]
    jobs, offset = [], 0
    while offset < WORKDAY_MAX:
        data = None
        for attempt in range(3):  # Workday answers 429 when it thinks we're too fast; wait and retry
            with describe._workday_lock:
                time.sleep(1.5)
                req = Request(f"https://{host}/wday/cxs/{tenant}/{site}/jobs",
                              data=json.dumps({"appliedFacets": {}, "limit": 20, "offset": offset, "searchText": "intern"}).encode(),
                              headers={"User-Agent": describe.BROWSER_UA, "Accept": "application/json",
                                       "Accept-Language": "en-US", "Content-Type": "application/json",
                                       "Origin": f"https://{host}", "Referer": f"https://{host}/{site}"})
                try:
                    with urlopen(req, timeout=30) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    break
                except HTTPError as e:
                    if e.code != 429 or attempt == 2:
                        raise
            time.sleep(15 * (attempt + 1))
        page = data.get("jobPostings") or []
        for j in page:
            title = j.get("title") or ""
            if not is_marketing(title, []):
                continue
            posted = None
            m = re.search(r"(Today|Yesterday|(\d+)\+? Days? Ago)", j.get("postedOn") or "")
            if m:
                days = 0 if m[1] == "Today" else 1 if m[1] == "Yesterday" else int(m[2])
                posted = (datetime.now(timezone.utc) - timedelta(days=days)).replace(microsecond=0).isoformat()
            path = j.get("externalPath") or ""
            jobs.append(make_job(company, "workday", path.rsplit("_", 1)[-1] or path, title,
                                 f"https://{host}/{site}{path}", j.get("locationsText") or "", False, posted, None,
                                 season_of(title)))
        offset += len(page)
        if not page or offset >= (data.get("total") or 0):
            break
    return jobs


BOARDS = {
    "greenhouse": from_greenhouse,
    "lever": from_lever,
    "ashby": from_ashby,
    "workable": from_workable,
    "smartrecruiters": from_smartrecruiters,
    "teamtailor": from_teamtailor,
    "page": from_page,
    "workday": from_workday,
}


# ---------- public internship lists ----------

SIMPLIFY_URL = "https://raw.githubusercontent.com/SimplifyJobs/Summer2027-Internships/dev/.github/scripts/listings.json"
COAWP_URL = "https://raw.githubusercontent.com/coawp-com/US-Business-Internships-2027/main/listings.json"
NOTIFY_URL = "https://raw.githubusercontent.com/notify-careers/summer-2027-marketing-internships-us/main/README.md"
ZAPPLY_URL = "https://raw.githubusercontent.com/zapplyjobs/Internships-2027/main/README.md"
ZAPPLY_SECTIONS = {"Product, Design & Research", "Business & Operations", "Other Internships"}
ZAPPLY_ROW = re.compile(
    r"^\|\s*\*\*(?P<company>.+?)\*\*\s*\|\s*(?P<title>.+?)\s*\|\s*(?P<location>.*?)\s*\|\s*(?P<age>\S*)\s*\|"
    r".*?\[<img[^\]]*\]\((?P<url>https?://[^)\s]+)\)\s*\|\s*$"
)
NOTIFY_ROW = re.compile(
    r"^\|\s*(?:\*\*(?P<company>.+?)\*\*|↳)\s*\|\s*(?P<title>.+?)\s*\|\s*(?P<location>.*?)\s*\|\s*"
    r"\[Apply\]\((?P<url>https?://[^)\s]+)\)\s*\|\s*(?P<date>[A-Z][a-z]{2} \d{1,2})\s*\|\s*$"
)
# Lists cover every field, so they need a clearer marketing signal than a company's own board.
LIST_MARKETING_RE = re.compile(
    r"\b(marketing|marketer|brand|branding|social media|communications|public relations|pr|publicity|"
    r"influencer|creators?|copywrit\w*|consumer insights?|go-to-market|gtm|creative(?! technolog)|"
    r"content (?:creat\w*|market\w*|strateg\w*|design)|partnerships?|campaigns?|comms|editorial|editors?|"
    r"journalis\w*|writers?|writing|storytell\w*|newsroom|press|employer brand|"
    r"media(?! (?:engineer|technolog|systems|lab|services|operations)))\b",
    re.I,
)
LIST_EXCLUDE_RE = re.compile(
    r"\b(product manag\w*|engineer\w*|risk|banking|documentation|economic development|industrial design|"
    r"technology intern|data scien\w*|software|hardware|r&d|optical|research and development|"
    r"technical writ\w*|grant writ\w*|medical writ\w*|legal|regulatory)\b",
    re.I,
)
# Tracking params that lists add to employer links. Everything else (like gh_jid) stays.
TRACKING_PARAM_RE = re.compile(r"^(utm_\w+|ref|source|gh_src)$", re.I)


def list_is_marketing(title):
    if not INTERN_RE.search(title) or not LIST_MARKETING_RE.search(title):
        return False
    if DESIGN_ONLY_RE.search(title) and not DESIGN_OK_RE.search(title):
        return False
    return not LIST_EXCLUDE_RE.search(title) or bool(re.search(r"marketing", title, re.I))


def clean_url(url):
    """Drop tracking params a list added, so the link is the employer's own."""
    if not url or "?" not in url:
        return url
    base, _, query = url.partition("?")
    query, _, frag = query.partition("#")
    keep = [p for p in query.split("&") if p and not TRACKING_PARAM_RE.match(p.split("=", 1)[0])]
    return base + ("?" + "&".join(keep) if keep else "") + ("#" + frag if frag else "")


AGE_UNITS = {"m": 60, "h": 3600, "d": 86400, "w": 604800, "mo": 2592000}


def fetch_text(url):
    req = Request(url, headers={"User-Agent": USER_AGENT})
    with urlopen(req, timeout=60) as resp:
        return resp.read().decode("utf-8")


def slugify(name):
    return re.sub(r"[^a-z0-9]+", "-", (name or "").lower()).strip("-") or "unknown"


def list_company(name, title):
    return {"name": name.strip(), "slug": slugify(name), "tags": ["b2b"] if re.search(r"\bB2B\b", title) else []}


def from_simplify(data=None):
    data = data if data is not None else fetch_json(SIMPLIFY_URL)
    jobs = []
    for x in data:
        if not x.get("active") or x.get("is_visible") is False:
            continue
        terms = x.get("terms") or []
        if not any(re.search(r"20(2[7-9]|3\d)", t) for t in terms):
            continue
        title = (x.get("title") or "").strip()
        if not list_is_marketing(title):
            continue
        location = " • ".join(x.get("locations") or [])
        posted = to_iso(x["date_posted"] * 1000) if x.get("date_posted") else None
        season = next((t for t in terms if "2027" in t), None) or season_of(title)
        job = make_job(list_company(x.get("company_name") or "", title), "simplify", x.get("id"), title,
                       clean_url(x.get("url")), location, remote_only_from_location(location), posted, None, season)
        job["source"] = "Simplify"
        jobs.append(job)
    return jobs


def from_coawp(data=None):
    """coawp.com's US business list. Its listings.json carries each employer's own apply link."""
    data = data if data is not None else fetch_json(COAWP_URL)
    jobs = []
    for x in data:
        title = (x.get("title") or "").strip()
        url = x.get("apply_url") or ""
        if not url or "coawp.com" in url:
            continue
        if x.get("category") == "marketing_communications":
            if LIST_EXCLUDE_RE.search(title) and not re.search(r"marketing", title, re.I):
                continue
        elif not list_is_marketing(title):
            continue
        terms = " ".join(x.get("terms") or [])
        if re.search(r"20(2[0-6])", terms):
            continue
        location = " • ".join(x.get("locations") or [])
        remote_only = x.get("work_mode") == "remote" or remote_only_from_location(location)
        job = make_job(list_company(x.get("company") or "", title), "coawp", x.get("id"), title, clean_url(url),
                       location, remote_only, to_iso(x.get("posted")), None, season_of(title, terms))
        job["source"] = "coawp"
        jobs.append(job)
    return jobs


def notify_date(text, now=None):
    now = now or datetime.now(timezone.utc)
    try:
        d = datetime.strptime(f"{text} {now.year}", "%b %d %Y").replace(tzinfo=timezone.utc)
    except ValueError:
        return None
    if d > now:
        d = d.replace(year=now.year - 1)
    return d.isoformat()


def from_notify(text=None):
    """Notify's Summer 2027 US marketing list. Every Apply link goes to the employer's posting."""
    text = text if text is not None else fetch_text(NOTIFY_URL)
    jobs, company = [], None
    for line in text.splitlines():
        r = NOTIFY_ROW.match(line)
        if not r:
            continue
        company = html.unescape(r["company"]).strip() if r["company"] else company
        title = html.unescape(r["title"]).strip()
        if not company or not list_is_marketing(title):
            continue
        location = html.unescape(r["location"]).strip()
        remote_only = location.lower() in ("remote", "remote (us)", "united states (remote)")
        url = clean_url(r["url"])
        job_id = re.sub(r"^https?://", "", url)[-120:]
        job = make_job(list_company(company, title), "notify", job_id, title, url, location, remote_only,
                       notify_date(r["date"]), None, season_of(title))
        job["source"] = "Notify"
        jobs.append(job)
    return jobs


ZAPPLY_DIRECT = [
    (re.compile(r"^greenhouse-(?P<slug>.+)-(?P<id>\d+)$"), "https://job-boards.greenhouse.io/{slug}/jobs/{id}"),
    (re.compile(r"^ashby-(?P<slug>.+)-(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"),
     "https://jobs.ashbyhq.com/{slug}/{id}"),
    (re.compile(r"^lever-(?P<slug>.+)-(?P<id>[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$"),
     "https://jobs.lever.co/{slug}/{id}"),
]


def zapply_original(link):
    """Rebuild the employer's own link from a zapply.jobs link, or None.

    Zapply links hide the employer link behind a Cloudflare check, so only Greenhouse,
    Ashby and Lever links (which can be rebuilt from the slug) are kept.
    """
    key = link.split("/l/d/")[-1].split("?")[0]
    for pattern, template in ZAPPLY_DIRECT:
        m = pattern.match(key)
        if m:
            return template.format(**m.groupdict())
    return None


def from_zapply(text=None):
    text = text if text is not None else fetch_text(ZAPPLY_URL)
    rows, section, now = [], None, datetime.now(timezone.utc).timestamp()
    for line in text.splitlines():
        if "<summary>" in line:
            m = re.search(r"<strong>(.+?)</strong>", line)
            section = html.unescape(m.group(1)) if m else None
            continue
        if section not in ZAPPLY_SECTIONS:
            continue
        r = ZAPPLY_ROW.match(line)
        if not r:
            continue
        title = html.unescape(r["title"]).strip()
        if not list_is_marketing(title):
            continue
        posted = None
        a = re.fullmatch(r"(\d+)(mo|m|h|d|w)", r["age"])
        if a:
            posted = datetime.fromtimestamp(now - int(a[1]) * AGE_UNITS[a[2]], tz=timezone.utc).replace(microsecond=0).isoformat()
        location = html.unescape(r["location"]).strip()
        job_id = r["url"].split("/l/d/")[-1].split("?")[0]
        company = list_company(html.unescape(r["company"]), title)
        rows.append((company, job_id, title, r["url"], location, posted))

    urls = [zapply_original(row[3]) for row in rows]
    jobs = []
    for (company, job_id, title, _, location, posted), url in zip(rows, urls):
        if not url:  # no original link, so leave it out
            continue
        job = make_job(company, "zapply", job_id, title, url, location,
                       remote_only_from_location(location), posted, None, season_of(title))
        job["source"] = "Zapply"
        jobs.append(job)
    return jobs


YC_URL = "https://www.ycombinator.com/jobs/role/marketing"


def from_yc(text=None):
    """YC's marketing jobs page. YC startups post there directly, so the link is the posting itself."""
    text = text if text is not None else fetch_text(YC_URL)
    m = re.search(r'data-page="([^"]+)"', text)
    if not m:
        raise ValueError("YC page layout changed")
    postings = json.loads(html.unescape(m.group(1))).get("props", {}).get("jobPostings", [])
    jobs = []
    for x in postings:
        title = (x.get("title") or "").strip()
        if x.get("type") != "Internship" and not INTERN_RE.search(title):
            continue
        location = x.get("location") or ""
        # YC writes places as "City, ST, CC" or "Remote (US)", so read the country code.
        if location and not re.search(r"(^|[\s,(;])US\b", location):
            continue
        company = {"name": x.get("companyName") or "", "slug": slugify(x.get("companyName")), "tags": ["startup"]}
        salary = x.get("salaryRange") or ""
        pay = pay_from_text(salary.replace(" / hourly", "/hr")) if "hour" in salary else None
        job = make_job(company, "yc", x.get("id"), title, "https://www.ycombinator.com" + (x.get("url") or ""),
                       location, location.startswith("Remote"), None, pay, season_of(title))
        if salary and not pay:
            job["pay"] = salary
        job["source"] = "YC"
        jobs.append(job)
    return jobs


INTERNSCOUT_DATA = "https://raw.githubusercontent.com/bpmcginley/InternshipFinder/data/docs/data/"
CANADA = {"AB", "BC", "MB", "NB", "NL", "NS", "NT", "NU", "ON", "PE", "QC", "SK", "YT", "Canada"}


def from_internscout(load=None):
    """InternScout's public listing data (the data branch of bpmcginley/InternshipFinder on GitHub).

    Read from GitHub only, never internscout.org, whose terms bar scripted requests. Each
    listing's apply_url is the employer's own posting. The files are split by state, so only
    US files with marketing or communications roles get downloaded.
    """
    load = load or (lambda path: fetch_json(INTERNSCOUT_DATA + path))
    index = load("listings/index.json")
    jobs = []
    for key, meta in (index.get("files") or {}).items():
        fields = meta.get("by_field") or {}
        if key in CANADA or not (fields.get("marketing") or fields.get("communications") or fields.get("media")):
            continue
        for x in load(meta["file"]):
            tags = set(x.get("field_tags") or [])
            title = (x.get("title") or "").strip()
            url = x.get("apply_url") or ""
            if x.get("status") != "open" or "internship" not in (x.get("stage") or []) or not url.startswith("http"):
                continue
            if "marketing" in tags:
                if LIST_EXCLUDE_RE.search(title) and not re.search(r"marketing", title, re.I):
                    continue
                if DESIGN_ONLY_RE.search(title) and not DESIGN_OK_RE.search(title):
                    continue
            elif not (tags & {"communications", "media"}) or not list_is_marketing(title):
                continue
            term = x.get("term") or ""
            if re.search(r"20(2[0-6])", term):
                continue
            location = " • ".join(r.get("loc") or "" for r in (x.get("regions") or []) if r.get("loc"))
            posted = x.get("posted_at")
            if posted and not re.search(r"(Z|[+-]\d\d:\d\d)$", posted):
                posted += "+00:00"
            pay = pay_from_text(x.get("salary") or "") if x.get("salary") else None
            job = make_job(list_company(x.get("company_name") or "", title), "internscout", x.get("id"), title,
                           clean_url(url), location, bool(x.get("is_remote")) and not location, to_iso(posted), pay,
                           season_of(title, term))
            job["source"] = "InternScout"
            jobs.append(job)
    return jobs


LISTS = {
    "Simplify internship list": from_simplify,
    "coawp business list": from_coawp,
    "Notify marketing list": from_notify,
    "Zapply internship list": from_zapply,
    "YC marketing jobs": from_yc,
    "InternScout data": from_internscout,
}


def dedupe_key(job):
    company = re.sub(r"[^a-z0-9]", "", job["company"].lower())[:8]
    title = re.sub(r"\(?\b(summer|fall|spring|winter)\s*20\d\d\b\)?|[^a-z0-9]", "", job["title"].lower())
    return company + "|" + title


# Job sites that repost other companies' roles. A list role linking here isn't the company's own posting.
AGGREGATOR_RE = re.compile(
    r"(^|\.)(indeed|ziprecruiter|monster|jobleads|snagajob|interninsider|linkedin|glassdoor|simplyhired|talent|"
    r"careerbuilder|lensa|jobright|simplify|zapply|wayup|joinhandshake|ladders|dice|jooble|adzuna|getwork|"
    r"whatjobs|jobgether|builtin|wellfound)\.(com|me|jobs|io|co)$|^go\.vansh\.nyc$"
)


def is_aggregator(url):
    host = re.sub(r"^https?://(www\.)?", "", url or "").split("/")[0].lower()
    return bool(AGGREGATOR_RE.search(host))


def url_key(url):
    """The same posting reached by two links (with /apply, a trailing slash, any query) counts once."""
    if not url:
        return None
    base = re.sub(r"^https?://(www\.)?", "", url.split("?")[0].split("#")[0]).lower().rstrip("/")
    base = re.sub(r"/(apply|application)$", "", base)
    base = base.replace("boards.greenhouse.io", "job-boards.greenhouse.io")
    return "url|" + base


# ---------- company list ----------

def notion_companies():
    """Read extra companies from a Notion database, if configured.

    The database needs a title property (company name), a select property called
    "Job board" (Greenhouse, Lever, Ashby, Workable, SmartRecruiters or Teamtailor) and a
    text property called "Board slug". An optional multi-select called "Feed tags" can hold
    b2b or b2b-finance, and a "Type" select of Startup adds the startup tag.
    """
    token, db = os.environ.get("NOTION_TOKEN"), os.environ.get("NOTION_COMPANIES_DB")
    if not token or not db:
        return []
    headers = {"Authorization": f"Bearer {token}", "Notion-Version": "2022-06-28", "Content-Type": "application/json"}
    out, cursor = [], None
    while True:
        body = {"page_size": 100}
        if cursor:
            body["start_cursor"] = cursor
        data = fetch_json(f"https://api.notion.com/v1/databases/{db}/query", data=body, headers=headers)
        for page in data.get("results", []):
            props = page.get("properties", {})
            name = next(("".join(t.get("plain_text", "") for t in p.get("title", [])) for p in props.values() if p.get("type") == "title"), "")
            board = ((props.get("Job board") or {}).get("select") or {}).get("name", "")
            slug = "".join(t.get("plain_text", "") for t in (props.get("Board slug") or {}).get("rich_text", []))
            tags = [o.get("name") for o in (props.get("Feed tags") or {}).get("multi_select", [])]
            if (((props.get("Type") or {}).get("select") or {}).get("name") or "").lower() == "startup":
                tags.append("startup")
            if name and board.lower() in BOARDS and slug.strip():
                out.append({"name": name.strip(), "board": board.lower(), "slug": slug.strip(), "tags": tags})
        if not data.get("has_more"):
            break
        cursor = data.get("next_cursor")
    return out


def load_companies():
    listed = json.loads(COMPANIES_FILE.read_text()).get("companies", [])
    errors = []
    try:
        from_notion = notion_companies()
    except Exception as e:  # keep the feed running if Notion is down or misconfigured
        from_notion = []
        errors.append({"company": "Notion company list", "error": str(e)[:200]})
    seen, merged = set(), []
    for c in listed + from_notion:
        key = (c["board"].lower(), c["slug"].lower())
        if key in seen:
            continue
        seen.add(key)
        merged.append({**c, "board": c["board"].lower()})
    return merged, errors


# ---------- main ----------

def add_descriptions(jobs, stamp):
    """Give every role its posting text, duties and fit. Text is cached in data/descriptions.json,
    so a posting is only fetched once (or again after a failed try, DESC_RETRY_HOURS later)."""
    try:
        cache = json.loads(DESC_FILE.read_text()) if DESC_FILE.exists() else {}
    except ValueError:
        cache = {}
    retry_before = (datetime.now(timezone.utc) - timedelta(hours=DESC_RETRY_HOURS)).isoformat()
    stats = {"from board": 0, "cached": 0, "fetched": 0, "missing": 0}

    def needs_fetch(j):
        if j.get("_desc"):
            return False
        hit = cache.get(j["id"])
        return not hit or (not hit.get("text") and hit.get("at", "") < retry_before)

    todo = [j for j in jobs if needs_fetch(j)]
    todo_ids = {j["id"] for j in todo}
    deadline = time.monotonic() + DESC_BUDGET_SECONDS
    stats["left for next run"] = 0

    def fetch(j):
        if time.monotonic() > deadline:
            return j, False, None
        return j, True, describe.fetch_description(j["url"])

    with ThreadPoolExecutor(max_workers=8) as pool:
        for j, tried, text in pool.map(fetch, todo):
            if not tried:
                stats["left for next run"] += 1
                continue
            cache[j["id"]] = {"text": text, "at": stamp}
            stats["fetched" if text else "missing"] += 1

    for j in jobs:
        if j.get("_desc"):
            stats["from board"] += 1
            cache[j["id"]] = {"text": j["_desc"], "at": stamp}
        elif j["id"] not in todo_ids and (cache.get(j["id"]) or {}).get("text"):
            stats["cached"] += 1
        text = j.pop("_desc", None) or (cache.get(j["id"]) or {}).get("text") or ""
        duties = describe.duties_from(text)
        j["duties"] = duties
        j["fit"], j["fit_label"], j["fit_why"] = describe.fit_from(text, duties)
        j.setdefault("found_by", "title")
        if not j["pay"] and text:  # list roles often carry pay only in the posting
            pay = pay_from_text(text)
            if pay:
                j["pay_min_hourly"], j["pay_max_hourly"], j["pay"], j["pay_currency"] = pay
                j["under_floor"] = pay[3] == "USD" and pay[1] < PAY_FLOOR and not NON_US_RE.search(j["location"] or "")

    keep = {j["id"] for j in jobs}
    DESC_FILE.parent.mkdir(parents=True, exist_ok=True)
    DESC_FILE.write_text(json.dumps({k: v for k, v in cache.items() if k in keep}, ensure_ascii=False, indent=0) + "\n")
    return stats


def check(company):
    try:
        return BOARDS[company["board"]](company), None
    except HTTPError as e:
        return [], {"company": company["name"], "error": f"HTTP {e.code}"}
    except (HTTPException, OSError, ValueError) as e:
        return [], {"company": company["name"], "error": str(e)[:200]}


def from_linkedin_file():
    """Roles from Maia's LinkedIn job alerts. Each entry is added by hand with the
    employer's own posting link, never a LinkedIn link, so the usual filters still apply."""
    if not LINKEDIN_FILE.exists():
        return []
    jobs = []
    for x in json.loads(LINKEDIN_FILE.read_text()):
        company = {"name": x["company"], "slug": re.sub(r"[^a-z0-9]+", "-", x["company"].lower()).strip("-")}
        location = x.get("location", "")
        job = make_job(company, "linkedin", x.get("id") or clean_url(x["url"]), x["title"], clean_url(x["url"]), location,
                       x.get("remote_only", remote_only_from_location(location)), x.get("posted_at"), None,
                       x.get("season") or season_of(x["title"]))
        job["source"] = "LinkedIn"
        jobs.append(job)
    return jobs


def main():
    companies, errors = load_companies()
    previous = {}
    if OUT_FILE.exists():
        try:
            previous = {j["id"]: j.get("first_seen") for j in json.loads(OUT_FILE.read_text()).get("jobs", [])}
        except (ValueError, KeyError):
            previous = {}

    stamp = now_iso()
    jobs = []
    with ThreadPoolExecutor(max_workers=8) as pool:
        for found, err in pool.map(check, companies):
            jobs.extend(found)
            if err:
                errors.append(err)
    # Company boards go first so their copy (with pay) wins over the same role from a list.
    for name, fetch in LISTS.items():
        try:
            jobs.extend(fetch())
        except (HTTPException, OSError, ValueError) as e:
            errors.append({"company": name, "error": str(e)[:200]})
    try:
        jobs.extend(from_linkedin_file())
    except (ValueError, KeyError) as e:
        errors.append({"company": "LinkedIn alerts", "error": str(e)[:200]})

    # List roles from a company we track pick up that company's tags (like startup).
    tags_by_name = {re.sub(r"[^a-z0-9]", "", c["name"].lower()): c.get("tags", []) for c in companies}
    # A role we've never seen that was posted days ago isn't new, so date it by its posting.
    old_cutoff = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()

    unique, seen_roles, dropped_non_us = {}, set(), 0
    for j in jobs:
        extra = tags_by_name.get(re.sub(r"[^a-z0-9]", "", j["company"].lower()), [])
        j["tags"] = sorted(set(j["tags"]) | set(extra))
        if not is_us(j["location"]):
            dropped_non_us += 1
            continue
        if j.get("source") and is_aggregator(j.get("url")):
            continue  # a list role that links to a job site instead of the company
        key, link = dedupe_key(j), url_key(j.get("url"))
        if key in seen_roles or (link and link in seen_roles):
            continue
        seen_roles.update(k for k in (key, link) if k)
        posted = j.get("posted_at")
        j["first_seen"] = previous.get(j["id"]) or (posted if posted and posted < old_cutoff else stamp)
        # Maia is in Madrid in spring 2027, so remote spring roles stay visible.
        j["remote_spring"] = bool(j["remote_only"]) and (j.get("season") or "").startswith("Spring")
        unique[j["id"]] = j
    jobs = sorted(unique.values(), key=lambda j: (j["first_seen"], j["posted_at"] or ""), reverse=True)
    desc_stats = add_descriptions(jobs, stamp)
    fb_stats = feedback.apply(jobs, feedback.load(FEEDBACK_FILE))

    OUT_FILE.parent.mkdir(parents=True, exist_ok=True)
    OUT_FILE.write_text(json.dumps({
        "updated_at": stamp,
        "pay_floor": PAY_FLOOR,
        "companies_checked": len(companies),
        "errors": errors,
        "jobs": jobs,
    }, indent=1, ensure_ascii=False) + "\n")
    print(f"{len(jobs)} US roles from {len(companies)} companies and {len(LISTS)} lists "
          f"({dropped_non_us} non-US dropped), {len(errors)} errors")
    print("Descriptions:", ", ".join(f"{k} {v}" for k, v in desc_stats.items()))
    print("Feedback:", ", ".join(f"{k} {v}" for k, v in fb_stats.items()))
    for e in errors:
        print(f"  ! {e['company']}: {e['error']}", file=sys.stderr)


if __name__ == "__main__":
    main()
