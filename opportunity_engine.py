#!/usr/bin/env python3
"""
STEAMery Grant Opportunity Engine
=================================

Finds OPEN grant opportunities (not just foundations) from the official
Grants.gov API, screens each one against The STEAMery's profile, and writes:

  opportunities.json   every opportunity checked, with the reason for each verdict
  opportunities.csv    the same, for spreadsheets
  opportunities.html   a readable report with the top picks first

Data sources
  - Grants.gov search2 + fetchOpportunity APIs (free, no key, US federal grants).
  - indiana_sources.json: a hand-checked list of Indiana funders. These have no
    live feed, so each entry carries a source link and a last-verified date.

What it does NOT promise
  - Federal listings often leave award amounts blank; the report says "not stated"
    instead of guessing.
  - "Eligible" means nothing in the listing rules The STEAMery out. Always read the
    full notice before applying.

Usage
  python3 opportunity_engine.py                 # full run (~2-5 minutes)
  python3 opportunity_engine.py --max-details 40
  python3 opportunity_engine.py --offline FILE  # re-screen a saved raw dump (testing)
"""

from __future__ import annotations

import argparse
import csv
import html
import json
import re
import sys
import time
from dataclasses import dataclass, field, asdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

import requests

# ─────────────────────────────────────────────────────────────────────────────
# SECTION 0: Settings and The STEAMery profile
# ─────────────────────────────────────────────────────────────────────────────

API = "https://api.grants.gov/v1/api"
USER_AGENT = "STEAMery-OpportunityEngine/1.0 (nonprofit research)"
REQUEST_DELAY_SECONDS = 0.4
HERE = Path(__file__).resolve().parent

# Searches run against Grants.gov. Each is (keyword, why it matters to The STEAMery).
SEARCHES = [
    ("STEM education", "core programs"),
    ("science education youth", "BioTech/BioArt, coding club"),
    ("informal science learning", "makerspace and lab model"),
    ("rural education", "Brown County is rural"),
    ("rural community development", "facility and local economy"),
    ("workforce training", "adult AI classes, Project Fish"),
    ("arts education", "Youth Art League, ceramics"),
    ("museum library learning", "informal learning institutions"),
    ("agriculture youth education", "Community Greenhouse Lab"),
    ("computer science education", "coding club, esports PC builds"),
    ("small business technical assistance rural", "Project Fish"),
    ("humanities community", "public programs"),
]

# Grants.gov applicant type codes.
#   12 = Nonprofits with 501(c)(3) status, other than higher education
#   25 = Others (see eligibility text)
#   99 = Unrestricted
SEARCH_ELIGIBILITIES = "12|25|99"
DIRECT_ELIGIBLE_TYPES = {"12", "99"}

PROFILE = {
    "name": "The STEAMery, Inc.",
    "type": "501(c)(3) nonprofit (not higher education)",
    "state": "IN",
    "incorporated": "2024-12",
    "facts": [
        "501(c)(3) since December 2024 (under 2 years old)",
        "Rural: Helmsburg, Brown County, Indiana (unincorporated village)",
        "Not a municipality, school district, tribe or university",
        "No audited financial statements",
        "No site control: does not own or lease its planned building",
        "No paid staff; very small operating budget",
    ],
}

# Text in an eligibility section that means "a person must check this".
# Each rule: (pattern, plain-language reason).
REVIEW_PATTERNS = [
    (r"institutions? of higher education|colleges? (and|or) universit", "Mentions universities as applicants"),
    (r"\bstate (agenc|government|educational agenc)", "May require a state agency applicant"),
    (r"\blocal (government|educational agenc)|\bmunicipal|\bcounty government|\bunits? of local government", "May require a local government applicant"),
    (r"\btribal|\bindian tribe", "May be limited to tribal applicants"),
    (r"\baudit(ed)?\b|single audit", "Mentions audits (The STEAMery has none)"),
    (r"\b(two|three|five|2|3|5)\s*\(?\d?\)?\s*years? (of|in) (operation|existence|experience)|established for at least", "May require years of operating history"),
    (r"\bsite control|\bown(s|ership)? (of )?the (property|facility|building)|long[- ]term lease", "May require site control"),
    (r"\bmatch(ing)? (funds|requirement)|cost[- ]shar", "May require matching funds"),
    (r"\bconsortium|\bpartnership (must|is required)|lead applicant", "May require a partnership or consortium"),
]

