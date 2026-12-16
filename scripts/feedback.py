"""Maia's "Not interested" choices from the board, and what the feed learns from them.

The board saves each choice to data/feedback.json through the GitHub API:

    {"decisions": [{"id": "...", "company": "...", "title": "...", "reason": "work",
                    "duties": ["..."], "url": "...", "at": "2026-12-11T...", "undo": false}]}

Reasons: work (the work isn't for me), company (not this company), timing (dates or season
don't work), location, pay, level (MBA, grad or senior roles), closed (posting closed),
applied (already applied), other. Timing, level and closed only hide that role; they don't teach. The latest entry for an id wins, so an undo cancels it.

What the feed does with them:
- Every role she passed on gets "dismissed" with her reason. The board hides those.
- "Not this company" hides every role from that company, now and later.
- "Work isn't for me" and "something else" teach it: roles whose title and duties look a lot
  like one she passed on get "like_passed" and drop 3 points in the Best match sort.
- "Already applied" works the other way: roles that look like one she applied to get
  "like_applied" and gain 1 point.
"""

import json
import math
import re
from collections import Counter

STOP = set("""a an and are as at be by for from has have in into is it its of on or our the their this to
we will with you your yours they them who what how all any can more most other than that these those
not but also may such each per via about across within while help helps helping work works working
team teams intern interns internship internships summer 2026 2027 2028 program role roles support
supporting assist assisting including include various new key ensure using use""".split())
# Cosine similarity of title + duties. Two unrelated marketing roles usually score under 0.15,
# and near-twins land above 0.3. Roles without duties aren't compared, since titles alone
# say too little (that's the point of reading the duties).
LIKE_PASSED = 0.25
LIKE_APPLIED = 0.25


def load(path):
    """The latest decision per role id, without undone ones."""
    try:
        data = json.loads(path.read_text()) if path.exists() else {}
    except ValueError:
        return {}
    latest = {}
    for d in data.get("decisions", []):
        if d.get("id"):
            latest[d["id"]] = d
    return {k: v for k, v in latest.items() if not v.get("undo")}


def norm_company(name):
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def _tokens(text):
    return [w for w in re.findall(r"[a-z][a-z&'-]{2,}", (text or "").lower()) if w not in STOP]


def role_text(job):
    return " ".join([job.get("title", "")] + list(job.get("duties") or []))


def _vectors(docs):
    counts = [Counter(_tokens(d)) for d in docs]
    df = Counter(w for c in counts for w in c)
    n = len(docs)
    vecs = []
    for c in counts:
        v = {w: tf * math.log(1 + n / df[w]) for w, tf in c.items()}
        norm = math.sqrt(sum(x * x for x in v.values())) or 1
        vecs.append({w: x / norm for w, x in v.items()})
    return vecs


def _cos(a, b):
    if len(a) > len(b):
        a, b = b, a
    return sum(x * b.get(w, 0) for w, x in a.items())


def apply(jobs, decisions):
    """Mark dismissed roles and roles that look like ones she passed on or applied to."""
    muted = {norm_company(d.get("company")) for d in decisions.values() if d.get("reason") == "company"}
    passed = [d for d in decisions.values() if d.get("reason") in ("work", "other") and len(d.get("duties") or []) >= 2]
    applied = [d for d in decisions.values() if d.get("reason") == "applied" and len(d.get("duties") or []) >= 2]

    for j in jobs:
        d = decisions.get(j["id"])
        if d:
            j["dismissed"] = d.get("reason") or "other"
        elif norm_company(j["company"]) in muted:
            j["dismissed"] = "company"

    live = [j for j in jobs if not j.get("dismissed") and len(j.get("duties") or []) >= 2]
    refs = passed + applied
    if not live or not refs:
        return {"dismissed": sum(1 for j in jobs if j.get("dismissed")), "like_passed": 0, "like_applied": 0}
    vecs = _vectors([role_text(j) for j in live] + [role_text(d) for d in refs])
    job_vecs, ref_vecs = vecs[:len(live)], vecs[len(live):]
    stats = Counter()
    for j, v in zip(live, job_vecs):
        best_pass = max(((_cos(v, rv), d) for rv, d in zip(ref_vecs[:len(passed)], passed)), default=(0, None), key=lambda x: x[0])
        best_app = max(((_cos(v, rv), d) for rv, d in zip(ref_vecs[len(passed):], applied)), default=(0, None), key=lambda x: x[0])
        if best_pass[0] >= LIKE_PASSED:
            j["like_passed"] = f"{best_pass[1].get('title')} at {best_pass[1].get('company')}"
            if j.get("fit") is not None:
                j["fit"] = max(0, j["fit"] - 3)
            stats["like_passed"] += 1
        if best_app[0] >= LIKE_APPLIED and not j.get("like_passed"):
            j["like_applied"] = f"{best_app[1].get('title')} at {best_app[1].get('company')}"
            if j.get("fit") is not None:
                j["fit"] = min(10, j["fit"] + 1)
            stats["like_applied"] += 1
    stats["dismissed"] = sum(1 for j in jobs if j.get("dismissed"))
    return dict(stats)
