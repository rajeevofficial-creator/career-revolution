# Sync & Refine Sources — Issues Backlog

Issues identified from active usage and testing. We track them systematically here before implementing solutions.

---

## ✅ Completed Product Backlog Items (Implemented & Verified)

### Issue #1: LinkedIn Jobs "Closed / No Longer Accepting Applications" (Stale Liveness) — ✅ RESOLVED
- **Reported:** User observed that when clicking "Fetch Jobs" and viewing on LinkedIn, many jobs were already closed.
- **Implemented Solution:**
  1. **Zero-Overhead Guest API Pre-Check ([`_inspect_guest_posting_fast`](file:///c:/Users/rajeev/career_revolution/app/services/linkedin_browser.py#L1007)):** Every job saved via [`_save_jobs()`](file:///c:/Users/rajeev/career_revolution/app/services/linkedin_browser.py#L1162) or backfilled via [`align_jobs()`](file:///c:/Users/rajeev/career_revolution/app/services/linkedin_browser.py#L1310) is checked against LinkedIn's Guest Job API (`/jobs-guest/jobs/api/jobPosting/{id}`). Any job returning HTTP 404/410 or containing closed DOM markers (*"No longer accepting applications"*, `closed-job__flavor`, `topcard__flavor--closed`, etc.) is immediately retired (`is_live=False`) in both `linkedin_jobs` and `job_opportunities`.
  2. **Parallel Liveness Sweep ([`validate_linkedin_liveness`](file:///c:/Users/rajeev/career_revolution/app/services/linkedin_browser.py#L1087)) & UI Controls:** Added `POST /linkedin/validate-liveness` (plus a fallback in `POST /linkedin/search-jobs` and hook in `POST /jobs/validate-liveness`) and a **"Check Still Open / Vet Live"** button in the LinkedIn tab ([`simple_frontend/index.html`](file:///c:/Users/rajeev/career_revolution/simple_frontend/index.html#L1181)).
  3. **Live Database Sweep Result:** Executed live sweep across all **70** stored LinkedIn jobs — **58 verified open**, **12 closed postings detected and retired**.

---

### Issue #2: Speed-to-Apply Competitive Advantage & Swiss Early Job Sources (RAV / Job-Room Pre-Access) — ✅ RESOLVED
- **Reported:** Popular LinkedIn roles receive 100+ applications within the first hour. Swiss legal mandates (*Stellenmeldepflicht*, Art. 21a AVG) require companies to post certain vacancies on SECO / RAV (`job-room.ch`) 5 working days before public platforms.
- **Implemented Solution:**
  1. **SECO / RAV Official Job-Room Integration ([`_ingest_job_room`](file:///c:/Users/rajeev/career_revolution/app/services/ingestion_service.py#L290)):** Added dedicated Tier-1 API + fallback ingestion for `job-room.ch` (`SECO / RAV Job-Room (Early Access)`, Source ID `82`, promoted to `validated`) and surfaced **`🏛️ RAV Pre-Access`** badges on Job-Room listings.
  2. **LinkedIn Fast-Lane (<24h) Fetch Mode:** Added `time_window="r86400"` support in [`LinkedInBrowserService.fetch_jobs()`](file:///c:/Users/rajeev/career_revolution/app/services/linkedin_browser.py#L463) and a **"⚡ Fast-Lane (<24h)"** button in the LinkedIn tab so the user can pull roles posted in the last 24 hours without waiting for the 7-day feed.
  3. **Early-Bird Speed Badges ([`computeSpeedBadge`](file:///c:/Users/rajeev/career_revolution/simple_frontend/app.js#L6020)):** Both LinkedIn cards and Job Finder cards now highlight **`⚡ Early Bird <2h`**, **`🔥 Fresh <24h`**, and **`🏛️ RAV Pre-Access`** so newly published roles stand out immediately.

---

### Issue #3: Automated Portal Account Creation & Live Email OTP/Verification Link Handling — ✅ RESOLVED
- **Reported:** When applying on corporate ATS portals (Workday, SuccessFactors, Umantis, Greenhouse, Lever) where the user doesn't have an account yet, the app should automatically create the portal account, save its credentials, and verify the account via IMAP email (`rajeev.sharma@mail.ch`).
- **Implemented Solution:**
  1. **Portal Credential Reuse & Auto-Generation ([`AutoApplyAgent._get_app_data`](file:///c:/Users/rajeev/career_revolution/agents/auto_apply_agent.py#L1690)):** Checks `auto_apply_accounts` for an existing account matching the target domain/company; if none exists, generates a compliant strong password (`portal_password`) and passes it to [`FormFiller`](file:///c:/Users/rajeev/career_revolution/agents/apply_engine/form_filler.py#L60) and [`ApplyOrchestrator`](file:///c:/Users/rajeev/career_revolution/agents/apply_engine/orchestrator.py#L346).
  2. **Auto-Click "Create Account" & Persist to `auto_apply_accounts` ([`_handle_auth`](file:///c:/Users/rajeev/career_revolution/agents/apply_engine/orchestrator.py#L346)):** When encountering a login screen on a portal with no saved account, the orchestrator automatically clicks *"Create Account" / "Register"*, fills the registration form, and persists the new account to `auto_apply_accounts` (visible in the **Portal Accounts Created** table).
  3. **Hands-Free IMAP Activation Link & OTP Handler ([`poll_for_verification_action`](file:///c:/Users/rajeev/career_revolution/app/services/email_verification.py#L242) & [`_handle_email_verify`](file:///c:/Users/rajeev/career_revolution/agents/apply_engine/orchestrator.py#L438)):** Polls `imap.mail.ch` for up to 45s when `PageState.EMAIL_VERIFY` is triggered, extracts activation URLs or 4–8 digit OTP codes across EN/DE/FR ATS emails, and either navigates to the activation link in a browser tab or fills and submits the OTP code automatically.

---

## ✅ Completed Audit & Implementation: Social Visibility & Executive PR Autopilot (`#tab-social`)

**Objective:** Replace high-cost CXO personal branding & executive PR management agencies (\$3k–\$10k/month) with an autonomous, end-to-end **Personal Branding, Portal Algorithm SEO & Social Visibility Engine** calibrated for all user levels (`L1` Specialist to `L4` CXO).

### Issue SV-1: "Auto-Post" & Scheduled Publishing Stubs — ✅ RESOLVED
- **Files:** [`app/services/linkedin_browser.py`](file:///c:/Users/rajeev/career_revolution/app/services/linkedin_browser.py#L1593-L1764) (`publish_post`), [`app/main.py`](file:///c:/Users/rajeev/career_revolution/app/main.py#L209-L263) (`_social_scheduled_publishing_loop`), [`app/main.py`](file:///c:/Users/rajeev/career_revolution/app/main.py#L3971-L4018) (`POST /social/content/{piece_id}/publish`), [`simple_frontend/social_visibility.js`](file:///c:/Users/rajeev/career_revolution/simple_frontend/social_visibility.js#L291-L343) (`autoPostPieceNow`).
- **Implemented Solution:**
  1. Added `LinkedInBrowserService.publish_post()` and `POST /social/content/{piece_id}/publish` using the user's authenticated Playwright `LinkedInSession` to open the LinkedIn feed, fill the post composer with the title, body, and hashtags, submit the post, and record the live `published_url`.
  2. Added the `_social_scheduled_publishing_loop()` background scheduler in [`app/main.py`](file:///c:/Users/rajeev/career_revolution/app/main.py#L209) that wakes up every 5 minutes, checks for due `scheduled` LinkedIn content (`scheduled_at <= utcnow()`), and publishes them automatically.

### Issue SV-2: 3-Tier Ontology, Market Gaps & Seniority Calibration (`L1`–`L4`) — ✅ RESOLVED
- **Files:** [`agents/social_content_agent.py`](file:///c:/Users/rajeev/career_revolution/agents/social_content_agent.py#L118-L276) (`_compute_career_years`, `_build_user_context`).
- **Implemented Solution:**
  1. Connected `SocialContentAgent` to [`build_master_context()`](file:///c:/Users/rajeev/career_revolution/app/services/profile_context.py), the **3-Pillar Executive Competency Matrix**, `MarketIntelligenceReport`, and `LinkedInProfileAudit` gaps so every suggested topic and post weaves in the exact 3-Tier Ontology keywords recruiters search for.
  2. Fixed the `experience_years` bug (`len(experiences)` -> `_compute_career_years()` calculating true career span, e.g., `20+ years`).
  3. Added dynamic **Seniority Altitude Calibration (`L1` Specialist, `L2` Lead/Architect, `L3` Director/VP, `L4` CXO/Board)** with an optional selector in both Article Studio and Post Composer.

### Issue SV-3: 1-Click Weekly PR Autopilot Campaign & 1-to-3 Content Multiplier — ✅ RESOLVED
- **Files:** [`agents/social_content_agent.py`](file:///c:/Users/rajeev/career_revolution/agents/social_content_agent.py#L455-L606) (`repurpose_article_to_posts`, `generate_weekly_autopilot_campaign`), [`app/main.py`](file:///c:/Users/rajeev/career_revolution/app/main.py#L3926-L3969) (`POST /social/content/{piece_id}/repurpose`, `POST /social/campaign/autopilot`).
- **Implemented Solution:**
  1. Added **"🚀 1-Click Weekly PR Autopilot"** (`runWeeklyAutopilotCampaign()`) which diagnoses the user's highest-leverage market topic, generates **1 Flagship Long-Form Article + 3 High-Impact LinkedIn Posts** (*Contrarian Hook*, *Tactical Playbook*, *Executive Debate*), and automatically schedules them onto optimal **Tue / Wed / Thu 08:30** slots.
  2. Added **"Multiply into 3 LinkedIn Posts"** (`repurposeCurrentArticle()`) inside Article Studio and Content Library.

### Issue SV-4: Saved Topics Auto-Loading & Post Composer Topic Picker — ✅ RESOLVED
- **Files:** [`simple_frontend/social_visibility.js`](file:///c:/Users/rajeev/career_revolution/simple_frontend/social_visibility.js#L465-L545) (`loadSavedTopics`, `renderPostQuickTopics`), [`simple_frontend/index.html`](file:///c:/Users/rajeev/career_revolution/simple_frontend/index.html#L1622-L1625).
- **Implemented Solution:**
  - Switching to `Article Studio` or `Post Composer` now automatically fetches `GET /social/topics` and renders both the topic cards and quick-select topic pills in `Post Composer`.

### Issue SV-5: Hook Replacement, Hashtag Saving & Copy-to-Clipboard Fixes — ✅ RESOLVED
- **Files:** [`simple_frontend/social_visibility.js`](file:///c:/Users/rajeev/career_revolution/simple_frontend/social_visibility.js#L618-L645) (`selectHook`), [`simple_frontend/social_visibility.js`](file:///c:/Users/rajeev/career_revolution/simple_frontend/social_visibility.js#L828-L850) (`savePostDraft`, `copyPostContent`).
- **Implemented Solution:**
  - `selectHook('a' | 'b')` now cleanly replaces any previously applied hook instead of stacking hooks on top of each other.
  - `savePostDraft()` persists edited title & hashtags, and `copyPostContent()` includes `#hashtags` alongside the post body.

### Issue SV-6 & SV-7: Unified Visibility & Portal Algorithm Score + Audit Fix — ✅ RESOLVED
- **Files:** [`agents/social_content_agent.py`](file:///c:/Users/rajeev/career_revolution/agents/social_content_agent.py#L653-L735) (`get_dashboard`), [`app/services/ontology.py`](file:///c:/Users/rajeev/career_revolution/app/services/ontology.py#L557-L567) (`CANONICAL_L2_CAPABILITIES`, `extract_weighted_capabilities_from_text`), [`app/main.py`](file:///c:/Users/rajeev/career_revolution/app/main.py#L4086-L4245) (`run_linkedin_audit`).
- **Implemented Solution:**
  - Unified `Visibility Score` (`#sv-score`) with `LinkedInProfileAudit` so the user sees their **Combined Visibility Score**, **3-Tier Recommended LinkedIn Headline**, **Top Market Capability Gaps** (with 1-click *"Write Post →"* buttons), and **Content Pipeline Velocity** in one command center.
  - Removed the unused legacy `SocialProfileAgent` import from [`app/main.py`](file:///c:/Users/rajeev/career_revolution/app/main.py#L88).

---

## ✅ Completed Experience Structure Upgrade: Internal Promotions & Consulting Client Engagements

### Issue EXP-1: Highlighting Internal Promotions & Consulting Multi-Client Engagements Cleanly — ✅ RESOLVED
- **Reported:**
  1. Promotions within the same company (e.g., `Dufry AG (Avolta)`, 2012–2019) were buried inside a plain-text parenthetical note `(Progressive promotions: ...)` instead of showing a clear executive promotion timeline.
  2. Consulting roles serving multiple clients (e.g., `Infosys Consulting AG` with `MSC Cruises`, `British American Tobacco`, and `Infosys M&A Practice`, or `Infosys Technologies Ltd` with `Novartis` and `Johnson Controls`) repeated the client name inside every single bullet instead of grouping achievements under clean Client Engagement sub-blocks.
- **Files:**
  - [`app/services/experience_structure.py`](file:///c:/Users/rajeev/career_revolution/app/services/experience_structure.py) (`enrich_experience_structure`, `parse_promotions_from_description`, `parse_client_engagements_from_bullets`)
  - [`app/models/database.py`](file:///c:/Users/rajeev/career_revolution/app/models/database.py#L260-L261) & [`app/models/schemas.py`](file:///c:/Users/rajeev/career_revolution/app/models/schemas.py#L187-L197) (`role_progression`, `client_engagements` JSON columns on `UserExperience`)
  - [`simple_frontend/app.js`](file:///c:/Users/rajeev/career_revolution/simple_frontend/app.js#L1410-L2125) (`parseExperienceStructuredView`, `renderMasterCV`, `renderExperienceList`, `downloadMasterCV`)
  - [`app/services/cv_export.py`](file:///c:/Users/rajeev/career_revolution/app/services/cv_export.py#L149-L215) & [`app/templates/cv_template_modern.html`](file:///c:/Users/rajeev/career_revolution/app/templates/cv_template_modern.html#L330-L375) & [`agents/job_preparation_agent.py`](file:///c:/Users/rajeev/career_revolution/agents/job_preparation_agent.py#L798-L845)
- **Implemented Solution:**
  1. **Database & Auto-Backfill:** Added `role_progression` and `client_engagements` to `user_experience` and automatically parsed and backfilled your existing `Dufry AG (Avolta)`, `Infosys Consulting AG`, and `Infosys Technologies Ltd` entries.
  2. **Executive Promotion Timeline:** Renders a dedicated **Internal Promotions & Career Progression** box (`↑ Promoted` badges + dates) under `Dufry AG (Avolta)` and strips the redundant `(Progressive promotions: ...)` text from the paragraph.
  3. **Consulting Client Engagement Sub-Blocks:** Automatically groups consulting achievements under `🏢 Client Engagement` headers (`MSC Cruises`, `British American Tobacco`, `Infosys M&A Advisory Practice`, `Novartis`, `Johnson Controls`) across the Dashboard Master CV, Full Profile Editor, Printable/Downloadable Master CV (`downloadMasterCV`), `/profile/export/html`, and Tailored Application CV PDFs (`cv_template_modern.html`).

---

## 🛠️ Prior P1 & P2 Bugs (From Earlier Sync Runs)

### 1. Dedup loses country-filtered URLs
**File**: `agents/job_search_agent/job_sourcing_agent.py` → `_cleanup_sources`
**Problem**: `_norm_url()` strips query params before dedup comparison. So
`careers.abb?facetCountry=CH` and `careers.abb?location=Switzerland` map to the
same key. The sort picks the lowest ID (oldest entry) which never has the CH filter.
Our manually fixed ABB, Roche, UBS, Logitech entries were all deactivated.
**Fix**: In the dedup sort, add a tiebreaker that prefers URLs containing
country-specific params (`facetCountry`, `locationsearch`, `country=CH`, `geoid`).

### 2. `vet_company_url` downgrades specific URLs
**File**: `app/services/source_discovery.py` → `vet_company_url`
**Problem**: Phase 2 (LLM) sometimes returns the base URL without country filter when
the input already has `?facetCountry=CH`. Since base URL HTTP-verifies, it replaces
the more specific one. Logitech: `logitech.wd5.myworkdayjobs.com/logitech?facetCountry=CH`
got downgraded to base Workday URL without the filter.
**Fix**: Before accepting the LLM URL, check that it doesn't *remove* country-specific
params that the current URL already has. If it does, keep the current URL.

### 3. Long CSV descriptions used as company names
**File**: `app/services/csv_import.py`
**Problem**: The `description` field in the stock CSV is a full company profile paragraph
("Baloise Holding AG, together with its subsidiaries, primarily engages in...").
`discover_career_url_by_name` receives the whole paragraph as the "company name" — LLM
can't reliably find a career URL for a paragraph. 8 companies ended up with empty URLs
(Baloise, Basler Kantonalbank, Bell Food, Lonza-CSV, Novartis, Swisscom, UBS-CSV,
Zurich Insurance-CSV).
**Fix**: In `csv_import.py`, extract company name as text before first comma, or before
keywords like "together with", "provides", "operates", "engages in".

---

## P2 — Infrastructure / Process

### 4. force_update=True re-vets everything — wasteful
**Problem**: Running sync with `force=True` re-runs Playwright visual validation on all
360 sources, including already-qualified ones. One full run takes ~75 minutes.
**Design intent**: `force=False` (default) only vets sources with `maturity_level='new'`.
The vetted list should be preserved and incremental sync should only process new entries.
**Action**: Never use `force=True` in production. Reserve it only for a deliberate
"re-validate everything" admin action. Document this clearly.

### 5. CSV source — stock portfolio list is not authoritative
**Problem**: The current `stock_profile.csv` is from a personal stock application —
not a canonical list of Swiss employers.
**Better source**: SIX Swiss Exchange (six-group.com) publishes the official SMI/SPI
constituent lists. The SPI (Swiss Performance Index) covers ~200 Swiss companies.
Options:
- SIX Exchange Regulation API or data downloads (check six-group.com/exchanges/shares)
- `swissindex.ch` or `six-group.com` data feeds
- As fallback: Wikipedia SMI constituent list is maintained and linkable
**Action**: Evaluate SIX data availability before next sync prep. If available,
replace the CSV with an SIX-sourced company list for the canonical Swiss employer set.

---

## P3 — Environment / Testing Artefacts (Not real production issues)

### 6. Geo-blocked sites (Swisscom, etc.)
**Status**: NOT a real issue in production.
The visual validation ran from the development machine (outside Switzerland).
Sites like Swisscom detect non-Swiss IPs and show a geo-block page.
When the application runs from a Swiss IP (user's machine or Swiss-hosted server),
these pages will render normally. No code change needed — this was a test environment
artefact.

---

## Already Fixed (this session)
- Country auto-detection from profile (Füllinsdorf bug) → country now admin-selected
- CSV blindly using web URLs → name-only import + LLM discovers career URL
- `_scrape_for_country_url` returning T&C/news/job-posting URLs
- `_llm_suggest_country_url` guessing wrong Workday GUIDs / unsupported params
- `visual_validate_source` bot-detection, cookie banners, scroll, API error handling
- `validate_job_page_image` returning False on inconclusive API responses
- `_cleanup_sources` method missing entirely
- `/jobs/sources/countries` dropdown endpoint added
- `/jobs/sources/run` country parameter now required
