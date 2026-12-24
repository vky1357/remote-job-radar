import asyncio
import email.utils
import hashlib
import html
import json
import os
import re
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import httpx

ROOT_DIR = Path(__file__).resolve().parent
CONFIG_PATH = ROOT_DIR / "config.json"
DATA_PATH = ROOT_DIR / "data" / "jobs.json"

HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; RemotePulseRadar/4.0; +https://github.com)",
    "Accept": "application/json, application/xml, text/xml;q=0.9, */*;q=0.8",
}

REMOTE_SIGNAL_TERMS = (
    "remote",
    "anywhere",
    "worldwide",
    "global",
    "distributed",
    "work from home",
    "wfh",
    "india",
    "apac",
)

INDIA_ALLOW_RE = re.compile(
    r"\b(india|bengaluru|bangalore|hyderabad|pune|mumbai|delhi|new delhi|ncr|gurgaon|gurugram|noida|chennai|kolkata|ahmedabad)\b",
    re.IGNORECASE,
)

WORLDWIDE_ALLOW_RE = re.compile(
    r"\b(worldwide|anywhere|work from anywhere|wfa|global|globally|everywhere|all countries|international|any location)\b",
    re.IGNORECASE,
)

APAC_ALLOW_RE = re.compile(r"\b(apac|asia[\s-]?pacific|asia)\b", re.IGNORECASE)

INDIA_BLOCK_RE = re.compile(
    r"\b(no india|except india|excluding india|excludes india|not hiring in india|not open to india|outside india)\b",
    re.IGNORECASE,
)

# Case-sensitive uppercase codes so words like "join us" aren't flagged as USA
RESTRICTED_CODE_RE = re.compile(
    r"(?<![A-Za-z])(?:US|U\.S\.|USA|UK|U\.K\.|EU|EEA|EMEA|LATAM|NYC|SF|LA|DC|CET|CEST|EST|EDT|PST|PDT|CST|CDT|MST|MDT|PT|ET)(?![A-Za-z])"
)

# US city, ST patterns like "Fort Lauderdale, FL" or "Austin, TX"
US_STATE_RE = re.compile(
    r",\s*(?:AL|AK|AZ|AR|CA|CO|CT|DE|DC|FL|GA|HI|ID|IL|IN|IA|KS|KY|LA|ME|MD|MA|MI|MN|MS|MO|MT|NE|NV|NH|NJ|NM|NY|NC|ND|OH|OK|OR|PA|RI|SC|SD|TN|TX|UT|VT|VA|WA|WV|WI|WY)\b"
)

# Timezones far from India (skips UTC+5 / GMT+5:30)
RESTRICTED_UTC_RE = re.compile(
    r"\b(?:utc|gmt)\s*(?:-\s*(?:[1-9]|1[0-2])|\+\s*[0-3])\b",
    re.IGNORECASE,
)

RESTRICTED_LOCATION_TERMS = (
    "us only", "u.s. only", "usa only", "usa", "united states", "u.s.",
    "north america", "south america", "americas", "canada", "mexico",
    "uk only", "united kingdom", "england", "scotland", "ireland", "dublin",
    "eu only", "europe", "european union", "emea", "middle east", "mena",
    "dubai", "uae", "saudi", "israel", "tel aviv", "africa",
    "latam", "latin america", "colombia", "columbia", "brazil", "argentina",
    "chile", "peru", "uruguay", "costa rica",
    "singapore", "australia", "new zealand", "japan", "tokyo", "korea", "taiwan",
    "philippines", "vietnam", "thailand", "malaysia", "indonesia", "china", "hong kong",
    "germany", "france", "spain", "portugal", "italy", "netherlands", "poland",
    "sweden", "norway", "denmark", "finland", "belgium", "austria", "switzerland",
    "czech", "romania", "hungary", "greece", "ukraine", "turkey",
    "san francisco", "bay area", "new york", "seattle", "austin", "boston",
    "chicago", "miami", "fort lauderdale", "los angeles", "denver", "atlanta",
    "london", "berlin", "munich", "paris", "amsterdam", "madrid", "barcelona",
    "lisbon", "toronto", "vancouver", "sydney", "melbourne", "hybrid or onsite",
    "us eastern", "us pacific", "eastern time", "pacific time",
)

RESTRICTED_DESC_PHRASES = (
    "us only", "u.s. only", "usa only", "united states only",
    "eu only", "europe only", "uk only", "canada only", "north america only",
    "right to work in the us", "right to work in the uk", "right to work in the eu",
    "authorized to work in the united states", "authorized to work in the us",
    "u.s. work authorization", "us work authorization",
    "us citizen", "u.s. citizen", "us citizens only",
    "must reside in the us", "must reside in", "must be located in the us",
    "must be in the us", "must be in the uk", "must be based in",
    "based in the us", "based in the uk", "based in europe",
    "no india", "except india", "excluding india", "not open to india",
    "not hiring in india", "w-2 only", "w2 only", "security clearance",
)

def load_config() -> dict[str, Any]:
    with CONFIG_PATH.open("r", encoding="utf-8") as f:
        return json.load(f)


