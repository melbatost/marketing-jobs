#!/usr/bin/env python3
"""Find which job board a company uses. Run by the "Probe boards" workflow.

Reads probe/candidates.json and writes probe/results.json. For each company it tries
slug guesses on Greenhouse, Ashby, Lever, Workable and SmartRecruiters, and counts
open roles and marketing internships. It also checks raw URLs (status, redirect target,
first bytes) and Workday career sites.
"""

import json
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener

sys.path.insert(0, str(Path(__file__).resolve().parent))
import fetch_jobs as fj  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent
IN_FILE = ROOT / "probe" / "candidates.json"
OUT_FILE = ROOT / "probe" / "results.json"
UA = {"User-Agent": "Mozilla/5.0 (compatible; marketing-jobs-probe/1.0)"}


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


NO_REDIRECT = build_opener(NoRedirect)


def slug_guesses(name, extra):
    base = name.lower().replace("&", "and")
    out = list(extra or [])
    for s in (re.sub(r"[^a-z0-9]", "", base), re.sub(r"[^a-z0-9]+", "-", base).strip("-")):
        if s not in out:
            out.append(s)
    return out


def count_greenhouse(slug):
    data = fj.fetch_json(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs")
    jobs = data.get("jobs", [])
    hits = [j["title"] for j in jobs if fj.is_marketing(j.get("title") or "", [])]
    return len(jobs), hits


def count_ashby(slug):
    data = fj.fetch_json(f"https://api.ashbyhq.com/posting-api/job-board/{slug}")
    jobs = data.get("jobs", [])
    hits = [j["title"] for j in jobs if fj.is_marketing(j.get("title") or "", [j.get("department") or "", j.get("team") or ""])]
    return len(jobs), hits


def count_lever(slug):
    data = fj.fetch_json(f"https://api.lever.co/v0/postings/{slug}?mode=json")
    jobs = data if isinstance(data, list) else []
    if not jobs:
        raise ValueError("empty")
    hits = [j["text"] for j in jobs if fj.is_marketing(j.get("text") or "", [(j.get("categories") or {}).get("team") or ""])]
    return len(jobs), hits


def count_workable(slug):
    data = fj.fetch_json(f"https://apply.workable.com/api/v1/widget/accounts/{slug}")
    jobs = data.get("jobs", [])
    hits = [j["title"] for j in jobs if fj.is_marketing(j.get("title") or "", [j.get("department") or ""])]
    return len(jobs), hits


def count_smartrecruiters(slug):
    data = fj.fetch_json(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings?limit=100")
    total = data.get("totalFound", 0)
    if not total:
        raise ValueError("empty")
    jobs = data.get("content", [])
    hits = [j["name"] for j in jobs if fj.is_marketing(j.get("name") or "", [(j.get("department") or {}).get("label") or ""])]
    return total, hits


ATS = {
    "greenhouse": count_greenhouse,
    "ashby": count_ashby,
    "lever": count_lever,
    "workable": count_workable,
    "smartrecruiters": count_smartrecruiters,
}


def probe_company(c):
    found = []
    for slug in slug_guesses(c["name"], c.get("slugs")):
        for board, fn in ATS.items():
            if c.get("boards") and board not in c["boards"]:
                continue
            try:
                total, hits = fn(slug)
            except (HTTPError, URLError, TimeoutError, ValueError, KeyError, TypeError):
                continue
            found.append({"board": board, "slug": slug, "open_roles": total, "marketing_interns": hits[:10]})
    return {"name": c["name"], "found": found}


def probe_url(u):
    url, method, body = u["url"], u.get("method", "GET"), u.get("body")
    data = json.dumps(body).encode() if body is not None else None
    headers = dict(UA, **({"Content-Type": "application/json", "Accept": "application/json"} if data else {}))
    req = Request(url, data=data, headers=headers, method=method)
    try:
        with NO_REDIRECT.open(req, timeout=30) as r:
            raw = r.read(5000000)
            text = raw.decode("utf-8", "replace")
            if u.get("save"):
                (ROOT / "probe" / "raw").mkdir(exist_ok=True)
                (ROOT / "probe" / "raw" / u["save"]).write_bytes(raw)
            return {"url": url, "status": r.status, "type": r.headers.get("Content-Type"), "head": text[:1500], "links": sorted(set(re.findall(r"https?://[a-z0-9.-]+(?:/[A-Za-z0-9_./-]{0,40})?", text)))[:300], "mentions": [text[max(0, m.start()-200):m.start()+200] for m in re.finditer(r"(?i)intern|collection_?id|getro|data-page", text)][:15]}
    except HTTPError as e:
        return {"url": url, "status": e.code, "location": e.headers.get("Location"),
                "head": e.read(600).decode("utf-8", "replace")}
    except (URLError, TimeoutError) as e:
        return {"url": url, "error": str(e)[:200]}


def main():
    spec = json.loads(IN_FILE.read_text())
    with ThreadPoolExecutor(max_workers=16) as pool:
        companies = list(pool.map(probe_company, spec.get("companies", [])))
        urls = list(pool.map(probe_url, spec.get("urls", [])))
    OUT_FILE.write_text(json.dumps({"companies": companies, "urls": urls}, indent=1, ensure_ascii=False) + "\n")
    hits = [c for c in companies if c["found"]]
    print(f"{len(hits)} of {len(companies)} companies found a board; {len(urls)} URLs checked")


if __name__ == "__main__":
    main()