# Text that makes an opportunity a poor fit even if technically open to nonprofits.
NOT_ELIGIBLE_PATTERNS = [
    (r"only (state|local|tribal) governments", "Only governments may apply"),
    (r"eligible applicants (are|is) limited to (state|local|tribal|institutions)", "Applicants limited to another type"),
    (r"must be an? (institution of higher education|accredited (college|university))", "Must be a university"),
    (r"foreign (organizations|entities) only|non-?U\.?S\.? (organizations|entities) only", "For non-US organizations only"),
]

# Relevance: words in the title, summary and categories.
RELEVANT_TERMS = {
    "stem": 3, "science": 2, "technology": 2, "engineering": 2, "math": 2,
    "education": 2, "learning": 2, "youth": 3, "student": 1, "k-12": 3,
    "informal": 3, "museum": 2, "library": 2, "makerspace": 4, "maker": 2,
    "rural": 4, "community": 1, "workforce": 3, "training": 1, "career": 2,
    "arts": 2, "art": 1, "humanities": 2, "agricultur": 2, "greenhouse": 4,
    "food": 1, "computer science": 3, "coding": 3, "after-school": 3,
    "afterschool": 3, "out-of-school": 3, "small business": 2, "entrepreneur": 2,
}
IRRELEVANT_TERMS = {
    "clinical trial": -6, "clinical": -3, "biomedical research": -5, "r01": -6,
    "dissertation": -5, "postdoctoral": -5, "fellowship": -2, "military": -4,
    "defense": -3, "naval": -5, "army": -4, "air force": -4, "nuclear": -4,
    "international": -2, "overseas": -4, "embassy": -6, "country": -2,
    "family planning": -6, "hiv": -4, "opioid": -2, "veteran": -2,
    "request for information": -6, "rfi": -4, "laboratory research": -3,
    "undergraduate": -5, "graduate": -4, "doctoral": -6, "phd": -6, "faculty": -4,
    "postsecondary": -3, "higher education": -3, "investigator": -4, "researchers": -3,
    "research": -2, "professional formation": -5, "law": -2, "cooperative agreement for": -1,
    "health": -2, "surveillance": -4, "hepatitis": -6, "cancer": -5, "maternity": -6,
    "obstetric": -6, "residency": -5, "drug": -4, "indemnity": -6, "artist exchange": -4,
    "suicide": -4, "safety and health": -3, "miner": -6, "sti ": -6, "radiation": -6,
    "behavioral health": -4, "disease": -3, "prevention": -2, "medical": -3,
}
# Positive phrases worth more than their single words.
RELEVANT_TERMS.update({"public humanities": 3, "informal stem": 6, "informal science": 5,
                       "technical assistance": 1, "community-based": 2, "rural development": 3})
RELEVANT_CATEGORIES = {
    "ED": 4,  # Education
    "AR": 3,  # Arts
    "HU": 3,  # Humanities
    "CD": 2,  # Community Development
    "ELT": 2, # Employment, Labor and Training
    "AG": 1,  # Agriculture
    "FN": 1,  # Food and Nutrition
    "ST": -1, # Science and Technology and other R&D: mostly research funding
    "HL": -5, # Health
}
PROGRAM_CATEGORIES = {"ED", "AR", "HU", "CD", "ELT", "AG", "FN"}

LARGE_AWARD = 2_000_000          # above this, flag as likely beyond capacity
CLOSING_SOON_DAYS = 21
PLACEHOLDER_YEARS_AHEAD = 5      # deadlines further out than this are "accepted any time" placeholders
TOP_PICKS = 3


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 1: Fetching from Grants.gov
# ─────────────────────────────────────────────────────────────────────────────

