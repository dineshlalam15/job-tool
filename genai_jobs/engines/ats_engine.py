"""
genai_jobs/engines/ats_engine.py
─────────────────────────────────────────────────────────────────────────────
Direct Career Portal API Engine — queries official ATS JSON/GraphQL endpoints
and structured SSR career pages directly without relying solely on aggregators.

Supported Direct Career Portal Adapters (58 portals + Amazon API = 59/94)
─────────────────────────────────────────────────────────────────────────
* Google Careers       (`www.google.com/about/careers/applications/jobs/results/`)
* Workday CXS API      (`*.myworkdayjobs.com` / `myworkdaysite.com`)
                       Adobe, Micron, Berkadia, Disney, Invesco, Quantiphi,
                       Wells Fargo, Caterpillar, Visa, Mastercard, Salesforce,
                       Cisco, Postman, BrowserStack, Nvidia,
                       Walmart Global Tech, Target, Citi, Fractal Analytics
* Oracle Cloud HCM API (`*.fa.oraclecloud.com/hcmRestApi/...`)
                       CHUBB, Honeywell, American Express, BNY Mellon,
                       Oracle, Uber, KPMG
* Goldman Sachs API    (`api-higher.gs.com/gateway/api/v1/graphql`)
* SAP SuccessFactors   (`careers.ey.com`, `southasiacareers.deloitte.com`):
                       EY, Deloitte
* ZS Associates API    (`jobs.zs.com/api/jobs`)
* Synopsys Career Site (`careers.synopsys.com`)
* Phenom People SSR    (`phApp.ddo`): eBay, HPE
* Eightfold PCSX API   (`*/api/pcsx/search`):
                       Ericsson, Qualcomm, Morgan Stanley
* SmartRecruiters API  (`api.smartrecruiters.com/v1/companies/...`):
                       ServiceNow, Freshworks, PhonePe
* Greenhouse Board API (`boards-api.greenhouse.io/v1/boards/...`):
                       Razorpay, DevRev, Glean, Anthropic, TrueFoundry, Kore.ai
* Ashby Job Board API  (`api.ashbyhq.com/posting-api/job-board/...`):
                       Sarvam AI, Composio, Ema, SpotDraft, OpenAI,
                       LangChain, LlamaIndex, Pinecone, Cognition, Mem0
* Lever Postings API   (`api.lever.co/v0/postings/...`): Paytm
* Workable Jobs API    (`apply.workable.com/api/v3/accounts/...`): Leena AI
"""
from __future__ import annotations

import html
import json
import logging
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date, datetime, timedelta, timezone
from typing import Optional
from urllib.parse import quote_plus

import httpx

try:
    import certifi
    _CA_BUNDLE: str | bool = certifi.where()
except ImportError:
    _CA_BUNDLE = True

from genai_jobs.config import get_search_terms
from genai_jobs.constants import DEFAULT_DAYS, DEFAULT_MAX_RESULTS
from genai_jobs.models import JobPosting
from genai_jobs.utils.filters import (
    detect_skills,
    extract_india_location,
    infer_seniority_from_title,
    is_india_location,
    matches_genai,
    parse_experience,
    truncate,
)
from genai_jobs.utils.security import apply_jitter_delay, get_stealth_headers

logger = logging.getLogger(__name__)

_HTTP_TIMEOUT = httpx.Timeout(9.0, connect=4.5)
_HTTP_LIMITS = httpx.Limits(max_connections=12, max_keepalive_connections=8)
_DEFAULT_ATS_SEARCH_TERMS = ["Generative AI", "Agentic AI", "LLM", "RAG"]


def _get_ats_search_terms() -> list[str]:
    """
    Retrieve search query terms for direct career-portal APIs from external
    configuration, falling back to ``["Generative AI", "Agentic AI", "LLM", "RAG"]``.

    Args:
        None.

    Returns:
        list[str]: Active search query terms.
    """
    return get_search_terms() or list(_DEFAULT_ATS_SEARCH_TERMS)


def _strip_html(raw: str) -> str:
    """
    Decode HTML entities, strip HTML tags, and collapse whitespace into a single
    plain-text string.

    Args:
        raw (str): Raw HTML or HTML-escaped string.

    Returns:
        str: Normalized plain text, or ``""`` when input is empty.
    """
    if not raw:
        return ""
    unescaped = html.unescape(raw)
    text = re.sub(r"<[^>]+>", " ", unescaped)
    return re.sub(r"\s+", " ", text).strip()


