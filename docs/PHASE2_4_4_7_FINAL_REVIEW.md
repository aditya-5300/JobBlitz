# Phase 2.4.4.7 Independent Final Review

**Branch**: `feat/naukri-company-metadata` (base `Prod` `bcf27c9af0363d022fa47f92b0a15d42c966b667`)
**Date**: 2026-12-09
**Verdict**: **GO**

## 1. Independent Verification Summary

1. **Scoped Company Extraction (`_extract_jd_company_name`)**:
   - Verified against live Naukri JD DOM (`styles_jhc__jd-top-head__MFoZl` / `styles_jd-header-comp-name__MvqAI`) and sanitized fixture [naukri_jd_header_031225011725.html](file:///D:/JobBlitz/tests/fixtures/naukri_jd_header_031225011725.html).
   - Fallback selectors remain target-scoped (`[class*='jhc__jd-top-head'] [class*='jd-header-comp-name'] > a`, `[class*='jd-header-comp-name'] > a`, `a.comp-name`, `.jd-header-comp-name > a`, `.jd-header-comp-name`, `[class*='jd-header-comp-name']`) and reject hidden nodes, `.similar-jobs`/sidebar containers, `rating-wrapper`/`ambitionbox.com` links, review strings, and generic placeholders.
2. **Adversarial Probes (isolated `JOB_HUNT_STORAGE_ROOT`)**:
   - Duplicate identical company names in JD header + AmbitionBox rating link + sidebar + hidden node -> extracts single `Senwell Solutions` (`ok`).
   - Conflicting company names in JD header -> `ambiguous` (`ambiguous_company_metadata`, `clicked_apply=False`).
   - Missing company metadata with active blacklist -> `missing_company_metadata`, `clicked_apply=False` (never trusts URL slug).
   - Backlog `job_info["company"]` conflicting with live JD company -> `identity_mismatch`, `clicked_apply=False` (backlog cannot override live JD identity).
3. **Behavioral Coverage & Candidate Eligibility**:
   - Audited `test_49` and `test_50` in [test_phase2_4_regressions.py](file:///D:/JobBlitz/tests/test_phase2_4_regressions.py): both exercise genuine DOM parsing, blacklist enforcement, hidden/conflicting/wrong-identity guards, and `clicked_apply=False`.
   - `Senwell Solutions` (`031225011725`) verified eligible read-only (`Pune`, `1 - 3 years`, `Posted: 3 weeks ago` / `age_days: 21`, `excluded=False`, `not_applied`, direct `Apply` button).
4. **Static, Hygiene & Full Test Suite**:
   - `compileall -q config src tests alembic`: Exit `0`.
   - `git diff --check`: Exit `0`.
   - Secret/privacy scan (`git diff`, completion report, final review, fixture): `0` matches.
   - `.\.venv\Scripts\python.exe tests/run_all_verifications.py` (isolated storage): **Ran 125 tests in 81.632s — OK (`OVERALL: ALL TESTS PASSED`)**.

## 2. Release Decision

**GO** — Approved to commit `"Fix Naukri company detection after website changes"` and push `feat/naukri-company-metadata` only (`Prod` and `main` unchanged).