class GrantsGov:
    def __init__(self, delay: float = REQUEST_DELAY_SECONDS):
        self.s = requests.Session()
        self.s.headers.update({"Content-Type": "application/json", "User-Agent": USER_AGENT})
        self.delay = delay

    def _post(self, endpoint: str, body: dict, tries: int = 3) -> dict:
        last = None
        for attempt in range(tries):
            try:
                time.sleep(self.delay)
                r = self.s.post(f"{API}/{endpoint}", json=body, timeout=40)
                r.raise_for_status()
                payload = r.json()
                if payload.get("errorcode") not in (0, None):
                    raise RuntimeError(payload.get("msg") or "Grants.gov error")
                return payload.get("data") or {}
            except Exception as e:  # network, HTTP or API error: back off and retry
                last = e
                time.sleep(2 * (attempt + 1))
        raise RuntimeError(f"Grants.gov {endpoint} failed after {tries} tries: {last}")

    def search(self, keyword: str, rows: int = 100, max_pages: int = 3) -> list[dict]:
        hits: list[dict] = []
        for page in range(max_pages):
            data = self._post("search2", {
                "keyword": keyword,
                "oppStatuses": "forecasted|posted",
                "eligibilities": SEARCH_ELIGIBILITIES,
                "rows": rows,
                "startRecordNum": page * rows,
            })
            batch = data.get("oppHits") or []
            hits.extend(batch)
            if len(batch) < rows:
                break
        return hits

    def details(self, opp_id: str) -> dict:
        return self._post("fetchOpportunity", {"opportunityId": int(opp_id)})


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 2: Normalising one opportunity
# ─────────────────────────────────────────────────────────────────────────────

def _strip_html(text: Optional[str]) -> str:
    if not text:
        return ""
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _money(value) -> Optional[int]:
    """Grants.gov sends amounts as numbers, numeric strings, 'none' or 0."""
    if value in (None, "", "none", "None"):
        return None
    try:
        n = int(float(str(value).replace(",", "").replace("$", "")))
    except ValueError:
        return None
    return n if n > 1 else None   # agencies enter $0 or $1 to mean "not stated"


def _date(value: Optional[str]) -> Optional[date]:
    """Accepts 'MM/DD/YYYY', 'YYYY-MM-DD-hh-mm-ss' and 'Mon DD, YYYY ...'."""
    if not value:
        return None
    value = value.strip()
    for fmt, cut in (("%m/%d/%Y", 10), ("%Y-%m-%d", 10), ("%b %d, %Y", 12)):
        try:
            return datetime.strptime(value[:cut], fmt).date()
        except ValueError:
            continue
    return None


@dataclass
class Opportunity:
    id: str
    number: str
    title: str
    agency: str
    status: str                      # posted | forecasted
    url: str
    open_date: Optional[str] = None
    close_date: Optional[str] = None
    close_date_note: str = ""
    award_floor: Optional[int] = None
    award_ceiling: Optional[int] = None
    award_text: str = "not stated"
    cost_sharing: Optional[bool] = None
    applicant_types: list = field(default_factory=list)
    eligibility_text: str = ""
    categories: list = field(default_factory=list)
    summary: str = ""
    last_updated: str = ""
    matched_searches: list = field(default_factory=list)
    # screening output
    verdict: str = ""                # eligible | needs review | not eligible | closed
    reasons: list = field(default_factory=list)
    evidence: list = field(default_factory=list)
    flags: list = field(default_factory=list)
    relevance: int = 0
    relevance_terms: list = field(default_factory=list)
    top_pick: bool = False


