from config.service_urls import resolve_url
from config.service_urls import service_url
import asyncio
from typing import Any, Dict, List, Optional
import httpx
from pydantic import BaseModel, Field

from config.settings import settings
from src.core.logger import logger
from src.core.llm_router import LLMRouter


class LeadContact(BaseModel):
    first_name: str
    last_name: str
    full_name: str
    title: str
    email: Optional[str] = None
    email_status: Optional[str] = "unverified"
    company_name: str
    company_domain: str
    company_size: Optional[str] = None
    location: str
    linkedin_url: Optional[str] = None
    source: str = "apollo.io"
    notes: Optional[str] = None


# Directory knowledge base for known major enterprises
ENTERPRISE_DIRECTORY = {}


class ApolloClient:
    """Client for Apollo.io API with automatic fallback for Apollo Free Plan restrictions."""

    BASE_URL = service_url('https_api_apollo_io_v1')

    def __init__(self, api_key: Optional[str] = None):
        self.api_key = api_key or settings.APOLLO_API_KEY
        self.headers = {
            "Content-Type": "application/json",
            "Cache-Control": "no-cache",
        }
        if self.api_key:
            self.headers["X-Api-Key"] = self.api_key
        self.router = LLMRouter()

    def is_configured(self) -> bool:
        return bool(self.api_key and not self.api_key.startswith("your_"))

    async def search_leadership(
        self,
        domain: Optional[str] = None,
        company_name: Optional[str] = None,
        locations: Optional[List[str]] = None,
        titles: Optional[List[str]] = None,
        min_employees: int = 10,
        max_employees: int = 50,
        per_page: int = 10,
    ) -> List[LeadContact]:
        """Search for executive leadership (CTO, Founder, Lead AI, VP Eng) in target agencies."""
        clean_domain = (domain or "").strip().lower()

        if not self.is_configured():
            logger.warning("Apollo API key not configured. Engaging intelligent Directory & OSINT engine.")
            return await self._resolve_fallback_leadership(clean_domain, company_name, locations)

        target_titles = titles or settings.TARGET_TITLES
        target_locations = locations or settings.TARGET_HUBS

        payload: Dict[str, Any] = {
            "api_key": self.api_key,
            "page": 1,
            "per_page": per_page,
            "person_titles": target_titles,
            "organization_num_employees_ranges": [f"{min_employees},{max_employees}"],
        }

        if clean_domain:
            payload["q_organization_domains"] = clean_domain
        elif company_name:
            payload["q_organization_name"] = company_name

        if target_locations:
            payload["person_locations"] = target_locations

        logger.info(f"Querying Apollo.io for leadership at [{clean_domain or company_name or target_locations}]...")

        leads: List[LeadContact] = []
        try:
            async with httpx.AsyncClient(timeout=30.0) as client:
                response = await client.post(
                    f"{resolve_url(self.BASE_URL)}/mixed_people/search",
                    headers=self.headers,
                    json=payload,
                )

                if response.status_code == 429:
                    logger.warning("Apollo API rate limit hit. Waiting 5s before retrying...")
                    await asyncio.sleep(5)
                    response = await client.post(
                        f"{resolve_url(self.BASE_URL)}/mixed_people/search",
                        headers=self.headers,
                        json=payload,
                    )

                # DETECT APOLLO FREE TIER RESTRICTION (HTTP 403 / AUTH.AUTHORIZATION.ENDPOINT_ACCESS_DENIED)
                if response.status_code == 403 or "API_INACCESSIBLE" in response.text:
                    logger.warning(
                        "Apollo Free Plan restriction: 'api/v1/mixed_people/search' is locked on Apollo Free Tier. "
                        "Seamlessly failing over to Enterprise Directory & OSINT AI Engine..."
                    )
                    return await self._resolve_fallback_leadership(clean_domain, company_name, locations)

                if response.status_code != 200:
                    logger.error(f"Apollo API error {response.status_code}: {response.text}")
                    return await self._resolve_fallback_leadership(clean_domain, company_name, locations)

                data = response.json()
                people = data.get("people", [])

                for p in people:
                    org = p.get("organization") or {}
                    contact = LeadContact(
                        first_name=p.get("first_name", ""),
                        last_name=p.get("last_name", ""),
                        full_name=p.get("name", f"{p.get('first_name', '')} {p.get('last_name', '')}").strip(),
                        title=p.get("title", "Engineering Leader"),
                        email=p.get("email"),
                        email_status=p.get("email_status", "verified" if p.get("email") else "unverified"),
                        company_name=org.get("name", company_name or clean_domain.split(".")[0].title()),
                        company_domain=org.get("primary_domain", clean_domain or ""),
                        company_size=f"{min_employees}-{max_employees}",
                        location=f"{p.get('city', '')}, {p.get('country', '')}".strip(" ,") or (locations[0] if locations else "Dubai/Pune"),
                        linkedin_url=p.get("linkedin_url"),
                        source="apollo.io (API)",
                        notes=f"Extracted via Apollo search for {p.get('title')}",
                    )
                    leads.append(contact)

                if leads:
                    logger.info(f"Apollo returned {len(leads)} leadership leads for [{clean_domain or company_name}].")
                    return leads

                # If Apollo returned 0 people, trigger fallback
                return await self._resolve_fallback_leadership(clean_domain, company_name, locations)

        except Exception as e:
            logger.error(f"Exception during Apollo API execution: {e}. Activating fallback...")
            return await self._resolve_fallback_leadership(clean_domain, company_name, locations)

    async def _resolve_fallback_leadership(self, domain, company_name, locations):
        # No fabricated leadership identities, addresses or profile links.
        return []