def strip_html(raw: str) -> str:
    if not raw:
        return ""
    # Unescape twice to handle double-encoded Greenhouse HTML
    text = html.unescape(html.unescape(raw))
    text = re.sub(r"<(br|p|div|li|h[1-6])[^>]*>", " ", text, flags=re.IGNORECASE)
    text = re.sub(r"<[^>]+>", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def make_dedup_key(title: str, company: str) -> str:
    t = re.sub(r"[^a-z0-9]+", "", (title or "").lower())
    c = re.sub(r"[^a-z0-9]+", "", (company or "").lower())
    return f"{t}::{c}"


def make_job_id(dedup_key: str) -> str:
    return "job_" + hashlib.sha1(dedup_key.encode("utf-8")).hexdigest()[:16]


def parse_timestamp(value: Any) -> float:
    if isinstance(value, (int, float)) and value > 0:
        val = float(value)
        return val / 1000.0 if val > 1e12 else val
    if isinstance(value, str) and value.strip():
        s = value.strip()
        if s.isdigit():
            val = float(s)
            return val / 1000.0 if val > 1e12 else val
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
        try:
            dt = email.utils.parsedate_to_datetime(s)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except (TypeError, ValueError):
            pass
    return 0.0


def format_amount(amount: float, currency: str = "USD") -> str:
    cur = (currency or "USD").upper()
    prefix = "$" if cur == "USD" else f"{cur} "
    if amount >= 1000:
        return f"{prefix}{round(amount / 1000)}k"
    return f"{prefix}{round(amount)}"


def annualize(val: float, period: str) -> float:
    p = (period or "annual").lower()
    if "hour" in p:
        return val * 2080
    if "week" in p:
        return val * 52
    if "fortnight" in p:
        return val * 26
    if "month" in p:
        return val * 12
    return val


def parse_salary(
    raw_text: str = "",
    sal_min: Any = None,
    sal_max: Any = None,
    currency: str = "",
    period: str = "annual",
) -> dict[str, Any]:
    cur = (currency or "").strip().upper()
    try:
        n_min = float(sal_min) if sal_min not in (None, "", 0, "0") else 0.0
        n_max = float(sal_max) if sal_max not in (None, "", 0, "0") else 0.0
    except (TypeError, ValueError):
        n_min, n_max = 0.0, 0.0

    if n_min > 0 or n_max > 0:
        a_min = annualize(n_min, period) if n_min > 0 else 0.0
        a_max = annualize(n_max, period) if n_max > 0 else 0.0
        low = a_min if a_min >= 5000 else a_max
        high = a_max if a_max >= 5000 else a_min
        if low >= 5000:
            if low > high:
                low, high = high, low
            eff_cur = cur or "USD"
            display = (
                f"{format_amount(low, eff_cur)} - {format_amount(high, eff_cur)}"
                if low != high
                else format_amount(low, eff_cur)
            )
            return {
                "salary_display": display,
                "salary_min": int(low),
                "salary_max": int(high),
                "is_usd": eff_cur == "USD",
                "has_salary": True,
            }

    text = (raw_text or "").strip()
    if not text:
        return {
            "salary_display": "",
            "salary_min": None,
            "salary_max": None,
            "is_usd": False,
            "has_salary": False,
        }

    lower = text.lower()
    is_usd = (cur == "USD") or (
        ("$" in text or "usd" in lower)
        and not any(c in lower for c in ("cad", "aud", "sgd", "nz$", "a$", "c$", "inr", "₹"))
    )

    cleaned = re.sub(r"401\s*\(?k\)?", "", lower)
    matches = re.findall(r"(\d{1,3}(?:,\d{3})+|\d+(?:\.\d+)?)\s*([kK])?", cleaned)

    values: list[float] = []
    is_hourly = any(u in lower for u in ("/hr", "/hour", "per hour", "hourly"))
    is_monthly = any(u in lower for u in ("/mo", "/month", "per month", "monthly"))

    for num_str, k_flag in matches:
        try:
            val = float(num_str.replace(",", ""))
        except ValueError:
            continue
        if k_flag:
            val *= 1000
        elif is_hourly and 5 <= val <= 500:
            val *= 2080
        elif is_monthly and 500 <= val <= 50000:
            val *= 12

        if 5000 <= val <= 1_000_000:
            values.append(val)

    if not values:
        return {
            "salary_display": text[:60],
            "salary_min": None,
            "salary_max": None,
            "is_usd": is_usd,
            "has_salary": bool(re.search(r"\d", text)),
        }

    return {
        "salary_display": text[:60],
        "salary_min": int(min(values)),
        "salary_max": int(max(values)),
        "is_usd": is_usd,
        "has_salary": True,
    }

def analyze_location(location: str, desc_text: str) -> tuple[bool, str, str]:
    """Returns (is_restricted, display_label, location_status).
    location_status is one of: 'india' | 'worldwide' | 'apac' | 'unverified' | 'restricted'.
    """
    loc_raw = (location or "").strip()
    loc = loc_raw.lower()
    desc = (desc_text or "").lower()

    # 1. Explicit India exclusion always wins
    if INDIA_BLOCK_RE.search(loc) or INDIA_BLOCK_RE.search(desc):
        return True, loc_raw or "Excludes India", "restricted"

    # 2. Explicit India allow (handles multi-location like "Remote - US; Remote - India")
    has_india = bool(INDIA_ALLOW_RE.search(loc))
    has_ist = bool(re.search(r"\bist\b", loc)) and not bool(
        re.search(r"\b(ireland|dublin|israel|tel aviv)\b", loc)
    )
    if has_india or has_ist:
        return False, loc_raw, "india"

    # 3. Check hard geographic/work-auth restrictions inside location
    for term in RESTRICTED_LOCATION_TERMS:
        if re.search(rf"(?<![a-z0-9]){re.escape(term)}(?![a-z0-9])", loc):
            return True, loc_raw, "restricted"

    if RESTRICTED_CODE_RE.search(loc_raw) or US_STATE_RE.search(loc_raw) or RESTRICTED_UTC_RE.search(loc_raw):
        return True, loc_raw, "restricted"

    # 4. Check hard restrictions inside description (overrides vague "Worldwide" labels)
    for phrase in RESTRICTED_DESC_PHRASES:
        if phrase in desc:
            return True, loc_raw or phrase.title(), "restricted"

    # 5. Explicit worldwide / global
    if WORLDWIDE_ALLOW_RE.search(loc):
        return False, loc_raw, "worldwide"

    # 6. Regional APAC (may or may not include India — kept separate)
    if APAC_ALLOW_RE.search(loc):
        return False, loc_raw, "apac"

    # 7. Fail-closed: bare "Remote" or unknown city is NOT confirmed India-open
    return False, loc_raw or "Unspecified", "unverified"

def detect_experience(title: str, desc_text: str, structured: list[str] | None = None) -> str:
    if structured:
        joined = " ".join(structured).lower()
        if any(k in joined for k in ("entry", "intern", "junior")):
            return "entry"
        if "mid" in joined:
            return "mid"
        if any(k in joined for k in ("senior", "lead", "manager", "director", "executive")):
            return "senior"

    t = (title or "").lower()
    d = (desc_text or "").lower()

    if re.search(r"\b(intern|internship|fresher|junior|jr\.?|entry[\s-]?level|graduate|trainee|associate)\b", t):
        return "entry"
    if re.search(r"\b(senior|sr\.?|staff|principal|lead|architect|head of|director|vp|chief|iii|iv)\b", t):
        return "senior"
    if re.search(r"\b(mid[\s-]?level|intermediate|ii)\b", t):
        return "mid"

    if re.search(r"\b(0[\s\-–to]+2|0[\s\-–to]+3|1[\s\-–to]+2)\s*years?\b", d):
        return "entry"
    if re.search(r"\b(5\+|6\+|7\+|8\+|10\+|5[\s\-–to]+[789])\s*years?\b", d):
        return "senior"
    if re.search(r"\b(2[\s\-–to]+[45]|3[\s\-–to]+[56]|2\+|3\+|4\+)\s*years?\b", d):
        return "mid"

    return "unspecified"


def score_job(
    title: str,
    tags: list[str],
    desc_text: str,
    is_restricted: bool,
    is_usd: bool,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    t_lower = (title or "").lower()
    body_lower = f"{t_lower} {' '.join(tags).lower()} {(desc_text or '').lower()[:3500]}"

    is_excluded = any(term in t_lower for term in cfg.get("exclude_title_terms", []))
    is_ai_training = any(term in body_lower for term in cfg.get("ai_training_terms", []))

    matched_tracks: list[str] = []
    matched_skills: list[str] = []
    raw_score = 0

    for track_name, track_cfg in cfg.get("tracks", {}).items():
        track_hit = False
        for kw in track_cfg.get("title_keywords", []):
            if kw in t_lower:
                raw_score += 24
                track_hit = True
                break

        skill_hits_in_track = 0
        for sk in track_cfg.get("skill_keywords", []):
            pattern = rf"(?<![a-z0-9]){re.escape(sk)}(?![a-z0-9])"
            if re.search(pattern, body_lower):
                if sk not in matched_skills:
                    matched_skills.append(sk)
                skill_hits_in_track += 1
                raw_score += 11 if skill_hits_in_track <= 4 else 5

        if track_hit or skill_hits_in_track >= 2:
            matched_tracks.append(track_name)

    if not is_restricted:
        raw_score += 8
    if is_usd:
        raw_score += 6
    if is_excluded:
        raw_score = max(0, raw_score - 45)
    if is_ai_training:
        raw_score = max(0, raw_score - 60)

    final_score = max(0, min(100, raw_score))
    return {
        "match_score": final_score,
        "matched_tracks": matched_tracks,
        "matched_skills": matched_skills[:10],
        "is_ai_training": is_ai_training,
        "is_excluded_title": is_excluded,
    }


def build_job(
    *,
    title: str,
    company: str,
    logo: str,
    posted_ts: float,
    location: str,
    is_restricted: bool,
    location_status: str,
    tags: list[str],
    experience: str,
    url: str,
    source: str,
    layer: str,
    salary_info: dict[str, Any],
    desc_text: str,
    cfg: dict[str, Any],
) -> dict[str, Any]:
    dedup_key = make_dedup_key(title, company)
    scoring = score_job(title, tags, desc_text, is_restricted, salary_info["is_usd"], cfg)
    return {
        "id": make_job_id(dedup_key),
        "dedup_key": dedup_key,
        "title": title,
        "company": company,
        "logo": logo,
        "posted_ts": posted_ts,
        "location": location,
        "is_restricted": is_restricted,
        "location_status": location_status,
        "tags": tags[:7],
        "experience": experience,
        "url": url,
        "source": source,
        "layer": layer,
        "description_snippet": (desc_text or "")[:500],
        **salary_info,
        **scoring,
    }


# ==================== LAYER 1: DIRECT EMPLOYER ATS APIS ====================

async def fetch_greenhouse_board(
    client: httpx.AsyncClient, slug: str, sem: asyncio.Semaphore, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    async with sem:
        resp = await client.get(
            f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs",
            params={"content": "true"},
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()

    company_display = slug.replace("-", " ").title()
    jobs: list[dict[str, Any]] = []

    for item in data.get("jobs", []):
        title = html.unescape(str(item.get("title") or "").strip())
        if not title:
            continue
        loc_raw = str((item.get("location") or {}).get("name") or "").strip()
        desc = strip_html(item.get("content") or "")

        # Keep only remote-friendly or India roles from company career boards
        loc_check = f"{loc_raw} {title}".lower()
        if not any(term in loc_check for term in REMOTE_SIGNAL_TERMS):
            continue

        is_restricted, loc_label, loc_status = analyze_location(loc_raw, desc)
        depts = [str(d.get("name")).strip() for d in (item.get("departments") or []) if d.get("name")]
        posted_ts = parse_timestamp(item.get("first_published") or item.get("updated_at"))

        jobs.append(
            build_job(
                title=title,
                company=company_display,
                logo="",
                posted_ts=posted_ts,
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=depts,
                experience=detect_experience(title, desc),
                url=item.get("absolute_url") or f"https://boards.greenhouse.io/{slug}",
                source="Greenhouse",
                layer="Direct ATS",
                salary_info=parse_salary(),
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


async def fetch_ashby_board(
    client: httpx.AsyncClient, slug: str, sem: asyncio.Semaphore, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    async with sem:
        resp = await client.get(
            f"https://api.ashbyhq.com/posting-api/job-board/{slug}",
            params={"includeCompensation": "true"},
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()

    company_display = slug.replace("-", " ").title()
    jobs: list[dict[str, Any]] = []

    for item in data.get("jobs", []):
        if item.get("isListed") is False:
            continue
        title = html.unescape(str(item.get("title") or "").strip())
        if not title:
            continue

        loc_raw = str(item.get("location") or "").strip()
        workplace = str(item.get("workplaceType") or "").lower()
        is_remote_flag = bool(item.get("isRemote")) or workplace == "remote"

        if not is_remote_flag and not any(term in f"{loc_raw} {title}".lower() for term in REMOTE_SIGNAL_TERMS):
            continue

        desc = strip_html(item.get("descriptionPlain") or item.get("descriptionHtml") or "")
        is_restricted, loc_label, loc_status = analyze_location(loc_raw or ("Worldwide" if is_remote_flag else ""), desc)

        comp = item.get("compensation") or {}
        comp_summary = str(comp.get("compensationTierSummary") or "").strip()
        salary_info = parse_salary(raw_text=comp_summary)

        tags = [str(x).strip() for x in (item.get("department"), item.get("team")) if x]
        posted_ts = parse_timestamp(item.get("publishedAt"))

        jobs.append(
            build_job(
                title=title,
                company=company_display,
                logo="",
                posted_ts=posted_ts,
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=tags,
                experience=detect_experience(title, desc),
                url=item.get("applyUrl") or item.get("jobUrl") or f"https://jobs.ashbyhq.com/{slug}",
                source="Ashby",
                layer="Direct ATS",
                salary_info=salary_info,
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


async def fetch_lever_board(
    client: httpx.AsyncClient, slug: str, sem: asyncio.Semaphore, cfg: dict[str, Any]
) -> list[dict[str, Any]]:
    async with sem:
        resp = await client.get(
            f"https://api.lever.co/v0/postings/{slug}",
            params={"mode": "json"},
        )
        if resp.status_code == 404:
            return []
        resp.raise_for_status()
        data = resp.json()

    if not isinstance(data, list):
        return []

    company_display = slug.replace("-", " ").title()
    jobs: list[dict[str, Any]] = []

    for item in data:
        title = html.unescape(str(item.get("text") or "").strip())
        if not title:
            continue

        cats = item.get("categories") or {}
        loc_raw = str(cats.get("location") or "").strip()
        workplace = str(item.get("workplaceType") or "").lower()
        if workplace != "remote" and not any(term in f"{loc_raw} {title}".lower() for term in REMOTE_SIGNAL_TERMS):
            continue

        desc = strip_html(item.get("descriptionPlain") or item.get("description") or "")
        is_restricted, loc_label, loc_status = analyze_location(loc_raw or ("Worldwide" if workplace == "remote" else ""), desc)

        sr = item.get("salaryRange") or {}
        salary_info = parse_salary(
            sal_min=sr.get("min"),
            sal_max=sr.get("max"),
            currency=str(sr.get("currency") or "USD"),
            period=str(sr.get("interval") or "annual"),
        )
        tags = [str(x).strip() for x in (cats.get("department"), cats.get("team")) if x]

        jobs.append(
            build_job(
                title=title,
                company=company_display,
                logo="",
                posted_ts=parse_timestamp(item.get("createdAt")),
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=tags,
                experience=detect_experience(title, desc),
                url=item.get("hostedUrl") or item.get("applyUrl") or f"https://jobs.lever.co/{slug}",
                source="Lever",
                layer="Direct ATS",
                salary_info=salary_info,
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


async def fetch_layer1_ats(client: httpx.AsyncClient, cfg: dict[str, Any]) -> tuple[list[dict[str, Any]], list[str]]:
    sem = asyncio.Semaphore(10)
    boards = cfg.get("ats_boards", {})
    tasks = []
    labels = []

    for slug in boards.get("greenhouse", []):
        tasks.append(fetch_greenhouse_board(client, slug, sem, cfg))
        labels.append(f"Greenhouse/{slug}")
    for slug in boards.get("ashby", []):
        tasks.append(fetch_ashby_board(client, slug, sem, cfg))
        labels.append(f"Ashby/{slug}")
    for slug in boards.get("lever", []):
        tasks.append(fetch_lever_board(client, slug, sem, cfg))
        labels.append(f"Lever/{slug}")

    results = await asyncio.gather(*tasks, return_exceptions=True)
    jobs: list[dict[str, Any]] = []
    failed_count = 0

    for label, res in zip(labels, results):
        if isinstance(res, Exception):
            failed_count += 1
        else:
            jobs.extend(res)

    warnings = [f"ATS: {failed_count}/{len(tasks)} company boards skipped"] if failed_count > 5 else []
    return jobs, warnings


# ==================== LAYER 2: PUBLIC REMOTE BOARDS ====================

async def fetch_himalayas(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    headers = {}
    api_key = os.getenv("HIMALAYAS_API_KEY", "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"

    queries = [
        {"worldwide": "true", "sort": "recent", "ai_training": "hide", "page": 1},
        {"worldwide": "true", "sort": "recent", "ai_training": "hide", "page": 2},
        {"country": "India", "sort": "recent", "ai_training": "hide", "page": 1},
        {"q": "python", "worldwide": "true", "sort": "recent", "ai_training": "hide", "page": 1},
        {"q": "ai engineer", "worldwide": "true", "sort": "recent", "ai_training": "hide", "page": 1},
    ]
    responses = await asyncio.gather(
        *[client.get("https://himalayas.app/jobs/api/search", params=q, headers=headers) for q in queries],
        return_exceptions=True,
    )

    jobs: list[dict[str, Any]] = []
    any_ok = False

    for resp in responses:
        if isinstance(resp, Exception):
            continue
        resp.raise_for_status()
        any_ok = True
        data = resp.json()

        for item in data.get("jobs", []):
            title = html.unescape(str(item.get("title") or "").strip())
            company = html.unescape(str(item.get("companyName") or "Unknown").strip())
            if not title:
                continue

            desc = strip_html(item.get("description") or item.get("excerpt") or "")
            loc_list = [str(x).strip() for x in (item.get("locationRestrictions") or []) if str(x).strip()]
            loc_raw = ", ".join(loc_list) if loc_list else "Worldwide"
            is_restricted, loc_label, loc_status = analyze_location(loc_raw, desc)

            cats = [str(c).replace("-", " ").title() for c in (item.get("categories") or [])]
            seniority = [str(s) for s in (item.get("seniority") or [])]
            salary_info = parse_salary(
                sal_min=item.get("minSalary"),
                sal_max=item.get("maxSalary"),
                currency=str(item.get("currency") or ""),
                period=str(item.get("salaryPeriod") or "annual"),
            )

            jobs.append(
                build_job(
                    title=title,
                    company=company,
                    logo=item.get("companyLogo") or "",
                    posted_ts=parse_timestamp(item.get("pubDate")),
                    location=loc_label,
                    is_restricted=is_restricted,
                    location_status=loc_status,
                    tags=[c for c in cats if c],
                    experience=detect_experience(title, desc, seniority),
                    url=item.get("applicationLink") or item.get("guid") or "https://himalayas.app",
                    source="Himalayas",
                    layer="Remote Boards",
                    salary_info=salary_info,
                    desc_text=desc,
                    cfg=cfg,
                )
            )

    if not any_ok:
        raise RuntimeError("All Himalayas queries failed")
    return jobs


async def fetch_jobicy(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://jobicy.com/api/v2/remote-jobs", params={"count": 100})
    resp.raise_for_status()
    data = resp.json()

    jobs: list[dict[str, Any]] = []
    for item in data.get("jobs", []):
        title = html.unescape(str(item.get("jobTitle") or "").strip())
        company = html.unescape(str(item.get("companyName") or "Unknown").strip())
        if not title:
            continue

        desc = strip_html(item.get("jobDescription") or item.get("jobExcerpt") or "")
        loc_raw = html.unescape(str(item.get("jobGeo") or "Anywhere").strip())
        is_restricted, loc_label, loc_status = analyze_location(loc_raw, desc)

        raw_ind = item.get("jobIndustry") or []
        if isinstance(raw_ind, str):
            raw_ind = [raw_ind]
        raw_type = item.get("jobType") or []
        if isinstance(raw_type, str):
            raw_type = [raw_type]
        tags = [html.unescape(str(t)).strip() for t in (*raw_ind, *raw_type) if str(t).strip()]
        job_level = str(item.get("jobLevel") or "").strip()

        salary_info = parse_salary(
            sal_min=item.get("salaryMin") or item.get("annualSalaryMin"),
            sal_max=item.get("salaryMax") or item.get("annualSalaryMax"),
            currency=str(item.get("salaryCurrency") or "USD"),
            period=str(item.get("salaryPeriod") or "annual"),
        )

        jobs.append(
            build_job(
                title=title,
                company=company,
                logo=item.get("companyLogo") or "",
                posted_ts=parse_timestamp(item.get("pubDate")),
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=tags,
                experience=detect_experience(title, desc, [job_level] if job_level else None),
                url=item.get("url") or "https://jobicy.com",
                source="Jobicy",
                layer="Remote Boards",
                salary_info=salary_info,
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


async def fetch_wwr(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://weworkremotely.com/remote-jobs.rss")
    resp.raise_for_status()
    root = ET.fromstring(resp.content)

    jobs: list[dict[str, Any]] = []
    for item in root.findall("./channel/item")[:100]:
        raw_title = html.unescape((item.findtext("title") or "").strip())
        if not raw_title:
            continue
        if ": " in raw_title:
            company, title = raw_title.split(": ", 1)
        else:
            company, title = "Unknown", raw_title
        company, title = company.strip(), title.strip()

        region = (item.findtext("region") or "").strip()
        cat_raw = (item.findtext("category") or "").strip()
        skills_raw = (item.findtext("skills") or "").strip()
        desc = strip_html(item.findtext("description") or "")

        tags = [s.strip() for s in skills_raw.split(",") if s.strip()]
        if not tags and cat_raw:
            tags = [cat_raw]

        logo = ""
        for child in item:
            if child.tag.endswith("content") and child.attrib.get("url"):
                logo = child.attrib["url"]
                break

        is_restricted, loc_label, loc_status = analyze_location(region, desc)
        link = (item.findtext("link") or item.findtext("guid") or "https://weworkremotely.com").strip()

        jobs.append(
            build_job(
                title=title,
                company=company,
                logo=logo,
                posted_ts=parse_timestamp(item.findtext("pubDate")),
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=tags,
                experience=detect_experience(title, desc),
                url=link,
                source="We Work Remotely",
                layer="Remote Boards",
                salary_info=parse_salary(),
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


async def fetch_remotive(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://remotive.com/api/remote-jobs", params={"limit": 100})
    resp.raise_for_status()
    data = resp.json()

    jobs: list[dict[str, Any]] = []
    for item in data.get("jobs", []):
        title = html.unescape(str(item.get("title") or "").strip())
        company = html.unescape(str(item.get("company_name") or "Unknown").strip())
        if not title:
            continue

        desc = strip_html(item.get("description") or "")
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        loc_raw = str(item.get("candidate_required_location") or "").strip()
        is_restricted, loc_label, loc_status = analyze_location(loc_raw, desc)
        salary_info = parse_salary(raw_text=str(item.get("salary") or ""))

        jobs.append(
            build_job(
                title=title,
                company=company,
                logo=item.get("company_logo") or item.get("company_logo_url") or "",
                posted_ts=parse_timestamp(item.get("publication_date")),
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=tags,
                experience=detect_experience(title, desc),
                url=item.get("url") or "https://remotive.com",
                source="Remotive",
                layer="Remote Boards",
                salary_info=salary_info,
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


async def fetch_remoteok(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    resp = await client.get("https://remoteok.com/api")
    resp.raise_for_status()
    data = resp.json()

    jobs: list[dict[str, Any]] = []
    if not isinstance(data, list):
        return jobs

    for item in data:
        if not isinstance(item, dict) or not item.get("position"):
            continue
        title = html.unescape(str(item.get("position") or "").strip())
        company = html.unescape(str(item.get("company") or "Unknown").strip())
        desc = strip_html(item.get("description") or "")
        tags = [str(t).strip() for t in (item.get("tags") or []) if str(t).strip()]
        loc_raw = str(item.get("location") or "").strip()
        is_restricted, loc_label, loc_status = analyze_location(loc_raw, desc)
        salary_info = parse_salary(
            sal_min=item.get("salary_min"),
            sal_max=item.get("salary_max"),
            currency="USD",
        )
        url = item.get("apply_url") or item.get("url") or "https://remoteok.com"
        if url.startswith("/"):
            url = f"https://remoteok.com{url}"

        jobs.append(
            build_job(
                title=title,
                company=company,
                logo=item.get("company_logo") or item.get("logo") or "",
                posted_ts=parse_timestamp(item.get("epoch") or item.get("date")),
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=tags,
                experience=detect_experience(title, desc),
                url=url,
                source="RemoteOK",
                layer="Remote Boards",
                salary_info=salary_info,
                desc_text=desc,
                cfg=cfg,
            )
        )
    return jobs


# ==================== LAYER 3: HACKER NEWS (YC WHO IS HIRING) ====================

async def fetch_hn_hiring(client: httpx.AsyncClient, cfg: dict[str, Any]) -> list[dict[str, Any]]:
    search_resp = await client.get(
        "https://hn.algolia.com/api/v1/search_by_date",
        params={"tags": "story,author_whoishiring", "hitsPerPage": 6},
    )
    search_resp.raise_for_status()
    hits = search_resp.json().get("hits", [])

    story_id = None
    for h in hits:
        if "who is hiring" in (h.get("title") or "").lower():
            story_id = h.get("objectID")
            break
    if not story_id:
        return []

    thread_resp = await client.get(f"https://hn.algolia.com/api/v1/items/{story_id}")
    thread_resp.raise_for_status()
    children = thread_resp.json().get("children") or []

    jobs: list[dict[str, Any]] = []
    for comment in children[:250]:
        raw_html = comment.get("text") or ""
        if not raw_html:
            continue
        plain = strip_html(raw_html)
        if "remote" not in plain.lower():
            continue

        # Parse standard HN pipe-separated header: Company | Role | Location | Salary
        first_chunk = re.split(r"<p>", html.unescape(raw_html), maxsplit=1, flags=re.IGNORECASE)[0]
        header_line = strip_html(first_chunk)
        parts = [p.strip() for p in header_line.split("|") if p.strip()]
        if len(parts) < 2:
            continue

        company = parts[0][:70]
        title = parts[1][:110]
        loc_candidates = [p for p in parts[2:] if not re.search(r"[$€£]\d", p)]
        sal_candidates = [p for p in parts[2:] if re.search(r"[$€£]\d|\d+k", p, re.IGNORECASE)]

        loc_raw = ", ".join(loc_candidates[:2]) or "Remote"
        is_restricted, loc_label, loc_status = analyze_location(loc_raw, plain)
        salary_info = parse_salary(raw_text=" ".join(sal_candidates))

        url_match = re.search(r"https?://[^\s<>\"')]+", html.unescape(raw_html))
        apply_url = url_match.group(0).rstrip(".,;)") if url_match else f"https://news.ycombinator.com/item?id={comment.get('id')}"

        jobs.append(
            build_job(
                title=title,
                company=company,
                logo="",
                posted_ts=parse_timestamp(comment.get("created_at_i") or comment.get("created_at")),
                location=loc_label,
                is_restricted=is_restricted,
                location_status=loc_status,
                tags=["YC / HN Hiring"],
                experience=detect_experience(title, plain),
                url=apply_url,
                source="Hacker News",
                layer="HN / YC Startups",
                salary_info=salary_info,
                desc_text=plain,
                cfg=cfg,
            )
        )
    return jobs


# ==================== PERMANENT ARCHIVE MERGE ====================

def load_existing_archive() -> dict[str, dict[str, Any]]:
    if not DATA_PATH.exists():
        return {}
    try:
        with DATA_PATH.open("r", encoding="utf-8") as f:
            payload = json.load(f)
        return {j["dedup_key"]: j for j in payload.get("jobs", []) if j.get("dedup_key")}
    except Exception:
        return {}


def pick_richer(existing: dict[str, Any], incoming: dict[str, Any]) -> dict[str, Any]:
    merged = dict(existing)
    merged["title"] = incoming["title"]
    merged["company"] = incoming["company"]
    merged["logo"] = incoming["logo"] or existing.get("logo", "")
    merged["posted_ts"] = max(existing.get("posted_ts", 0.0), incoming.get("posted_ts", 0.0))
    merged["last_seen_ts"] = incoming["last_seen_ts"]
    merged["is_active"] = True
    merged["location"] = incoming["location"]
    merged["is_restricted"] = incoming["is_restricted"]
    merged["tags"] = incoming["tags"] or existing.get("tags", [])
    merged["experience"] = (
        incoming["experience"]
        if incoming["experience"] != "unspecified"
        else existing.get("experience", "unspecified")
    )
    merged["url"] = incoming["url"] or existing["url"]
    merged["match_score"] = max(existing.get("match_score", 0), incoming.get("match_score", 0))
    merged["matched_tracks"] = incoming["matched_tracks"] or existing.get("matched_tracks", [])
    merged["matched_skills"] = incoming["matched_skills"] or existing.get("matched_skills", [])
    merged["is_ai_training"] = incoming["is_ai_training"]
    if incoming["has_salary"]:
        merged["salary_display"] = incoming["salary_display"]
        merged["salary_min"] = incoming["salary_min"]
        merged["salary_max"] = incoming["salary_max"]
        merged["is_usd"] = incoming["is_usd"]
        merged["has_salary"] = True
    if len(incoming.get("description_snippet", "")) > len(existing.get("description_snippet", "")):
        merged["description_snippet"] = incoming["description_snippet"]
    return merged


async def main() -> None:
    cfg = load_config()
    min_score = int(cfg.get("min_score_to_archive", 18))
    sync_ts = time.time()
    t0 = time.perf_counter()

    timeout = httpx.Timeout(10.0, connect=5.0)
    errors: list[str] = []
    source_counts: dict[str, int] = {}
    succeeded_sources: set[str] = set()
    fresh_batch: list[dict[str, Any]] = []

    async with httpx.AsyncClient(headers=HEADERS, timeout=timeout, follow_redirects=True) as client:
        results = await asyncio.gather(
            fetch_layer1_ats(client, cfg),
            fetch_himalayas(client, cfg),
            fetch_jobicy(client, cfg),
            fetch_wwr(client, cfg),
            fetch_remotive(client, cfg),
            fetch_remoteok(client, cfg),
            fetch_hn_hiring(client, cfg),
            return_exceptions=True,
        )

    # Layer 1 ATS
    ats_res = results[0]
    if isinstance(ats_res, Exception):
        errors.append(f"Direct ATS failed ({type(ats_res).__name__})")
        print(f"[WARN] Direct ATS: {ats_res}")
    else:
        ats_jobs, ats_warns = ats_res
        errors.extend(ats_warns)
        for src in ("Greenhouse", "Ashby", "Lever"):
            cnt = sum(1 for j in ats_jobs if j["source"] == src)
            source_counts[src] = cnt
            if cnt > 0:
                succeeded_sources.add(src)
        fresh_batch.extend(ats_jobs)
        print(f"[OK]   Direct ATS: {len(ats_jobs)} remote/India roles")

    # Layers 2 & 3
    named_results = [
        ("Himalayas", results[1]),
        ("Jobicy", results[2]),
        ("We Work Remotely", results[3]),
        ("Remotive", results[4]),
        ("RemoteOK", results[5]),
        ("Hacker News", results[6]),
    ]
    for name, res in named_results:
        if isinstance(res, Exception):
            errors.append(f"{name} unavailable ({type(res).__name__})")
            source_counts[name] = 0
            print(f"[WARN] {name}: {type(res).__name__}: {res}")
        else:
            source_counts[name] = len(res)
            succeeded_sources.add(name)
            fresh_batch.extend(res)
            print(f"[OK]   {name}: {len(res)} jobs")

    # Keep relevant roles (or strong matches) and deduplicate the live batch
    filtered_live: dict[str, dict[str, Any]] = {}
    for job in fresh_batch:
        if job.get("is_excluded_title") and job["match_score"] < 35:
            continue
        if job["match_score"] < min_score:
            continue
        job["first_seen_ts"] = sync_ts
        job["last_seen_ts"] = sync_ts
        job["is_active"] = True

        key = job["dedup_key"]
        if key not in filtered_live:
            filtered_live[key] = job
        else:
            filtered_live[key] = pick_richer(filtered_live[key], job)

    # Merge into permanent archive (never delete existing rows)
    archive = load_existing_archive()
    new_count = 0

    for key, job in filtered_live.items():
        if key in archive:
            archive[key] = pick_richer(archive[key], job)
        else:
            archive[key] = job
            new_count += 1

    # Flip expired listings from succeeded sources to Archived (is_active = False)
    for key, job in archive.items():
        if key not in filtered_live and job.get("source") in succeeded_sources:
            job["is_active"] = False

    all_jobs = sorted(
        archive.values(),
        key=lambda j: (j.get("posted_ts") or 0.0, j.get("first_seen_ts") or 0.0),
        reverse=True,
    )

    DATA_PATH.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "last_updated": datetime.now(timezone.utc).isoformat(),
        "sync_ts": sync_ts,
        "new_in_last_sync": new_count,
        "total_live": sum(1 for j in all_jobs if j.get("is_active")),
        "total_archived": sum(1 for j in all_jobs if not j.get("is_active")),
        "source_counts": source_counts,
        "errors": errors,
        "jobs": all_jobs,
    }
    with DATA_PATH.open("w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, separators=(",", ":"))

    elapsed = time.perf_counter() - t0
    print(
        f"[DONE] +{new_count} new | {payload['total_live']} live | "
        f"{payload['total_archived']} archived | total={len(all_jobs)} in {elapsed:.2f}s"
    )


if __name__ == "__main__":
    asyncio.run(main())