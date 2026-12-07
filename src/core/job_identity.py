"""Canonical job URL normalization and deterministic portal job-ID resolution."""
import hashlib
import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

_TRACKING_QUERY_PREFIXES = ("utm_", "xp_", "seo", "fbclid", "gclid", "mc_", "trk")
_TRACKING_QUERY_KEYS = frozenset({"ref", "src", "source", "sid", "sp", "from", "vjs"})


def normalize_job_url(url: str) -> str:
    """Normalize a job URL by removing tracking parameters, fragments, and trailing slashes."""
    raw = (url or "").strip()
    if not raw:
        return ""
    parsed = urlparse(raw)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path.rstrip("/") or "/"
    kept_params = []
    for k, v in parse_qsl(parsed.query, keep_blank_values=False):
        kl = k.lower()
        if kl in _TRACKING_QUERY_KEYS or any(kl.startswith(p) for p in _TRACKING_QUERY_PREFIXES):
            continue
        kept_params.append((k, v))
    kept_params.sort(key=lambda item: item[0].lower())
    query = urlencode(kept_params)
    return urlunparse((scheme, netloc, path, "", query, ""))


def infer_portal_from_url(url: str, fallback: str = "external") -> str:
    """Infer portal name from a job listing URL."""
    u = (url or "").lower()
    if "naukri.com" in u:
        return "naukri"
    if "indeed." in u:
        return "indeed"
    if "cutshort.io" in u:
        return "cutshort"
    if "wellfound.com" in u:
        return "wellfound"
    if "hirist.tech" in u or "hirist.com" in u:
        return "hirist"
    return fallback


def canonicalize_job_id(url: str = "", portal: str = "", explicit_job_id: str = "") -> str:
    """Return a deterministic canonical job_id for a portal listing URL or explicit portal ID."""
    exp = (explicit_job_id or "").strip()
    if exp and not exp.startswith(("direct_", "auto_", "ext_")):
        return exp

    eff_portal = (portal or infer_portal_from_url(url)).lower().strip()
    norm = normalize_job_url(url)

    if eff_portal == "naukri" or "naukri.com" in norm:
        nums = re.findall(r"\d{10,}", norm)
        if nums:
            return nums[-1]
        digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
        return f"naukri_{digest}"

    if eff_portal == "indeed" or "indeed." in norm:
        parsed = urlparse(norm)
        params = dict(parse_qsl(parsed.query))
        jk = params.get("jk") or params.get("vjk")
        if jk:
            return f"ind_{jk}"
        digest = hashlib.sha1(norm.encode("utf-8")).hexdigest()[:12]
        return f"ind_{digest}"

    prefix_map = {
        "cutshort": "cs_",
        "wellfound": "wf_",
        "hirist": "hirist_",
    }
    prefix = prefix_map.get(eff_portal, "ext_")
    digest = hashlib.sha1((norm or exp).encode("utf-8")).hexdigest()[:12]
    return f"{prefix}{digest}"
