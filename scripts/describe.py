"""Job descriptions: fetch them, pull out the responsibilities, and score the work.

The feed used to judge roles by title. A title like "Business Operations Intern" can be
a brand role, and "Marketing Intern" can be cold calling, so this module reads what the
role actually involves. Everything here is standard library only.

    fetch_description(url)  -> plain text of the posting, or None
    duties_from(text)       -> up to 6 lines from the responsibilities section
    fit_from(text, duties)  -> (score, label, reasons)
    marketing_evidence(...) -> True when a non-marketing title describes marketing work
"""

import html
import json
import re
import threading
import time
from http.client import HTTPException
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

USER_AGENT = "marketing-jobs-feed/1.0 (+https://github.com/melbatost/marketing-jobs)"
BROWSER_UA = "Mozilla/5.0 (compatible; marketing-jobs-feed/1.0; +https://github.com/melbatost/marketing-jobs)"
MAX_TEXT = 12000  # characters kept per description


# ---------- turning HTML into readable text ----------

def text_from_html(value):
    """HTML to plain text that keeps headings, paragraphs and bullets on their own lines."""
    if not value:
        return ""
    if "&lt;" in value and "<" not in value[:200]:
        value = html.unescape(value)  # Greenhouse sends escaped HTML
    value = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", value)
    value = re.sub(r"(?i)<li[^>]*>", "\n• ", value)
    value = re.sub(r"(?i)<br\s*/?>|</?(p|div|h[1-6]|ul|ol|tr|section|article)[^>]*>|</li>", "\n", value)
    value = re.sub(r"<[^>]+>", " ", value)
    value = html.unescape(value).replace("\xa0", " ")
    lines = [re.sub(r"[ \t]+", " ", line).strip() for line in value.split("\n")]
    out, blank = [], False
    for line in lines:
        if not line or line == "•":
            blank = True
            continue
        if blank and out:
            out.append("")
        out.append(line)
        blank = False
    return "\n".join(out).strip()[:MAX_TEXT]


# ---------- fetching ----------

def _get(url, accept="application/json", data=None, ua=USER_AGENT, limit=3_000_000):
    headers = {"User-Agent": ua, "Accept": accept}
    body = None
    if data is not None:
        body = json.dumps(data).encode()
        headers["Content-Type"] = "application/json"
    req = Request(url, data=body, headers=headers, method="POST" if body else "GET")
    with urlopen(req, timeout=25) as resp:
        return resp.read(limit).decode("utf-8", "replace")


_ashby_boards = {}


def _greenhouse(m):
    data = json.loads(_get(f"https://boards-api.greenhouse.io/v1/boards/{m['slug']}/jobs/{m['id']}"))
    return text_from_html(data.get("content"))


def _lever(m):
    return lever_text(json.loads(_get(f"https://api.lever.co/v0/postings/{m['slug']}/{m['id']}")))


def lever_text(data):
    """A Lever posting's text: the intro, each list (responsibilities, requirements...) and the closing."""
    parts = [text_from_html(data.get("description") or "") or (data.get("descriptionPlain") or "")]
    for section in data.get("lists") or []:
        parts.append((section.get("text") or "").strip() + ":")
        parts.append(text_from_html(section.get("content") or ""))
    parts.append(text_from_html(data.get("additional") or "") or (data.get("additionalPlain") or ""))
    return "\n\n".join(p for p in parts if p)


def _ashby(m):
    slug = m["slug"]
    if slug not in _ashby_boards:
        data = json.loads(_get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}"))
        _ashby_boards[slug] = {j.get("id"): j for j in data.get("jobs", [])}
    job = _ashby_boards[slug].get(m["id"])
    if not job:
        return None
    return text_from_html(job.get("descriptionHtml")) or job.get("descriptionPlain")


def _smartrecruiters(m):
    data = json.loads(_get(f"https://api.smartrecruiters.com/v1/companies/{m['slug']}/postings/{m['id']}"))
    sections = (data.get("jobAd") or {}).get("sections") or {}
    parts = []
    for key in ("jobDescription", "qualifications", "additionalInformation"):
        s = sections.get(key) or {}
        if s.get("text"):
            parts.append((s.get("title") or "") + ":")
            parts.append(text_from_html(s["text"]))
    return "\n\n".join(parts)


