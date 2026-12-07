"""Derive portal search queries and URLs dynamically from the active candidate profile."""
from urllib.parse import quote
from src.core.profile_repository import ProfileRepository
from config.service_urls import service_url


def preferences():
    """Return the candidate's saved search preferences dictionary."""
    return ProfileRepository().load().get("preferences",{})

def keywords():
    """Return configured job title / skill search keywords."""
    return preferences().get("keywords",[])

def locations():
    """Return configured target locations, defaulting to a single empty string for nationwide search."""
    return preferences().get("target_locations",[]) or [""]

def pairs():
    """Return the Cartesian product of (keyword, location) search pairs."""
    return [(k,l) for k in keywords() for l in locations()]

def apply_naukri_search_filters(base_url, sort_by_date=True, job_age_days=None):
    """Attach supported Naukri freshness query parameters (?sort=date, jobAge) cleanly."""
    from urllib.parse import urlencode, urlparse, parse_qsl, urlunparse
    parsed = urlparse(base_url)
    params = dict(parse_qsl(parsed.query, keep_blank_values=True))
    if sort_by_date:
        params["sort"] = "date"
    if job_age_days is not None and int(job_age_days) >= 0:
        # Naukri supports jobAge parameter (1..30) on search endpoints
        params["jobAge"] = str(min(max(int(job_age_days), 1), 30))
    return urlunparse(parsed._replace(query=urlencode(params)))


def naukri_urls(sort_by_date=False, job_age_days=None):
    """Build URL-encoded Naukri search URLs for every configured (keyword, location) pair."""
    urls = [
        service_url("naukri_search_base")
        + quote(k.strip().replace(" ", "-"))
        + "-jobs"
        + ("-in-" + quote(l.strip().replace(" ", "-")) if l else "")
        for k, l in pairs()
    ]
    if sort_by_date or job_age_days is not None:
        return [apply_naukri_search_filters(u, sort_by_date=sort_by_date, job_age_days=job_age_days) for u in urls]
    return urls
