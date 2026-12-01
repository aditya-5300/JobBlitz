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

def naukri_urls():
    """Build URL-encoded Naukri search URLs for every configured (keyword, location) pair."""
    return [service_url("naukri_search_base")+quote(k.strip().replace(" ","-"))+"-jobs"+("-in-"+quote(l.strip().replace(" ","-")) if l else "") for k,l in pairs()]