def build_opportunity(hit: dict, detail: Optional[dict]) -> Opportunity:
    detail = detail or {}
    syn = detail.get("synopsis") or {}
    fc = detail.get("forecast") or {}
    src = syn or fc           # posted opportunities have a synopsis, forecasts a forecast

    status = (hit.get("oppStatus") or ("posted" if syn else "forecasted")).lower()
    opp_id = str(hit.get("id") or detail.get("id"))

    if syn:
        close = _date(syn.get("responseDateStr")) or _date(syn.get("responseDate")) or _date(hit.get("closeDate"))
    else:
        close = _date(fc.get("estApplicationResponseDateStr")) or _date(fc.get("estApplicationResponseDate")) or _date(hit.get("closeDate"))
    note = "" if syn else ("estimated" if close else "")
    if close and close > date.today() + timedelta(days=365 * PLACEHOLDER_YEARS_AHEAD):
        close, note = None, "rolling: no fixed deadline (placeholder date in listing)"
    if not close and not note:
        note = ("not yet announced (forecast)" if not syn
                else "rolling or not stated: no deadline in the listing")

    opened = _date(hit.get("openDate")) or _date(src.get("postingDateStr")) or _date(src.get("postingDate"))
    floor = _money(src.get("awardFloor"))
    ceiling = _money(src.get("awardCeiling"))
    if floor and ceiling:
        award_text = f"${floor:,} – ${ceiling:,}"
    elif ceiling:
        award_text = f"up to ${ceiling:,}"
    elif floor:
        award_text = f"from ${floor:,}"
    else:
        award_text = "not stated"

    return Opportunity(
        id=opp_id,
        number=hit.get("number") or detail.get("opportunityNumber") or "",
        title=html.unescape(hit.get("title") or detail.get("opportunityTitle") or ""),
        agency=hit.get("agency") or src.get("agencyName") or hit.get("agencyCode") or "",
        status=status,
        url=f"https://www.grants.gov/search-results-detail/{opp_id}",
        open_date=opened.isoformat() if opened else None,
        close_date=close.isoformat() if close else None,
        close_date_note=note,
        award_floor=floor,
        award_ceiling=ceiling,
        award_text=award_text,
        cost_sharing=src.get("costSharing") if isinstance(src.get("costSharing"), bool) else None,
        applicant_types=[{"id": t.get("id"), "label": t.get("description")} for t in (src.get("applicantTypes") or [])],
        eligibility_text=_strip_html(src.get("applicantEligibilityDesc")),
        categories=[{"id": c.get("id"), "label": c.get("description")} for c in (src.get("fundingActivityCategories") or [])],
        summary=_strip_html(src.get("synopsisDesc") or src.get("forecastDesc"))[:1500],
        last_updated=str(src.get("lastUpdatedDate") or ""),
    )


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 3: Screening against The STEAMery profile
# ─────────────────────────────────────────────────────────────────────────────

def _snippet(text: str, m: re.Match, width: int = 90) -> str:
    a, b = max(0, m.start() - width), min(len(text), m.end() + width)
    return ("…" if a else "") + text[a:b].strip() + ("…" if b < len(text) else "")


def _term_score(text: str) -> tuple[int, list[str]]:
    score, hits = 0, []
    text = text.lower()
    for term, w in {**RELEVANT_TERMS, **IRRELEVANT_TERMS}.items():
        if re.search(r"(?<![a-z])" + re.escape(term), text):
            score += w
            hits.append(term if w > 0 else f"-{term}")
    return score, hits


def title_score(title: str) -> int:
    return _term_score(html.unescape(title or ""))[0]


def score_relevance(o: Opportunity) -> None:
    t_score, t_hits = _term_score(o.title)
    s_score, s_hits = _term_score(o.summary)
    score = 2 * t_score + s_score
    hits = [f"title:{h}" for h in t_hits] + [h for h in s_hits if h not in t_hits]
    for c in o.categories:
        w = RELEVANT_CATEGORIES.get(c.get("id") or "", 0)
        if w:
            score += w
            hits.append(f"category:{c.get('label')}")
    o.relevance, o.relevance_terms = score, hits


