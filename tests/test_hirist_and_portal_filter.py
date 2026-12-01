"""
Comprehensive verification test suite for Hirist.tech automation & multi-portal checkbox filter.
Runs directly as a standalone Python test script.
"""

import inspect
import json
import sys
from pathlib import Path
from unittest.mock import patch, MagicMock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from src.api.main import app
from src.automation.naukri_scraper import NaukriJobScraper
from src.automation.indeed_scraper import IndeedJobScraper
from src.automation.cutshort_scraper import CutshortJobScraper
from src.automation.wellfound_scraper import WellfoundJobScraper
from src.automation.hirist_scraper import HiristJobScraper
from src.automation.sso_manager import SSOManager
PLATFORM_CONFIGS = SSOManager.PLATFORM_CONFIGS
from src.automation.portal_apply_engine import MultiPortalApplyEngine as PortalApplyEngine
from src.automation.hourly_apply_cron import HourlyApplyCron
from config.settings import settings
from fastapi.testclient import TestClient

client = TestClient(app)


def test_uniform_scraper_signatures():
    """Verify that all 5 scrapers have matching parameter signatures for run_autonomous_apply_cycle."""
    print("\n--- Test 1: Uniform Scraper Parameter Signatures ---")
    scrapers = [
        ("naukri", NaukriJobScraper),
        ("indeed", IndeedJobScraper),
        ("cutshort", CutshortJobScraper),
        ("wellfound", WellfoundJobScraper),
        ("hirist", HiristJobScraper),
    ]

    expected_params = ["max_jobs_to_apply", "max_age_days", "dry_run", "target_location", "excluded_companies"]

    for name, scraper_cls in scrapers:
        sig = inspect.signature(scraper_cls.run_autonomous_apply_cycle)
        for param in expected_params:
            assert param in sig.parameters, f"Scraper '{name}' is missing expected parameter '{param}' in run_autonomous_apply_cycle"

        # Verify that each accepts **kwargs without throwing TypeError
        has_var_keyword = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
        assert has_var_keyword, f"Scraper '{name}' must accept **kwargs in run_autonomous_apply_cycle"
        print(f"  ✅ Scraper [{name}] signature verified with all parameters and **kwargs")


def test_hirist_sso_config():
    """Verify that Hirist SSO configuration is properly registered and accessible."""
    print("\n--- Test 2: Hirist SSO Manager Configuration ---")
    assert "hirist" in PLATFORM_CONFIGS, "hirist not found in PLATFORM_CONFIGS"
    cfg = PLATFORM_CONFIGS["hirist"]
    assert "Hirist" in cfg["name"]
    assert "hirist.tech" in cfg["login_url"]
    assert "hirist.tech" in cfg["profile_url"]
    assert len(cfg["auth_cookies"]) > 0

    mgr = SSOManager("hirist")
    assert mgr.platform == "hirist"
    info = mgr.get_sso_info()
    assert "platform" in info and info["platform"] == "hirist"
    assert "authenticated" in info
    assert "cookies_count" in info
    assert "candidate_name" in info
    assert hasattr(mgr, "has_session")
    print(f"  ✅ Hirist SSO configured correctly: {cfg['login_url']}")
    print(f"  ✅ Hirist SSO Info Query: {info}")


def test_hirist_settings():
    """Verify that Hirist configuration settings exist on the settings object."""
    print("\n--- Test 3: Hirist Settings & Base URL ---")
    assert hasattr(settings, "HIRIST_USERNAME"), "settings missing HIRIST_USERNAME"
    assert hasattr(settings, "HIRIST_PASSWORD"), "settings missing HIRIST_PASSWORD"
    assert hasattr(settings, "HIRIST_BASE_URL"), "settings missing HIRIST_BASE_URL"
    assert "hirist.tech" in settings.HIRIST_BASE_URL
    print(f"  ✅ Settings verified: HIRIST_BASE_URL={settings.HIRIST_BASE_URL}")


