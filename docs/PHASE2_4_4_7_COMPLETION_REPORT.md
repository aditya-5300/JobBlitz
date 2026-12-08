# Phase 2.4.4.7 Completion Report — Scoped Naukri Company Metadata Extraction

**Branch**: `feat/naukri-company-metadata` (branched from `Prod` `bcf27c9af0363d022fa47f92b0a15d42c966b667`)
**Date**: 2026-12-09
**Status**: **GO (for independent review)**

## 1. Root Cause Analysis (Live Read-Only DOM Evidence)

Read-only inspection of live Naukri JD pages (`031225011725`, `050826504478`, `280526502189`) revealed:
- Naukri's JD header CSS module hash changed from `.styles_jd-header-comp-name__MvDUX` to `.styles_jd-header-comp-name__MvqAI` inside `<div class="styles_jhc__jd-top-head__MFoZl">`:
  - Company link: `<div class="styles_jd-header-comp-name__MvqAI"><a href="https://www.naukri.com/...-jobs-careers-..." ...>Senwell Solutions</a><div class="styles_rating-wrapper__jPmOo"><a href="https://www.ambitionbox.com/reviews/...">2.2 132 Reviews</a></div></div>`
- Because `naukri_apply_engine.py` queried `"a.comp-name, .jd-header-comp-name a, .jd-header-comp-name, .styles_jd-header-comp-name__MvDUX a"`, `comp_name` resolved to `""` on live JD pages. With `excluded_companies` active from the user profile (`['Avasyn IT Solution']`) and `company=""` in Manual Single URL Apply, Phase 2.4.4.6's `missing_company_metadata` guard correctly aborted pre-submission rather than bypassing the blacklist.

## 2. Targeted Fix (`src/automation/naukri_apply_engine.py`)

- Added `_extract_jd_company_name(self, page: Page) -> tuple[str, str]`:
  - Uses scoped JD header selectors (`[class*='jhc__jd-top-head'] [class*='jd-header-comp-name'] > a`, `[class*='jd-header-comp-name'] > a`, `a.comp-name`, `.jd-header-comp-name > a`, `.jd-header-comp-name`, `[class*='jd-header-comp-name']`).
  - Rejects hidden nodes (`not await el.is_visible()`), sidebar/recommended cards (`.similar-jobs`, `.sim-jobs`, `.srp-jobtuple-wrapper`, `[class*="similar"]`, `[class*="recommend"]`, `[class*="sidebar"]`), rating/AmbitionBox links (`[class*="rating-wrapper"]`, `ambitionbox.com`), review strings, and generic placeholders.
  - Detects conflicting company names in the JD header and aborts pre-submission (`ambiguous_company_metadata`, `clicked_apply=False`).
  - Preserves `missing_company_metadata` protection when `excluded_companies` is non-empty and never trusts URL slugs alone.

## 3. Candidate Eligibility & Job ID vs. Posting Age Investigation (`031225011725`)

- **Live Read-Only Extraction**: `_extract_jd_company_name` returned `("Senwell Solutions", "ok")` on `031225011725`, `("Jumpgrowth", "ok")` on `050826504478`, and `("Augmatrixgo", "ok")` on `280526502189` (`excluded=False`).
- **Job ID vs. Posting Age**: Although job ID `031225011725` begins with `031225` (original creation prefix `03 Dec 2025`), the live Naukri JD stats block explicitly displays `Posted: 3 weeks ago` (`Openings: 5`, `Applicants: 100+`), matching `date_posted_str: "3 weeks ago"` and `age_days: 21` in `job_queue` (reposted/refreshed listing retaining its original job ID).

## 4. Verification Evidence

- **Sanitized Fixture & Regressions**:
  - Added [naukri_jd_header_031225011725.html](file:///D:/JobBlitz/tests/fixtures/naukri_jd_header_031225011725.html)
  - Added `test_49_phase244_7_scoped_company_extraction_live_dom_and_blacklist` and `test_50_phase244_7_missing_conflicting_and_wrong_identity_company_guards` in [test_phase2_4_regressions.py](file:///D:/JobBlitz/tests/test_phase2_4_regressions.py).
- **`compileall`**: `.\.venv\Scripts\python.exe -m compileall -q config src tests alembic` -> Exit `0`.
- **`git diff --check`**: Exit `0`.
- **Secret/Privacy Scan**: `git diff` and `tests/fixtures/naukri_jd_header_031225011725.html` -> `0` matches.
- **Full Suite (isolated `JOB_HUNT_STORAGE_ROOT=%TEMP%\jb_p2447_full`)**:
  - `.\.venv\Scripts\python.exe tests/run_all_verifications.py` -> **Ran 125 tests in 81.607s — OK (`OVERALL: ALL TESTS PASSED`)**.

## 5. Recommendation

- **GO** for independent review on `feat/naukri-company-metadata` (no commits, pushes, merges, server startup, or Apply clicks performed).