def screen(o: Opportunity, today: Optional[date] = None) -> Opportunity:
    today = today or date.today()
    reasons, evidence, flags = [], [], []

    # 1. Still open?
    close = date.fromisoformat(o.close_date) if o.close_date else None
    if close and close < today:
        o.verdict, o.reasons = "closed", [f"Closed on {close.isoformat()}"]
        score_relevance(o)
        return o
    if close and (close - today).days <= CLOSING_SOON_DAYS:
        flags.append(f"Closes soon: {close.isoformat()}")
    if o.status == "forecasted":
        flags.append("Forecast only: not yet open for applications")
    if not close:
        flags.append("No deadline listed: check the notice")

    # 2. Applicant type.
    type_ids = {t.get("id") for t in o.applicant_types}
    verdict = "eligible"
    if type_ids & DIRECT_ELIGIBLE_TYPES:
        reasons.append("501(c)(3) nonprofits are a listed applicant type" if "12" in type_ids
                       else "Open to any applicant type")
    elif "25" in type_ids:
        verdict = "needs review"
        reasons.append("Eligibility is 'Other': the notice text decides")
    elif type_ids:
        verdict = "not eligible"
        labels = ", ".join(sorted(t.get("label") or "" for t in o.applicant_types))[:200]
        reasons.append(f"501(c)(3) nonprofits are not a listed applicant type ({labels})")
    else:
        verdict = "needs review"
        reasons.append("Applicant types not listed")

    # 3. Eligibility text.
    text = o.eligibility_text
    if verdict != "not eligible":
        for pat, why in NOT_ELIGIBLE_PATTERNS:
            m = re.search(pat, text, re.I)
            if m:
                verdict = "not eligible"
                reasons.append(why)
                evidence.append(_snippet(text, m))
        for pat, why in REVIEW_PATTERNS:
            m = re.search(pat, text, re.I)
            if m:
                if verdict == "eligible":
                    verdict = "needs review"
                reasons.append(why)
                evidence.append(_snippet(text, m))

    # 4. Money.
    if o.cost_sharing is True:
        if verdict == "eligible":
            verdict = "needs review"
        reasons.append("Listing says cost sharing or matching is required")
    if o.award_floor and o.award_floor >= LARGE_AWARD:
        flags.append(f"Minimum award ${o.award_floor:,}: likely beyond current capacity")
    elif o.award_ceiling and o.award_ceiling >= LARGE_AWARD * 5:
        flags.append("Very large program: awards may favour established organisations")

    o.verdict, o.reasons, o.evidence, o.flags = verdict, reasons, evidence[:4], flags
    score_relevance(o)
    return o


def pick_top(opps: list[Opportunity], n: int = TOP_PICKS) -> None:
    order = {"eligible": 0, "needs review": 1}
    pool = [o for o in opps if o.verdict in order and o.status == "posted" and o.relevance >= 10
            and not any(f.startswith("Minimum award") for f in o.flags)
            and not any("universities" in r for r in o.reasons)
            and any(c.get("id") in PROGRAM_CATEGORIES for c in o.categories)]
    pool.sort(key=lambda o: (order[o.verdict], -o.relevance, o.close_date or "9999"))
    for o in pool[:n]:
        o.top_pick = True


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 4: Outputs
# ─────────────────────────────────────────────────────────────────────────────

VERDICT_ORDER = {"eligible": 0, "needs review": 1, "not eligible": 2, "not screened": 3, "closed": 4}


def sort_key(o: Opportunity):
    # Top picks first, then usable listings by how well they fit, then the rest.
    unusable = o.verdict in ("not eligible", "not screened", "closed")
    return (not o.top_pick, unusable, -o.relevance, VERDICT_ORDER.get(o.verdict, 9), o.close_date or "9999")


def write_json(path: Path, opps: list[Opportunity], meta: dict) -> None:
    path.write_text(json.dumps({**meta, "opportunities": [asdict(o) for o in opps]}, indent=2))