async def test_portal_apply_engine_hirist_routing():
    """Verify that PortalApplyEngine routes 'hirist' to _apply_hirist."""
    print("\n--- Test 4: Portal Apply Engine Routing for Hirist ---")
    engine = PortalApplyEngine(platform="hirist")
    assert hasattr(engine, "_apply_hirist"), "MultiPortalApplyEngine missing _apply_hirist method"

    mock_context = MagicMock()
    mock_page = MagicMock()
    mock_page.url = "https://www.hirist.tech/j/senior-ai-engineer-123.html"

    async def mock_qs(sel):
        return None
    mock_page.query_selector = mock_qs

    async def mock_screenshot(path=None, full_page=True):
        return None
    mock_page.screenshot = mock_screenshot

    with patch("src.automation.ats_engine.AdaptiveExternalApplyEngine.apply_adaptively", new_callable=MagicMock) as mock_ats:
        async def mock_ats_apply(*args, **kwargs):
            return {"status": "applied", "message": "Applied adaptively"}
        mock_ats.side_effect = mock_ats_apply

        result = await engine._apply_hirist(
            context=mock_context,
            page=mock_page,
            is_dubai=False,
            dry_run=True,
            timestamp="20261121_120000",
            job_info={"title": "Senior AI Engineer"}
        )
        assert result["platform"] == "hirist"
        assert result["status"] == "applied"
        assert result["dry_run"] is True
        print(f"  ✅ MultiPortalApplyEngine successfully processed Hirist application: {result['status']}")


def test_hourly_apply_cron_active_portals():
    """Verify HourlyApplyCron supports dynamic active portals."""
    print("\n--- Test 5: Hourly Apply Cron Dynamic Active Portals ---")
    cron = HourlyApplyCron()
    assert "hirist" in cron.SUPPORTED_PORTALS, "hirist not in cron.SUPPORTED_PORTALS"
    assert "naukri" in cron.SUPPORTED_PORTALS

    cron.set_active_portals(["hirist", "naukri"])
    assert cron.active_portals == ["hirist", "naukri"], f"Expected ['hirist', 'naukri'], got {cron.active_portals}"

    cron.set_active_portals(["hirist", "fake_portal"])
    assert cron.active_portals == ["hirist"], f"Expected ['hirist'], got {cron.active_portals}"
    print(f"  ✅ Cron active portals verified: {cron.active_portals}")


def test_api_multi_portal_scrape_and_apply_routing():
    """Verify POST /api/multi-portal/scrape-and-apply accepts 'hirist' and all other portals without TypeError."""
    print("\n--- Test 6: API Multi-Portal Endpoint Scrape & Apply Routing ---")
    test_portals = ["naukri", "cutshort", "indeed", "wellfound", "hirist"]

    with patch("src.automation.naukri_scraper.NaukriJobScraper.run_autonomous_apply_cycle") as mock_naukri, \
         patch("src.automation.cutshort_scraper.CutshortJobScraper.run_autonomous_apply_cycle") as mock_cutshort, \
         patch("src.automation.indeed_scraper.IndeedJobScraper.run_autonomous_apply_cycle") as mock_indeed, \
         patch("src.automation.wellfound_scraper.WellfoundJobScraper.run_autonomous_apply_cycle") as mock_wellfound, \
         patch("src.automation.hirist_scraper.HiristJobScraper.run_autonomous_apply_cycle") as mock_hirist:

        for mock in [mock_naukri, mock_cutshort, mock_indeed, mock_wellfound, mock_hirist]:
            mock.return_value = {
                "scraped": 1,
                "applied": 1,
                "skipped_already_applied": 0,
                "skipped_excluded_company": 0,
                "details": []
            }

        # Test each portal individually
        for portal in test_portals:
            res = client.post(
                "/api/multi-portal/scrape-and-apply",
                json={
                    "location": "Pune, India",
                    "max_age_days": 20,
                    "batch_limit": 2,
                    "dry_run": True,
                    "excluded_companies": ["BlacklistCorp"],
                    "portals": [portal]
                }
            )
            assert res.status_code == 200, f"Failed for portal {portal}: {res.text}"
            data = res.json()
            assert data["status"] == "cycle_completed"
            assert portal in data["portal_results"]
            print(f"  ✅ Portal [{portal}] executed cleanly via API without crash")

        # Test all portals simultaneously
        res_all = client.post(
            "/api/multi-portal/scrape-and-apply",
            json={
                "location": "Pune, India",
                "max_age_days": 20,
                "batch_limit": 1,
                "dry_run": True,
                "excluded_companies": ["BlacklistCorp"],
                "portals": test_portals
            }
        )
        assert res_all.status_code == 200
        data_all = res_all.json()
        assert data_all["status"] == "cycle_completed"
        for portal in test_portals:
            assert portal in data_all["portal_results"]
        print(f"  ✅ All 5 portals [{', '.join(test_portals)}] executed simultaneously in one cycle!")