def _parse_relative_date(raw: str) -> Optional[date]:
    """
    Parse relative or calendar date strings emitted by career portals (such as
    ``"Posted Today"``, ``"Posted 3 Days Ago"``, ISO timestamps, or ``"Nov 3, 2026"``).

    Args:
        raw (str): Raw date text from a career portal response.

    Returns:
        Optional[date]: Parsed calendar ``date`` object, or ``None`` if unrecognized.
    """
    if not raw:
        return None
    cleaned = re.sub(r"\s+", " ", raw.strip())
    s = cleaned.lower()
    today = datetime.now().date()
    if "today" in s:
        return today
    if "yesterday" in s:
        return today - timedelta(days=1)
    m = re.search(r"(\d+)\+?\s*day", s)
    if m:
        return today - timedelta(days=int(m.group(1)))
    m_iso = re.match(r"(\d{4}-\d{2}-\d{2})", cleaned)
    if m_iso:
        try:
            return datetime.strptime(m_iso.group(1), "%Y-%m-%d").date()
        except ValueError:
            pass
    for fmt in ("%b %d, %Y", "%B %d, %Y", "%d %b %Y", "%d %B %Y", "%m/%d/%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(cleaned, fmt).date()
        except ValueError:
            continue
    return None


def _is_senior_title(title: str) -> bool:
    """
    Quickly detect whether a job title explicitly indicates >= 4 years seniority
    (e.g., Senior, Lead, Manager, Principal, Director) via ``infer_seniority_from_title()``.

    Args:
        title (str): Raw job posting title.

    Returns:
        bool: True when inferred minimum experience floor is >= 4 years, else False.
    """
    if not title:
        return False
    t_lo, _ = infer_seniority_from_title(title)
    return t_lo >= 4


def _match_and_normalize_location(
    raw_loc: str,
    location_target: str,
    extra_context: str = "",
) -> Optional[str]:
    """
    Validate a job's raw location string against the requested ``location_target``
    (handling India, specific Indian cities, global/all, and foreign locations)
    and return a normalized display location, or ``None`` if it does not match.

    Args:
        raw_loc (str): Location text supplied by the ATS API.
        location_target (str): Requested target location string from CLI/config.
        extra_context (str): Optional extra location context (e.g. title or URL).

    Returns:
        Optional[str]: Normalized location string if matched, else ``None``.
    """
    loc_clean = (location_target or "").strip()
    loc_lower = loc_clean.lower()

    if not loc_clean or loc_lower in ("all", "global", "anywhere", "any"):
        return raw_loc or "Global"

    if loc_lower in ("india", "ind"):
        if not is_india_location(raw_loc, extra_context):
            return None
        return extract_india_location(f"{raw_loc} {extra_context}") or raw_loc or "India"

    if is_india_location(loc_clean):
        target_city_norm = extract_india_location(loc_clean)
        if (target_city_norm and extract_india_location(raw_loc) == target_city_norm) or (
            loc_lower in raw_loc.lower()
        ):
            return extract_india_location(raw_loc) or raw_loc
        return None

    combined = f"{raw_loc} {extra_context}".lower()
    if loc_lower in combined:
        return raw_loc or loc_clean
    return None


def _evaluate_and_build_job(
    company: str,
    title: str,
    raw_loc: str,
    posted_on: Optional[date],
    url: str,
    source: str,
    full_text: str,
    location_target: str,
    cutoff_date: Optional[date],
    extra_loc_ctx: str = "",
) -> Optional[JobPosting]:
    """
    Apply shared recency, seniority, location, Gen-AI keyword, and experience
    parsing filters to one candidate posting and return a normalized ``JobPosting``.

    Args:
        company (str): Canonical company name.
        title (str): Job posting title.
        raw_loc (str): Raw location text from the ATS response.
        posted_on (Optional[date]): Parsed posting date if available.
        url (str): Direct career-portal job URL.
        source (str): Source identifier (e.g. ``"ats/greenhouse"``).
        full_text (str): Plain-text job description and qualifications.
        location_target (str): Requested target location filter.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        extra_loc_ctx (str): Optional supplementary location context.

    Returns:
        Optional[JobPosting]: Validated ``JobPosting`` or ``None`` if filtered out.
    """
    if not title or not url:
        return None
    if cutoff_date and posted_on and posted_on < cutoff_date:
        return None
    if _is_senior_title(title):
        return None

    norm_loc = _match_and_normalize_location(raw_loc, location_target, extra_loc_ctx or title)
    if norm_loc is None:
        return None
    if not matches_genai(title, full_text):
        return None

    exp_min, exp_max = parse_experience(full_text or title, title=title)
    skills = detect_skills(title, full_text)
    return JobPosting(
        company=company,
        title=title,
        location=norm_loc,
        date_posted=posted_on,
        url=url,
        source=source,
        description_snippet=truncate(full_text or title),
        exp_min=exp_min,
        exp_max=exp_max,
        skills=skills,
    )


# ─── Google Careers Direct Fetcher ────────────────────────────────────────────

def _fetch_google_careers(
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch active Gen-AI job postings directly from Google Careers HTML search
    pages by extracting embedded ``AF_initDataCallback`` JSON payloads and
    filtering by seniority, location, date cutoff, and Gen-AI relevance.

    Args:
        location (str): Target search location string (default normalized to ``"India"``).
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching Google ``JobPosting`` records.
    """
    queries = _get_ats_search_terms()
    loc_param = "India" if (not location or "india" in location.lower()) else location
    headers = get_stealth_headers("text/html,application/xhtml+xml")

    seen_ids: set[str] = set()
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        for q in queries:
            if not unlimited and len(jobs) >= max_results:
                break
            url = (
                "https://www.google.com/about/careers/applications/jobs/results/"
                f"?q={quote_plus(q)}&location={quote_plus(loc_param)}&sort_by=date"
            )
            try:
                resp = client.get(url)
                if resp.status_code != 200:
                    logger.debug("Google Careers HTTP %d for query=%r", resp.status_code, q)
                    continue
            except Exception as exc:
                logger.debug("Google Careers request failed for query=%r: %s", q, exc)
                continue

            blocks = re.findall(
                r"AF_initDataCallback\(\{key:\s*'ds:1'[^}]*?data:(.*?), sideChannel:",
                resp.text,
                re.S,
            )
            if not blocks:
                continue

            try:
                payload = json.loads(blocks[0])
                raw_items = payload[0] if isinstance(payload, list) and payload else []
            except Exception as exc:
                logger.debug("Google Careers JSON parse error: %s", exc)
                continue

            for item in raw_items:
                if not isinstance(item, list) or len(item) < 10:
                    continue
                job_id = str(item[0] or "").strip()
                if not job_id or job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                title = str(item[1] or "").strip()
                if not title or _is_senior_title(title):
                    continue

                raw_locs = item[9] if isinstance(item[9], list) else []
                loc_names = [
                    str(loc_entry[0]).strip()
                    for loc_entry in raw_locs
                    if isinstance(loc_entry, list) and loc_entry and loc_entry[0]
                ]
                loc_str = "; ".join(loc_names[:3])

                if location and location.strip().lower() in ("india", "ind"):
                    if not is_india_location(loc_str, title):
                        continue
                    extracted = extract_india_location(loc_str)
                    if extracted:
                        loc_str = extracted

                date_posted: Optional[date] = None
                for ts_idx in (12, 13, 14):
                    if len(item) > ts_idx and isinstance(item[ts_idx], list) and item[ts_idx]:
                        ts_val = item[ts_idx][0]
                        if isinstance(ts_val, (int, float)) and ts_val > 1_000_000_000:
                            date_posted = datetime.fromtimestamp(ts_val, tz=timezone.utc).date()
                            break

                if cutoff_date and date_posted and date_posted < cutoff_date:
                    continue

                resp_html = item[3][1] if len(item) > 3 and isinstance(item[3], list) and len(item[3]) > 1 else ""
                qual_html = item[4][1] if len(item) > 4 and isinstance(item[4], list) and len(item[4]) > 1 else ""
                desc_html = item[10][1] if len(item) > 10 and isinstance(item[10], list) and len(item[10]) > 1 else ""
                pref_html = item[19][1] if len(item) > 19 and isinstance(item[19], list) and len(item[19]) > 1 else ""
                full_text = _strip_html(f"{qual_html} {pref_html} {resp_html} {desc_html}")

                if not matches_genai(title, full_text):
                    continue

                exp_min, exp_max = parse_experience(full_text, title=title)
                skills = detect_skills(title, full_text)
                job_url = f"https://www.google.com/about/careers/applications/jobs/results/{job_id}"

                jobs.append(
                    JobPosting(
                        company="Google",
                        title=title,
                        location=loc_str or "India",
                        date_posted=date_posted,
                        url=job_url,
                        source="ats/google",
                        description_snippet=truncate(full_text),
                        exp_min=exp_min,
                        exp_max=exp_max,
                        skills=skills,
                    )
                )
                if not unlimited and len(jobs) >= max_results:
                    break

    return jobs


# ─── Workday CXS JSON API Fetcher ─────────────────────────────────────────────

_WORKDAY_PORTALS: dict[str, dict[str, str]] = {
    "Adobe": {
        "host": "adobe.wd5.myworkdayjobs.com",
        "tenant": "adobe",
        "site": "external_experienced",
    },
    "Micron": {
        "host": "micron.wd1.myworkdayjobs.com",
        "tenant": "micron",
        "site": "External",
    },
    "Berkadia": {
        "host": "berkadia.wd1.myworkdayjobs.com",
        "tenant": "berkadia",
        "site": "Berkadia",
    },
    "Disney": {
        "host": "disney.wd5.myworkdayjobs.com",
        "tenant": "disney",
        "site": "disneycareer",
    },
    "Invesco": {
        "host": "invesco.wd1.myworkdayjobs.com",
        "tenant": "invesco",
        "site": "IVZ",
    },
    "Quantiphi": {
        "host": "quantiphi.wd1.myworkdayjobs.com",
        "tenant": "quantiphi",
        "site": "Careers_at_Quantiphi",
    },
    "Wells Fargo": {
        "host": "wd1.myworkdaysite.com",
        "tenant": "wf",
        "site": "WellsFargoJobs",
        "url_prefix": "/recruiting/wf/WellsFargoJobs",
    },
    "Caterpillar": {
        "host": "cat.wd5.myworkdayjobs.com",
        "tenant": "cat",
        "site": "CaterpillarCareers",
    },
    "Visa": {
        "host": "visa.wd5.myworkdayjobs.com",
        "tenant": "visa",
        "site": "visa",
    },
    "Mastercard": {
        "host": "mastercard.wd1.myworkdayjobs.com",
        "tenant": "mastercard",
        "site": "CorporateCareers",
    },
    "Salesforce": {
        "host": "salesforce.wd12.myworkdayjobs.com",
        "tenant": "salesforce",
        "site": "External_Career_Site",
    },
    "Cisco": {
        "host": "cisco.wd5.myworkdayjobs.com",
        "tenant": "cisco",
        "site": "Cisco_Careers",
    },
    "Postman": {
        "host": "postman.wd108.myworkdayjobs.com",
        "tenant": "postman",
        "site": "careers",
    },
    "BrowserStack": {
        "host": "browserstack.wd3.myworkdayjobs.com",
        "tenant": "browserstack",
        "site": "External",
    },
    "Nvidia": {
        "host": "nvidia.wd5.myworkdayjobs.com",
        "tenant": "nvidia",
        "site": "NVIDIAExternalCareerSite",
    },
    "Walmart Global Tech": {
        "host": "walmart.wd504.myworkdayjobs.com",
        "tenant": "walmart",
        "site": "WalmartExternal",
    },
    "Target": {
        "host": "target.wd5.myworkdayjobs.com",
        "tenant": "target",
        "site": "targetcareers",
    },
    "Citi": {
        "host": "citi.wd5.myworkdayjobs.com",
        "tenant": "citi",
        "site": "2",
    },
    "Fractal Analytics": {
        "host": "fractal.wd1.myworkdayjobs.com",
        "tenant": "fractal",
        "site": "Careers",
    },
}


def _fetch_workday_company(
    company: str,
    cfg: dict[str, str],
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Query a company's Workday CXS JSON endpoint across configured search terms,
    pre-filter candidates by date, India location, and title seniority, then
    concurrently fetch full descriptions to verify Gen-AI match and experience.

    Args:
        company (str): Canonical company name.
        cfg (dict[str, str]): Workday configuration containing ``host``, ``tenant``,
            ``site``, and optional ``url_prefix``.
        location (str): Target location filter string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from the company's Workday portal.
    """
    host = cfg["host"]
    tenant = cfg["tenant"]
    site = cfg["site"]
    url_prefix = cfg.get("url_prefix") or f"/en-US/{site}"
    list_url = f"https://{host}/wday/cxs/{tenant}/{site}/jobs"

    headers = get_stealth_headers(
        accept_type="application/json",
        referer=f"https://{host}/{site}",
    )
    headers["Content-Type"] = "application/json"

    is_india_target = not location or location.strip().lower() in ("india", "ind")
    loc_suffix = " India" if is_india_target else f" {location}"
    search_terms = [f"{term}{loc_suffix}" for term in _get_ats_search_terms()]

    seen_paths: set[str] = set()
    candidates: list[dict] = []
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
    ) as client:
        for term in search_terms:
            # Paginate up to 2 pages (40 hits) per search term when total > 20
            for offset in (0, 20):
                try:
                    resp = client.post(
                        list_url,
                        json={
                            "appliedFacets": {},
                            "limit": 20,
                            "offset": offset,
                            "searchText": term,
                        },
                    )
                    if resp.status_code != 200:
                        logger.debug("Workday %s HTTP %d for %r", company, resp.status_code, term)
                        break
                    data = resp.json()
                except Exception as exc:
                    logger.debug("Workday %s list failed for %r: %s", company, term, exc)
                    break

                postings = data.get("jobPostings", [])
                if not postings:
                    break

                recent_hits = 0
                for item in postings:
                    ext_path = (item.get("externalPath") or "").strip()
                    title = (item.get("title") or "").strip()
                    if not ext_path or not title or ext_path in seen_paths:
                        continue
                    seen_paths.add(ext_path)

                    posted_on = _parse_relative_date(item.get("postedOn") or "")
                    if cutoff_date and posted_on and posted_on < cutoff_date:
                        continue
                    recent_hits += 1

                    raw_loc = (item.get("locationsText") or "").strip()
                    combined_loc_ctx = f"{raw_loc} {ext_path.replace('-', ' ').replace('/', ' ')}"
                    if is_india_target and not is_india_location(raw_loc, combined_loc_ctx):
                        continue

                    if _is_senior_title(title):
                        continue

                    candidates.append(
                        {
                            "title": title,
                            "ext_path": ext_path,
                            "raw_loc": raw_loc,
                            "posted_on": posted_on,
                        }
                    )

                total = data.get("total") or 0
                if (offset + len(postings)) >= total or recent_hits == 0:
                    break

        if not candidates:
            return []

        def _hydrate(cand: dict) -> Optional[JobPosting]:
            """
            Fetch detailed job description and location for one Workday candidate
            posting and construct a filtered ``JobPosting`` if valid.

            Args:
                cand (dict): Pre-filtered candidate metadata with ``title``,
                    ``ext_path``, ``raw_loc``, and ``posted_on``.

            Returns:
                Optional[JobPosting]: Hydrated ``JobPosting`` or ``None`` if filtered out.
            """
            detail_url = f"https://{host}/wday/cxs/{tenant}/{site}{cand['ext_path']}"
            full_text = ""
            final_loc = cand["raw_loc"]
            try:
                dr = client.get(detail_url)
                if dr.status_code == 200:
                    info = dr.json().get("jobPostingInfo", {})
                    full_text = _strip_html(info.get("jobDescription") or "")
                    detail_loc = (info.get("location") or "").strip()
                    if detail_loc:
                        final_loc = detail_loc
            except Exception as exc:
                logger.debug("Workday detail fetch failed for %s: %s", detail_url, exc)

            if is_india_target:
                combined_ctx = f"{final_loc} {cand['ext_path'].replace('-', ' ')}"
                if not is_india_location(final_loc, combined_ctx):
                    return None
                extracted = extract_india_location(combined_ctx)
                if extracted:
                    final_loc = extracted

            if not matches_genai(cand["title"], full_text):
                return None

            exp_min, exp_max = parse_experience(full_text or cand["title"], title=cand["title"])
            skills = detect_skills(cand["title"], full_text)
            apply_url = f"https://{host}{url_prefix}{cand['ext_path']}"

            return JobPosting(
                company=company,
                title=cand["title"],
                location=final_loc or "India",
                date_posted=cand["posted_on"],
                url=apply_url,
                source="ats/workday",
                description_snippet=truncate(full_text or cand["title"]),
                exp_min=exp_min,
                exp_max=exp_max,
                skills=skills,
            )

        with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
            for job in pool.map(_hydrate, candidates):
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break

    return jobs


# ─── Oracle Cloud HCM JSON API (CHUBB, Honeywell, Amex, BNY Mellon, Oracle, Uber, KPMG)

_ORACLE_PORTALS: dict[str, dict[str, str]] = {
    "CHUBB": {
        "host": "fa-ewgu-saasfaprod1.fa.ocs.oraclecloud.com",
        "site": "CX_2001",
    },
    "Honeywell": {
        "host": "ibqbjb.fa.ocs.oraclecloud.com",
        "site": "CX_1001",
    },
    "American Express": {
        "host": "egug.fa.us2.oraclecloud.com",
        "site": "CX_1",
    },
    "BNY Mellon": {
        "host": "eofe.fa.us2.oraclecloud.com",
        "site": "CX_1",
    },
    "Oracle": {
        "host": "eeho.fa.us2.oraclecloud.com",
        "site": "CX_1",
    },
    "Uber": {
        "host": "iaziqy.fa.ocs.oraclecloud.com",
        "site": "CX_1",
    },
    "KPMG": {
        "host": "ejgk.fa.em2.oraclecloud.com",
        "site": "CX_3",
    },
}


def _fetch_oracle_company(
    company: str,
    cfg: dict[str, str],
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch Gen-AI job requisitions from an Oracle Cloud HCM Recruiting API
    sorted newest-first with server-side country filtering (using ``India`` for
    India and Indian-city targets, then verifying exact primary/secondary city
    locations), pre-filter candidate metadata, and concurrently hydrate
    requisition details.

    Args:
        company (str): Canonical company name.
        cfg (dict[str, str]): Oracle portal configuration with ``host`` and ``site``.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` objects from the Oracle HCM portal.
    """
    host = cfg["host"]
    site = cfg["site"]
    base_api = f"https://{host}/hcmRestApi/resources/latest"
    headers = get_stealth_headers("application/json")

    loc_clean = (location or "").strip()
    loc_lower = loc_clean.lower()
    is_india_target = not loc_clean or loc_lower in ("india", "ind")
    is_india_city = (not is_india_target) and is_india_location(loc_clean)
    target_city_norm = extract_india_location(loc_clean) if is_india_city else None

    if is_india_target or is_india_city:
        api_loc_clause = ",location=India"
    elif loc_lower in ("all", "global", "anywhere", "any"):
        api_loc_clause = ""
    else:
        api_loc_clause = f",location={quote_plus(loc_clean)}"

    seen_ids: set[str] = set()
    candidates: list[dict] = []
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    keywords = _get_ats_search_terms()
    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
    ) as client:
        for kw in keywords:
            for offset in (0, 25, 50):
                list_url = (
                    f"{base_api}/recruitingCEJobRequisitions"
                    f"?onlyData=true&expand=requisitionList.secondaryLocations"
                    f"&finder=findReqs;siteNumber={site},keyword={quote_plus(kw)}"
                    f"{api_loc_clause},sortBy=POSTING_DATES_DESC,limit=25,offset={offset}"
                )
                try:
                    r = client.get(list_url)
                    if r.status_code != 200:
                        break
                    items = r.json().get("items", [])
                    reqs = items[0].get("requisitionList", []) if items else []
                    total_jobs = (items[0].get("TotalJobsCount") or 0) if items else 0
                except Exception as exc:
                    logger.debug("Oracle %s list failed for %r: %s", company, kw, exc)
                    break

                if not reqs:
                    break

                saw_in_window = False
                reached_cutoff = False
                for req in reqs:
                    posted_on = _parse_relative_date(req.get("PostedDate") or "")
                    if cutoff_date and posted_on and posted_on < cutoff_date:
                        reached_cutoff = True
                        continue
                    saw_in_window = True

                    req_id = str(req.get("Id") or "").strip()
                    title = (req.get("Title") or "").strip()
                    if not req_id or not title or req_id in seen_ids:
                        continue
                    seen_ids.add(req_id)

                    primary_loc = (req.get("PrimaryLocation") or "").strip()
                    sec_locs = [
                        str(sec.get("Name") or sec.get("LocationName") or "").strip()
                        for sec in (req.get("secondaryLocations") or [])
                        if isinstance(sec, dict)
                    ]
                    sec_locs = [s for s in sec_locs if s]
                    all_locs = [loc for loc in [primary_loc, *sec_locs] if loc]

                    display_loc = primary_loc or (sec_locs[0] if sec_locs else "")
                    if is_india_city:
                        matched_city = next(
                            (
                                entry
                                for entry in all_locs
                                if (target_city_norm and extract_india_location(entry) == target_city_norm)
                                or (loc_lower in entry.lower())
                            ),
                            None,
                        )
                        if not matched_city:
                            continue
                        display_loc = extract_india_location(matched_city) or matched_city
                    elif is_india_target:
                        matched_india = next(
                            (entry for entry in all_locs if is_india_location(entry, title)),
                            None,
                        )
                        if not matched_india:
                            if (req.get("PrimaryLocationCountry") or "").strip().upper() == "IN" and not primary_loc:
                                matched_india = "India"
                            else:
                                continue
                        display_loc = extract_india_location(matched_india) or matched_india

                    if _is_senior_title(title):
                        continue

                    candidates.append(
                        {
                            "id": req_id,
                            "title": title,
                            "location": display_loc or "India",
                            "posted_on": posted_on,
                            "short_desc": req.get("ShortDescriptionStr") or "",
                        }
                    )

                if (offset + len(reqs)) >= total_jobs or not saw_in_window or reached_cutoff:
                    break

        if not candidates:
            return []

        def _hydrate(cand: dict) -> Optional[JobPosting]:
            """
            Retrieve full qualifications and responsibilities for a single Oracle
            HCM job requisition and convert it into a filtered ``JobPosting``.

            Args:
                cand (dict): Pre-filtered requisition dict containing ``id``,
                    ``title``, ``location``, ``posted_on``, and ``short_desc``.

            Returns:
                Optional[JobPosting]: Normalized ``JobPosting`` if matched, else ``None``.
            """
            detail_url = (
                f"{base_api}/recruitingCEJobRequisitionDetails"
                f"?onlyData=true&finder=ById;Id=%22{cand['id']}%22,siteNumber={site}"
            )
            full_text = cand["short_desc"]
            try:
                dr = client.get(detail_url)
                if dr.status_code == 200:
                    d_items = dr.json().get("items", [])
                    if d_items:
                        d0 = d_items[0]
                        raw_html = " ".join(
                            str(d0.get(k) or "")
                            for k in (
                                "ExternalQualificationsStr",
                                "ExternalResponsibilitiesStr",
                                "ExternalDescriptionStr",
                                "ShortDescriptionStr",
                            )
                        )
                        stripped = _strip_html(raw_html)
                        if stripped:
                            full_text = stripped
            except Exception as exc:
                logger.debug("Oracle %s detail failed for %s: %s", company, cand["id"], exc)

            if not matches_genai(cand["title"], full_text):
                return None

            exp_min, exp_max = parse_experience(full_text or cand["title"], title=cand["title"])
            skills = detect_skills(cand["title"], full_text)
            apply_url = f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{cand['id']}"
            return JobPosting(
                company=company,
                title=cand["title"],
                location=cand["location"],
                date_posted=cand["posted_on"],
                url=apply_url,
                source="ats/oracle",
                description_snippet=truncate(full_text or cand["title"]),
                exp_min=exp_min,
                exp_max=exp_max,
                skills=skills,
            )

        with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
            for job in pool.map(_hydrate, candidates):
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break

    return jobs


# ─── Goldman Sachs GraphQL API ───────────────────────────────────────────────

def _fetch_goldman_sachs(
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Query Goldman Sachs' Higher GraphQL API (``GetRoles``) for early-career
    and professional openings matching ``location``, then filter results by
    seniority, recency cutoff, India verification, and Gen-AI keywords.

    Args:
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching Goldman Sachs ``JobPosting`` objects.
    """
    api_url = "https://api-higher.gs.com/gateway/api/v1/graphql"
    headers = get_stealth_headers("application/json", referer="https://higher.gs.com/")
    headers["Content-Type"] = "application/json"

    is_india_target = not location or location.strip().lower() in ("india", "ind")
    search_term = "India" if is_india_target else location

    query_gql = """
    query GetRoles($searchQueryInput: RoleSearchQueryInput!) {
      roleSearch(searchQueryInput: $searchQueryInput) {
        totalCount
        items {
          roleId
          corporateTitle
          jobTitle
          division
          jobFunction
          lastPostedDate
          shortDescription
          descriptionHtml
          skills
          locations {
            city
            state
            country
            primary
          }
          externalSource {
            sourceId
          }
        }
      }
    }
    """

    seen_ids: set[str] = set()
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        for page_num in (0, 1):
            try:
                resp = client.post(
                    api_url,
                    json={
                        "operationName": "GetRoles",
                        "variables": {
                            "searchQueryInput": {
                                "page": {"pageSize": 100, "pageNumber": page_num},
                                "sort": {"sortStrategy": "RELEVANCE", "sortOrder": "DESC"},
                                "filters": [],
                                "experiences": ["PROFESSIONAL", "EARLY_CAREER"],
                                "searchTerm": search_term,
                            }
                        },
                        "query": query_gql,
                    },
                )
                if resp.status_code != 200:
                    break
                role_search = (resp.json().get("data") or {}).get("roleSearch") or {}
                items = role_search.get("items") or []
                total_count = role_search.get("totalCount") or 0
            except Exception as exc:
                logger.debug("Goldman Sachs GraphQL failed: %s", exc)
                break

            if not items:
                break

            for item in items:
                sid = str((item.get("externalSource") or {}).get("sourceId") or item.get("roleId") or "").strip()
                title = (item.get("jobTitle") or "").strip()
                if not sid or not title or sid in seen_ids:
                    continue
                seen_ids.add(sid)

                corp_title = (item.get("corporateTitle") or "").strip()
                combined_title = f"{title} {corp_title}".strip()
                if _is_senior_title(combined_title):
                    continue

                posted_on = _parse_relative_date(item.get("lastPostedDate") or "")
                if cutoff_date and posted_on and posted_on < cutoff_date:
                    continue

                locs = item.get("locations") or []
                loc_parts = [
                    ", ".join(p for p in [l.get("city"), l.get("state"), l.get("country")] if p)
                    for l in locs
                    if isinstance(l, dict)
                ]
                loc_str = "; ".join(loc_parts[:2])
                if is_india_target:
                    if not is_india_location(loc_str, combined_title):
                        continue
                    extracted = extract_india_location(loc_str)
                    if extracted:
                        loc_str = extracted

                skills_txt = " ".join(item.get("skills") or []) if isinstance(item.get("skills"), list) else str(item.get("skills") or "")
                full_text = _strip_html(
                    f"{item.get('shortDescription') or ''} {item.get('descriptionHtml') or ''} {skills_txt}"
                )
                if not matches_genai(title, full_text):
                    continue

                exp_min, exp_max = parse_experience(full_text, title=combined_title)
                skills = detect_skills(title, full_text)
                jobs.append(
                    JobPosting(
                        company="Goldman Sachs",
                        title=title,
                        location=loc_str or "India",
                        date_posted=posted_on,
                        url=f"https://higher.gs.com/roles/{sid}",
                        source="ats/goldman",
                        description_snippet=truncate(full_text or title),
                        exp_min=exp_min,
                        exp_max=exp_max,
                        skills=skills,
                    )
                )
                if not unlimited and len(jobs) >= max_results:
                    return jobs

            if (page_num + 1) * 100 >= total_count:
                break

    return jobs


# ─── SAP SuccessFactors Career Portals (EY, Deloitte) ────────────────────────

_SUCCESSFACTORS_PORTALS: dict[str, dict[str, object]] = {
    "EY": {
        "base_url": "https://careers.ey.com",
        "search_path": "/ey/search/",
        "source": "ats/ey",
        "strip_staff_band": True,
    },
    "Deloitte": {
        "base_url": "https://southasiacareers.deloitte.com",
        "search_path": "/search/",
        "source": "ats/successfactors",
        "strip_staff_band": False,
    },
}


def _fetch_successfactors_company(
    company: str,
    cfg: dict[str, object],
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Search a company's SAP SuccessFactors career portal across configured search
    terms, parse newest-first HTML result rows, verify target location and
    seniority tiers (supporting EY's junior ``Staff`` band via JD experience),
    and concurrently hydrate individual job pages for posting dates and Gen-AI match.

    Args:
        company (str): Canonical company name.
        cfg (dict[str, object]): Portal settings with ``base_url``, ``search_path``,
            ``source``, and ``strip_staff_band``.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from the SuccessFactors portal.
    """
    base_url = str(cfg["base_url"])
    search_path = str(cfg["search_path"])
    source_tag = str(cfg["source"])
    strip_staff_band = bool(cfg.get("strip_staff_band", False))
    headers = get_stealth_headers("text/html,application/xhtml+xml")

    loc_clean = (location or "").strip()
    loc_lower = loc_clean.lower()
    is_india_target = not loc_clean or loc_lower in ("india", "ind")
    is_india_city = (not is_india_target) and is_india_location(loc_clean)
    target_city_norm = extract_india_location(loc_clean) if is_india_city else None

    if is_india_target or is_india_city:
        loc_q = "India"
    elif loc_lower in ("all", "global", "anywhere", "any"):
        loc_q = ""
    else:
        loc_q = loc_clean

    seen_hrefs: set[str] = set()
    candidates: list[dict] = []
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
        verify=_CA_BUNDLE,
    ) as client:
        for q in _get_ats_search_terms():
            for startrow in (0, 25):
                loc_part = f"&locationsearch={quote_plus(loc_q)}" if loc_q else ""
                url = (
                    f"{base_url}{search_path}?q={quote_plus(q)}{loc_part}"
                    f"&sortColumn=referencedate&sortDirection=desc&startrow={startrow}"
                )
                try:
                    r = client.get(url)
                    if r.status_code != 200:
                        break
                except Exception as exc:
                    logger.debug("SuccessFactors %s failed for %r: %s", company, q, exc)
                    break

                rows = re.findall(r'<tr class="data-row">(.*?)</tr>', r.text, re.S)
                if not rows:
                    break

                saw_in_window = False
                for row_html in rows:
                    m_link = re.search(
                        r'<a[^>]+href="([^"]+)"[^>]*class="jobTitle-link"[^>]*>([^<]+)</a>',
                        row_html,
                    ) or re.search(
                        r'<a[^>]+class="jobTitle-link"[^>]*href="([^"]+)"[^>]*>([^<]+)</a>',
                        row_html,
                    )
                    if not m_link:
                        continue
                    href = html.unescape(m_link.group(1)).strip()
                    title = html.unescape(m_link.group(2)).strip()
                    if not href or not title or href in seen_hrefs:
                        continue
                    seen_hrefs.add(href)

                    m_row_date = re.search(r'<span class="jobDate"[^>]*>\s*([^<]+)', row_html)
                    row_date = _parse_relative_date(m_row_date.group(1) if m_row_date else "")
                    if cutoff_date and row_date and row_date < cutoff_date:
                        continue
                    saw_in_window = True

                    m_loc = re.search(r'<span class="jobLocation">\s*([^<]+)', row_html)
                    raw_loc = re.sub(r"\s+", " ", m_loc.group(1)).strip() if m_loc else ""
                    display_loc = raw_loc
                    if is_india_city:
                        if not (
                            (target_city_norm and extract_india_location(raw_loc) == target_city_norm)
                            or (loc_lower in raw_loc.lower())
                        ):
                            continue
                        display_loc = extract_india_location(raw_loc) or raw_loc
                    elif is_india_target:
                        if not is_india_location(raw_loc, title):
                            continue
                        extracted = extract_india_location(f"{raw_loc} {title}")
                        if extracted:
                            display_loc = extracted

                    seniority_title = title
                    if strip_staff_band:
                        # EY uses "Staff" for its junior band; split underscores/camelCase for senior ranks.
                        seniority_title = re.sub(r"([a-z])([A-Z])", r"\1 \2", title.replace("_", " "))
                        seniority_title = re.sub(r"\bstaff\b", " ", seniority_title, flags=re.I)
                        seniority_title = re.sub(r"\s+", " ", seniority_title).strip()
                    if _is_senior_title(seniority_title):
                        continue

                    candidates.append(
                        {
                            "title": title,
                            "seniority_title": seniority_title,
                            "url": href if href.startswith("http") else f"{base_url}{href}",
                            "location": display_loc or "India",
                            "row_date": row_date,
                        }
                    )

                if len(rows) < 25 or not saw_in_window:
                    break

        if not candidates:
            return []

        def _hydrate(cand: dict) -> Optional[JobPosting]:
            """
            Fetch a SuccessFactors job detail page, extract its posting date
            and description HTML, enforce cutoff/Gen-AI checks, and return a ``JobPosting``.

            Args:
                cand (dict): Pre-filtered candidate dict with ``title``, ``seniority_title``,
                    ``url``, ``location``, and ``row_date``.

            Returns:
                Optional[JobPosting]: Hydrated ``JobPosting`` if valid, else ``None``.
            """
            full_text = ""
            posted_on: Optional[date] = cand["row_date"]
            try:
                dr = client.get(cand["url"])
                if dr.status_code == 200:
                    m_date = re.search(
                        r'data-careersite-propertyid="date"[^>]*>\s*([^<]+)',
                        dr.text,
                        re.I,
                    ) or re.search(r'class="jobDate"[^>]*>([^<]+)', dr.text)
                    parsed_detail_date = _parse_relative_date(m_date.group(1) if m_date else "")
                    if parsed_detail_date:
                        posted_on = parsed_detail_date
                    if cutoff_date and posted_on and posted_on < cutoff_date:
                        return None
                    m_desc = re.search(
                        r'class="jobdescription"[^>]*>(.*?)</span>\s*</div>',
                        dr.text,
                        re.S | re.I,
                    )
                    full_text = _strip_html(m_desc.group(1) if m_desc else dr.text[:15000])
            except Exception as exc:
                logger.debug("SuccessFactors %s detail failed for %s: %s", company, cand["url"], exc)

            if not matches_genai(cand["title"], full_text):
                return None

            exp_min, exp_max = parse_experience(full_text or cand["title"], title=cand["seniority_title"])
            skills = detect_skills(cand["title"], full_text)
            return JobPosting(
                company=company,
                title=cand["title"],
                location=cand["location"],
                date_posted=posted_on,
                url=cand["url"],
                source=source_tag,
                description_snippet=truncate(full_text or cand["title"]),
                exp_min=exp_min,
                exp_max=exp_max,
                skills=skills,
            )

        with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
            for job in pool.map(_hydrate, candidates):
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break

    return jobs


# ─── ZS Associates Career Portal (iCIMS Jibe JSON API) ─────────────────────────

def _fetch_zs_portal(
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Query ZS Associates' iCIMS Jibe JSON API across configured Gen-AI search
    terms sorted newest-first, enforcing recency cutoffs, India/city location
    matching, seniority filtering, and experience extraction from full JSON details.

    Args:
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ZS Associates ``JobPosting`` records.
    """
    base_url = "https://jobs.zs.com"
    api_url = f"{base_url}/api/jobs"
    headers = get_stealth_headers("application/json", referer=f"{base_url}/jobs")

    loc_clean = (location or "").strip()
    loc_lower = loc_clean.lower()
    is_india_target = not loc_clean or loc_lower in ("india", "ind")
    is_india_city = (not is_india_target) and is_india_location(loc_clean)
    target_city_norm = extract_india_location(loc_clean) if is_india_city else None

    if loc_lower in ("all", "global", "anywhere", "any"):
        api_loc = ""
    elif is_india_target:
        api_loc = "India"
    else:
        api_loc = loc_clean

    seen_slugs: set[str] = set()
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
    ) as client:
        for kw in _get_ats_search_terms():
            if not unlimited and len(jobs) >= max_results:
                break
            for page in (1, 2):
                params: dict[str, str | int] = {
                    "keywords": kw,
                    "sortBy": "posted_date",
                    "descending": "true",
                    "limit": 25,
                    "page": page,
                }
                if api_loc:
                    params["location"] = api_loc

                try:
                    resp = client.get(api_url, params=params)
                    if resp.status_code != 200:
                        break
                    data = resp.json()
                    raw_jobs = data.get("jobs") or []
                    total_count = data.get("totalCount") or 0
                except Exception as exc:
                    logger.debug("ZS Associates API failed for %r: %s", kw, exc)
                    break

                if not raw_jobs:
                    break

                saw_in_window = False
                reached_cutoff = False
                for entry in raw_jobs:
                    jd = entry.get("data") or {}
                    posted_on = _parse_relative_date(str(jd.get("posted_date") or jd.get("create_date") or ""))
                    if cutoff_date and posted_on and posted_on < cutoff_date:
                        reached_cutoff = True
                        continue
                    saw_in_window = True

                    slug = str(jd.get("slug") or jd.get("req_id") or "").strip()
                    title = (jd.get("title") or "").strip()
                    if not slug or not title or slug in seen_slugs:
                        continue
                    seen_slugs.add(slug)

                    raw_loc = (jd.get("full_location") or jd.get("short_location") or jd.get("city") or "").strip()
                    loc_entries = [p.strip() for p in re.split(r"[;|]", raw_loc) if p.strip()]
                    display_loc = raw_loc

                    if is_india_city:
                        matched_city = next(
                            (
                                part
                                for part in loc_entries
                                if (target_city_norm and extract_india_location(part) == target_city_norm)
                                or (loc_lower in part.lower())
                            ),
                            None,
                        )
                        if not matched_city:
                            continue
                        display_loc = extract_india_location(matched_city) or matched_city
                    elif is_india_target:
                        if not is_india_location(raw_loc, title):
                            continue
                        display_loc = extract_india_location(raw_loc) or raw_loc or "India"

                    if _is_senior_title(title):
                        continue

                    full_text = _strip_html(
                        " ".join(
                            str(jd.get(k) or "")
                            for k in ("description", "qualifications", "responsibilities")
                        )
                    )
                    if not matches_genai(title, full_text):
                        continue

                    exp_min, exp_max = parse_experience(full_text or title, title=title)
                    skills = detect_skills(title, full_text)
                    jobs.append(
                        JobPosting(
                            company="ZS Associates",
                            title=title,
                            location=display_loc or "India",
                            date_posted=posted_on,
                            url=f"{base_url}/jobs/{slug}",
                            source="ats/icims",
                            description_snippet=truncate(full_text or title),
                            exp_min=exp_min,
                            exp_max=exp_max,
                            skills=skills,
                        )
                    )
                    if not unlimited and len(jobs) >= max_results:
                        return jobs

                if len(raw_jobs) < 25 or (page * 25) >= total_count or not saw_in_window or reached_cutoff:
                    break

    return jobs


# ─── Synopsys TalentBrew Career Portal ────────────────────────────────────────

def _fetch_synopsys_portal(
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Query Synopsys' TalentBrew search endpoint across configured Gen-AI search
    terms, parse job cards from HTML/JSON results, and concurrently hydrate
    candidate detail pages to verify keywords and experience bounds.

    Args:
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching Synopsys ``JobPosting`` records.
    """
    base_url = "https://careers.synopsys.com"
    headers = get_stealth_headers("application/json, text/html")
    is_india_target = not location or location.strip().lower() in ("india", "ind")

    seen_hrefs: set[str] = set()
    candidates: list[dict] = []
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
    ) as client:
        for kw in _get_ats_search_terms():
            search_url = (
                f"{base_url}/search-jobs/results"
                f"?ActiveFacetID=0&CurrentPage=1&RecordsPerPage=30"
                f"&Keywords={quote_plus(kw)}&Location=India&LocationType=2&LocationPath=1269750"
                f"&OrganizationIds=44408&SortCriteria=7&SortDirection=0&SearchType=1"
            )
            try:
                r = client.get(search_url)
                if r.status_code != 200:
                    continue
                ctype = r.headers.get("content-type", "")
                html_block = r.json().get("results", "") if "application/json" in ctype else r.text
            except Exception as exc:
                logger.debug("Synopsys portal failed for %r: %s", kw, exc)
                continue

            items = re.findall(r'<li[^>]*class="search-results-list__list-item"[^>]*>(.*?)</li>', html_block, re.S)
            for li_html in items:
                m_href = re.search(r'<a[^>]+href="([^"]+)"[^>]*data-job-id="\d+"', li_html)
                m_title = re.search(r'<h2>([^<]+)', li_html)
                if not m_href or not m_title:
                    continue
                href = m_href.group(1).strip()
                title = html.unescape(m_title.group(1)).strip()
                if not href or not title or href in seen_hrefs:
                    continue
                seen_hrefs.add(href)

                m_date = re.search(r'Posted:\s*</strong>\s*([\d/]+)', li_html)
                posted_on = _parse_relative_date(m_date.group(1) if m_date else "")
                if cutoff_date and posted_on and posted_on < cutoff_date:
                    continue

                m_loc = re.search(r'class="job-location"[^>]*>.*?/>([^<]+)', li_html, re.S)
                raw_loc = (m_loc.group(1) if m_loc else "").strip()
                if is_india_target:
                    if not is_india_location(raw_loc, title):
                        continue
                    extracted = extract_india_location(raw_loc)
                    if extracted:
                        raw_loc = extracted

                if _is_senior_title(title):
                    continue

                candidates.append(
                    {
                        "title": title,
                        "url": href if href.startswith("http") else f"{base_url}{href}",
                        "location": raw_loc or "India",
                        "posted_on": posted_on,
                    }
                )

        if not candidates:
            return []

        def _hydrate(cand: dict) -> Optional[JobPosting]:
            """
            Fetch a Synopsys job detail page, extract its ``ats-description`` HTML
            block, verify Gen-AI keyword relevance, and build a ``JobPosting``.

            Args:
                cand (dict): Pre-filtered candidate dict with ``title``, ``url``,
                    ``location``, and ``posted_on``.

            Returns:
                Optional[JobPosting]: Hydrated ``JobPosting`` if valid, else ``None``.
            """
            full_text = ""
            try:
                dr = client.get(cand["url"])
                if dr.status_code == 200:
                    m_desc = re.search(
                        r'class="ats-description"[^>]*>(.*?)</section>',
                        dr.text,
                        re.S | re.I,
                    )
                    full_text = _strip_html(m_desc.group(1) if m_desc else dr.text[:15000])
            except Exception as exc:
                logger.debug("Synopsys detail failed for %s: %s", cand["url"], exc)

            if not matches_genai(cand["title"], full_text):
                return None

            exp_min, exp_max = parse_experience(full_text or cand["title"], title=cand["title"])
            skills = detect_skills(cand["title"], full_text)
            return JobPosting(
                company="Synopsys",
                title=cand["title"],
                location=cand["location"],
                date_posted=cand["posted_on"],
                url=cand["url"],
                source="ats/synopsys",
                description_snippet=truncate(full_text or cand["title"]),
                exp_min=exp_min,
                exp_max=exp_max,
                skills=skills,
            )

        with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
            for job in pool.map(_hydrate, candidates):
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break

    return jobs


# ─── Phenom People Direct Fetcher (eBay, HPE) ─────────────────────────────────

_PHENOM_PORTALS: dict[str, str] = {
    "eBay": "https://jobs.ebayinc.com/us/en/search-results",
    "HPE": "https://careers.hpe.com/us/en/search-results",
}


def _fetch_phenom_company(
    company: str,
    base_url: str,
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch Gen-AI job openings from Phenom People-powered career portals (eBay, HPE)
    by extracting server-rendered ``phApp.ddo`` JSON payloads and applying
    seniority, location, date cutoff, and Gen-AI keyword filters.

    Args:
        company (str): Canonical company name.
        base_url (str): Search-results base URL of the Phenom career portal.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from the Phenom portal.
    """
    headers = get_stealth_headers("text/html,application/xhtml+xml")
    is_india_target = not location or location.strip().lower() in ("india", "ind")
    seen_ids: set[str] = set()
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True) as client:
        for kw in _get_ats_search_terms():
            if not unlimited and len(jobs) >= max_results:
                break
            url = f"{base_url}?keywords={kw}&location={'India' if is_india_target else location}"
            try:
                r = client.get(url)
                if r.status_code != 200:
                    continue
            except Exception as exc:
                logger.debug("Phenom %s failed: %s", company, exc)
                continue

            m = re.search(r"phApp\.ddo\s*=\s*(\{.*?\});\s*</script>", r.text, re.S)
            if not m:
                continue
            try:
                ddo = json.loads(m.group(1))
                raw_jobs = ddo.get("eagerLoadRefineSearch", {}).get("data", {}).get("jobs", [])
            except Exception:
                continue

            for item in raw_jobs:
                job_id = str(item.get("jobId") or item.get("reqId") or "").strip()
                title = (item.get("title") or "").strip()
                if not title or (job_id and job_id in seen_ids):
                    continue
                if job_id:
                    seen_ids.add(job_id)

                if _is_senior_title(title):
                    continue

                loc_raw = (
                    item.get("cityStateCountry")
                    or item.get("location")
                    or f"{item.get('city', '')}, {item.get('country', '')}"
                ).strip()
                if is_india_target and not is_india_location(loc_raw, title):
                    continue

                posted_on = _parse_relative_date(item.get("postedDate") or "")
                if cutoff_date and posted_on and posted_on < cutoff_date:
                    continue

                desc = _strip_html(item.get("descriptionTeaser") or item.get("description") or "")
                if not matches_genai(title, desc):
                    continue

                apply_url = (item.get("applyUrl") or "").strip()
                if not apply_url:
                    continue
                exp_min, exp_max = parse_experience(desc or title, title=title)
                skills = detect_skills(title, desc)
                norm_loc = extract_india_location(loc_raw) or loc_raw or "India"

                jobs.append(
                    JobPosting(
                        company=company,
                        title=title,
                        location=norm_loc,
                        date_posted=posted_on,
                        url=apply_url,
                        source="ats/phenom",
                        description_snippet=truncate(desc or title),
                        exp_min=exp_min,
                        exp_max=exp_max,
                        skills=skills,
                    )
                )
                if not unlimited and len(jobs) >= max_results:
                    break

    return jobs


# ─── Eightfold PCSX JSON API (Ericsson) ──────────────────────────────────────

_EIGHTFOLD_PORTALS: dict[str, dict[str, str]] = {
    "Ericsson": {
        "host": "jobs.ericsson.com",
        "domain": "ericsson.com",
    },
    "Qualcomm": {
        "host": "careers.qualcomm.com",
        "domain": "qualcomm.com",
    },
    "Morgan Stanley": {
        "host": "morganstanley.eightfold.ai",
        "domain": "morganstanley.com",
    },
}


def _fetch_eightfold_company(
    company: str,
    cfg: dict[str, str],
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Query an Eightfold-powered career portal's PCSX search JSON API across
    configured search terms, pre-filter candidate positions by recency, location,
    and title seniority, and concurrently fetch position details to verify
    Gen-AI keyword relevance and experience requirements.

    Args:
        company (str): Canonical company name.
        cfg (dict[str, str]): Eightfold configuration containing ``host`` and ``domain``.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from the Eightfold portal.
    """
    host = cfg["host"]
    domain = cfg["domain"]
    search_url = f"https://{host}/api/pcsx/search"
    detail_url = f"https://{host}/api/pcsx/position_details"

    headers = get_stealth_headers(
        accept_type="application/json",
        referer=f"https://{host}/careers",
    )

    is_india_target = not location or location.strip().lower() in ("india", "ind")
    loc_param = "India" if is_india_target else location

    seen_ids: set[str] = set()
    candidates: list[dict] = []
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
    ) as client:
        for term in _get_ats_search_terms():
            for start in (0, 10, 20):
                try:
                    resp = client.get(
                        search_url,
                        params={
                            "domain": domain,
                            "query": term,
                            "location": loc_param,
                            "start": start,
                            "sort_by": "timestamp",
                        },
                    )
                    if resp.status_code != 200:
                        logger.debug("Eightfold %s HTTP %d for %r", company, resp.status_code, term)
                        break
                    data = resp.json().get("data") or {}
                except Exception as exc:
                    logger.debug("Eightfold %s search failed for %r: %s", company, term, exc)
                    break

                positions = data.get("positions") or []
                if not positions:
                    break

                saw_in_window = False
                for item in positions:
                    pos_id = str(item.get("id") or "").strip()
                    title = (item.get("name") or "").strip()
                    if not pos_id or not title:
                        continue

                    posted_ts = item.get("postedTs")
                    posted_on: Optional[date] = None
                    if isinstance(posted_ts, (int, float)) and posted_ts > 0:
                        posted_on = datetime.fromtimestamp(posted_ts, tz=timezone.utc).date()

                    if cutoff_date and posted_on and posted_on < cutoff_date:
                        continue
                    saw_in_window = True

                    if pos_id in seen_ids:
                        continue
                    seen_ids.add(pos_id)

                    raw_locs = item.get("locations") or []
                    loc_str = "; ".join(str(loc_val).strip() for loc_val in raw_locs[:2] if loc_val)
                    if is_india_target and not is_india_location(loc_str, title):
                        continue

                    if _is_senior_title(title):
                        continue

                    pos_url = (item.get("positionUrl") or "").strip()
                    full_url = (
                        pos_url
                        if pos_url.startswith("http")
                        else f"https://{host}{pos_url or f'/careers/job/{pos_id}'}"
                    )

                    candidates.append(
                        {
                            "id": pos_id,
                            "title": title,
                            "raw_loc": loc_str,
                            "posted_on": posted_on,
                            "url": full_url,
                        }
                    )

                total = data.get("count") or 0
                if (start + len(positions)) >= total or not saw_in_window:
                    break

        if not candidates:
            return []

        def _hydrate(cand: dict) -> Optional[JobPosting]:
            """
            Fetch detailed job description HTML for one Eightfold position and
            build a filtered ``JobPosting`` if Gen-AI keywords match.

            Args:
                cand (dict): Pre-filtered candidate dict containing ``id``,
                    ``title``, ``raw_loc``, ``posted_on``, and ``url``.

            Returns:
                Optional[JobPosting]: Hydrated ``JobPosting`` if valid, else ``None``.
            """
            full_text = ""
            try:
                dr = client.get(
                    detail_url,
                    params={
                        "domain": domain,
                        "position_id": cand["id"],
                        "location": loc_param,
                        "hl": "en",
                    },
                )
                if dr.status_code == 200:
                    d_data = dr.json().get("data") or {}
                    full_text = _strip_html(d_data.get("jobDescription") or "")
            except Exception as exc:
                logger.debug("Eightfold %s detail failed for %s: %s", company, cand["id"], exc)

            if not matches_genai(cand["title"], full_text):
                return None

            exp_min, exp_max = parse_experience(full_text or cand["title"], title=cand["title"])
            skills = detect_skills(cand["title"], full_text)
            final_loc = cand["raw_loc"]
            if is_india_target:
                final_loc = extract_india_location(cand["raw_loc"]) or cand["raw_loc"] or "India"

            return JobPosting(
                company=company,
                title=cand["title"],
                location=final_loc or "India",
                date_posted=cand["posted_on"],
                url=cand["url"],
                source="ats/eightfold",
                description_snippet=truncate(full_text or cand["title"]),
                exp_min=exp_min,
                exp_max=exp_max,
                skills=skills,
            )

        with ThreadPoolExecutor(max_workers=min(4, len(candidates))) as pool:
            for job in pool.map(_hydrate, candidates):
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break

    return jobs


# ─── SmartRecruiters Public JSON API (ServiceNow, Freshworks, PhonePe) ────────

_SMARTRECRUITERS_PORTALS: dict[str, str] = {
    "ServiceNow": "ServiceNow",
    "Freshworks": "Freshworks",
    "PhonePe": "PHONEPELIMITED",
}


def _fetch_smartrecruiters_company(
    company: str,
    company_id: str,
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Query SmartRecruiters' public v1 postings API for ``company_id``, pre-filter
    candidates by release date, location, and title seniority, and concurrently
    hydrate full posting details to verify Gen-AI keywords and experience bounds.

    Args:
        company (str): Canonical company name.
        company_id (str): SmartRecruiters company identifier.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from SmartRecruiters.
    """
    base_api = f"https://api.smartrecruiters.com/v1/companies/{company_id}/postings"
    headers = get_stealth_headers("application/json")
    loc_lower = (location or "").strip().lower()
    is_india_scope = not loc_lower or loc_lower in ("india", "ind") or is_india_location(location)

    seen_ids: set[str] = set()
    candidates: list[dict] = []
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    with httpx.Client(
        headers=headers,
        timeout=_HTTP_TIMEOUT,
        limits=_HTTP_LIMITS,
        follow_redirects=True,
        verify=_CA_BUNDLE,
    ) as client:
        for offset in (0, 100):
            params: dict[str, str | int] = {"limit": 100, "offset": offset}
            if is_india_scope:
                params["country"] = "in"
            try:
                resp = client.get(base_api, params=params)
                if resp.status_code != 200:
                    logger.debug("SmartRecruiters %s HTTP %d", company, resp.status_code)
                    break
                payload = resp.json()
            except Exception as exc:
                logger.debug("SmartRecruiters %s list failed: %s", company, exc)
                break

            content = payload.get("content") or []
            if not content:
                break

            for item in content:
                job_id = str(item.get("id") or "").strip()
                title = (item.get("name") or "").strip()
                if not job_id or not title or job_id in seen_ids:
                    continue
                seen_ids.add(job_id)

                posted_on = _parse_relative_date(str(item.get("releasedDate") or ""))
                if cutoff_date and posted_on and posted_on < cutoff_date:
                    continue
                if _is_senior_title(title):
                    continue

                loc_obj = item.get("location") or {}
                raw_loc = (
                    loc_obj.get("fullLocation")
                    or ", ".join(p for p in (loc_obj.get("city"), loc_obj.get("region"), loc_obj.get("country")) if p)
                ).strip()
                norm_loc = _match_and_normalize_location(raw_loc, location, title)
                if norm_loc is None:
                    continue

                candidates.append(
                    {
                        "id": job_id,
                        "title": title,
                        "location": norm_loc,
                        "posted_on": posted_on,
                    }
                )

            total_found = payload.get("totalFound") or 0
            if (offset + len(content)) >= total_found:
                break

        if not candidates:
            return []

        def _hydrate(cand: dict) -> Optional[JobPosting]:
            """
            Fetch detailed SmartRecruiters jobAd sections for one candidate
            posting and construct a ``JobPosting`` if Gen-AI keywords match.

            Args:
                cand (dict): Pre-filtered candidate dict with ``id``, ``title``,
                    ``location``, and ``posted_on``.

            Returns:
                Optional[JobPosting]: Hydrated ``JobPosting`` if valid, else ``None``.
            """
            full_text = ""
            posting_url = f"https://jobs.smartrecruiters.com/{company_id}/{cand['id']}"
            try:
                dr = client.get(f"{base_api}/{cand['id']}")
                if dr.status_code == 200:
                    d_json = dr.json()
                    posting_url = (d_json.get("postingUrl") or posting_url).strip()
                    sections = ((d_json.get("jobAd") or {}).get("sections") or {})
                    html_parts = [
                        str((sections.get(sec) or {}).get("text") or "")
                        for sec in ("jobDescription", "qualifications", "additionalInformation")
                    ]
                    full_text = _strip_html(" ".join(html_parts))
            except Exception as exc:
                logger.debug("SmartRecruiters %s detail failed for %s: %s", company, cand["id"], exc)

            if not matches_genai(cand["title"], full_text):
                return None

            exp_min, exp_max = parse_experience(full_text or cand["title"], title=cand["title"])
            skills = detect_skills(cand["title"], full_text)
            return JobPosting(
                company=company,
                title=cand["title"],
                location=cand["location"],
                date_posted=cand["posted_on"],
                url=posting_url,
                source="ats/smartrecruiters",
                description_snippet=truncate(full_text or cand["title"]),
                exp_min=exp_min,
                exp_max=exp_max,
                skills=skills,
            )

        with ThreadPoolExecutor(max_workers=min(6, len(candidates))) as pool:
            for job in pool.map(_hydrate, candidates):
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break

    return jobs


# ─── Greenhouse Public JSON API ──────────────────────────────────────────────

_GREENHOUSE_PORTALS: dict[str, str] = {
    "Razorpay": "razorpaysoftwareprivatelimited",
    "DevRev": "devrev",
    "Glean": "gleanwork",
    "Anthropic": "anthropic",
    "TrueFoundry": "truefoundry",
    "Kore.ai": "koreaiinc",
}


def _fetch_greenhouse_company(
    company: str,
    board_token: str,
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch active Gen-AI job postings from a Greenhouse public Job Board JSON
    endpoint with full HTML job descriptions included in a single request.

    Args:
        company (str): Canonical company name.
        board_token (str): Greenhouse board slug/token.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from Greenhouse.
    """
    api_url = f"https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs"
    headers = get_stealth_headers("application/json")
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    try:
        with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True, verify=_CA_BUNDLE) as client:
            resp = client.get(api_url, params={"content": "true"})
            if resp.status_code != 200:
                logger.debug("Greenhouse %s HTTP %d", company, resp.status_code)
                return []
            raw_jobs = resp.json().get("jobs") or []
    except Exception as exc:
        logger.debug("Greenhouse %s request failed: %s", company, exc)
        return []

    for item in raw_jobs:
        title = (item.get("title") or "").strip()
        job_url = (item.get("absolute_url") or "").strip()
        raw_loc = ((item.get("location") or {}).get("name") or "").strip()
        posted_on = _parse_relative_date(str(item.get("first_published") or item.get("updated_at") or ""))
        full_text = _strip_html(item.get("content") or "")

        job = _evaluate_and_build_job(
            company=company,
            title=title,
            raw_loc=raw_loc,
            posted_on=posted_on,
            url=job_url,
            source="ats/greenhouse",
            full_text=full_text,
            location_target=location,
            cutoff_date=cutoff_date,
        )
        if job:
            jobs.append(job)
            if not unlimited and len(jobs) >= max_results:
                break

    return jobs


# ─── Ashby Public Job Board JSON API ─────────────────────────────────────────

_ASHBY_PORTALS: dict[str, str] = {
    "Sarvam AI": "sarvam",
    "Composio": "composio",
    "Ema": "ema",
    "SpotDraft": "spotdraft",
    "OpenAI": "openai",
    "LangChain": "langchain",
    "LlamaIndex": "llamaindex",
    "Pinecone": "pinecone",
    "Cognition": "cognition",
    "Mem0": "mem0",
}


def _fetch_ashby_company(
    company: str,
    board_slug: str,
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch active Gen-AI job postings from an Ashby public posting-api JSON
    endpoint and evaluate recency, location, Gen-AI match, and experience bounds.

    Args:
        company (str): Canonical company name.
        board_slug (str): Ashby job board slug.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from Ashby.
    """
    api_url = f"https://api.ashbyhq.com/posting-api/job-board/{board_slug}"
    headers = get_stealth_headers("application/json")
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    try:
        with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True, verify=_CA_BUNDLE) as client:
            resp = client.get(api_url)
            if resp.status_code != 200:
                logger.debug("Ashby %s HTTP %d", company, resp.status_code)
                return []
            raw_jobs = resp.json().get("jobs") or []
    except Exception as exc:
        logger.debug("Ashby %s request failed: %s", company, exc)
        return []

    for item in raw_jobs:
        if item.get("isListed") is False:
            continue
        title = (item.get("title") or "").strip()
        job_url = (item.get("jobUrl") or item.get("applyUrl") or "").strip()
        sec_locs = [
            str(s.get("location") or "").strip()
            for s in (item.get("secondaryLocations") or [])
            if isinstance(s, dict) and s.get("location")
        ]
        primary_loc = str(item.get("location") or "").strip()
        raw_loc = "; ".join(loc for loc in [primary_loc, *sec_locs] if loc)
        posted_on = _parse_relative_date(str(item.get("publishedAt") or ""))
        full_text = (item.get("descriptionPlain") or _strip_html(item.get("descriptionHtml") or "")).strip()

        job = _evaluate_and_build_job(
            company=company,
            title=title,
            raw_loc=raw_loc,
            posted_on=posted_on,
            url=job_url,
            source="ats/ashby",
            full_text=full_text,
            location_target=location,
            cutoff_date=cutoff_date,
        )
        if job:
            jobs.append(job)
            if not unlimited and len(jobs) >= max_results:
                break

    return jobs


# ─── Lever Public Postings JSON API (Paytm) ──────────────────────────────────

_LEVER_PORTALS: dict[str, str] = {
    "Paytm": "paytm",
}


def _fetch_lever_company(
    company: str,
    slug: str,
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch active Gen-AI job postings from Lever's public JSON postings endpoint
    and apply recency, location, seniority, Gen-AI keyword, and experience filters.

    Args:
        company (str): Canonical company name.
        slug (str): Lever company site slug.
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from Lever.
    """
    api_url = f"https://api.lever.co/v0/postings/{slug}?mode=json"
    headers = get_stealth_headers("application/json")
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    try:
        with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True, verify=_CA_BUNDLE) as client:
            resp = client.get(api_url)
            if resp.status_code != 200:
                logger.debug("Lever %s HTTP %d", company, resp.status_code)
                return []
            raw_jobs = resp.json() if isinstance(resp.json(), list) else []
    except Exception as exc:
        logger.debug("Lever %s request failed: %s", company, exc)
        return []

    for item in raw_jobs:
        title = (item.get("text") or "").strip()
        job_url = (item.get("hostedUrl") or item.get("applyUrl") or "").strip()
        cats = item.get("categories") or {}
        all_locs = cats.get("allLocations") or []
        raw_loc = (cats.get("location") or (all_locs[0] if all_locs else "") or "").strip()
        extra_loc = "; ".join(str(x) for x in all_locs if x)

        created_ms = item.get("createdAt")
        posted_on: Optional[date] = None
        if isinstance(created_ms, (int, float)) and created_ms > 0:
            posted_on = datetime.fromtimestamp(created_ms / 1000, tz=timezone.utc).date()

        list_text = " ".join(
            f"{lst.get('text') or ''} {_strip_html(lst.get('content') or '')}"
            for lst in (item.get("lists") or [])
            if isinstance(lst, dict)
        )
        full_text = " ".join(
            part
            for part in (
                item.get("descriptionPlain") or _strip_html(item.get("description") or ""),
                list_text,
                item.get("additionalPlain") or _strip_html(item.get("additional") or ""),
            )
            if part
        ).strip()

        job = _evaluate_and_build_job(
            company=company,
            title=title,
            raw_loc=raw_loc,
            posted_on=posted_on,
            url=job_url,
            source="ats/lever",
            full_text=full_text,
            location_target=location,
            cutoff_date=cutoff_date,
            extra_loc_ctx=f"{extra_loc} {title}",
        )
        if job:
            jobs.append(job)
            if not unlimited and len(jobs) >= max_results:
                break

    return jobs


# ─── Workable Public Jobs API (Leena AI) ──────────────────────────────────────

_WORKABLE_PORTALS: dict[str, str] = {
    "Leena AI": "leena-ai",
}


def _format_workable_locations(item: dict) -> str:
    """Build a readable location string from Workable v3 ``location``/``locations`` metadata."""
    locs = item.get("locations") or []
    if not locs and isinstance(item.get("location"), dict):
        locs = [item["location"]]
    parts: list[str] = []
    for loc in locs:
        if not isinstance(loc, dict):
            continue
        loc_bits = [str(loc.get(k) or "").strip() for k in ("city", "region", "country")]
        label = ", ".join(bit for bit in loc_bits if bit)
        if label and label not in parts:
            parts.append(label)
    if item.get("remote") and "Remote" not in " ".join(parts):
        parts.append("Remote")
    return "; ".join(parts)


def _fetch_workable_company(
    company: str,
    slug: str,
    location: str,
    cutoff_date: Optional[date],
    max_results: int,
) -> list[JobPosting]:
    """
    Fetch active Gen-AI job postings from a Workable public board (v3 listing
    plus v2 job detail descriptions) and evaluate recency, location, Gen-AI
    match, and experience bounds.

    Args:
        company (str): Canonical company name.
        slug (str): Workable account slug (e.g. ``"leena-ai"``).
        location (str): Target search location string.
        cutoff_date (Optional[date]): Oldest allowed posting date (inclusive).
        max_results (int): Maximum jobs to return (<= 0 means unlimited).

    Returns:
        list[JobPosting]: Matching ``JobPosting`` records from Workable.
    """
    list_url = f"https://apply.workable.com/api/v3/accounts/{slug}/jobs"
    headers = get_stealth_headers("application/json")
    headers["Content-Type"] = "application/json"
    jobs: list[JobPosting] = []
    unlimited = not max_results or max_results <= 0

    try:
        with httpx.Client(headers=headers, timeout=_HTTP_TIMEOUT, follow_redirects=True, verify=_CA_BUNDLE) as client:
            resp = client.post(list_url, json={"query": "", "department": [], "location": []})
            if resp.status_code != 200:
                logger.debug("Workable %s HTTP %d", company, resp.status_code)
                return []
            raw_jobs = resp.json().get("results") or []

            candidates: list[dict] = []
            for item in raw_jobs:
                shortcode = (item.get("shortcode") or "").strip()
                title = (item.get("title") or "").strip()
                if not shortcode or not title:
                    continue
                posted_on = _parse_relative_date(str(item.get("published") or ""))
                if cutoff_date and posted_on and posted_on < cutoff_date:
                    continue
                if _is_senior_title(title):
                    continue
                raw_loc = _format_workable_locations(item)
                if _match_and_normalize_location(raw_loc, location, title) is None:
                    continue
                candidates.append(
                    {
                        "shortcode": shortcode,
                        "title": title,
                        "raw_loc": raw_loc,
                        "posted_on": posted_on,
                    }
                )

            for cand in candidates:
                sc = cand["shortcode"]
                detail_url = f"https://apply.workable.com/api/v2/accounts/{slug}/jobs/{sc}"
                full_text = ""
                try:
                    dr = client.get(detail_url)
                    if dr.status_code == 200:
                        djson = dr.json()
                        full_text = " ".join(
                            _strip_html(str(djson.get(k) or ""))
                            for k in ("description", "requirements")
                            if djson.get(k)
                        ).strip()
                except Exception as exc:
                    logger.debug("Workable detail fetch failed for %s: %s", detail_url, exc)

                job = _evaluate_and_build_job(
                    company=company,
                    title=cand["title"],
                    raw_loc=cand["raw_loc"],
                    posted_on=cand["posted_on"],
                    url=f"https://apply.workable.com/{slug}/j/{sc}/",
                    source="ats/workable",
                    full_text=full_text or cand["title"],
                    location_target=location,
                    cutoff_date=cutoff_date,
                )
                if job:
                    jobs.append(job)
                    if not unlimited and len(jobs) >= max_results:
                        break
    except Exception as exc:
        logger.debug("Workable %s request failed: %s", company, exc)
        return []

    return jobs


# ─── Public Dispatcher ────────────────────────────────────────────────────────

def get_supported_ats_companies() -> set[str]:
    """
    Build the set of all canonical company names that have direct JSON, GraphQL,
    or SSR career portal adapters implemented in this module.

    Args:
        None.

    Returns:
        set[str]: Supported canonical company names across Google, Goldman Sachs,
            ZS Associates, Synopsys, SuccessFactors, Workday, Oracle, Phenom,
            Eightfold, SmartRecruiters, Greenhouse, Ashby, Lever, and Workable adapters.
    """
    supported = {"Google", "Goldman Sachs", "ZS Associates", "Synopsys"}
    supported.update(_SUCCESSFACTORS_PORTALS.keys())
    supported.update(_WORKDAY_PORTALS.keys())
    supported.update(_ORACLE_PORTALS.keys())
    supported.update(_PHENOM_PORTALS.keys())
    supported.update(_EIGHTFOLD_PORTALS.keys())
    supported.update(_SMARTRECRUITERS_PORTALS.keys())
    supported.update(_GREENHOUSE_PORTALS.keys())
    supported.update(_ASHBY_PORTALS.keys())
    supported.update(_LEVER_PORTALS.keys())
    supported.update(_WORKABLE_PORTALS.keys())
    return supported


def fetch_via_ats_apis(
    companies: list[str],
    location: str = "India",
    days: int = DEFAULT_DAYS,
    max_results: int = DEFAULT_MAX_RESULTS,
    progress_callback=None,
) -> list[JobPosting]:
    """
    Concurrently execute all applicable direct ATS career-portal fetchers for
    the requested companies, invoking ``progress_callback`` upon each portal
    completion and returning deduplicated ``JobPosting`` records.

    Args:
        companies (list[str]): Canonical company names requested for fetching.
        location (str): Target search location string (default: ``"India"``).
        days (int): Recency cutoff window in days; 0 disables cutoff.
        max_results (int): Maximum jobs kept per portal fetcher (<= 0 means unlimited).
        progress_callback (Optional[Callable[[str, str], None]]): Optional callback
            invoked as ``progress_callback(company, "direct-api")``.

    Returns:
        list[JobPosting]: Deduplicated list of matching ``JobPosting`` objects across
            all executed direct career-portal adapters.
    """
    cutoff_date = (
        datetime.now().date() - timedelta(days=days)
        if days else None
    )

    target_set = set(companies)
    tasks = []

    if "Google" in target_set:
        tasks.append(("Google", lambda: _fetch_google_careers(location, cutoff_date, max_results)))
    if "Goldman Sachs" in target_set:
        tasks.append(("Goldman Sachs", lambda: _fetch_goldman_sachs(location, cutoff_date, max_results)))
    if "ZS Associates" in target_set:
        tasks.append(("ZS Associates", lambda: _fetch_zs_portal(location, cutoff_date, max_results)))
    if "Synopsys" in target_set:
        tasks.append(("Synopsys", lambda: _fetch_synopsys_portal(location, cutoff_date, max_results)))
    for co, cfg in _SUCCESSFACTORS_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, conf=cfg: _fetch_successfactors_company(c, conf, location, cutoff_date, max_results)))
    for co, cfg in _WORKDAY_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, conf=cfg: _fetch_workday_company(c, conf, location, cutoff_date, max_results)))
    for co, cfg in _ORACLE_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, conf=cfg: _fetch_oracle_company(c, conf, location, cutoff_date, max_results)))
    for co, base_url in _PHENOM_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, u=base_url: _fetch_phenom_company(c, u, location, cutoff_date, max_results)))
    for co, cfg in _EIGHTFOLD_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, conf=cfg: _fetch_eightfold_company(c, conf, location, cutoff_date, max_results)))
    for co, cid in _SMARTRECRUITERS_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, s_id=cid: _fetch_smartrecruiters_company(c, s_id, location, cutoff_date, max_results)))
    for co, tok in _GREENHOUSE_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, g_tok=tok: _fetch_greenhouse_company(c, g_tok, location, cutoff_date, max_results)))
    for co, slug in _ASHBY_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, a_slug=slug: _fetch_ashby_company(c, a_slug, location, cutoff_date, max_results)))
    for co, slug in _LEVER_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, l_slug=slug: _fetch_lever_company(c, l_slug, location, cutoff_date, max_results)))
    for co, slug in _WORKABLE_PORTALS.items():
        if co in target_set:
            tasks.append((co, lambda c=co, w_slug=slug: _fetch_workable_company(c, w_slug, location, cutoff_date, max_results)))

    if not tasks:
        return []

    seen_keys: set[str] = set()
    all_jobs: list[JobPosting] = []

    with ThreadPoolExecutor(max_workers=min(12, len(tasks))) as executor:
        future_map = {executor.submit(fn): co for co, fn in tasks}
        for future in as_completed(future_map):
            co = future_map[future]
            if progress_callback:
                progress_callback(co, "direct-api")
            try:
                res = future.result()
                for job in res:
                    if job.dedup_key not in seen_keys:
                        seen_keys.add(job.dedup_key)
                        all_jobs.append(job)
            except Exception as exc:
                logger.warning("Direct ATS fetcher failed for %s: %s", co, exc)

    return all_jobs