def _workable(m):
    data = json.loads(_get(f"https://apply.workable.com/api/v2/accounts/{m['slug']}/jobs/{m['id']}"))
    parts = [text_from_html(data.get("description"))]
    if data.get("requirements"):
        parts += ["Requirements:", text_from_html(data["requirements"])]
    return "\n\n".join(p for p in parts if p)


_workday_lock = threading.Lock()


def _workday(m):
    """Workday rate-limits fast callers, so these go one at a time with a pause, and back off on 429."""
    host, tenant, site, path = m["host"], m["tenant"], m["site"], m["path"]
    url = f"https://{host}/wday/cxs/{tenant}/{site}/job/{path}"
    for attempt in range(2):
        with _workday_lock:
            time.sleep(1.2)
            try:
                data = json.loads(_get(url, ua=BROWSER_UA))
                return text_from_html((data.get("jobPostingInfo") or {}).get("jobDescription"))
            except HTTPError as e:
                if e.code != 429:
                    raise
            time.sleep(8)
    return None


def _oracle(m):
    """Oracle Cloud career sites (like Macy's) have a public requisition endpoint."""
    url = (f"https://{m['host']}/hcmRestApi/resources/latest/recruitingCEJobRequisitionDetails"
           f"?expand=all&onlyData=true&finder=ById;Id=%22{m['id']}%22,siteNumber={m['site']}")
    items = json.loads(_get(url)).get("items") or []
    if not items:
        return None
    job = items[0]
    parts = [text_from_html(job.get(k) or "") for k in ("ExternalDescriptionStr", "ExternalResponsibilitiesStr", "ExternalQualificationsStr")]
    return "\n\n".join(p for p in parts if p)


def _bamboohr(m):
    data = json.loads(_get(f"https://{m['co']}.bamboohr.com/careers/{m['id']}/detail"))
    job = (data.get("result") or {}).get("jobOpening") or {}
    return text_from_html(job.get("description") or "")


def _icims(m):
    # iCIMS pages wrap the posting in an iframe. The iframe version carries the JobPosting data.
    return _json_ld(f"https://{m['host']}/jobs/{m['id']}/job?in_iframe=1")