def test_api_status_and_settings_endpoints():
    """Verify /api/status and /api/settings/portals endpoints include Hirist."""
    print("\n--- Test 7: API Status & Settings Endpoints Include Hirist ---")
    res_status = client.get("/api/status")
    assert res_status.status_code == 200
    data_status = res_status.json()
    assert "hirist_authenticated" in data_status
    assert "hirist_sso" in data_status
    print("  ✅ /api/status returns hirist_authenticated and hirist_sso")

    res_portals = client.get("/api/settings/portals")
    assert res_portals.status_code == 200
    data_portals = res_portals.json()
    assert "hirist_has_session" in data_portals
    assert "hirist_sso" in data_portals
    print("  ✅ /api/settings/portals returns hirist_has_session and hirist_sso")


def test_html_template_contains_all_hirist_ui_elements():
    """Verify that index.html contains all required DOM elements for Hirist and platform filtering."""
    print("\n--- Test 8: index.html DOM Elements for Hirist ---")
    html_file = PROJECT_ROOT / "src" / "api" / "templates" / "index.html"
    with open(html_file, "r", encoding="utf-8") as f:
        html = f.read()

    assert 'id="hirist-auth-badge"' in html, "Missing #hirist-auth-badge in index.html"
    print("  ✅ Found #hirist-auth-badge")

    assert 'id="dash-hirist-name"' in html, "Missing #dash-hirist-name in index.html"
    print("  ✅ Found #dash-hirist-name")

    assert 'id="portal-hirist"' in html, "Missing #portal-hirist checkbox in index.html"
    print("  ✅ Found #portal-hirist checkbox")

    assert 'id="btn-hirist-sso"' in html, "Missing #btn-hirist-sso in index.html"
    print("  ✅ Found #btn-hirist-sso")

    assert 'id="hirist-session-pill"' in html, "Missing #hirist-session-pill in index.html"
    print("  ✅ Found #hirist-session-pill")

    assert '<option value="hirist">' in html, "Missing option[value='hirist'] in #ledger-filter-portal"
    print("  ✅ Found option[value='hirist'] in Ledger portal filter")


def test_sso_bootstrap_endpoint_launch():
    """Verify that POST /api/sso/bootstrap initiates background browser launch without ModuleNotFoundError."""
    print("\n--- Test 9: SSO Bootstrap In-Process Browser Launch ---")
    with patch("src.api.main.safe_playwright_exec") as mock_exec:
        async def mock_bootstrap(*args, **kwargs):
            return {"status": "success", "platform": "hirist"}
        mock_exec.side_effect = mock_bootstrap

        res = client.post("/api/sso/bootstrap", json={"platform": "hirist", "timeout_seconds": 2})
        assert res.status_code == 200, f"Bootstrap API failed: {res.text}"
        data = res.json()
        assert data["status"] in ["launched", "already_running"]
        assert data["platform"] == "hirist"
        assert "message" in data
        print("  ✅ POST /api/sso/bootstrap launched in-process browser task successfully!")


if __name__ == "__main__":
    print("======================================================================")
    print("HIRIST.TECH & MULTI-PORTAL CHECKBOX FILTER VERIFICATION SUITE")
    print("======================================================================")
    import asyncio
    test_uniform_scraper_signatures()
    test_hirist_sso_config()
    test_hirist_settings()
    asyncio.run(test_portal_apply_engine_hirist_routing())
    test_hourly_apply_cron_active_portals()
    test_api_multi_portal_scrape_and_apply_routing()
    test_api_status_and_settings_endpoints()
    test_html_template_contains_all_hirist_ui_elements()
    test_sso_bootstrap_endpoint_launch()
    print("\n======================================================================")
    print("🎉 ALL 9 TESTS PASSED SUCCESSFULLY!")
    print("======================================================================")