def write_csv(path: Path, opps: list[Opportunity]) -> None:
    """One row per opportunity shown in the report: closed and unscreened listings are left out."""
    opps = [o for o in opps if o.verdict not in ("closed", "not screened")]
    cols = ["top_pick", "verdict", "relevance", "title", "agency", "number", "status", "open_date",
            "close_date", "award_text", "reasons", "flags", "url"]
    with path.open("w", newline="") as f:
        w = csv.writer(f)
        w.writerow(cols)
        for o in opps:
            w.writerow([o.top_pick, o.verdict, o.relevance, o.title, o.agency, o.number, o.status,
                        o.open_date or "", o.close_date or o.close_date_note or "", o.award_text,
                        "; ".join(o.reasons), "; ".join(o.flags), o.url])


def _e(s) -> str:
    return html.escape(str(s if s is not None else ""))


def write_html(path: Path, opps: list[Opportunity], meta: dict, indiana: list[dict]) -> None:
    counts = meta["counts"]
    rows = []
    for o in opps:
        if o.verdict in ("closed", "not screened"):
            continue
        badge = {"eligible": "ok", "needs review": "warn", "not eligible": "no"}.get(o.verdict, "no")
        detail = "".join(f"<li>{_e(r)}</li>" for r in o.reasons + o.flags)
        quotes = "".join(f"<blockquote>{_e(q)}</blockquote>" for q in o.evidence)
        close = _e(o.close_date or o.close_date_note or "not stated")
        if o.close_date and o.close_date_note:
            close += f" <span class='muted'>({_e(o.close_date_note)})</span>"
        rows.append(f"""
<tr class="v-{badge}{' top' if o.top_pick else ''}" data-verdict="{_e(o.verdict)}">
  <td>{'★ ' if o.top_pick else ''}<span class="badge {badge}">{_e(o.verdict)}</span></td>
  <td><a href="{_e(o.url)}" target="_blank" rel="noopener">{_e(o.title)}</a>
      <div class="muted">{_e(o.agency)} · {_e(o.number)} · {_e(o.status)}</div>
      <details><summary>Why</summary><ul>{detail}</ul>{quotes}
      <p class="muted">Relevance {o.relevance}: {_e(', '.join(o.relevance_terms) or 'no matching terms')}</p></details></td>
  <td>{close}</td>
  <td>{_e(o.award_text)}</td>
  <td class="num">{o.relevance}</td>
</tr>""")

    ind_rows = "".join(f"""
<tr><td><a href="{_e(s.get('url'))}" target="_blank" rel="noopener">{_e(s.get('name'))}</a>
<div class="muted">{_e(s.get('what'))}</div></td>
<td>{_e(s.get('fit'))}</td><td>{_e(s.get('last_verified') or 'not yet verified')}</td></tr>""" for s in indiana)

    facts = "".join(f"<li>{_e(f)}</li>" for f in PROFILE["facts"])
    path.write_text(f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>STEAMery Grant Opportunities</title>
<style>
:root{{--ink:#1e293b;--muted:#64748b;--line:#e2e8f0;--ok:#15803d;--warn:#b45309;--no:#b91c1c}}
body{{font:15px/1.5 system-ui,-apple-system,sans-serif;color:var(--ink);margin:0;background:#f8fafc}}
main{{max-width:1100px;margin:0 auto;padding:28px 20px 60px}}
h1{{font-size:24px;margin:0 0 4px}} h2{{font-size:18px;margin:32px 0 8px}}
.muted{{color:var(--muted);font-size:13px}}
.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}
.card{{background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px 16px;min-width:130px}}
.card b{{display:block;font-size:22px}}
table{{width:100%;border-collapse:collapse;background:#fff;border:1px solid var(--line);border-radius:10px;overflow:hidden}}
th,td{{text-align:left;padding:10px 12px;border-bottom:1px solid var(--line);vertical-align:top}}
th{{font-size:12px;text-transform:uppercase;letter-spacing:.04em;color:var(--muted);background:#f1f5f9}}
td.num{{text-align:right;font-variant-numeric:tabular-nums}}
tr.top td{{background:#fffbeb}}
.badge{{display:inline-block;font-size:12px;font-weight:600;padding:2px 8px;border-radius:99px;border:1px solid}}
.badge.ok{{color:var(--ok)}} .badge.warn{{color:var(--warn)}} .badge.no{{color:var(--no)}}
blockquote{{margin:6px 0;padding:6px 10px;border-left:3px solid var(--line);color:var(--muted);font-size:13px}}
.filters button{{font:inherit;border:1px solid var(--line);background:#fff;border-radius:8px;padding:4px 10px;cursor:pointer}}
.filters button.on{{border-color:var(--ink)}}
.note{{background:#fff;border:1px solid var(--line);border-radius:10px;padding:12px 16px}}
a{{color:#1d4ed8}}
</style></head><body><main>
<h1>Grant Opportunities for The STEAMery</h1>
<p class="muted">Updated {_e(meta['generated_at'])} · Source: Grants.gov (official US federal listings) · {counts['listings']} listings found, {counts['checked']} with relevant titles checked in detail</p>
<p><a href="opportunities.csv" download>Download as spreadsheet (CSV)</a></p>

<div class="cards">
 <div class="card"><b>{counts['top_picks']}</b>top picks</div>
 <div class="card"><b>{counts['eligible']}</b>eligible</div>
 <div class="card"><b>{counts['needs review']}</b>need review</div>
 <div class="card"><b>{counts['not eligible']}</b>not eligible</div>
</div>

<div class="note"><b>How to read this.</b> "Eligible" means nothing in the listing rules The STEAMery out;
"needs review" means a rule might, and the quoted text shows which. Neither replaces reading the full notice.
Award amounts are shown only when the agency states them. Profile used for screening:<ul>{facts}</ul></div>

<h2>Federal opportunities</h2>
<p class="filters">Show:
 <button class="on" data-f="useful">Eligible + needs review</button>
 <button data-f="eligible">Eligible only</button>
 <button data-f="all">Everything</button></p>
<table id="opps"><thead><tr><th>Verdict</th><th>Opportunity</th><th>Closes</th><th>Award</th><th>Relevance</th></tr></thead>
<tbody>{''.join(rows) or '<tr><td colspan=5>No open opportunities found this run.</td></tr>'}</tbody></table>

<h2>Indiana sources (checked by hand)</h2>
<p class="muted">No free live feed exists for these. Each link was checked on the date shown; confirm current deadlines on the funder's site.</p>
<table><thead><tr><th>Funder</th><th>Possible fit</th><th>Last verified</th></tr></thead><tbody>{ind_rows or '<tr><td colspan=3>None listed yet.</td></tr>'}</tbody></table>

<p class="muted" style="margin-top:28px">Also see the <a href="report.html">foundation research report</a> (private foundations from tax filings; not open grants).</p>
</main>
<script>
const rows=[...document.querySelectorAll('#opps tbody tr[data-verdict]')];
function apply(f){{rows.forEach(r=>{{const v=r.dataset.verdict;r.hidden=f==='all'?false:f==='eligible'?v!=='eligible':v==='not eligible';}});}}
document.querySelectorAll('.filters button').forEach(b=>b.onclick=()=>{{document.querySelectorAll('.filters button').forEach(x=>x.classList.remove('on'));b.classList.add('on');apply(b.dataset.f);}});
apply('useful');
</script></body></html>""")


# ─────────────────────────────────────────────────────────────────────────────
# SECTION 5: Main
# ─────────────────────────────────────────────────────────────────────────────

def load_indiana_sources() -> list[dict]:
    p = HERE / "indiana_sources.json"
    if not p.exists():
        return []
    return json.loads(p.read_text()).get("sources", [])


def collect(api: GrantsGov, max_details: int) -> list[dict]:
    """Returns raw records: [{'hit':..., 'detail':..., 'searches':[...]}]."""
    by_id: dict[str, dict] = {}
    for kw, _why in SEARCHES:
        try:
            hits = api.search(kw)
        except RuntimeError as e:
            print(f"  ! search '{kw}' failed: {e}", file=sys.stderr)
            continue
        print(f"  search '{kw}': {len(hits)} listings")
        for h in hits:
            rec = by_id.setdefault(str(h["id"]), {"hit": h, "detail": None, "searches": []})
            rec["searches"].append(kw)

    # Fetch details for the listings most likely to matter first: posted before
    # forecast, then those matched by more searches.
    recs = sorted(by_id.values(), key=lambda r: (-title_score(r["hit"].get("title")), r["hit"].get("oppStatus") != "posted", -len(r["searches"])))
    chosen = [r for r in recs if title_score(r["hit"].get("title")) > 0][:max_details]
    print(f"  {len(by_id)} unique listings; {len(chosen)} have relevant titles and get a full check")
    for i, rec in enumerate(chosen, 1):
        try:
            rec["detail"] = api.details(rec["hit"]["id"])
        except RuntimeError as e:
            print(f"  ! details {rec['hit']['id']} failed: {e}", file=sys.stderr)
        if i % 25 == 0:
            print(f"  details fetched: {i}/{len(chosen)}")
    return recs


def run(raw: list[dict], today: Optional[date] = None) -> tuple[list[Opportunity], dict]:
    opps = []
    for rec in raw:
        o = build_opportunity(rec["hit"], rec.get("detail"))
        o.matched_searches = rec.get("searches", [])
        if rec.get("detail") is None:
            o.verdict, o.reasons = "not screened", ["Title did not match The STEAMery's programs, so it was not checked in detail"]
            score_relevance(o)
        else:
            screen(o, today)
        opps.append(o)
    pick_top(opps)
    opps.sort(key=sort_key)
    counts = {k: sum(o.verdict == k for o in opps) for k in VERDICT_ORDER}
    counts["checked"] = sum(o.verdict not in ("closed", "not screened") for o in opps)
    counts["listings"] = len(opps)
    counts["top_picks"] = sum(o.top_pick for o in opps)
    meta = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"),
        "tool": "STEAMery Grant Opportunity Engine 1.0",
        "source": "Grants.gov search2 and fetchOpportunity APIs",
        "profile": PROFILE,
        "counts": counts,
    }
    return opps, meta


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--max-details", type=int, default=200, help="listings to fetch full details for")
    ap.add_argument("--offline", help="screen a saved raw dump instead of calling Grants.gov")
    ap.add_argument("--save-raw", help="also save the raw Grants.gov records to this file")
    ap.add_argument("--out", default=str(HERE), help="output folder")
    args = ap.parse_args(argv)

    out = Path(args.out)
    if args.offline:
        raw = json.loads(Path(args.offline).read_text())
    else:
        print("Fetching open opportunities from Grants.gov…")
        raw = collect(GrantsGov(), args.max_details)
        if not raw:
            print("No listings returned; leaving previous report in place.", file=sys.stderr)
            return 2
    if args.save_raw:
        Path(args.save_raw).write_text(json.dumps(raw))

    opps, meta = run(raw)
    write_json(out / "opportunities.json", opps, meta)
    write_csv(out / "opportunities.csv", opps)
    write_html(out / "opportunities.html", opps, meta, load_indiana_sources())
    c = meta["counts"]
    print(f"Done: {c['listings']} found · {c['checked']} checked · {c['eligible']} eligible · {c['needs review']} need review · "
          f"{c['not eligible']} not eligible · {c['closed']} closed · {c['top_picks']} top picks")
    for o in opps:
        if o.top_pick:
            print(f"  ★ {o.title[:80]} (closes {o.close_date or 'n/a'}, relevance {o.relevance})")
    return 0


if __name__ == "__main__":
    sys.exit(main())