def _json_ld(url):
    """Most career sites put a schema.org JobPosting in the page for search engines."""
    page = _get(url, accept="text/html,application/xhtml+xml", ua=BROWSER_UA)
    for block in re.findall(r'(?is)<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page):
        try:
            data = json.loads(block.strip())
        except ValueError:
            continue
        stack = data if isinstance(data, list) else [data]
        while stack:
            item = stack.pop()
            if isinstance(item, dict):
                kind = item.get("@type")
                if kind == "JobPosting" or (isinstance(kind, list) and "JobPosting" in kind):
                    return text_from_html(item.get("description") or "")
                stack.extend(v for v in item.values() if isinstance(v, (list, dict)))
            elif isinstance(item, list):
                stack.extend(item)
    return None


ROUTES = [
    (re.compile(r"(?:job-)?boards(?:\.eu)?\.greenhouse\.io/(?P<slug>[^/?#]+)/jobs/(?P<id>\d+)"), _greenhouse),
    (re.compile(r"jobs\.lever\.co/(?P<slug>[^/?#]+)/(?P<id>[0-9a-f-]{36})"), _lever),
    (re.compile(r"jobs\.ashbyhq\.com/(?P<slug>[^/?#]+)/(?P<id>[0-9a-f-]{36})"), _ashby),
    (re.compile(r"jobs\.smartrecruiters\.com/(?P<slug>[^/?#]+)/(?P<id>\d+)"), _smartrecruiters),
    (re.compile(r"apply\.workable\.com/(?P<slug>(?!j/|api/)[^/?#]+)/j/(?P<id>[A-Z0-9]+)"), _workable),
    (re.compile(r"(?P<host>(?P<tenant>[a-z0-9-]+)\.wd\d+\.myworkdayjobs\.com)/(?:[a-z]{2}-[A-Z]{2}/)?(?P<site>[^/?#]+)/job/(?P<path>[^?#]+)"), _workday),
    (re.compile(r"(?P<host>wd\d+\.myworkdaysite\.com)/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/(?P<tenant>[^/?#]+)/(?P<site>[^/?#]+)/job/(?P<path>[^?#]+)"), _workday),
    (re.compile(r"(?P<host>[a-z0-9.-]+\.oraclecloud\.com)/hcmUI/CandidateExperience/[a-z]{2}(?:-[A-Z]{2})?/sites/(?P<site>[^/?#]+)/(?:requisitions/preview|job)/(?P<id>\d+)"), _oracle),
    (re.compile(r"(?P<co>[a-z0-9-]+)\.bamboohr\.com/(?:careers|jobs)/(?:view\.php\?id=)?(?P<id>\d+)"), _bamboohr),
    (re.compile(r"(?P<host>[a-z0-9.-]+\.icims\.com)/jobs/(?P<id>\d+)"), _icims),
]


def fetch_description(url):
    """The posting's text, from the job board's API when we know it, else the page's JobPosting data."""
    if not url:
        return None
    for pattern, fn in ROUTES:
        m = pattern.search(url)
        if m:
            try:
                text = fn(m.groupdict())
                if text:
                    return text[:MAX_TEXT]
            except (HTTPException, OSError, ValueError, KeyError):
                pass
            break
    try:
        text = _json_ld(url)
        return text[:MAX_TEXT] if text else None
    except (HTTPException, OSError, ValueError):
        return None


# ---------- responsibilities ----------

BULLET_RE = re.compile(r"^\s*(?:[•\-*–·▪●◦➤►✓✔]|\d{1,2}[.)])\s+")
DUTIES_HEAD_RE = re.compile(
    r"(what (you('|’)ll|you will|you'?d|you('|’)re going to) (do|be doing|work on|own|accomplish|tackle)|"
    r"responsibilit|duties|day[- ]to[- ]day|in this role|the role|your role|role overview|"
    r"what (the|this) (job|role|internship) (involves|looks like)|your impact|how you('|’)ll (contribute|help)|"
    r"projects|you will|the opportunity|what you('|’)ll learn and do|key (tasks|areas))",
    re.I,
)
STOP_HEAD_RE = re.compile(
    r"(qualifications?|requirements?|who you are|about you|what we('|’)?re looking for|you (have|bring|are|might|may)|"
    r"nice to have|preferred|bonus|benefits|perks|compensation|pay range|salary|about us|about the (company|team)|"
    r"why (join|work)|equal (opportunity|employment)|minimum|basic|skills|eligib|what you('|’)ll need|"
    r"what you bring|you should|ideal candidate|to apply|application|location|schedule|our (values|mission)|"
    r"who we are|what we offer|the details|logistics|program dates)",
    re.I,
)
NOT_A_DUTY_RE = re.compile(
    r"^(currently|pursuing|enrolled|experience|strong|proficien|excellent|ability|bachelor|must|minimum|"
    r"familiarity|knowledge|you are|you have|available|graduat|eligible|authorized|preferred|a passion|"
    r"passion|interest in|comfortable|detail[- ]oriented|self[- ]starter|\d+\+? years|applicants?|candidates?|"
    r"requires?|a minimum|paid\b|full[- ]time|part[- ]time|position (will be|is)|based (in|out)|located|"
    r"the internship program|\d+[- ]weeks?|hours|salary|compensation|benefits|start date|dates?:|gpa|"
    r"be (enrolled|at least|authorized|able|available|a |an )|able to|willing|flexibility|can (work|commit)|"
    r"approach all|open to)",
    re.I,
)


def _is_heading(line):
    if BULLET_RE.match(line) or len(line) > 90:
        return False
    return line.endswith(":") or line.isupper() or not re.search(r"[.!?]$", line)


def _clean(line):
    line = BULLET_RE.sub("", line).strip()
    return line[:217].rstrip() + "..." if len(line) > 220 else line


WEAK_HEAD_RE = re.compile(r"^(about )?(the|your|this) (role|opportunity|position)|role overview|in this role|^about the (role|job|internship)", re.I)


def _section(lines, i, limit):
    """Duties under the heading at lines[i]: its bullets, or its paragraphs when it has no bullets."""
    items, prose = [], []
    for nxt in lines[i + 1:]:
        if _is_heading(nxt) and (STOP_HEAD_RE.search(nxt) or items):
            break
        if BULLET_RE.match(nxt):
            items.append(_clean(nxt))
        elif not items and not _is_heading(nxt) and len(nxt) > 25:
            prose.append(_clean(nxt))
        if len(items) >= limit:
            break
    items = [x for x in items if not NOT_A_DUTY_RE.search(x)]
    if len(items) >= 2:
        return items[:limit]
    prose = [x for x in prose if not NOT_A_DUTY_RE.search(x)]
    return prose[:limit] if len(prose) >= 2 else []


def duties_from(text, limit=6):
    """Lines from the posting's responsibilities section, or its first list of tasks."""
    if not text:
        return []
    lines = [l.strip() for l in text.split("\n") if l.strip()]
    heads = [i for i, line in enumerate(lines)
             if _is_heading(line) and DUTIES_HEAD_RE.search(line) and not STOP_HEAD_RE.search(line)]
    # "Responsibilities" or "What you'll do" beats a general "About the role".
    for i in sorted(heads, key=lambda i: (bool(WEAK_HEAD_RE.search(lines[i])), i)):
        found = _section(lines, i, limit)
        if found:
            return found
    # No responsibilities heading: use the first run of 3+ bullets that read like tasks.
    run = []
    for line in lines + [""]:
        if BULLET_RE.match(line):
            run.append(_clean(line))
            continue
        tasks = [r for r in run if not NOT_A_DUTY_RE.search(r)]
        if len(run) >= 3 and len(tasks) >= len(run) * 0.6:
            return tasks[:limit]
        run = []
    return []


# ---------- how well the work matches ----------

# What Maia wants to do more of, from her stated targets: brand, product marketing, brand
# strategy, creator and growth marketing, consumer strategy and insights, and (since Dec 11)
# internal comms and media/editorial work like her Endeavor and Adobe comms applications. Weights are hers to tune.
GOOD = [
    ("Product marketing and launches", 3, r"product marketing|go-to-market|\bgtm\b|\blaunch(es|ing)?\b|positioning|messaging|value prop"),
    ("Brand and campaigns", 3, r"\bbrand(s|ing| strategy)?\b|campaigns?|creative briefs?|integrated marketing"),
    ("Consumer insights and research", 3, r"(consumer|customer|market|desk|competitive|competitor|audience|user|shopper|cultural|social listening)\s+(research|insights?|behaviou?r|patterns|analysis|landscape|trends?)|shopping (and buying )?patterns|surveys?|focus groups?|trend (research|reports?)"),
    ("Comms and editorial", 3, r"internal communications|internal comms|employee (communications|engagement|stories|recognition|newsletters?)|corporate communications|executive communications|editorial|journalis\w*|newsroom|\b(write|tell|produce|pitch|edit)\w* (staff |people |employee )?(stories|articles|features|profiles)|stories about|interview(ing)? (colleagues|employees|sources|people|staff)|announcements|talking points|press releases|employer brand"),
    ("Creators and community", 2, r"creators?|influencers?|ambassadors?|communit(y|ies)|\bugc\b"),
    ("Growth and lifecycle", 2, r"\bgrowth\b|lifecycle|email marketing|\bcrm\b|a/b test|experiments?|user acquisition|retention|funnels?|conversion"),
    ("Content and copy", 2, r"\bcontent\b|copy(writing)?\b|storytelling|\bwrit(e|es|ing)\b|editorial|newsletters?|scripts?|\bvideos?\b|podcasts?|case stud(y|ies)|website"),
    ("Partnerships and PR", 1, r"partnerships?|public relations|\bpr\b|press|media relations|communications (plan|strateg\w*|outreach|campaigns?)|publicity"),
    ("Social media", 1, r"social media|tiktok|instagram|short[- ]form|social content|social strategy"),
    ("General marketing", 0, r"marketing|collateral|promotional|promotions?\b"),
    ("Data and reporting", 1, r"analy[sz](e|is|ing)|metrics|dashboards?|performance reports?|kpis?"),
    ("AI tools", 1, r"\bai\b|generative|\bllms?\b|chatgpt|claude"),
]
BAD = [
    ("Sales calls and prospecting", 3, r"cold[- ]call|outbound|prospect(ing|s)?\b|lead gen|quotas?|book(ing)? (meetings|demos)|sales calls|door[- ]to[- ]door|\b[sb]dr\b"),
    ("Admin work", 2, r"data entry|administrative|clerical|answer(ing)? (the )?phones?|filing|calendar management|reception"),
    ("Event staffing", 2, r"event (staffing|setup|set-up)|set up and (tear|break) down|street team|load[- ]in"),
    ("Retail floor", 3, r"retail (store|floor)|sales floor|cashier|stocking shelves"),
    ("Design production", 1, r"photoshop|illustrator|indesign|after effects|figma|graphic design|design (assets|graphics)"),
    ("Coding", 2, r"\bpython\b|\bsql\b|javascript|write code|software development"),
]
GOOD_RE = [(name, w, re.compile(p, re.I)) for name, w, p in GOOD]
BAD_RE = [(name, w, re.compile(p, re.I)) for name, w, p in BAD]
CORE = {"Comms and editorial", "Product marketing and launches", "Brand and campaigns", "Consumer insights and research",
        "Creators and community", "Growth and lifecycle", "Content and copy"}


SUPPORTING = {"Data and reporting", "AI tools", "General marketing"}  # good to see, but not marketing work on their own


def _hits(body, table):
    return [(n, w) for n, w, r in table if r.search(body)]


def fit_from(text, duties):
    """(score 0-10, label, reasons) for how much of the work is the marketing Maia wants.

    With a responsibilities list, the score is the share of duties that are marketing work,
    minus duties that are sales calls, admin and so on. Without one, it falls back to
    which kinds of work the whole posting mentions, and tops out at "Some match".
    """
    if not text and not duties:
        return None, "No description", []
    if len(duties) >= 3:
        def credit(d):
            names = {n for n, _ in _hits(d, GOOD_RE)}
            if names - SUPPORTING:
                return 1  # a kind of marketing work Maia targets
            return 0.5 if "General marketing" in names else 0  # says marketing, but not which kind
        good_lines = sum(credit(d) for d in duties)
        bad_lines = sum(1 for d in duties if _hits(d, BAD_RE))
        body = "\n".join(duties)
        good, bad = _hits(body, GOOD_RE), _hits(body, BAD_RE)
        score = 10 * (good_lines - 0.7 * bad_lines) / len(duties)
        if {n for n, _ in good} & {"Product marketing and launches", "Brand and campaigns", "Consumer insights and research", "Comms and editorial"}:
            score += 1
        score = max(0, min(10, round(score)))
        label = "Strong match" if score >= 7 else "Some match" if score >= 4 else "Light on marketing"
    else:
        good, bad = _hits(text, GOOD_RE), _hits(text, BAD_RE)
        raw = sum(w for _, w in good) - sum(w for _, w in bad)
        score = max(0, min(6, round(raw * 0.6)))
        # No duties list to read, so don't call it light on marketing. Just say it's unclear.
        label = "Some match" if score >= 4 else "Duties unclear"
    reasons = [n for n, _ in sorted(good, key=lambda x: -x[1]) if n not in SUPPORTING][:4]
    reasons += [f"Also: {n.lower()}" for n, _ in bad]
    return score, label, reasons


def marketing_evidence(text, duties):
    """True when a role whose title doesn't say marketing still describes marketing work."""
    if not text or len(duties) < 3:
        return False
    core = {n for n, _ in _hits("\n".join(duties), GOOD_RE) if n in CORE}
    score, _, _ = fit_from(text, duties)
    return len(core) >= 2 and (score or 0) >= 6 and re.search(r"marketing", text, re.I) is not None


if __name__ == "__main__":  # python scripts/describe.py URL [URL...]
    import sys
    for u in sys.argv[1:]:
        t = fetch_description(u)
        d = duties_from(t)
        print(u, "\n  chars:", len(t or ""), "\n  duties:", *d, sep="\n    ")
        print("  fit:", fit_from(t, d))
