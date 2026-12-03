# Career Revolution — Comprehensive Guide & Feature Reference (`CLAUDE.md`)

**Version**: 2.0 (November 2026)  
**System Architecture**: FastAPI Backend (Python) + Modular Vanilla JS/Bootstrap Frontend (`simple_frontend`) + Autonomous Multi-Agent Automation Engine + SQLite Database.

---

## 0. Engineering Principles

> These frame every decision in this codebase. Where a principle conflicts with
> a quick fix, the principle wins. Read this before §5 (architecture) or §6 (testing).

This is a **professional product intended to scale globally** — not a personal
script that happens to work on one machine, in one country, for one user.
Switzerland is the first market, not the only one; user 1 is the first user, not
the only one. Write every feature as if a user in Singapore signs up tomorrow.

### 0.1 Global by default

Nothing may be hardcoded to a single country, language, locale, currency or
timezone. Region-specific knowledge belongs in **data** (lookup tables, config),
never in **logic** (branches, literals).

- Country always resolves through `app/services/country_resolver.py`.
- LinkedIn search derives its country from the profile; verified `geoId`s live in
  a dict with a documented fallback, never inline in a URL string.
- City, alias and keyword lists are module-level data, extensible without
  touching control flow.
- Assume non-English postings. A German or French title is a first-class input,
  not an edge case — matching logic must not require English tokens.

### 0.2 Poka-yoke — the app absorbs user error

Design so the wrong thing is **hard to do, and impossible to do silently.** The
user should not need to know the system's internals to avoid breaking it.

**The cardinal rule: a bad input must never produce a silently empty result.**
That is the worst failure mode in this codebase's history — every major defect
found so far presented as a blank screen with a 200 OK, not as an error.

Apply in this order:

1. **Make the invalid state unrepresentable.** `normalize_country()` returns a
   canonical name or `None` — it *cannot* return free text, so a poisoned join
   key can no longer exist.
2. **Constrain at the source.** Dropdowns are populated from the same canonical
   list the backend validates against, so the two cannot drift.
3. **Reject loudly at the boundary.** `/jobs/sources/run` returns 400 on an
   unsupported country rather than accepting it and writing it to the DB.
4. **Degrade safely, never silently.** An unrecognised filter falls back to a
   sensible default *and logs a warning* — it never narrows the result set to
   zero without explanation.
5. **Unknown is not a reason to exclude.** Missing data must not be treated as
   a failed match. See §5 invariant 2.
6. **Self-heal.** Schema auto-migration on import; migration scripts default to
   a dry run and take a timestamped backup before `--apply`.
7. **Empty states must diagnose.** If a view is empty, tell the user *why* and
   what to change — never a bare "no results".

When adding a feature, ask: *what is the most likely user mistake here, and does
the app absorb it or punish it?*

### 0.3 Find an issue → propose the fix

**Reporting a problem without a solution is half an answer.** Any issue raised —
in review, in an audit, in passing — must come with:

- **Root cause**, not the symptom. "My Matches is empty" is a symptom; "the
  country filter joins on a non-canonical value" is a cause.
- **A concrete proposed fix**, specific enough to act on.
- **Blast radius** — what else this affects, and how it presents to the user.
- **Either the implementation, or an explicit reason it is out of scope** plus
  what it would take.

Corollaries:

- **Fix the cause, not the symptom.** When a query keyed on a free-text column
  broke, the fix was to key it on the canonical column — not to migrate the
  free-text values and leave the fragile query in place.
- **Leave the guard behind.** A fix is not complete until something prevents the
  regression: a test, a constraint, a type, or a validation boundary.
- **Record what is knowingly deferred.** Anything not fixed goes in §5
  "Known gaps" with its consequence, so it is a decision rather than an
  oversight.

### 0.4 Scale assumptions

Write for N sources, N jobs and N users from the start.

- **No per-row queries inside loops.** Pre-load into a dict and look up.
- **Long-running work belongs in a background job**, not an HTTP request.
  *(Currently violated — see §5 Known gaps. Do not add to the violation.)*
- **Bound every resource**: page-size caps, per-source timeouts, concurrency
  semaphores, result limits.
- **Global tables need an owner.** `JobSource` has no `user_id`, so mutating it
  affects every user — those endpoints are admin-guarded. Any new shared table
  must decide its ownership model explicitly.

### 0.5 Do the work once, store it once

Every expensive thing this app does — fetching a page, calling a model, deriving
a field — must happen **once**, at the point where the answer is first available,
and be **stored in exactly one place**.

Two duplications had already cost real money and correctness:

- **The same page fetched twice.** `job_enrichment` and `job_liveness` each
  performed their own `requests.get()` of the same posting URL, in separate
  sweeps, and each parsed the same `<script type="application/ld+json">` block —
  one for `datePosted`, the other for `validThrough`. Now `posting_capture`
  fetches once and both parsers read that single response.
- **The same fact stored twice.** `JobOpportunity.relevance_score` and
  `JobMatch.relevance_score` both existed; the first was written once as `0` and
  read by nothing. Two columns with one name means no reader can tell which is
  authoritative.

Rules:

1. **Capture at the source.** If you are already fetching a page or calling an
   API, extract everything it offers in that pass. Greenhouse was called with
   `?content=true` and the description thrown away; jobs.ch's `publicationDate`
   was read, formatted into a display string, and discarded as data. A second
   trip to recover what you already had is pure waste.
2. **One field, one owner.** Derived values live in one column. If two places
   need it, they read the same column — they do not each keep a copy.
3. **Never re-do completed work.** Capture skips postings that already have a
   body (`enriched_at` set). A weekly run costs the new postings only; the first
   run over 1,024 postings took 204 seconds, subsequent ones take seconds.
4. **Compose, don't re-implement.** `posting_capture` calls
   `liveness.verdict_from_response()` rather than carrying its own copy of the
   closure rules. Two implementations of one rule *will* drift, and then the
   capture path and the sweep disagree about whether the same job is open.
5. **Idempotence.** Re-running any stage must converge, not accumulate.
   Re-ingesting a job updates it; it does not insert a second row, and it never
   downgrades a captured 8,000-character posting to a 40-character teaser.

### 0.6 LLM calls are the budget — two providers, one job each

Model calls are the only part of this system that costs money per operation, so
they are governed by policy, not by attention.

**The provider set is closed:**

| Provider | Role | Models |
|---|---|---|
| **DeepSeek** | **All text work** | `deepseek-chat` (MICRO), `deepseek-reasoner` (POWER) |
| **Gemini** | **Vision only** — screenshots, scanned documents | `gemini-3.5-flash` |

No other provider may be configured. Claude/Anthropic support was **removed**,
not left dormant: an unused code path that can still spend money is a liability,
not flexibility. There is no `settings.llm_provider` any more — it used to select
Gemini *or* Claude for everything, which meant the same task could bill to
different vendors on different days and nobody could answer what a feature cost.
`llm_budget.assert_provider_allowed()` **raises** on anything else rather than
falling back, because a silent fallback is exactly how a bill arrives from a
model nobody configured.

**Routing is a property of the task, not a runtime choice.** `LLMBridge` takes no
`provider` argument. `bridge.text()` goes to DeepSeek; `bridge.vision()` goes to
Gemini.

**Prefer text over vision, always.** Vision is the expensive tier and is only
correct when the answer is genuinely visual. Liveness is a fact-extraction
question — a closure banner below the fold is plain in the HTML and invisible in
a screenshot. Vision earns its place for *structural* questions ("is this page a
job board at all?"), which is why `source_discovery` uses it and
`job_liveness` does not.

**Tier discipline:** MICRO unless the task cannot be done from text. POWER only
for multi-document strategic reasoning.

### 0.7 Every limit is enforced, counted, and visible

A limit that is documented but not enforced is not a limit. See
`app/services/llm_budget.py`.

- **200 calls per provider per day** (`LLM_DAILY_CALL_CAP`), counted in the
  `llm_usage` table — **persisted, not in memory**. An in-memory counter would
  hand the app a fresh allowance on every restart, which is meaningless
  precisely when something is crash-looping.
- **Reserve before the call, not after.** A call that is made and then fails
  still cost money, and a crash between call and bookkeeping must not create
  free allowance.
- **Refused calls are counted separately** (`refused`, not `calls`), or the
  counter stops meaning "what we spent" and the cap ratchets against itself.
- **Loop detection.** The same prompt fingerprint more than
  `LLM_LOOP_REPEAT_THRESHOLD` times inside `LLM_LOOP_WINDOW_SECONDS` is refused
  as a retry loop. An agent retrying a failing call is what turns a small bug
  into a large overnight bill. A blocked call never reaches the network, so it
  is not billed against the daily allowance either.
- **Refusal is loud.** Every refusal returns `llm_refused: True` with a
  human-readable reason *and* raises a `SystemIssue`. A budget that quietly
  disables features leaves the operator looking at a broken app with no reason
  for it — worse than having no budget at all.

If the workload genuinely needs more than 200 calls, that is a decision for the
operator to make by raising the cap, having been told. It is never a thing the
app decides by itself.

#### LLM Loop Prevention Checklist (Mandatory Review When Coding or Using LLMs)

Every loop that calls `LLMBridge` (`bridge.text()`, `bridge.vision()`, `bridge.multimodal()`, or `LLMAnalysisService`) MUST satisfy these five rules. Measured in production on `2026-11-26 22:32:01` (`App #15` and `App #16` on `jobs.ch`): `probe_and_prepare_portal` ran a 6-step `for step in range(6)` loop with no stuck-state guard and no handler for `PageState.OVERLAY`, sending the identical `_DOM_CLASSIFY_PROMPT` to DeepSeek 6 times in 5 minutes and triggering `LLM_LOOP_SUSPECTED`.

1. **Every multi-step browser/agent loop MUST have a stuck-state signature guard (`MAX_SAME_STATE_REPEATS <= 3`).**
   Never write a `for step in range(N)` or `while` loop around `PageAnalyst.analyse()` or `FormFiller.fill_step()` without comparing `(state, len(fields), top_field_labels)` against the previous iteration and breaking after at most 2–3 identical consecutive states. Both `ApplyOrchestrator.run()` and `AutoApplyAgent.probe_and_prepare_portal()` enforce this.
2. **Every `PageState` enum value MUST have an explicit branch in every state loop.**
   A loop that handles `JOB_DESCRIPTION`, `LOGIN`, `REGISTER`, `EMAIL_VERIFY`, `FORM_STEP`, and `REVIEW` but forgets `OVERLAY`, `LOADING`, or `UNKNOWN` will silently `continue` to the next iteration without changing the page, re-sending the exact same DOM prompt until the loop guard trips.
3. **Never escalate to Vision (`GEMINI`) or retry when a call returns `llm_refused: True`.**
   When `check_and_reserve()` refuses a call, it returns `{"error": ..., "llm_refused": True}`. Because a refusal dict has no `"confidence"` key, `PageAnalysis.confidence` defaults to `0`. `PageAnalysis.needs_vision` and `FormFiller.fill_step()` MUST check `if self.llm_refused: return False` — otherwise a text refusal (`DEEPSEEK`) immediately cascades into a vision call (`GEMINI`), and `ApplyOrchestrator` / `probe_and_prepare_portal` must abort the loop on `llm_refused`.
4. **Reset in-memory loop tracking at independent run boundaries, never inside a loop.**
   Call `llm_budget.reset_loop_state()` at the start of an independent user-initiated or batch-item run (`ApplyOrchestrator.run()`, `probe_and_prepare_portal()`) so back-to-back applications on the same ATS domain do not false-positive across separate jobs, while keeping the guard active across all iterations *within* a run.
5. **Use deterministic DOM classification before calling an LLM on known ATS shells.**
   If the page state can be determined from deterministic DOM selectors (e.g., SAP SuccessFactors `#career_ns` / `span[id$="_submitBtn"]`, Workday `[data-automation-id="createAccountSubmitButton" | "signInSubmitButton" | "bottom-navigation-next-button" | "adventureButton"]`), return the `PageAnalysis` deterministically in `PageAnalyst.analyse()` rather than spending a DeepSeek call on every step.
6. **A loop guard must catch oscillation, not only consecutive repeats.**
   Measured 2026-11-30 (job-room, EY #33): login → login → cookie overlay → login → login. The overlay reset every "same state twice in a row" counter, and the sixth identical prompt reached the budget's loop detector. The probe uses `auto_apply_agent.probe_progress_verdict()`: three identical consecutive states **or** a third visit to any non-progress bucket (`auth` = LOGIN+REGISTER, `overlay`, `unknown`, `loading`, `redirect`) in one run stops it. `ApplyOrchestrator.run()` is bounded the same way by its per-application budget (`MAX_LLM_CALLS_WITHOUT_PROGRESS`, reset only by a never-before-seen page). Any new loop reuses one of these — never a fresh counter.
7. **A missing page is a verdict, not a reason to try again.** `looks_like_missing_page()` ("Page Not Found", "nicht mehr verfügbar", "page introuvable" …) marks the job closed at once. A dead LinkedIn page once cost three DOM-classification calls.
8. **Resolve the target before the probe opens a browser** (§0.14 rule 1). Both the apply run and the Prepare-time probe call `AutoApplyAgent._resolve_target()`; a withdrawn job-room ad or an unresolvable listing stops there for free.

### 0.8 Problems go on the banner, not only in the log

**Every failure in this codebase's history reached the user as a blank screen
with a 200 OK, or as a feature that quietly did nothing.** The server log is not
a user interface.

`app/services/system_issues.py` + `GET /system/issues` + the
`#systemIssueBanner` element are the channel. The instance is operated by its
admin, so the banner is the right surface: the person who needs to know the
crawl failed is the person logged in.

Rules:

- **Keyed by a stable `code`**, never by message text. Re-raising the same
  condition updates one row and increments `occurrences` — "the LLM cap was hit
  40 times today" is one problem with a magnitude, not 40 problems.
- **Magnitude is part of the diagnosis.** Show the count and the last
  occurrence, not just the message.
- **Dismissal is not resolution.** The operator can clear the banner, but the
  issue returns when the condition next raises it. A problem the app still has
  must not be permanently hideable.
- **Assert health unconditionally.** `resolve_issue()` is safe to call when no
  such issue exists, so a healthy path never has to check whether it previously
  complained.
- **Diagnostics must never break what they describe.** A failure to fetch or
  record an issue is swallowed; the banner degrades to silent, never to a broken
  page.

Conditions currently wired: LLM daily cap reached, LLM loop suspected, LLM
provider unconfigured, capture run failed or returned nothing, job data older
than `DATA_STALE_AFTER_DAYS`.

### 0.9 A generated document may only assert what the profile supports

The Applying Engine writes CVs and cover letters in the user's name. A fabricated
claim there is the highest-cost failure this system can produce: it is sent to a
real employer, and it collapses in an interview.

**The profile is the only permitted source of facts about the candidate.** Naming
the employer or describing *their* business is fine; asserting that the candidate
has done something is not.

Three layers, because the first two can be talked out of a verdict and the third
cannot:

1. **One assembler.** `app/services/profile_context.py` builds both what the
   writer may draw on and what a claim is checked against. They must come from
   one place: when the writer's view was narrower, a grounding check built on it
   flagged *true* statements — "fluent in German" is genuine (German is a
   `language` skill) but the writer's view never passed languages.
2. **The critic gets the master data.** `_audit_content()` asked the model to
   "list any claims not in the Master Data" and was never given the Master Data.
   The check was structurally impossible and silently approved everything.
3. **A deterministic backstop.** `app/services/claim_grounding.py` needs no model
   and cannot be persuaded. It caught GDPR, EFTA, "Guest Experience Technology"
   and an invented acronym expansion on a real letter, for free.

**Enforce in code, never in the prompt.** `hallucination_check` existed only
inside the prompt text and was never read; the pipeline trusted `is_approved` —
the model's verdict on its own output. Both are now enforced in Python.

**Calibrate, or the gate gets switched off.** Only *falsifiable* claims block:
named regulations, standards and certifications, and acronyms expanded into
something unsupported. A general ungrounded acronym (GRC, NPV, IRR) is advisory —
it usually means the profile is thinner than the CV. The first version made every
ungrounded acronym blocking and produced 11 findings on a broadly accurate
letter; a gate that blocks everything protects nothing.

**Never silently ship a flagged document.** If claims survive refinement, the
application is saved with status `needs_review` and `grounding_flags` naming
them. Failing outright leaves the user with nothing; saving silently hands them
invented experience.

### 0.10 A profile change must reach the user's matches

Nothing in the profile path is cached — `build_master_context()` and
`ProfileGovernanceService` read the database on every call. The failure was that
nothing *ran*: alignment happened only on two manual buttons, the post-crawl
worker, and the weekly capture. A user could change their target title, see an
identical My Matches ranked against the old profile, and get no indication
anything needed clicking — for up to seven days.

Every profile mutation now calls `profile_change.request_realign()`, which:

- **marks matches stale first**, synchronously, so a launch failure degrades to
  "the banner tells you to click Target Scoring", never to "your matches are
  silently wrong";
- **launches a debounced background re-align** that refuses to run beside a crawl
  or another alignment, because they write the same `JobMatch` rows;
- **clears the mark only when a re-align completes.**

The re-align must never break the edit. The user asked to change their profile,
not to re-rank jobs, so a scheduling failure is logged and swallowed.

### 0.11 Private bytes need a route, not a mount

One line — `app.mount("/uploads", StaticFiles(directory="uploads"))` — made every
user's CV, certificate, photo and generated application PDF downloadable by
anyone who could reach the port. No token, no session. Measured before the fix:
an unauthenticated `GET` returned a 233,924-byte `.docx` with HTTP 200, and 319
tailored CVs and cover letters sat under predictable, date-stamped names.

**A UUID filename is not an access control.** The app published those
filenames — `profile_picture_url`, and the Documents tab built the URL
client-side — so the one thing standing between a stranger and a CV was a string
the app handed out.

Rules:

- **Every byte we store is served by an endpoint that resolves it through the
  database**, so the ownership check and the lookup are the same query:
  `GET /documents/{id}/file`,
  `GET /applications/{id}/materials/{cv|cover_letter}`. A path component never
  addresses a file — `which` selects a *column*.
- **An upload's extension is a claim; its first bytes are the evidence.**
  `app/services/upload_validation.py` holds one table answering both halves of
  one question (§0.5): what may be stored, and what it is served as. A `.pdf`
  that does not start `%PDF-` is refused rather than stored and later served as
  `application/pdf`.
- **Never echo back a caller-supplied MIME type.** `UploadFile.content_type`
  and `UserDocument.mime_type` both originate with the uploader. Serving a
  `.png` as `text/html` from our own origin is how the bearer token in
  `localStorage` leaves the building.
- **Anything not provably inert is `attachment`, with `nosniff`.** Only PDF and
  raster images render in place.
- **Sanitise the filename at the boundary.** `original_filename` is rendered
  into the frontend with `innerHTML`; cleaning it on the way in makes every
  present and future reader safe without having to find them all.
- **The guard sits in the storage layer too.** `save_document` is reachable from
  scripts, and a stored `.html` is a live payload however it arrived (§0.3).
- `<img>` and `<iframe>` cannot send a bearer token. They carry
  `data-auth-src`, and a MutationObserver in `app.js` swaps in a blob URL — so
  no caller has to remember to call a hydrator.

### 0.12 Nothing may require a human at the server

`headless=False` was hardcoded in the apply agent, so every automated
application opened a Chromium window **on the server's desktop**. One argument,
and the app could never have more than one user — there is no desktop on a
hosted instance to open it on.

The deeper error is the one worth remembering: the agent's own error text said
*"check the browser window"*, and that was already impossible **locally**. The
browser context is torn down before the user is asked anything, so the window
they were told to check had closed. A feature can be broken for everybody and
still look like it works, if the person testing it knows what it meant to do.

Rules:

- **Headless is the default and the only supported mode.** `AUTO_APPLY_HEADLESS=false`
  exists to watch a run while debugging a portal. Nothing in the product may
  depend on a human being able to see that window.
- **A mistyped flag never opens one.** Only the explicit off-switches turn
  headless off; anything else stays headless and logs a warning. It also must
  not raise at import — a debug flag may not take the server down.
- **Replace the window with evidence, captured before teardown.** A screenshot
  and the page's visible form fields, recorded while the page still exists.
  After `context.close()` there is nothing left to photograph.
- **Evidence is private.** It is a picture of a page the user was signing into,
  served only through an authenticated, owner-scoped route (§0.11). The status
  response says `has_screenshot`, never a path.
- **A diagnostic may not break what it describes** (§0.8). Every capture step
  is best-effort; a page that has navigated away costs us the screenshot, not
  the user's ability to answer.
- **Stale evidence is worse than none**, because it is believed. The previous
  run's screenshot is cleared before a new run starts.
- **Put the branch where a test can reach it.** The decision "does this result
  need evidence?" lives in `_attach_evidence`, not inline in the browser
  session — inline, a mutation that disabled it left the whole suite green.

### 0.13 A form answer is a claim — only the profile may make it

§0.9 guarded the CV and cover letter and left the application *form* open. The
form is where the false claims actually shipped. Measured on the 2026-11-26..28
runs, all on applications that reached real employers: nationality submitted as
**British Indian Ocean Territory** (substring "india" ⊂ "indian"), a country as
**AFGHANISTAN** 13 times, a language level as **A1 – beginner**, a canton as
**Aargau**, gender as **Female** (`'female'.includes('male')`), a protected-veteran
declaration on a US EEO form, and an Indian national's nationality answered
**Swiss**. Every one came from one of two patterns: *click the first option when
nothing matches*, and *a fixed preference list applied without reading the
question*. Hardcoded fallbacks also carried one user's date of birth, nationality
and permit, which any other user would have submitted as their own.

Rules, in `app/services/portal_answers.py`:

- **`targets_for_question()` is the only source of an answer**, and it reads
  only the profile and the user's saved portal defaults. An unrecognised question
  or a missing fact returns `None` — the field is left for the LLM step (which
  sees the whole profile) or the user.
- **`choose_option()` never picks an option for being first.** Exact, then alias,
  then whole-token; ambiguous means nothing. Country aliases are exact-only,
  because nationality adjectives occur inside other countries' names.
- **An empty required field is the correct failure.** It produces a validation
  message and an intervention naming it. A wrong value is submitted silently.
- **Personal facts are never defaulted** — not gender, salutation, nationality,
  date of birth or permit. `tests/test_portal_answers.py` fails on a hardcoded
  DOB or a first-option fallback in the apply engine.
- **A verification mail must name this employer or platform** and must have
  arrived after the agent submitted; password-reset mails are never
  verifications. A Swiss Re run opened a Lonza password-reset link.
- **Passwords never reach the stored log.** A listener on
  `JobApplication.auto_apply_log` masks them on every write.
- **A question with no text is identified by its options.**
  `question_implied_by_options()`: a radio group labelled weiblich / männlich /
  divers *is* the gender question in any language. Stämpfli's form had no
  legend, the guard saw an empty question and never ran, and the model ticked
  "weiblich" while its own reason said "männlich" — **submitted** (2026-11-30).
  When the profile answers the question and the model points at the wrong
  option, the filler ticks the option the profile names; with no profile value it
  ticks nothing.
- **Reading the question label must never switch a guard off.** The label read
  is defensive: a short or failed read leaves what it has; a blank question
  silently disables every personal-fact guard.
- **Education level is a claim on the ISCED 2011 scale.** `isced_level()` maps
  the profile's degrees and the portal's options onto UNESCO's levels (Bachelor
  6, Master/MBA 7, Doctorate 8 …); `education_target_level()` answers a row with
  the level of the degree whose institution that row names, or the only level the
  profile holds — **never a guess across several degrees**, because overstating a
  degree is as false as understating it. EY #34 went out with three rows of "High
  School Diploma/GED" for a Bachelor of Engineering and an MBA: the apply data
  carried no education at all. It now carries `education`.

### 0.14 Know the portal: platform, tenant, playbook

Automated applying succeeds when the account is created correctly the **first
time** and the application is then submitted without a human. Most target
employers run SAP SuccessFactors or Workday, whose account screens are identical
on every tenant — so they are driven by a structured playbook, not rediscovered
by the LLM on every page.

1. **Resolve the target before any browser.** `app/services/application_target.py`:
   a consolidator (jobs.ch, job-room.ch, recruiters) is a *listing*. job-room and
   jobs.ch resolve via their APIs; any other listing via its outbound link to a
   known ATS. No link → stop with `[consolidator_unresolved]`; a listing page is
   never filled as if it were an application form. **One entry point:**
   `AutoApplyAgent._resolve_target()` serves both the apply run and the
   Prepare-time portal probe. The probe once had its own path and drove
   job-room's login page until the loop guard refused.
2. **Identify platform + tenant.** `app/services/ats_identity.py`: host rules,
   then page fingerprints for career sites on the employer's own domain
   (careers.ey.com is SuccessFactors tenant `EYHRISPRD1`). Host-only detection
   had labelled every SuccessFactors employer GENERIC.
3. **An account is per tenant.** `AutoApplyAccount.ats_platform/ats_tenant` are
   its identity; lookup is by tenant first, company label only as fallback.
4. **Playbooks** (`agents/apply_engine/playbooks/`): sign in with the saved
   account, or create it; a rejected password or an "account already exists" is
   recovered automatically through the portal's own reset e-mail; the new
   password is stored **only after signing in with it**. CAPTCHA stops (never
   bypassed). At most 3 passes over account screens per run.
5. **Honeypots are never filled** (Workday `beecatcher`), by playbooks or the
   generic filler.
6. **Every step is measured.** `PortalEvent` rows; `GET /auto-apply/portal-metrics`
   reports first-time account success, sign-in success, resets and submissions
   per platform, with the top failures. A platform below target shows up there.

7. **An account's Auto-Apply Mode is derived from evidence, never typed.**
   `app/services/portal_account_mode.py` computes `full_auto` /
   `auto_unconfirmed` / `not_proven` server-side from `PortalEvent` rows,
   submitted applications and employer e-mail evidence ("Confirmed by email: …"
   in `intervention_message`). A label written by hand or by an agent's notes is
   a claim; the mode shown in the UI must be reproducible from the database.
8. **A submission is recognised in the posting's language.**
   `orchestrator.SUBMISSION_CONFIRMED_PHRASES` is the one table (EN/DE formal and
   informal/FR/IT), read over the **whole** body — a confirmation is often a
   toast at the end of the DOM, over the still-visible form. Two drifted copies
   (English plus one formal German phrase) recorded Stämpfli's submitted
   application as needing attention.
9. **A listing site serves one ad under a path per language.** jobs.ch is
   `/vacancies/`, `/stellenangebote/`, `/offres-emplois/` …
   (`consolidator_resolver._JOBS_CH_DETAIL_SEGMENTS`); only the English path was
   parsed, so a German link handed over by job-room never resolved.
10. **The probe uses the orchestrator's per-run state.** `ApplyOrchestrator`
    initialises it in `__init__` (`_reset_run_state()`); the probe calls
    `_handle_auth()` without `run()` and crashed on EY.

Platforms without a playbook use the generic orchestrator path. Add a platform
by adding its identity rules and a playbook — never a `"x" in page.url` branch.

### 0.15 No user's data lives in code — the profile is the only source

**This is an architecture rule, not a style rule.** The app is multi-user
(§0.1); anything about one person written into code becomes every other user's
default, silently. Measured on 2026-11-30, all of these had shipped:

| Where | What was hardcoded |
|---|---|
| `job_preparation_agent.py` | DOB, phone, street address, LinkedIn URL, nationality "India", marital status "Married", "Swiss C-Permit" as fallbacks |
| writer prompt | "cite CHF 120M synergies / CHF 70M savings", "DACH market expertise", "deal origination" for every letter |
| `profile_context.py` | one user's full competency matrix (ISO 27001, NIS2, DORA, FINMA, SAP …) for any profile without one — **and the same function feeds the grounding corpus, so those claims were also approved by the §0.9 check** |
| `profile_governance.py` / finder | target "IT Director", industry "IT Management", sector "Technology", always "Digital Transformation", exact-title keywords "Head of IT" / "Director IT", skills "IT Strategy …" |
| LinkedIn search | "IT Director" / "Head of IT" when the profile had no title |
| headline / social / UI | one user's headline, positioning, e-mail address as defaults |

Rules:

- **Missing means empty.** A fact the profile does not hold is `""`/`None`/`[]`
  and the template hides the row (`cv_template_modern.html` wraps every
  personal and contact row in `{% if %}`). Never another person's value, never a
  "typical" value.
- **No user-specific literals in product code** — names, e-mails, phone numbers,
  addresses, birth dates, URLs, employers, figures, headlines, career angles.
  Examples inside prompts must be generic too (no real name in a sign-off
  example). Tests may use fixtures; product code may not.
- **A sparse profile degrades loudly.** No target title → LinkedIn searches
  nothing and raises `linkedin_no_target_title` on the banner (§0.8); it never
  searches somebody else's titles.
- **Domain vocabulary is data, not a default.** Synonym families
  (`TITLE_SYNONYMS`) may exist for any field, but they are *looked up* from the
  user's own titles, never *substituted* for them.
- **Questionnaire defaults are policies, never facts.** One table,
  `app/services/portal_defaults.py`, read by the settings API and the apply agent.
  Two copies had defaulted every user to Swiss work authorisation, "Permit C",
  a two-month notice period and one user's salary range; the HTML and JS also
  pre-filled those values. Every personal answer is blank until the user saves it.
- **One fact, one owner — gender and salutation live on the profile.** The
  questionnaire reads and writes `UserProfile.gender/.salutation`; it used to keep
  a second, empty copy, so the user's choice "did not save" while the agent read
  the profile (2026-12-01).
- **A stored secret is shown only to its owner, on request, with consent.**
  `AutoApplySettingsResponse` has no field that could carry a password (it used
  to return both decrypted on every page load). The owner keeps their passwords
  here and asked to see them, so the eye icon calls
  `GET /auto-apply/settings/password/{linkedin|email}` — authenticated,
  owner-scoped, `Cache-Control: no-store` — and only after a recorded consent
  (`auto_apply_credentials.password_reveal_consent_at`, given once in a prompt or
  the settings switch, withdrawable). Portal account passwords follow the same
  consent in `GET /auto-apply/accounts`.
- **Every stored password is encrypted at rest.** `auto_apply_accounts.password`
  was plaintext; it is now `EncryptedText` (`app/utils/security.py`), written
  Fernet-encrypted and read back as plaintext, so no reader changed. Backfill:
  `scripts/encrypt_portal_passwords.py` (dry run; `--apply` backs up first).
- **A password is verified the moment it is stored.** A new LinkedIn password
  starts a background sign-in check (`POST /linkedin/verify-login`, state
  `checking`), and the panel polls `/linkedin/status` and shows the verdict
  inline in about 20–30 s; a new e-mail password is tested over IMAP during the
  save and the result returned in `email_status`. The banner is for faults that
  need someone (`email_login`, `linkedin_session`), not for routine confirmation.
  A save that changed nothing says so (`linkedin_status: unchanged_rejected`)
  rather than claiming a sign-in started.
- **LinkedIn credentials change only through `save_credentials`.** The settings
  endpoint wrote the session row directly, leaving a "password rejected" state, so
  a corrected password was never tried. A real change now sets
  `credentials_changed` and triggers a fetch immediately.
- **The target field may hold a whole headline.** `profile_governance.target_titles()`
  is the only reader: it keeps segments that state a level or a role noun and
  drops tags ("Swiss C-Permit", "ServiceNow & SAP S/4HANA"), which had become
  discipline words in matching.
- Guards: `tests/test_document_consistency.py::test_the_generator_carries_no_users_personal_facts`,
  `tests/test_profile_driven_matching.py` (governance, matrix, grounding corpus).

### 0.16 A generated document answers THIS posting

The candidate's strongest story is not the employer's question. Reviewed on
2026-11-30: letters to EY (Tax Consultant – Graduate; People Consulting) and to
Brack.Alltron (Head of Engineering Market Insights), all **submitted**, named the
candidate's own headline "Head of IT & Digital Transformation" as the role
applied for; Brack's letter described a retailer in banking terms
("Change-the-Bank") and repeated one achievement twice.

Rules (`agents/job_preparation_agent.py`):

1. **The posting decides the lead.** `_lead_directive(job_title, top_skills)`
   tells the writer to lead with experience that answers the posting's own top
   requirements, and to *omit* a requirement the profile has no evidence for
   rather than reframe unrelated experience to fit it. It replaced a three-way
   persona switch (regulated IT ops / commercial dealmaker / AI architect) — one
   user's career angles chosen by keyword counts. **Never reintroduce a fixed
   persona list.**
2. **Write at the target role's level**, from `calibrate_seniority_tier()` —
   not "executive / C-level" for every job. A graduate role does not get a
   board-level CV.
3. **Name the role exactly as posted.** Never the candidate's headline or
   desired title.
4. **Describe the employer only from its posting and company profile.** No
   transplanted industry vocabulary.
5. **Figures only as the profile states them**; no estimated or "illustrative"
   numbers; no mandated metric in every bullet (that invites invention).
6. **Distinct achievements** — the same one never appears twice.
7. **Enforce in code** (§0.9): `claim_grounding.check_letter_consistency()` makes a
   wrong role named (`wrong_role`) and a repeated achievement (`duplicate`) hard
   findings — refined, then `needs_review` if they survive. Thresholds were
   calibrated on every stored letter: duplicate = token overlap ≥ 0.45 (the only
   pair above 0.35 was the real Brack duplicate at 0.48).
8. **Everything around the letter speaks the letter's language.**
   `app/services/text_language.py` (deterministic, model-free) holds
   salutations, labels ("An: / Bewerbung als / Freundliche Grüsse") and month
   names as data. The **letter body** is the authority on its language
   (`align_salutation`), not the posting — Stämpfli's stored posting was a
   305-character snippet and its German letter opened "Dear Hiring Manager,".
   A named contact gets a gender-neutral greeting (§0.13). The labels are decided
   once, in `pdf_service.create_cl_pdf`, where both render paths meet.
9. **The grounding gate knows one instrument under several names.**
   `claim_grounding.CREDENTIAL_EQUIVALENTS` (GDPR = DSGVO = RGPD …) is strict
   equivalence only — Switzerland's revDSG is a different law and is not listed.
   Without it, German letters citing the candidate's real GDPR work as "DSGVO"
   were held as ungrounded.
10. **No "N/A" on a CV.** A missing field is omitted from the markdown CV as
    from the PDF (§0.15).

### 0.17 One seniority scale — the standard tiers

Seniority is the **L1–L4 tier model**: LinkedIn's experience levels mapped by
`job_refinement.LEVEL_TO_TIER` (Associate → L1, Mid-Senior → L2, Director → L3,
Executive → L4), labelled by `TIER_LABELS`, mirrored in the UI's tier glossary.
Do not confuse it with the **skills ontology** (`app/services/ontology.py`):
pillar → capability → skill, anchored to ESCO / ISCO-08 / Lightcast / O*NET.
Both say "level"; they measure different things, and neither may be re-derived
somewhere else.

- **One title rule.** `job_refinement.title_seniority_level(title)` is the only
  title → level function; `title_seniority_rank()` is that level's tier ordinal
  (1–4). Calibration, Stage-1 metadata, alignment scoring, eligibility,
  governance (LinkedIn `f_E`) and document generation all read it. There were
  three disagreeing copies; one treated any of manager/lead/officer as equal to
  director. **Never add a second scale or a local token list.**
- **Title only** (§5 invariant 5); `None` when the title states no level — an
  unknown level never excludes (§5 invariant 2).
- Rule order: Executive → Director → entry words (junior, intern, graduate,
  trainee, Praktikum, Werkstudent, Absolvent, Berufseinsteiger, stagiaire …) →
  Mid-Senior (manager, lead, senior, principal …) → plain "Associate".
  Multilingual: "Leiter/Leitung" is head-of-unit (L3) in every field, not only IT.
- **Guards from the catalogue:** an assistant *to* an executive is not one
  ("Executive Assistant to CFO", "Assistenz des CEO" → no executive level); a
  deputy caps at Director ("Stv. Geschäftsführer:in", "Stv. CIO").
- **Matching:** a full role match needs the target's tier or one above; one tier
  below is the discipline-only band; **two or more tiers below is ineligible**
  ("Seniority mismatch") — the rule that would have stopped EY "Tax Consultant
  (Graduate)" reaching a director's queue.
- **A target title's function words are not a discipline.** "Head **of** IT"
  made "of" a discipline token, so every "Head of <anything>" scored as the right
  field and level (supplier innovation, logistics, compliance at 98).
  `TITLE_FUNCTION_WORDS` (multilingual) are dropped before matching.
- **Titles are text.** `clean_job_title()` strips markup and entities at ingest
  for every source — job-room embeds its search highlighting
  (`<em>Head</em> Global <em>IT</em>`), 1,597 rows were stored that way, and a
  title flows into the CV, the letter and the role-name check. Backfill:
  `scripts/clean_job_titles.py`.
- **Measure before you change it.** Any edit to these rules is diffed old-vs-new
  over the whole catalogue (tier transitions with examples) before it ships. The
  consolidation moved 732 of 15,024 jobs (95.1% unchanged) and surfaced the
  assistant/deputy defects that tests had not.

### 0.18 A status means one thing

| Status | Meaning | Set by |
|---|---|---|
| `rejected` | an **employer** turned the candidate down | only an employer rejection e-mail (`inbox_watcher`), and only from a pre-submission or `applied` state |
| `closed` | the **job** closed before anything was submitted | `application_status.mark_job_closed()` — batch liveness, withdrawn job-room / expired jobs.ch ads, Prepare-time liveness |
| `applied` / `interviewing` / `offered` | submitted | evidence (confirmation, e-mail) |

- `SUBMITTED_STATUSES` and `RUNNABLE_STATUSES` live in
  `app/services/application_status.py`; nothing else defines them.
  `mark_job_closed()` never touches a submitted application.
- **Run Auto is offered only for runnable statuses**; `/applications/{id}/apply`
  returns 409 for submitted, rejected and closed.
- **Prepare checks liveness first** and spends no model call on a dead posting.
- The UI says "REJECTED BY EMPLOYER" / "JOB CLOSED · Not applied", never a bare
  word the user has to interpret. Nine applications once showed REJECTED with a
  Run Auto button although none had been submitted.
- Backfill of old rows: `scripts/reclassify_closed_applications.py` (dry run;
  `--apply` backs up first); a real employer rejection is never reclassified.

---

## 1. Overview

**Career Revolution** is an end-to-end, AI-powered career portal and job search automation platform. It turns static career artifacts (resumes, certificates, cover letters) into an active, intelligent career management system. 

### Core Value Proposition
- **Automatic Master Profile Building**: Upload your CVs and certificates; AI parses, normalizes, and consolidates your skills, work history, and education.
- **Precision Job Discovery**: Scrapes 450+ company career pages and portals, scoring relevance directly against your master profile.
- **1-Click / Automated Applications**: Tailors bespoke CVs and cover letters per job posting and automates browser applications (LinkedIn Easy Apply, Workday, Greenhouse, Lever, SmartRecruiters).
- **Human-in-the-Loop Intervention**: Gracefully pauses for CAPTCHAs, 2FA, or custom user prompts, resuming seamlessly upon answer submission.

---

## 2. Key UI Tabs & Feature Breakdown

The user interface consists of **7 primary tabs** in the navigation bar:

```
┌─────────────┬───────────┬────────────┬─────────────────┬─────────────┬──────────┬──────────────────┐
│  Dashboard  │ Documents │ Job Finder │ Applying Engine │ Job Sources │ LinkedIn │ Social Visibility│
└─────────────┴───────────┴────────────┴─────────────────┴─────────────┴──────────┴──────────────────┘
```

---

### 🟢 Tab 1: Dashboard (`#tab-dashboard`)
The central command hub summarizing profile status, quick controls, preferences, and auto-apply credentials.

* **System Issue Banner** (`#systemIssueBanner`, above the tab content): the app's
  only channel for "something is wrong" — LLM budget exhausted, capture run
  failed, job data stale, LinkedIn session invalid. Polled every 60s from
  `GET /system/issues`, sorted most-severe-first, dismissible per issue but
  re-raised while the condition holds. See §0.8.

* **Master Career Profile (CV Summary)**: Displays consolidated skills, experience bullet points, education history, contact info, and extracted LinkedIn links.
* **Profile Completion Bar**: Displays calculated completeness score (0–100%) with alerts highlighting missing attributes (e.g., target salary, location).
* **Summary Metric Cards**:
  - **Documents**: Total uploaded & processed files.
  - **Skills**: Total distinct skills parsed across documents.
  - **Profile Completion**: % profile score.
  - **Job Matches**: Count of indexed jobs matching profile criteria.
* **Job Preferences Panel**:
  - Target Role / Job Title (e.g. *Senior Product Owner*, *Software Engineer*)
  - Target Location (e.g. *Basel, Switzerland*)
  - Job Types (*Permanent*, *Contract / Freelance*)
  - Work Modes (*On-site*, *Hybrid*, *Remote*)
  - Experience Level (*Entry*, *Associate*, *Mid-Senior*, *Director*, *Executive*)
  - Monthly Salary Expectation (in CHF/USD)
* **Auto-Application Credentials Settings**:
  - **AI Provider**: fixed, not selectable — **DeepSeek** for all text work,
    **Gemini** for vision only (§0.6). The legacy Gemini/Claude toggle was removed
    on 2026-12-01; the panel states the routing instead.
  - **LLM budget today**: calls used and refused per provider against the
    200/day cap, from `GET /system/issues`.
  - **LinkedIn Credentials**: Encrypted storage of LinkedIn login credentials for Easy Apply.
  - **Application Email Credentials**: Storage for email accounts created during portal registrations.
  - **Created Portal Accounts**: Audit log of external job portal accounts registered by the agent.

---

### 📄 Tab 2: Documents (`#tab-documents`)
Document repository and AI processing manager.

* **Multi-Format Upload**: Drag-and-drop or file selector supporting PDF, DOCX, TXT, and PNG/JPG.
* **Batch Upload**: Process multiple resumes and certificates simultaneously.
* **Background AI Analysis**: Automatic extraction of:
  - Technical & soft skills (categorized by proficiency and confidence level).
  - Experience history (companies, roles, dates, achievement bullets).
  - Education & Certifications (institutions, degrees, issue dates).
  - Contact information & embedded URLs (LinkedIn, GitHub).
* **Document Management**: View status (`pending`, `processing`, `completed`, `failed`), inspect raw extracted JSON, or delete documents.

---

### 🔍 Tab 3: Job Finder (`#tab-jobs`)
Precision job search, filtering, and multi-factor relevance scoring.

* **Search & Filters**:
  - Keyword / Title search
  - Region filter (e.g., *Basel / Kaiseraugst*, *Zürich*, *Geneva*, *Remote*)
  - Job Type, Work Mode, Experience Level, and Recency filter (*Last 24h*, *3d*, *7d*, *14d*).
* **Views**:
  - **My Matches**: Jobs that passed the eligibility gate (Stage 2), ordered by relevance score (Stage 3).
  - **Market Discovery**: Full catalog of indexed jobs, unfiltered by profile.
* **Action Controls** — see §5 for the stage model:
  - **`Refresh Jobs`**: Stage 1 (ingest from all sources) then Stages 2–3 (align + rank).
  - **`Target Scoring`**: Re-runs Stages 2–3 only, against the current profile. No crawling.
  - **`Analyze Alignment (AI Deep Check)`**: Fetches and **persists** the real posting text for
    top candidates, re-ranks from it, then runs LLM gap analysis. This is the only path that
    currently enriches descriptions — see the known gaps in §5.
  - **`Apply`**: Transfers job posting directly to the **Applying Engine**.
* **Filter semantics**: Job Type / Work Mode / Experience Level are *inferred* attributes and are
  frequently unknown. Filters are NULL-tolerant — a job is hidden only when it positively does not
  match, never because it could not be classified.

---

### 🤖 Tab 4: Applying Engine (`#tab-applications`)
Application lifecycle tracker and Playwright browser automation suite.

* **Application Pipeline**: Status tracking table supporting stages:
  `Draft` → `Prepared` → `Applying` → `Applied` → `Interviewing` → `Offered`
* **Manual Add**: Paste any external job URL (e.g., LinkedIn job link) to track and automate manually found positions.
* **Materials Generator**:
  - **Tailored CV**: Dynamically generates a customized CV emphasizing skills required for the target job.
  - **Cover Letter**: Generates a compelling, role-specific cover letter via DeepSeek (§0.6).
* **Browser Automation Execution**:
  - Automated form completion via Playwright stealth browser.
  - Auto-fills candidate info, uploads tailored CV/Cover Letter, and submits application.
* **Human Intervention Handler**:
  - Automatically detects CAPTCHAs, email verification codes, or ambiguous form questions.
  - **The browser is headless** (§0.12), so when the agent stops it captures a
    full-page screenshot plus the page's URL, title and visible form fields
    *before* the context closes, and the intervention modal shows them. The
    user sees what the agent saw, wherever the server is running.
  - Screenshots are served only by `GET /applications/{id}/intervention/screenshot`,
    authenticated and owner-scoped — a picture of a page someone was signing
    into is private data (§0.11).
  - **Aggregator listings are resolved before any browser starts.** A job-room.ch
    ad is a listing, not a form: `app/services/job_room.py` reads its public API
    for the real `applyChannel` and status. A URL is applied at with its ATS
    re-detected; a withdrawn ad is retired with no browser; an e-mail, phone or
    postal channel becomes an intervention naming it.
  - **Auto-apply is a background task** (`auto_apply`), one per user at a time
    across single and batch runs, because they share one Chromium profile. The
    request returns 202 with a task id; the status poller reports the outcome.
    An application is never left `applying`: a crashed worker and a server
    restart both release it with the reason.
  - **Resume** starts a new run with the user's answer. A verification code or
    activation link is used by the email-verification step; a CAPTCHA answer
    cannot be (a fresh browser gets a fresh CAPTCHA), so CAPTCHA-gated portals
    must be finished by hand.

---

### 🔗 Tab 5: Job Sources (`#tab-sources`)
Management of job portals, company career pages, and recruitment feeds.

* **Source Registry**: Catalogs 450+ company portals (Roche, Novartis, UBS, ABB, Logitech, etc.) and job aggregators.
* **Source Role** (`JobSource.source_role`): every source is stored as `employer`
  (the employer's own board — where its applications and logins live) or
  `consolidator` (jobs.ch, job-room.ch, recruiters, LinkedIn — lists other
  employers' jobs, which must be resolved to the employer's portal before
  applying). One classifier, `consolidator_resolver.classify_source_role()`,
  runs on every insert/update via an ORM listener, so no creation path can skip
  it. Host evidence outranks the typed `source_type`; `government_portal` is
  split by host (job-room = consolidator, ETH/Federal Administration = employer).
  No evidence leaves it NULL ("Unclassified"), never a guess. Admins override
  with `PUT /jobs/sources/{id}/role` (`"auto"` hands it back); `GET
  /jobs/sources?role=` filters and rejects an unknown role with 400. Backfill:
  `scripts\classify_source_roles.py` (dry run; `--apply` backs up first).
* **Maturity & Quality Status**: Categorizes sources into `new` (queued for validation) and `qualified` (verified active).
* **Source Management**: Enable/disable individual sources, filter by country (*CH*, *DE*, *Global*).
* **Source Vetting Pipeline**: Trigger visual/browser validation (`/jobs/sources/vet`) to verify structural health and job listing presence.

---

### 💼 Tab 6: LinkedIn Integration (`#tab-linkedin`)
Authenticated LinkedIn job sourcing plus profile optimization.

* **Session**: Fernet-encrypted credentials, cookie-based session (25-day TTL, auto re-login),
  30-minute minimum gap between fetches. Playwright + stealth.
* **Job Fetching** (`POST /linkedin/fetch-jobs`, `/linkedin/search-jobs`):
  Search keywords, seniority codes (`f_E`) and country are all derived from the profile via
  `ProfileGovernanceService` + the country resolver — **nothing is hardcoded to Switzerland**.
  Only LinkedIn `geoId`s verified against live LinkedIn are used (`LINKEDIN_GEO_IDS`);
  everything else falls back to the `location=` parameter, because a wrong geoId silently
  returns another country's jobs.
* **Alignment**: `align_jobs()` runs automatically after every fetch and applies the **same**
  Stage 2 eligibility and Stage 3 ranking as the Job Finder (§5) — the two surfaces must never
  disagree about how well a role fits. `GET /linkedin/jobs` returns best-match-first.
* **URL Detection**: Auto-detects and extracts LinkedIn profile handles from uploaded resumes.
* **Profile Optimization**: Evaluates profile headline, summary, and experience sections; suggests improvements tailored to target roles.
* **Status Monitor**: Displays extraction status, profile completeness, and last sync timestamp.
* **Runs on its own, daily** (`_linkedin_daily_fetch_loop`, decision in the pure
  `linkedin_browser.scheduled_fetch_verdict`). Until 2026-12-01 LinkedIn fetched
  only on a button click; the last fetch was 13 Nov, the one before in August,
  and nothing said so.
* **Silence is a banner.** A session that is not authenticated raises
  `linkedin_session` (set in `_record_session_state`, the one place that records
  state); no successful fetch for `LINKEDIN_STALE_AFTER_DAYS` (3) raises
  `linkedin_stale`. Both clear themselves on recovery.
* **A rejected password is never retried** until the credentials change
  (`credentials_rejected()`, multilingual phrases as data); any other failed
  sign-in waits 24 h. Repeated failed logins are how an account gets locked.
  The agent signs in with stored credentials only; nobody else types them.
* **Saving settings does not invalidate an unchanged session.**
  `save_credentials` compares before resetting, and a real change sets
  `session_state = credentials_changed` — never `is_valid=False` beside an
  "authenticated" state.
* **The session cookie is the evidence of a sign-in**, not the URL: LinkedIn
  renders the feed in place while the address still reads `/login/`, and a
  successful sign-in passes through `/checkpoint/lg/login-submit`. Success =
  the `li_at` cookie (`_has_session_cookie`) or a settled signed-in URL; a
  successful sign-in records `authenticated` immediately.
* **Wait for the outcome, then keep the evidence.** After submit the sign-in
  waits (≤ 20 s) for the page to leave `/login` or show an error, and an
  unrecognised outcome is saved as a screenshot plus the page's message under
  `uploads/<user>/linkedin/` — never the git-tracked `scratch/` folder (§0.11).
* **Capture is tiered, measured and escalated** (`app/services/linkedin_capture.py`).
  LinkedIn changes its markup without notice, so no single method is trusted.
  Each field comes from the first tier that yields it, and the tier is stored per
  job (`linkedin_jobs.capture_provenance`):

  | Tier | Source | Breaks when |
  |---|---|---|
  | 1 `selector` | known class names | LinkedIn renames classes |
  | 2 `structure` | the card's reading order (title, company, location); the card is the largest ancestor holding only one job | the card's text order changes |
  | 3 `slug` | the public URL `…-at-<company>-<id>` | the URL drops the slug |
  | 4 `guest_page` | the public job page, already fetched for liveness | rate-limited (HTTP 429) — tier 4 stops for the run on the first 429 |

  Every fetch measures itself (`CaptureStats`, stored as
  `linkedin_sessions.capture_health`, shown in `GET /linkedin/status`) and
  `assess_capture_health()` escalates — each issue clears on a healthy fetch:

  | Code | Severity | Raised when |
  |---|---|---|
  | `linkedin_capture_failed` | critical | the page showed job links but no card could be read |
  | `linkedin_capture_degraded` | warning | a field is missing on > 20% of cards after every tier |
  | `linkedin_layout_changed` | warning | no card matched the known layout and tier 1 read nothing — running on fallbacks, before they fail too |

  A line is metadata if it *contains* a metadata word anywhere
  (`looks_like_card_metadata`: "Promoted by hirer · …", "12 applicants"), not
  only if it equals one — live, "Promoted by hirer · No response insights
  available yet" was stored as two jobs' location. The selector tier's location
  is checked the same way, and a stored metadata location is replaced on the next
  fetch.
  Fewer than 3 cards are not judged (too noisy). Add a tier by extending
  `resolve_card_fields`; never a one-off `if` in the extractor.
* **A card's company comes from its reading order when selectors fail.** LinkedIn
  changed its card markup in Nov 2026 and every job since stored company
  "Unknown". `company_and_location_from_card_lines()` reads the card's text in
  order (title, company, location, metadata), skipping the repeated title and
  multilingual metadata phrases (`_CARD_META`, whole words — "Chicago" is not
  "ago"). The guest posting page, already fetched for liveness, supplies the
  company too (§0.5). An unread employer is stored empty, never "Unknown", and a
  later fetch fills it on both `linkedin_jobs` and the `JobOpportunity` copy. Cards
  without a readable company are saved to `uploads/<user>/linkedin/cards_without_company.html`
  as evidence for the next markup change.
* **The extractor is JavaScript inside a Python string — test it in a browser.**
  In the non-raw Python string a JavaScript newline must be written `\\n`; a single
  `\n` reached Chromium as a raw line break and broke every fetch with a
  SyntaxError no Python test could see.
  `test_the_card_extractor_runs_in_a_browser_and_reads_the_company` runs it in
  Chromium on a card in the current shape.
* **Known gap**: LinkedIn's guest API rate-limits (HTTP 429) under repeated
  calls, so it cannot be the primary source of company names.

---

### 📡 Tab 7: Social Visibility (`#tab-social`)
Personal branding and professional outreach hub.

* **Content Generation**: Generates industry-focused LinkedIn posts, articles, and video topics to boost candidate authority.
* **Outreach Strategy**: Suggested networking templates for reaching out to hiring managers and recruiters.
* **Activity Analytics**: Tracks content engagement and visibility metrics.

---

## 3. Recommended Workflow & Sequence of Use

To maximize results with Career Revolution, follow this **step-by-step operational sequence**:

```mermaid
flowchart TD
    Step1["1. Account Setup & Credentials"] --> Step2["2. Document Ingestion"]
    Step2 --> Step3["3. Profile & Preferences Audit"]
    Step3 --> Step4["4. Job Discovery & Scoring"]
    Step4 --> Step5["5. Deep Alignment Analysis"]
    Step5 --> Step6["6. Application Preparation"]
    Step6 --> Step7["7. Automated Application & Tracking"]
```

### Step 1: Account Setup & Credentials Setup
1. Log in to [http://localhost:8010](http://localhost:8010) (Credentials: `rajeev.sharma@mail.ch` / `SecurePass123`).
2. Go to **Dashboard** → **Auto-Application Settings**.
3. AI routing is fixed — DeepSeek for text, Gemini for vision. Nothing to choose.
4. Save your **LinkedIn Email/Password** and **Application Email** credentials securely (encrypted via Fernet).

### Step 2: Upload Career Documents
1. Navigate to **Documents** tab.
2. Click **Upload Document** and upload your latest CVs, certificates, and reference letters.
3. Wait ~10–15 seconds for background AI analysis to finish parsing skills, experience, and education.

### Step 3: Review Master Profile & Job Preferences
1. Return to **Dashboard**.
2. Review the **Master Career Profile** card to ensure skills and experience entries were properly parsed.
3. Under **Job Preferences**, set your:
   - Target Job Title (e.g. *Senior Technical Project Manager*)
   - Target Location (e.g. *Basel, Switzerland*)
   - Job Types & Work Modes (e.g. *Permanent*, *Hybrid*)
   - Expected Salary
4. Click **Save Preferences**.

### Step 4: Run Job Discovery & Relevance Scoring
1. Go to **Job Finder** tab.
2. Click **Refresh Jobs** to ingest new postings from all configured sources (Stage 1),
   then align and rank them against your profile (Stages 2–3).
3. Click **Target Scoring** to re-run alignment and ranking only, without crawling —
   use this after changing your profile or preferences.
4. Switch to **My Matches** to see eligible jobs ordered by relevance score.

> If **My Matches** is empty, check the attribute filters before assuming there are no jobs.
> `Market Discovery` shows the unfiltered catalog — if it has rows and `My Matches` does not,
> the cause is the filters or the score floor, not the crawl.

### Step 5: AI Deep Alignment Check (Optional)
1. Select a high-scoring job posting from **Job Finder**.
2. Click **Analyze Alignment (AI Deep Check)**.
3. Review the LLM-generated skill match analysis and tailored advice.

### Step 6: Prepare Application Materials
1. Click **Apply** on the target job in **Job Finder** (or manually paste a job URL in **Applying Engine**).
2. Under **Applying Engine**, locate the draft application and click **Prepare Materials**.
3. Review the auto-generated **Tailored CV** and **Cover Letter**.

### Step 7: Launch Automated Application
1. Click **Submit Application (Auto-Apply)**.
2. The agent launches a background Playwright browser session to complete the application form.
3. If an intervention alert appears (CAPTCHA / verification code), enter the required response in the prompt modal and click **Resume**.
4. Track application progress through `Applied` → `Interviewing` status.

---

## 4. Technical Commands & Operational Notes

### Starting the Server
Run the unified start batch script or python entry point:
```cmd
:: Method 1: Batch script
start_career_revolution.bat

:: Method 2: Direct Python launch
venv\Scripts\python.exe run.py
```
* **Restarting: confirm the old process is gone.** Stopping the launching shell
  can leave the `python.exe run.py` child holding port 8010; the new server then
  fails to bind while `/health` still answers — from the **old** code. After a
  restart, check the listener's PID changed (`netstat -ano | findstr :8010`)
  before claiming the new code is live. Observed 2026-11-30.
* **A watchdog keeps the server up.** `autostart_backend.ps1` (started at logon
  via `start_backend_hidden.vbs`) relaunches `run.py` within 10 s whenever port
  8010 is free, logging to `autostart_server.log`. To restart, stop the listening
  process and let the watchdog relaunch it with the code on disk; a second
  `run.py` started by hand fails to bind while the watchdog's copy answers.
* **job-room runs hourly** (`JOB_ROOM_FAST_LANE_MINUTES`, `app/config.py`, env
  override); it was 30 minutes. The interval is a business choice only — the
  earlier freeze came from running the work on the event loop, not its frequency.
* **job-room capture is complete, incremental and unfiltered.** It is the
  official Swiss *public* portal (SECO/RAV), read through its public API with no
  login. Capture pages newest-first (`JOB_ROOM_PAGE_SIZE` 100) until a page is
  ≥ 90% already in the catalogue, job-room runs out, or `JOB_ROOM_MAX_PAGES`
  (10) — measured: first run 1,000 ads (+839 jobs), the next one page and stop.
  It read one page of 80 and never paged, and filtered by keyword at capture: a
  fixed IT list saw 2,441 of 12,576 weekly ads; the users' titles as phrases saw
  33. Relevance is decided per user by Stages 3–4, never at capture. An explicit
  keyword (a manual search) is still honoured.
* **It is not early access.** Ads reserved for RAV-registered job seekers for 5
  working days (Stellenmeldepflicht, `PUBLISHED_RESTRICTED`) need a RAV-linked
  sign-in (AGOV + 2FA) the app does not use; a non-registered account sees the
  same public ads. Nothing may claim otherwise — the UI badge is "job-room"
  ("official public portal, often first"), set by host (`_is_job_room_host`),
  never by `"rav" in source_name`.
* **Heavy work never runs on the server's event loop.** `app/services/isolated.run_isolated(work)`
  gives `work(db)` its own loop, thread and DB session. The job-room fast lane
  re-aligned every user's matches on the loop 25 s after each start and every
  30 min, and `/health` timed out for the duration (2026-12-01). The fast lane,
  the twice-daily refresh and every LinkedIn browser call go through it;
  `tests/test_event_loop_isolation.py` fails if a loop awaits that work inline.
* **Scripts load `.env` by explicit path.** `load_dotenv()` searches from the
  *script's* directory, not the working directory; a helper run from elsewhere
  silently gets no `SECRET_KEY` and mints tokens the server rejects (401). Use
  `load_dotenv(os.path.join(ROOT, ".env"))`.
* **Frontend & Backend Base URL**: `http://localhost:8010`
* **Swagger API Docs**: `http://localhost:8010/docs`

### Useful Python CLI Scripts
- `venv\Scripts\python.exe run_refresh_jobs.py` — Manual execution of job scraping engine.
- `venv\Scripts\python.exe run_align_jobs.py` — Manual profile-job relevance alignment.
- `venv\Scripts\python.exe check_state.py` — Check job sources maturity and system health.
- `venv\Scripts\python.exe run_document_processing.py` — Re-process all pending user documents.

### Weekly Capture Automation

The 7-day freshness model assumes the catalogue is refreshed weekly. A Windows
Scheduled Task does it, invoking a CLI outside the web process:

```cmd
:: install (default: Monday 06:00) / inspect / remove / run immediately
powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1
powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -Action Status
powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -Action RunNow
powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -Action Remove
powershell -ExecutionPolicy Bypass -File scripts\register_weekly_capture.ps1 -DayOfWeek Sunday -Time 22:00

:: run the capture by hand
venv\Scripts\python.exe scripts\weekly_capture.py
venv\Scripts\python.exe scripts\weekly_capture.py --dry-run
```

Task Scheduler rather than an in-process scheduler: an APScheduler inside FastAPI
dies with the app, and the capture must run whether or not the app is up.

**Exit codes carry the outcome**, because Task Scheduler only surfaces the code:

| Code | Meaning |
|---|---|
| 0 | completed |
| 1 | failed, or every source returned nothing |
| 2 | skipped — another capture run was already in flight |
| 3 | misconfigured — no active sources |

**Only one crawl at a time.** A run registers as a `BackgroundTask`, and refuses
to start if any `weekly_capture` *or* `ingest_jobs` task is pending/running — a
manual Refresh Jobs from the UI blocks the scheduled run and vice versa. Two
concurrent crawls would not merely duplicate work: the second stamps
`last_seen_at` while the first is still deciding which postings are absent, so
the retirement sweep would see a half-stamped catalogue. A run stuck in
"running" for over `STALE_RUN_AFTER` (6h) is reaped, so one crashed process
cannot block the scheduler forever.

Because the run registers as a `BackgroundTask`, it is visible on the Job Finder
tab exactly like a manual run. Logs rotate at `logs/weekly_capture.log`.

**The server must not reap the scheduler's task.** `reap_orphans()` marks tasks
left "running" by a restart as failed, and it excludes
`EXTERNALLY_OWNED_TASK_TYPES`. A server restart says nothing about whether a
separate process is still working: this was observed marking a live capture
"Interrupted by a server restart" while it went on to capture another 400
postings — the row said failed, the banner reported a failure, and the overlap
guard would then have allowed a second concurrent crawl. Any new externally-run
task type must be added to that tuple.

**Never hold the write lock through long work.** A DELETE or flush takes SQLite's
write lock until commit, even when it changes nothing; alignment held it while
scoring 22,000 jobs and the capture started meanwhile died with "database is
locked" (2026-12-03). Compute first, then write and commit in one go.

**SQLite is now shared by two processes** (the server and this CLI), so the
engine sets `journal_mode=WAL`, `busy_timeout=30000` and `synchronous=NORMAL`.
Without those, a capture committing ~1,000 rows while the server reads raises
"database is locked" and the run dies half-finished.

### Monthly Source Validation

The weekly capture answers *"what is published?"*. This answers a different
question — *"are our sources still real?"* — and they decay on different
timescales. Postings turn over weekly; a careers URL changes maybe once a year,
and when it does the source silently produces nothing while still claiming to be
qualified.

```cmd
:: install (default: every 4 weeks, Sunday 05:00) / inspect / remove / run now
powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1
powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Action Status
powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Action RunNow
powershell -ExecutionPolicy Bypass -File scripts\register_source_validation.ps1 -Country UAE

:: by hand
venv\Scripts\python.exe scripts\validate_sources.py
venv\Scripts\python.exe scripts\validate_sources.py --country UAE --dry-run
```

**`qualified` means demonstrated yield, and nothing else.** It used to be set by
a vetting step that asked whether a page *looked* like a job board. Measured on
the live registry, 229 of 231 active sources were marked qualified while **29%**
had produced a job. A label that reports health it does not have is worse than no
label, because it stops anyone looking.

Two gates, in `app/services/source_qualification.py`:

| Gate | Question | Effect |
|---|---|---|
| 1 — Reachability | Does the registered URL still answer? | Diagnosis only |
| 6 — Yield | Did it produce jobs inside `YIELD_WINDOW_DAYS` (35)? | **The only gate that may set `qualified`** |

**Yield is checked first, and outranks the probe.** A portal may refuse a bare
GET from us while the ingestion tier reaches it through an API; evidence of
actual output beats a synthetic probe. It also keeps a monthly sweep cheap —
healthy sources are never probed at all.

**Failures are distinguished, because the fixes differ.** Measured across the
registry: `http_404` 38, `no_yield` 83, `unreachable` 23, `blocked` 14,
`http_error` 5. A 404 needs a corrected URL — the site is usually fine — while a
403 needs different headers and a JS shell needs a browser. Collapsing these into
"broken" sends the fix in the wrong direction, and 404 is the single largest
cause.

**A non-productive source never keeps `qualified`.** The two-strike rule governs
how harsh the demotion is (`unproductive` vs `unreachable`), never whether a
stale label survives. Leaving the label in place on the first strike kept 78 dead
sources labelled healthy and reported 63% instead of 29% — the defect this whole
mechanism exists to remove, reintroduced inside its own fix.

**Demotion is a label, never a deletion.** Nothing here deactivates a source;
turning one off is an operator decision, and an automatic one would silently
shrink coverage.

Registry health is surfaced at `GET /jobs/sources/health` with a remedy per
diagnosis, and the banner raises `sources_degraded` below 50%.

**A second row for one site is a duplicate, not a dead source.** Postings are
deduplicated by URL, so every posting is credited to the first row that reads
it. Audit 2026-12-02: 38 of 131 silent Swiss sources were such rows — job-room
×4, the Federal Administration ×6, Geneva ×4, LHH ×3, Stadt Zürich, Clariant,
Endress+Hauser … `source_qualification.site_key()` names the site (registered
domain; on a shared platform host — Workday, SmartRecruiters, SuccessFactors —
the tenant), and a silent row whose site another row reads productively is
labelled `duplicate` naming that row, never probed and never deactivated (an
admin call). Two productive rows on one domain (Michael Page Basel and IT) are
both kept. Health reports `distinct_sites` and `qualified_pct_of_sites`.

**One HTTP identity.** `app/services/http_identity.browser_headers()` is the only
definition of how the app presents itself; ten modules each kept a User-Agent and
sent no `Accept`. group.schindler.com answered 406 to that and 200 with `Accept`
— 119 Swiss jobs behind a header nobody sent.

#### URL rediscovery — propose, never rewrite

38 of 231 sources returned HTTP 404 while their sites were alive: the path moved,
the source did not die. `app/services/source_rediscovery.py` walks the site root's
navigation and a bounded list of well-known paths, then **proposes** a
replacement.

**Nothing changes `JobSource.url` automatically.** Rediscovery is inference, and
inference applied silently to a shared registry converts a *diagnosable* dead
source into an invisible one — nobody would know which of 459 rows had been
quietly rewritten. A candidate lands in `proposed_url` with its evidence; an
admin accepts or rejects. Accepting keeps the old URL in `validation_notes` so
the edit is reversible, and resets the source to `new` — a corrected address is
not evidence it produces anything, and only yield may set `qualified`.

Candidates are ranked on evidence, in this order of weight: **job links found**
(primary), a listing-shaped path (`/jobsuche/…` beats `/hayscareer`), a country
hint, and a listing signal for pages whose results are JS-rendered. Each proposal
carries a confidence tier from the link count, because a real sweep produced 13
high, 5 medium and 6 low — and one low-confidence proposal was plainly wrong
(a US veterans page offered for a Swiss IT source). The tiers exist so obvious
repairs can be accepted quickly and attention goes where it is needed.

**A repair must not move the source to another country.** Three guards, each
from an observed bad proposal:

| Guard | Effect | The case that motivated it |
|---|---|---|
| Foreign country scope | **suppressed entirely** | A Swiss source was offered the German site (`/de-de/`) |
| Different registered domain | capped at low confidence | `wittigonia.com` → `wittigonia.net` |
| Lost country scope | capped at low confidence | `/en-ch/it-jobs` → `/en/careers/veterans-military`, a US veterans page |

Locale segments are read as `language-COUNTRY`, and the **country** half is what
counts. Reading the language half made `jobcloud.ch/c/de-ch/` look German and
suppressed the best proposal in a whole sweep — 47 job links on a correct Swiss
page. `de-ch` is German-language Switzerland.

Measured: **20 proposals for 44 dead sources — 9 high, 4 medium, 7 low**. The
high tier is unambiguous (ETH Zurich 133 job links, Canton Geneva 70, Jobup 47,
Hays 28) and the low tier carries an explicit warning naming the doubt.

```
POST /jobs/sources/rediscover                    admin, background task
GET  /jobs/sources/proposals                     sorted by confidence
POST /jobs/sources/{id}/proposal/accept          admin
POST /jobs/sources/{id}/proposal/reject          admin
```

### Data Migration Scripts (`scripts/`)
All migration scripts **default to a dry run** and print a before/after diff.
Pass `--apply` to commit; a timestamped `.bak` of the DB is taken automatically.

- `scripts\migrate_source_countries.py` — Canonicalise `JobSource.country` via the country resolver.
- `scripts\backfill_job_metadata.py` — Re-derive `job_type` / `work_mode` / `experience_level` from posting text.
- `scripts\refine_jobs.py` — Stage 1c over the whole catalogue: seniority, workload, city and decision keywords, each with its provenance. Fetches nothing. `--no-assume` writes evidence only.
- `scripts\promote_owner_to_admin.py` — Grant admin to the instance owner (`--revoke ID` to reverse).

---

## 5. Job Finder Pipeline — Architecture

The Job Finder runs as **four distinct stages**. Keeping them separate is a
design requirement, not an implementation detail — collapsing them is what
produced most of the historical defects.

```mermaid
flowchart LR
    S1["Stage 1 - CAPTURE<br/>what is published?<br/>text + date + open?"]
    S2["Stage 2 - SWEEP<br/>what has gone?<br/>retire withdrawn"]
    S3["Stage 3 - ELIGIBILITY<br/>is this a candidate<br/>for this person?"]
    S4["Stage 4 - ALIGNMENT<br/>how well does it fit?<br/>0-100"]
    UI["Display<br/>eligible, ordered by fit"]
    S1 --> S2 --> S3 --> S4 --> UI
```

| Stage | Entry point | Writes | Question it answers |
|---|---|---|---|
| 1 — Capture | `POST /jobs/refresh-async` → `JobFinderAgent.ingest_jobs(country)` | `JobOpportunity` (shared, `user_id=None`) | What is published in this market, in full? |
| 1b — Detail | `JobFinderAgent._capture_posting_details()` → `PostingCaptureService` | `description`, `posted_at`, `date_confidence`, `company`, `job_type`, `work_mode`, `experience_level`, `salary_range`, closure state | What does this posting actually say? |
| 1c — Refine | `JobFinderAgent._capture_posting_details()` → `job_refinement.refine()`; re-runnable via `scripts/refine_jobs.py` | `experience_level`, `employment_type`, `workload_pct`, `city`, `decision_keywords`, `field_provenance` | What does the posting *imply*? |
| 2 — Sweep | `job_retirement.sweep_absent_jobs()` | `absence_strikes`, `is_live`, `closed_reason`, `closed_at` | What has been withdrawn? |
| 3 — Eligibility | `JobFinderAgent._evaluate_eligibility()` | `JobMatch.is_eligible` + `eligibility_reason` | Is this job a candidate at all? |
| 4 — Alignment | `JobFinderAgent._calculate_alignment_score()` | `JobMatch.alignment_score` | How well does it fit this profile? |

Stages 3 and 4 run inside `POST /jobs/align` (and `POST /jobs/score`).
`GET /jobs/search?filter_type=recommended` reads the result: eligible rows above
`ALIGNMENT_SCORE_FLOOR`, ordered by score.

### Alignment means profile fit, and nothing else

The score is called `alignment_score` because that is what it measures. As
`relevance_score` ("relevant to whom?") it accumulated three meanings, and a
stored `0` could mean any of them:

| Was `0` because | Root cause |
|---|---|
| we judged it a poor fit | legitimate — but indistinguishable from the others |
| it is not a candidate at all | `... if eligible else 0` at **five** call sites |
| it was never scored | the 90-day alignment window excluded it forever |

All three are fixed:

- **Eligibility never touches the score.** Every job is scored, eligible or not.
  The verdict lives in `is_eligible` + `eligibility_reason`. Suppressing the
  score added nothing and destroyed information — an ineligible role with a high
  alignment score tells you something about your scorer.
- **`0` is now unreachable.** The scorer floors at `BASE_SCORE`, so a real
  assessment cannot produce 0. Do not add a `return 0` path.
- **`NULL` is the only way to say "not scored"**, and the column is nullable so
  it can.
- **There is no age window.** Alignment scores every `is_live == True` job.
  Freshness belongs to Stage 1 (which records `posted_at`) and Stage 2 (which
  retires withdrawn postings); bounding alignment by age solved nothing and
  stranded 679 rows beyond reach.

`JobOpportunity` carries **no score at all**. It is a market fact shared by every
user, so per-user relevance has no meaning on it.

### Capture reads everything published, not a first page

Measured 2026-12-02 against each portal's own count: **jobs.ch published 40,402
ads in 7 days and capture read one page of 100 (0.25%)**; job-room 12,576 and
capture read 80. A portal API that pages must be paged:
`ingestion_service` reads newest-first until a page is ≥ 90% already in the
catalogue (`catalogue_page_already_known`, one IN query, shared by every paged
source), the portal runs out, or a per-portal cap (`JOBS_CH_MAX_PAGES` 40,
`JOB_ROOM_MAX_PAGES` 10). No keyword filter at capture — relevance is Stages 3–4.

**A paged capture keeps what it read.** `asyncio.wait_for` cancelling a source
discards everything it collected: on 2026-12-01 jobs.ch reached page ~30 when the
60 s per-source limit fired, and the run kept none of it, logging only a timeout
warning. Paged portals stop themselves at `PAGED_SOURCE_BUDGET_S` (stop reason
"time budget") and the run allows them that budget + 30 s.

**Portal APIs are routed by host** (`ingestion_service.portal_api_for`, invariant
18). `"jobs.ch" in url` sent ten other boards — itjobs.ch, ict-jobs.ch,
financejobs.ch, pharmajobs.ch, publicjobs.ch, swissdevjobs.ch, tech-jobs.ch,
zentralschweizjobs.ch, jobs.chmedia.ch — to the jobs.ch API. Their own listings
were never read, and their yield was credited to jobs.ch, so they were labelled
`unproductive`/`unreachable`. The next validation sweep re-judges them on their own output.

Capture records the **listing** a portal publishes, with the text and date its
search API already returns; it makes no per-ad detail call. jobs.ch used to call
its detail API once per ad to find the employer link — thousands of calls at full
volume — which `_resolve_target` already does at apply time through the same API
(§0.14). Verified on 2026-12-02: every live job with full text is aligned for the user.
Some live jobs are outside Switzerland (US and Polish LinkedIn postings seen in a
2026-12-02 sample), and the stored location cannot tell which (PENDING D9).

### Employer career sites are read through their platform

`app/services/career_sites.py`. Measured 2026-12-01: 75 of 106 active Swiss
employer sources had produced no job in 35 days — Swisscom, Roche, Novartis,
Julius Bär, Logitech, Lonza, Geberit — because their listings are rendered from a
platform API that a link scraper never sees. One adapter per **platform** covers
every employer on it, in every country:

| Tier | Platform | How | Seen live |
|---|---|---|---|
| A | Workday | the public CXS JSON the site itself calls (`/wday/cxs/<tenant>/<site>/jobs`), filtered by the site's own country facet | Lonza 213, Roche, Julius Bär 65, Swisscom 52, Accelleron 26 |
| B | SmartRecruiters | public postings API, `country=` | CERN 57 |
| C | SuccessFactors | classic search page (`tr.data-row`, paged) + RSS feed (newest, full text, "(City, CC)" titles); **Career Site Builder** sites have no rows and are read from `POST /services/recruiting/v1/jobs` per locale (`capture_sf_csb`) | Coop 519, EY 116, Nestlé 97, Avolta 88, Schindler 119, ALSO, SIG |
| D | anything else | sitemap + schema.org `JobPosting` (the data employers publish for Google for Jobs) | Phenom sites (Straumann), Novartis, Hilti, Galenica, BKW, City of Zurich 451 |

The platform is found by host, then by the career page's own links (Swisscom's
page links to Workday). Rules, each from a defect seen while building it:

- **A country, never a city.** `country_resolver.country_from_name()` accepts a
  value only if it *is* a country (name, alias, ISO-2, ISO-3). `normalize_country`
  reads "Zurich" as Switzerland, so a city facet would have narrowed a capture to
  one city; "Baden-Wurttemberg" read as Swiss Baden.
- **A named foreign country excludes; only silence is unknown.** Without a
  country facet (Roche, Temenos) each new posting's own country decides. Brazil
  and "CN" are not supported countries, and the first version read them as
  unknown and kept São Paulo and Johannesburg.
- **Examine a page once.** Out-of-market and no-data pages are remembered in
  `career_site_urls` for `CAREER_SITE_RECHECK_DAYS`; in-market ones are in the
  catalogue. Roche (~1,200 jobs worldwide) converges in a few runs and then costs
  only its new postings. Detail fetches run six at a time per source.
- **One job, one URL.** Hilti's sitemap lists every job once per locale (10,231
  URLs); `dedupe_locales` reads each once.
- **A local site may be silent about place.** A site on the market's ccTLD that
  has never shown a foreign job (stadt-zuerich.ch) publishes no structured data;
  its pages count as in market (§5 invariant 2), the page text as the body. A
  title that reads like a listing ("… jobs in …", "Jobs & Stellen") is never a
  posting. Recruiter boards never use this fallback.
- **Nothing found is not a verdict on the source.** If the career-site route
  yields nothing, the link scraper still runs — a wrong registry URL (Syngenta's
  pointed at someone else's SmartRecruiters board) must not stop a source that
  the scraper served.
- **Bounded and self-stopping:** `CAREER_SITE_BUDGET_S` (45 s, inside the 60 s
  per-source limit), `CAREER_SITE_MAX_JOBS`, `CAREER_SITE_MAX_PAGE_FETCHES`; the
  capture returns what it read when the budget ends.

- **Detect on the address that answered.** group.schindler.com redirects to
  job.schindler.com, where the platform lives.
- **A builder location's last segment is its country.** "5047 SX, Tilburg,
  Niederlande" names a country even though "Niederlande" is not in the alias
  table — it excludes; only an empty location is unknown.

**Everything else: the postings are the repeated link shape.** The generic
scraper chose links by keyword ("job", "stellen", "detail") and kept "Update
Language", "Forgot password?" and "Jobs teilen" while dropping Hays' postings,
whose last path segment is "1". `app/services/listing_links.posting_links()`
groups a page's links by URL shape and takes the largest group that carries a
posting identifier (4+ digits, UUID, opaque token); bare title slugs count only
under the listing page's own path. A short number (`?tag=626`, `?region=101`) is a
filter, a constant word after the identifier (`/save_job`) is an action, a
varying one (`/bern`, `/zug`) is data, and editorial sections (`EDITORIAL_SEGMENTS`,
multilingual data) are never listings. A button label takes its card's heading; a
card's title beats its longer description link. The keyword pass stays as a
second opinion behind it, so no source that works today loses a job. Measured on
page 1 of every active source: +425 real postings, −1.

**Recruiter boards** (`source_type = boutique_recruiter`: Randstad, Goldwyn,
Experis, Zühlke …) are read the same way. A posting whose employer is the
recruiter itself stores no company (invariant 6, `is_same_org`); a named client
is kept. The apply side already treats a recruiter's own page as the
application target — recruiter hosts are not on `CONSOLIDATOR_HOSTS`.

### The portal reader: learn a site once, prove it, replay it

`app/services/portal_reader.py` (how) and `app/services/portal_recipes.py` (which
source, when). Portals differ without limit, so nothing is written per employer:

1. **Observe** — open the site in a headless browser, walk at most `MAX_PAGES` (6)
   careers links, record links, frames and the JSON each page loads.
2. **Propose** — every JSON list with a title, an address and two kinds of job
   field; every group of same-shaped links.
3. **Prove** — open sample postings. A list counts only when the postings' own
   pages read as postings. A word in an address is never proof.
4. **Remember** — the cheapest way that works (`json` | `html` | `browser`) in
   `portal_recipes`. Every capture replays it; two empty replays mean learn again.

A source is learned when it has no fresh job with a body, or most of its jobs have
none (`sources_to_learn`; 12 per capture run, after the sweep). No model is called.
By hand: `scripts/learn_portals.py` (dry run; `--apply` backs up first).

| Recipe status | What capture does |
|---|---|
| none | built-in readers (portal API, platform, sitemap, scraper) |
| `working` | replay; built-in readers only when it returns nothing |
| `refuses_automation` | site left alone; an employer's ads come from the market's public portal (jobs.ch, by employer), credited to that portal's row |
| `no_text_published`, `no_listing_found`, `moved_elsewhere`, `unreachable` | built-in readers plus the same fallback |

Rules, each from a defect measured over 110 silent or weak sources:

- **A refusal is respected.** 401/403/406 or a bot check on the source's own host
  ends learning. No proxy around it either: EPFL's page linked to itself through
  translate.goog. 429 means "slow down": tried again after 7 days. The browser
  says it is headless.
- **Never another organisation, country edition or consolidator.**
  `same_organisation()` wants the registered domain, or the name plus a generic
  word (coopjobs.ch, holcimgroup.com) — not a path (instagram.com/coop.jobs), not
  another word (epfl-innovationpark.ch). An employer's page may otherwise lead only
  to a known hiring platform, and never to that platform's advertisement (`utm_`).
- **Read one level down** (`unnest`) **and join split texts.** Prospective keeps
  the address in `links.directlink` and tasks and requirements in separate fields:
  Coop's 2,751 jobs were read as four links.
- **Ask for the list's true size**: a larger page where the request states one,
  rewound to its first page, before comparing lists. The fullest proved list wins.
- **Similar jobs on one posting's page are not the list**; postings are for
  proof, not for walking.
- **A page built by script gets a second, rendered try** (`render_texts`, pierces
  web components, one page at a time per site) when capture finds no body; two
  misses end it for that host, and the text must describe a role. **A page not
  reached in time is not "tried"**: marking it would retire the job unread. A source
  whose recipe says `detail: browser` is rendered even when the plain request fails
  (PSI, K2).
- **On a shared platform only the tenant is the employer.** Four employer sources
  pointed at SmartRecruiters' public directory: 807 jobs of Domino's, Accor and Sixt
  worldwide were live as Syngenta's, Swissquote's, Avaloq's and SGS's.
  `another_boards_postings()` drops a mixed board on every capture;
  `scripts/close_directory_leaks.py` cleans stored ones (dry run by default).
- **A moved source is not read at its new address**, and the frequent run reads a
  learned source whatever its old maturity label says.
- **`JobSource.url` is never rewritten**; `MOVED` is evidence for an operator.
- **A sitemap also reports the known postings it still lists**, or every one of
  them collects absence strikes (City of Zurich: 462 live jobs).

### Storage refuses page furniture, never postings

Audit 2026-12-02: capture read jobs that storage then threw away, silently.
Replaying one run's 9,359 unique candidates:

| Filter | Defect | Discarded per run |
|---|---|---|
| junk words | one list matched as **substrings** of title *and* URL: "karriere" is in nearly every German career-site URL (all of KSBL, Interroll), "home" in every `/de/home/` URL (Federal Administration, Swiss Life), "abo" inside "Laborant/in" and "Collaborateur", "policy"/"dashboard" are real titles | 550 |
| "jobness" | ≥ 5 words or an English noun list, applied to **every** result: "Pflegefachfrau HF 50 - 100% (m/w/d)" fails | 3,737 (1,433 from the jobs.ch API) |

Rules (`job_finder_agent`):

- **`junk_reason()` matches whole tokens.** `JUNK_TITLE_PHRASES` must occur as a
  run of whole words in the title; a URL is junk only when a path segment *is* a
  utility page (`JUNK_URL_SEGMENTS`: login, datenschutz, impressum …). Career words
  are never junk.
- **The jobness heuristic is for scraped links only.** `is_structured_source()`:
  a portal API, a platform reader or JobPosting data delivers postings by
  construction; only `direct_*` results can be menu entries.
- **One word can be a whole title** ("Geschäftsführer:in", "Lagerist:in"): the
  one-word rule, like the jobness heuristic, is for scraped links only. It refused
  437 postings in one run.
- **A posting marker is evidence in any language** (`POSTING_TITLE_MARKERS`, data):
  (m/w/d), (h/f), (all), a workload %, Mitarbeiter:in / Koch*in / Analytiker/-in,
  EFZ, HF, CFC.

### One storage path, whatever the source or the schedule

`app/services/job_store.store_postings()` is the only code that creates a
`JobOpportunity` (a test fails on any other `JobOpportunity(` in product code).
The full crawl, the hourly job-room lane, LinkedIn's catalogue copy and a job the
user adds by hand all call it. Frequency is a scheduling choice; admission,
storage and refinement are not. Measured 2026-12-02 before it existed: the
job-room lane had its own insert loop (no storage gate, no refinement, no detail
capture, "the first active job-room row" — which split job-room's jobs across
rows 82 and 399), LinkedIn kept a third, and **10,900 of 20,952 live jobs had
never been refined**, because refinement ran only after a detail fetch.

- **The gate** is `job_finder_agent.refusal_reason()` — every rule names its
  evidence (invariant 23). `admit_all` skips it only for a job the user added.
- **Refinement** is `job_store.refine_stored()`, run whenever a job gains its
  full text — at storage, or after detail capture. One step, not two.
- **Detail capture** reaches every live job without full text whose capture was
  never tried (`incomplete_job_ids`), whichever path stored it.
- job-room ads are captured from the per-ad API (`job_room.parse_ad` keeps the
  longest description, the publication date and the status) — its page is an SPA
  shell. 4,200 job-room rows held 200-character extracts of an old keyword search.

### A job without its own posting text is not shown or matched

Decided by evidence in the text, not by its length (D7). `app/services/posting_text.py`
gives one verdict, stored in `JobOpportunity.text_defect` by an ORM listener
whenever the text or title changes; every reader uses `has_body()` / `lacks_body()`.

| Verdict | Evidence | Effect |
|---|---|---|
| `missing` | under 120 characters | held |
| `page_shell` | bot check, error page, or short text dominated by one repeated phrase (navigation) | held |
| `garbled` | UTF-8 read as Latin-1 ("fÃ¼r") | held |
| `fragment` | under 400 characters and starts mid-sentence / inside a list, or ends in "…" | held |
| `short_no_role` | under `MIN_DESCRIPTION_CHARS` (300) and nothing about the role | held |
| `no_role` | longer, but no recognised role section or sentence | **matched**; captured once |
| NULL | the posting's body | matched |

Held = captured once, no match, not shown, counted as `awaiting_full_text`,
retired `no_description` after `INCOMPLETE_GRACE_DAYS` (3). `no_role` never holds
a job back: the phrase lists are finite and many of those postings are real.

Why 300 characters was not enough (measured 2026-12-02): 1,554 job-room search
extracts passed it and were never captured; 510 jobs.coop.ch rows were menu text;
20 Robert Walters rows were a bot check. Causes fixed at capture:

- **A highlighted search extract (`<em>`) is a snippet**, never the description.
- **Structured data may be a one-sentence summary** (Swisslinx, Nordwand,
  Experis: 164 characters against 2,491 on the page). `best_body()` takes the page
  text then; complete structured data still wins.
- **One decoder**, `http_identity.response_text()`: without a charset header
  `requests` assumes Latin-1, and all 945 publicjobs.ch postings were garbled.
- **Replacement is by quality, then length** (`job_store.is_better_text`): a garbled
  copy is longer than the clean one, and an error page never replaces a body.
- **New text drops `description_clean`.** Scoring prefers the cleaned copy, so a
  re-captured job would have kept its old fragment's score.

After changing the rules: `scripts/judge_posting_text.py` (dry run; `--apply`), and
`scripts/recapture_jobs.py` to fetch again. Both take a backup first.

Both matching entry points — Refresh's align and the Target Scoring button —
select jobs through one method, `JobFinderAgent._matchable_jobs()`. Target
Scoring kept its own query without the gate and re-created 662 matches on jobs
without text that Refresh had withdrawn.

Required for a job: title, employer, full text, live. **Good to have** — city,
workload, contract type, work mode, salary, date: refined when the text states
them, filterable NULL-tolerantly, never required (invariant 2).

### Open, fresh, and market evidence are three different questions

`app/services/job_retention.py`. Conflating them broke two features:

| Question | Decided by | Effect |
|---|---|---|
| Is the job open? | evidence from its source only (listing, page, API status) | **age never closes a job** |
| Worth applying to now? | age, `FRESH_JOB_DAYS` (30) | My Matches lists fresh jobs first, then by fit; older open jobs stay listed below |
| Market evidence? | open, or closed within `MARKET_CORPUS_DAYS` (365) for a real reason | `job_retention.market_corpus()` — read by market intelligence, the ontology sync and the LinkedIn profile audit |

Measured 2026-12-02: a 60-day age-out closed 1,175 jobs, **638 of which their
source had listed in the last three days**, and every one left market
intelligence, which read only `is_live`. They were reopened. Never close a job
for age, and never point a market feature at `is_live == True` — use
`market_corpus()`. Rows closed as "never a job" (`not_a_posting*`,
`foreign_aggregator_leak`, `no_description`) are not market evidence.

How long rows are kept, run at the end of every capture (`enforce()`):

| Rule | Effect | Setting |
|---|---|---|
| no full text 3 days after capture was tried | retired `no_description` | `INCOMPLETE_GRACE_DAYS` |
| closed > 365 days | **deleted**, with its matches | `CLOSED_JOB_RETENTION_DAYS`, only if `JOB_PURGE_ENABLED` (off) |
| any job with an application | never retired or deleted here | — |

### Role text and employer text are separated (D8)

`job_refinement.section_spans()` / `segment_job_sections()` / `role_text()`.
Zones: **role** — `mission`, `core`, `nice_to_have` (scored); **employer** —
`company` ("About us", "Über uns", "Qui sommes-nous" …) and `offer` (benefits,
contact, how to apply) — never scored. `JobFinderAgent._scoring_text()` returns
`role_text()`, so eligibility and alignment read the role only.

- **Headings are data** (`SECTION_HEADINGS`, EN/DE/FR/IT). Captured text is
  flattened, so a heading is recognised by its surroundings — after a sentence
  end, bullet or markdown; before a colon, bullet or capitalised word — and its
  first letter must be upper case (the same words mid-sentence are not a
  heading). Detection rose from 8% to 44% of postings.
- **Untitled text is classified by sentence**: employer sentences ("X ist ein
  Agrarunternehmen", "we offer", "5 Wochen Ferien") leave; a sentence about the
  role ("you will", "Sie verfügen über", "erforderlich") or naming the job's own
  title stays.
- **Three guards, each from an observed defect:** an employer section ends at
  the first role sentence (IKEA's "Company description" swallowed 5,144 of 5,146
  characters); employer text never takes more than half a posting (past that the
  headings are misread, so only sentence-level employer text goes); escaped
  markdown (`\*\*Why join us?\*\*`) is normalised by same-length substitution
  so offsets stay exact.
- **Measured over 20,203 jobs before shipping:** 6.1% of characters are employer
  text; 19,247 scores unchanged, 901 lower (their points came from benefits,
  company self-description, e.g. "training on Microsoft and Fortinet", or an
  address in the contact block), 55 higher, no eligibility changes; 68 jobs left
  My Matches, 5 entered.
- **Location is not re-added from the job's fields** (PENDING D9): for a
  country-level target every job in a per-country catalogue qualifies, and doing
  so lifted 14,273 scores and put 934 unrelated roles into My Matches.

### Capture is not enrichment

Stage 1 records **what is published**, which includes the body text, the real
publication date, and whether applications are still open. All three come from
**one** fetch per posting (§0.5).

This was previously wrong in a way that invalidated the whole ranking.
`SearchResult` had no field able to carry a description, so `ingest_jobs` stored
the search *snippet* instead. Measured on a real 1,528-job database:

- 93% of jobs had under 200 characters of "description"
- 96% had no `posted_at`
- jobs **with** real text averaged 64.0; jobs **without** averaged 12.1

With a visibility floor of 50, that meant the score was reporting our own fetch
coverage rather than anyone's job fit. Fixing capture moved description coverage
from 8% to 77% and "My Matches" from 85 to 447.

**Alignment means profile fit and nothing else.** It is not a measure of data
quality, not a proxy for freshness, and not an eligibility gate.

### Inferred attributes are re-derived from the body, and only ever filled in

`_detect_job_metadata()` runs during Stage 1, when all we hold is a listing
teaser — and a teaser almost never says whether a role is hybrid or permanent.
The real body arrives in Stage 1b minutes later, and for a long time nothing
re-read it. Measured: 85% of live jobs carried a real posting body while
`work_mode` was populated on **2.7%** of them and `job_type` on 5.1%. We had
already paid to fetch the answer and discarded it (§0.5).

Capture now re-derives those attributes, plus `salary_range` via
`app/services/job_structure.py`, from the text it just fetched — one fetch, every
field it supports.

**Fill-only, never overwrite.** A value already set came from evidence too, and
a body that happens not to repeat it is not evidence against it (§5 invariant 2).
`scripts/backfill_job_metadata.py` follows the same rule; it is no longer allowed
to clear a value, only to fill a NULL.

**Pay extraction is deterministic and model-free.** A salary line is a number
next to a currency, not a judgement, and paying a model to read one is the waste
§0.6 exists to prevent. It is also guarded hard in both directions, because a
*wrong* salary is worse than none — the user filters on it and never sees what it
hid. A figure counts as pay only with an explicit currency **and** a salary word
nearby, and not when a disqualifier is in range: headcount, revenue, a founding
year, a referral bounty. Non-annual units are labelled (`/ month`, `/ day`), since
a monthly 2,200 in the same column as an annual 120,000 is not comparable.

`skills_required` is deliberately left empty. Deciding that "led the Azure
migration" evidences Azure is a semantic judgement, and a hand-written vocabulary
would bake in exactly the brittleness the semantic-matching work exists to remove.
The Inspect view says so per job rather than showing a blank that could mean
either thing.

### The posting is not the page it arrived on

Capture stores whatever readable text a page yields, which on many sites means
the cookie banner, the navigation, the footer and a "similar jobs" sidebar. The
catalogue's most common decision keywords were `provider, discovered, cookie,
switzerland, opens, consent, analytics, google, linkedin` — page furniture,
ranked above anything about the roles.

It is not inert. The sidebar donated another job's Pensum and contract type, and
the same sidebar had three unrelated postings sharing one salary figure. Cleaning
*reduced* `city` from 992 to 928 and `workload_pct` from 1,125 to 1,089 — those
were false, recorded as `observed` because a sidebar states things as
confidently as a posting does.

**Repetition is the discriminator, not a blocklist.** A phrase list needs a new
entry per site, per language, forever, and rots silently. Text appearing verbatim
across many postings is by definition not specific to any of them — a corpus
statistic, exactly like the IDF weighting for keywords, and it works in German
and French without being told they exist. Two passes: catalogue-wide catches text
shared across sites; **per-source** catches each site's own template, which is
most of it ("Discovered via Michael Page IT" is 100% of that source and 1.5% of
the catalogue).

**Length is not a discriminator, and treating it as one protected the worst
offenders** — a 1,259-character cookie block on 22 postings, a 2,098-character
nav menu on 22 more. `MIN_KEEP_RATIO` handles the one case length was standing in
for: a 1,848-character body shared by 25 near-identical postings from one
employer, where removal would gut the posting and is refused outright.

**Split on sentences, not lines.** Captured text contains **zero newlines** —
capture flattens the page — so a line-based splitter saw each posting as one
unique line, removed 1.6% of the corpus and changed no keyword at all.

**The clean text is stored alongside the raw, never over it.** Capture owns
`description`; refinement owns `description_clean` and `boilerplate_pct`.
Cleaning is inference, and destructive inference over the primary alignment
signal cannot be undone if the cleaner is wrong. Scoring and eligibility read
`JobFinderAgent._scoring_text()`, which prefers the clean text and falls back to
raw for a posting captured before corpus statistics existed.

Result: **1,732,506 characters removed, 17.7% of the corpus.**

### Filling a blank is allowed only with its provenance attached

Stage 1c derives what the body implies but never states. That is useful and it
is dangerous, and the danger has already shipped once: the detector used to
default to Permanent / Hybrid / Mid-Senior whenever the text was silent, and
**791 of 800 rows came out "Hybrid"** — invented values the UI filtered on as
fact. Refusing to fill anything is the opposite failure: a user asking for
permanent roles saw 29% of the catalogue.

So every derived value records **how we know it**, in
`JobOpportunity.field_provenance`:

| | Meaning |
|---|---|
| `observed` | the posting states it |
| `inferred` | derived from other evidence *in this posting* |
| `assumed` | a market default, with no evidence in this posting at all |

**An `assumed` value may inform display and may never narrow a result set.**
`GET /jobs/search` treats it exactly like NULL, via `_not_asserted()`. That is
not a nicety: refinement fills 1,805 of 2,583 silent postings with "Permanent",
and a filter that believed them dropped a Contract search from 2,037 results to
245 — 1,792 jobs hidden behind a value nobody observed. The Inspect view shows
the badge, so "Permanent (assumed — the posting does not say)" is legible rather
than a confident lie, and `derived_filled` excludes assumptions so the quality
figure cannot flatter itself.

**Refinement is re-runnable and fetches nothing.** Bodies are captured once and
stored (§0.5), so a parser improvement sweeps 2,583 jobs in seconds instead of
re-crawling for hours. `apply_refinement()` upgrades a field only with strictly
better evidence, so a re-run can replace an assumption with a fact but never the
reverse.

**Three axes that were being conflated.** `job_type` is permanent vs contract;
`employment_type` is full- vs part-time; `work_mode` is remote/hybrid/on-site.
Swiss postings state a workload (`Pensum`, "80-100%") far more often than a
contract type — 44% against 30% — and that is what `workload_pct` records. The
band's *top* decides the type: an 80-100% role can be done full-time, and
calling it part-time would hide it from anyone filtering for full-time work.

**What refinement cannot reach, and why it matters.** Using every available
route — title, a years-of-experience requirement, and the salary band —
`experience_level` reaches **36.6%**. 63.4% of postings carry no seniority
evidence of any kind. That ceiling is a property of what employers publish, not
of the parser, and it is the argument for scoring that normalises over the
signals actually present rather than assuming a fixed denominator.

**`decision_keywords` is scored by rarity, not frequency.** A term common in
*this* posting and uncommon across the catalogue discriminates; a term on every
posting does not. Frequency alone returned "their", "through", "einem" and
"sowie" alongside the real signal. A document-frequency cut removes those in
every language at once, which a hand-written stopword list could never keep up
with — and this is a stopgap with a named successor in BM25 over FTS5.

### Retirement is inference, so it is guarded

Absence from a crawl is **weak evidence**. A source that times out, rate-limits
us, or silently changes its HTML returns zero results — and the naive reading of
that closes an entire employer's catalogue in one pass. Four guards, in
`app/services/job_retirement.py`:

1. **Per-source gating** — only jobs from a source that crawled *successfully*
   this run are considered.
2. **A zero-result crawl is not a success.** We cannot distinguish "this board is
   empty today" from "our selectors broke". Jobs on a genuinely emptied board
   still retire, but via the liveness path, which needs positive evidence from
   the posting page itself.
3. **Two strikes** (`ABSENCE_STRIKES_TO_RETIRE`), and strikes must be
   *consecutive* — being seen resets the counter.
4. **Applied-to jobs are never retired.** They are the user's history and stay
   referenced by `job_applications`.

Nothing is deleted. Retirement sets `is_live = False` with `closed_reason` and
`closed_at`, and `revive_reappeared_job()` reverses it automatically if the
posting returns — but only for absence. A job closed because its page positively
said applications were closed stays closed: a stale listing index is weaker
evidence than the posting's own words.

### Freshness has three timestamps, and they are not interchangeable

| Column | Meaning |
|---|---|
| `posted_at` | When the employer published it. **Only** ever set from a real source signal. |
| `first_seen_at` | When we first crawled it. |
| `last_seen_at` | The most recent capture run in which it was still on its source. |

The "Posted Within" filter and the default ordering both use
`COALESCE(posted_at, first_seen_at)` via `_effective_posted_at()`, so "newest
first" and "posted in the last N days" cannot disagree about a job's age.

`date_confidence` records which of the first two an age is based on: `exact` when
`posted_at` came from the source, `estimated` when it falls back to crawl time.
Crawl time is a *conservative* stand-in — it can make a posting look younger than
it is (everything looks new on a source's first crawl) but never older. That is
acceptable only as long as the UI never presents an estimate as a fact.

### The alignment score is explainable, and title-led

`explain_alignment_score()` owns the rules; `_calculate_alignment_score()` is a
thin wrapper returning its `score`. One implementation, because an explanation
that can drift from the number it explains is worse than none — it is trusted.

**A title carries two independent facts: discipline and seniority.** Matching
them separately is what lets "IT Infrastructure Director" match an "IT Director"
target while "Creative Director" does not. Matching the target as a contiguous
phrase — the previous behaviour — fired on **1 job in 1,919**, because real
postings say "Director of IT", "Head of Information Technology" or "Chief
Technology Officer". The most heavily weighted signal contributed nothing.

**Corroborating signals are scaled by title confidence**, in three bands:

| Title evidence | Factor | Ceiling |
|---|---|---|
| exact phrase, or discipline + seniority | 1.0 | 98 |
| discipline only (right field, wrong level) | 0.75 | ~85 |
| none | 0.5 | 70 |

Measured before this: "HR manager", "Junior communications manager" and
"Strategy consultant" all scored **98** against an IT Director target, tying with
real matches. The arithmetic made it inevitable — base (25) plus location, skills
and description (15+20+25) reaches exactly 100, so the title was not *necessary*
to max out. Generic overlap is corroborating evidence, not primary evidence.

Scaling rather than a flat ceiling: a ceiling was tried first and collapsed 1,150
jobs onto exactly 55, destroying every distinction among them.

**Validate against labels, not intuition.** `scripts/rate_jobs.py` exports a
sample stratified across the whole score range — not the top N, because a
matcher's expensive failures are the good jobs it buried, which nobody ever sees
— and reports the AUC separation between good and bad once rated.

### Invariants

These are load-bearing. Violating one produces a silently empty or wrong result
set rather than an error — the failure mode is always a blank screen.

1. **Country is canonical or nothing.**
   Every country value must pass through `app/services/country_resolver.py`.
   `normalize_country()` returns a name from `SUPPORTED_COUNTRIES` or `None` —
   never free text. `JobSource.country` is a join key for every country-scoped
   query; one unrecognised value there hides the entire source registry.
   Resolution order on a profile: `desired_location` → `location` → default.
   Never parse a country out of a postal address by string slicing.

2. **Unknown ≠ known-not-matching.**
   Inferred attributes (`job_type`, `work_mode`, `experience_level`) are `None`
   when the text gives no evidence. Never substitute a plausible default.
   Query filters on these columns must be NULL-tolerant — exclude a row only
   when we positively know it does not match.

3. **Reject only on positive evidence.**
   Stage 2 rejects a job when it *is* something disqualifying (unrelated
   domain, hands-on role for a leadership target). Never reject for the absence
   of an expected signal — "no English IT keyword found" is not evidence.

4. **Keyword matching is whole-token.**
   Use `JobFinderAgent._kw_hit()`, never `substring in text`. `"cto"` is a
   substring of `"director"`; `"intern"` of `"international"`.

5. **Seniority comes from the title.**
   Descriptions say "reports to the CTO" and "graduates welcome"; neither
   describes the advertised role's level.

6. **The employer is not the source.**
   `SearchResult.company` is a first-class field. A portal or recruiter scrape
   that cannot determine the employer leaves it `None` — it must not fall back
   to the source name.

7. **One freshness window.**
   Both align and score read `JOB_ALIGNMENT_WINDOW_DAYS` from `app/config.py`.
   Never hardcode a day count in either path.

8. **A snippet is never a description.**
   `SearchResult.snippet` is a listing teaser; `description` is posting body
   text. Storing the former in the latter is what made 93% of the catalogue
   unscoreable while every row still looked populated. A source that gives no
   body leaves `description` empty and the posting is queued for capture.

9. **An empty result must explain itself.**
   `GET /jobs/search` returns `empty_reason` whenever `total == 0`, naming the
   most likely cause in the order the user can act on: keyword, then region,
   then attribute filters, then the score threshold. A bare zero cannot
   distinguish a quiet market from a broken filter from a crawl that never ran.

10. **`posted_at` is only ever a real source signal.**
   Never a guess, never a substituted crawl time. When the source is silent,
   `posted_at` stays NULL and `date_confidence` is `estimated`. The UI must
   distinguish "Posted 3d ago" from "Seen 3d ago".

11. **Absence is not death; only positive evidence closes a job.**
    Retirement requires a *successful* crawl of that job's source, two
    consecutive misses, and it never touches applied-to jobs. A source that
    returned zero results did not crawl successfully. Timeouts and 403s are
    UNKNOWN, forever.

12. **One rule, one implementation.**
    Closure rules live in `job_liveness.verdict_from_response()` and are called
    by both the liveness sweep and posting capture. Two copies of a rule drift,
    and then two surfaces disagree about the same job.

13. **Every LLM call passes the budget guard, and no loop may ignore `llm_refused` or lack a stuck-state break.**
    No code path may call a model without going through `LLMBridge`, and
    therefore `llm_budget.check_and_reserve()`. Text is DeepSeek, vision is
    Gemini, and an unrecognised provider raises rather than falling back.
    Any multi-step agent or probe loop must break after at most 2–3 identical
    consecutive page states, handle every `PageState` branch (including `OVERLAY`),
    and stop immediately on `llm_refused: True` without escalating to vision (§0.7).

18. **A platform is identified by its host, never by a substring of the URL.**
   `"jobs.ch" in url` matched `ictjobs.ch`; job-room hands out jobup.ch links
   carrying `utm_source=job-room.ch`. Normalise a scheme-less URL before
   reading its host — 38% of job-room's `formUrl` values have none. Same
   principle as invariant 4 for keywords.

17. **No automation requires a human at the server.**
   The apply browser is headless; `headless=False` must never be hardcoded
   again. When an agent stops, it captures what it was looking at before the
   context closes and the user sees it in the app. See §0.12.

16. **An endpoint names the fields it accepts; a request body never does.**
   No `setattr` loop over a client-supplied dict. `PATCH /applications/{id}`
   takes a model with `extra="forbid"`, so an unaccepted field is a 422 that
   names it. Ownership (`user_id`), row identity, audit timestamps and any
   path the server later reads (`cv_path`, `cl_path`,
   `profile_picture_url`) are never settable from a body — and neither is
   `grounding_flags`, or the §0.9 gate has an off-switch in the browser.

15. **No private file is reachable without an ownership check.**
   `uploads/` must never be mounted as `StaticFiles`; a test asserts on the
   app's own route table so the line cannot return under another name. Both
   the extension and the content of an upload are validated before it is
   stored, and the type it is served as comes from `upload_validation.ALLOWED`
   rather than from the uploader. See §0.11.

14. **LinkedIn shares the finder's brain.**
   `LinkedInBrowserService.align_jobs()` calls the same `_evaluate_eligibility`
   and `_calculate_heuristic_score`. The two surfaces must never disagree about
   how well a role fits. Search parameters (keywords, seniority, country) come
   from `ProfileGovernanceService` + the country resolver — nothing is
   hardcoded to Switzerland.
   **Alignment fetches nothing and retires nothing** — liveness belongs to
   capture and Stage 2. `align_jobs()` once did both, and reported jobs as
   scored that it had skipped (REG-1).

19. **No user's data in product code.** Personal facts, career figures,
    headlines, competency lists, search titles and e-mail addresses come from the
    profile or are empty. A fallback to one user's values is a multi-user data
    leak and, through the grounding corpus, a §0.9 bypass. See §0.15.

20. **One seniority scale.** `title_seniority_level()` / `title_seniority_rank()`
    over the standard L1–L4 tiers is the only title → level rule; two or more
    tiers below the target is ineligible; a title with no level is unknown,
    never excluded. See §0.17.

21. **`rejected` is an employer's word; `closed` is the job's.** Only an
    employer e-mail sets `rejected`; a dead posting before submission is
    `closed` via `mark_job_closed()`; neither offers Run Auto. See §0.18.

22. **A document names the posting's role and answers the posting's
    requirements.** No persona lists, no fixed executive framing, no
    transplanted domain vocabulary; wrong role named or a repeated achievement
    is a hard grounding finding. See §0.16.

23. **A filter that refuses a posting must name evidence, in any language.**
    Whole tokens, never substrings; structured sources are never judged by a
    scraper heuristic. A storage filter that discards silently is the §0.2
    cardinal failure. See §5 "Storage refuses page furniture".

24. **One storage path.** Only `job_store.store_postings()` creates a job; every
    source and schedule goes through its gate, its refinement and detail capture.
    A second insert loop is how a lane skipped every rule. See §5.

25. **No full text, no match.** A job whose `text_defect` is a held verdict (`posting_text`) is captured,
    held back from matching and display, then retired if it cannot be completed.
    Age never closes a job; long-closed rows leave by `job_retention`, and
    market features read `market_corpus()`, never only open jobs.

26. **Score the role, not the employer.** Scoring reads `role_text()`; company
    and offer text are separated by multilingual headings and sentence evidence
    (D8). Never score a posting's "About us" or benefits as requirements.

27. **A portal is learned, proved and replayed — never hand-coded per employer**,
    and a refusal is never worked around. A list is accepted on its postings' own
    pages. See §5 "The portal reader".

### Known gaps (not yet fixed)

> Recorded deliberately per §0.3 — accepted decisions, not oversights.
> **The live backlog is [PENDING_ACTIONS.md](PENDING_ACTIONS.md)**; this section
> keeps only the architectural ones. Anything fixed moves out of here rather
> than lingering as a false warning.

- **The generator's soft-skill bucket is always empty.** `strengths` reads
  `category == 'soft'`, and nothing in the codebase writes that category, so the
  writer is told the candidate has no soft strengths. The assembler now surfaces
  whatever exists rather than inventing a category, but the producer side is
  still missing. *(PD9)*
- **The alignment scorer over-credits title tokens.** "Creative director"
  scores 98 against an "IT Director" target and "Intern - Technology Consulting"
  scores 85. Stage 3 eligibility correctly rejects both, so the user never sees
  them — but it means the score is a weaker signal than its precision suggests,
  and it leans on eligibility to catch its mistakes. Now visible because
  ineligible rows keep their scores.
- **Only 275 of 1,166 live jobs have a real `posted_at`.** Many sites (LinkedIn
  especially) hide `datePosted` from unauthenticated fetches, so ~76% of ages are
  `estimated` from crawl time. The filter handles this honestly via
  `COALESCE`, but it caps how precise the weekly 7-day model can be. *(D5)*
- **`/admin/sources/sync-schedule` is still a stub.** It records a frequency
  preference that nothing reads. It now says so explicitly in its response, but
  the endpoint should be removed or wired to the real Scheduled Task. *(A3)*
- **`_detect_location` falls back to the crawl country**, so 90% of jobs are
  located "Switzerland" and region filtering barely works. *(D2)*
- **Captured text carries boilerplate.** The `_readable_text` fallback pulls in
  cookie banners and navigation on some sites, which wastes prompt tokens and
  feeds noise to scoring. *(D1)*
- **`SECRET_KEY` has two sources of truth.** `auth.py` reads `os.getenv` at
  import and ignores `settings.secret_key`, falling back to the dev default
  committed in the repo. *(X1)*
- **Employer career sites still out of reach** after career-site capture (§5
  "Employer career sites"): UBS, Swiss Life, Holcim (HTTP 403/404 to a plain
  client), SBB and Schindler (SuccessFactors *classic* `career?company=` boards,
  no adapter yet), the Federal Administration, ETH, EPFL, the Basel cantons
  (custom apps with no sitemap job pages), Google. Each needs either a corrected
  source URL (several registry URLs are wrong — Syngenta and Swissquote pointed
  at a SmartRecruiters `/karriere` board that is not theirs) or a platform
  adapter. The capture log names the reason per source.
- **Source coverage measured by text, 2026-12-03: 120 of 187 active rows deliver jobs
  that mostly have their own text** (102 before the portal reader; 34 of all rows with
  jobs hold five or fewer). 13 rows have jobs mostly without text, 54 have none: 24 no
  listing found, 9 refuse automation, 7 moved, 5 unreachable, 8 read correctly but list
  nothing new in the market, 1 (jobup.ch) has no recipe. Live: 27,008 jobs, 26,044
  with text. The count below is the older, looser measure ("produced anything").
- **Swiss source coverage after the 2026-12-02 registry clean-up: 128 of 188
  active rows produce (68%).** Removed that day (deactivated with the reason in
  `validation_notes`, never deleted; backup `career_revolution.db.bak_registry_*`):
  25 duplicate rows, 17 confirmed dead (10 domains gone, 3 redirected to another
  business or a parking page, 4 refusing or timing out on ports 80 and 443), and
  2 superseded (Alpha.ch = Alpha-Jobs; Gulp now serves randstad.ch). Proposals:
  4 accepted (Swisslinx, Implenia, Flughafen Zürich, Canton Vaud; reset to `new`
  until a capture proves yield), 5 rejected (foreign or non-listing pages). The
  60 still silent, by cause: 31 `no_yield` (Oracle HCM (ELCA), Teamtailor,
  shared-host SuccessFactors without a company id (Belimo), EPFL, Baloise, KPMG
  global, recruiter home pages — Albedis, Agap2, Kienbaum); 16 `http_404` (no
  usable proposal); 5 `unreachable` but alive (iET and Accurio answer 409, RM
  Group serves only plain HTTP, Basel-Stadt moved to bs.ch, Swatch is slow);
  7 `blocked` (UBS, Swiss Life, PSI, Basel-Landschaft, UN, Monster, Jooble);
  1 `http_error` (Apsida, Cloudflare 520). Platform readers still missing:
  Oracle HCM, Teamtailor, Refline.
- **A deactivated source cannot keep `qualified`.** The sweep reads only active
  rows, so the label could never be corrected: 56 inactive rows still said
  `qualified`. `database.retire_inactive_label()` (ORM listener) hands any
  deactivated row back to `new`; only yield promotes it after re-activation.
- **1,200 live jobs had no listing, liveness or capture evidence for 7 days**
  (2026-12-03, after the 807 closures: Michael Page 223, Jobscout24 176, jobs.ch 166,
  Rocken 109, Jobwinner 89). Paged portals stop at known ads, so older ones are only checked
  one by one. Fix: a scheduled liveness pass over every live job, oldest evidence first.
- **Registry addresses that are wrong**: Syngenta Switzerland (126; row 31 works),
  Swissquote (252), Avaloq (128), SGS (540). They need the employer's own board.
- **New sources are found only on demand.** Source discovery
  (`POST /jobs/sources/run`, the Job Sourcing Agent) is a manual admin button;
  neither the weekly run nor the validation sweep scouts for new sources, and the
  last source was added on 2026-11-13. Proposed: rank employers that appear in
  consolidator postings (job-room, jobs.ch) by posting count, resolve each one's
  career site through the apply-target resolver, and propose — never add — the
  ones with no employer source.
- **Two LinkedIn crawl rows** (2 and 624) read LinkedIn, and job-room is still
  read through two rows (82, 399); switching one off leaves its jobs unswept.
  Fix: re-credit its jobs to the primary row first.
- **jobs.coop.ch publishes only the job title.** The text is on the newer portal,
  jobs.coopjobs.ch, which the portal reader reads; the old rows are held and retire
  as `no_description`. A job present on both is stored once per address.
- **Portal reader, not solved**: data embedded in a page whose next page is not
  `?page=2` (financejobs.ch: first 10 only), search forms that list nothing until
  submitted (UBS, KPMG), sites whose career page names no list (EPFL redirects,
  Canton Vaud). `portal_recipes.evidence` names the reason per source.
- **company.sbb.ch information pages are stored as jobs** ("La terrasse
  «biotope»", found 2026-12-02): pages with text but no posting. `no_role` marks
  them; nothing removes them yet.
- **"LinkedIn Personal Feed" and "Manual Applications" are buckets, not sources.**
  Both were active with a linkedin.com/jobs URL and crawled every run; both are
  now created inactive with the owner's country.
- **The keyword pass still lets some page furniture through** on generic sites
  (GKB culture pages, "More about …" links): ~40 rows a run, kept because removing
  the keyword pass would lose real postings on sites the structural selector
  misses. Eligibility keeps them out of My Matches.
- **One posting from two sources is two jobs.** Deduplication is by URL, so a
  Coop or Hirslanden ad captured from jobs.ch *and* from the employer's own site
  is stored twice: 527 of 5,803 jobs new on 2026-12-01 (9%) share title and
  employer with a job from another source. Fix: a posting key (normalised
  title + `employer_core` + city) at Stage 1, keeping one row and preferring the
  employer-site URL, since that is where the application is made (§0.14).
- **Premium executive search publishes no mandates.** Egon Zehnder, Spencer
  Stuart, Heidrick & Struggles, Russell Reynolds, Korn Ferry, Odgers, Boyden,
  Stanton Chase and the Swiss boutiques (Jörg Lienert, Schilling, Witena, Knight
  Gianella) were probed on 2026-12-01: their sites carry articles and office
  pages, not openings. The mandates they do advertise reach the catalogue
  through job-room and jobs.ch under the firm's name (143 live). The channel
  for the rest is the firms' candidate registration and relationships — a
  product feature (outreach), not a crawler.
- **Listing chains end at another listing.** job-room ads often point to
  jobscout24 or jobwinner, which are listings too; they stop as
  `[consolidator_unresolved]` (correct — nothing is filled) but cannot be applied
  to. Following such a chain one more hop to the employer link is the fix.
  2026-11-30 batch: Aebi Schmidt, Opacc, Loomis.
- **Values a portal stores from an earlier run persist there.** EY's candidate
  profile still holds the education level submitted on #34; the ISCED guard
  corrects it on the next EY run, not retroactively.
- **Matching is lexical, and its requirement vocabulary is one career.** The
  ontology's 22 capability labels match one user's competency matrix word for
  word, so a requirement outside it (market research, tax, clinical) is
  invisible to the deterministic ranker; `UNRELATED_DOMAINS` is a hand-written
  blocklist. The LLM's `top_skills` and the §0.16 lead directive compensate in
  generation, not in matching. Successor: semantic requirement ↔ profile
  matching, field- and language-agnostic.
- **jobup.ch capture calls a host that does not exist** (`api.jobup.ch` — DNS
  fails), so it has produced nothing. jobup belongs to JobCloud with jobs.ch;
  whether jobs.ch's API covers its ads is unverified.
- **Other boards are still one page.** Jobscout24, Jobwinner, Alpha-Jobs and
  similar are scraped generically from their first results page; each needs the
  same paged capture if its API supports paging.
- **Two active job-room rows** (82, 399) both route to the same API and both
  hold jobs, so job-room is queried twice per run. 399 cannot simply be switched
  off: its jobs keep `source_id` 399, and an inactive source is never swept, so
  they would never retire by absence. Fix: re-credit 399's jobs to 82, then
  deactivate it.
- **No numeric-claim guard and a truncated critic.** The grounding gate does
  not check figures (none were invented in the 2026-11-30 sample, but nothing
  prevents it), and `_audit_content` sees the CV cut to 2,000 characters.
- **Recruiter job-ad pages with an apply CTA and no form** (Consult & Pepper)
  are misread as a form step; classify them deterministically as
  `job_description`.
- **Confirmation e-mails with identical subjects** (EY #5/#19) are not
  attached; match by time proximity to the submission.
- Long crawls now run in a background task with progress
  (`/jobs/refresh-async`, `/tasks/{id}`), and liveness re-validation, enrichment
  and `posted_at` all exist — these were listed as gaps in v1.0 and are done.

## 6. Testing

```cmd
venv\Scripts\python.exe -m pytest tests\ -q
```

**1,167 tests** collected (2026-12-03; 2 known failures, 2 `test_e2e_pipeline.py` errors, the rest pass) — previously 941 (2026-11-30: all but the known failures below pass; 2 known failures —
`test_market_intelligence::test_competency_gap_classification_and_apply_upgrades`
and `test_posting_capture::...::test_single_dead_verdict_does_not_retire_on_first_strike`,
both failing before the 2026-11-30 changes too — plus the 2 `test_e2e_pipeline.py` errors below).
The table lists the main suites:

| Suite | Tests | Covers |
|---|---|---|
| `test_workflow_linkedin_to_apply.py` | 83 | LinkedIn fetch → prepare CV/CL → auto-apply → confirmation; LLM bridge routing |
| `test_job_finder_pipeline.py` | 92 | Country resolution, metadata detection, eligibility vs alignment, no-age-window, search filters, LinkedIn alignment, routing |
| `test_llm_no_leaks.py` | 18 | Structural: no provider SDK outside the bridge, every entry point metered, vision routes to Gemini |
| `test_weekly_capture.py` | 17 | Overlap guard, stale-run reaping, exit codes, task visibility, WAL config |
| `test_claim_grounding.py` | 33 | Full-profile assembly, ungrounded credentials, acronym re-expansion, false-positive avoidance, end-to-end gate |
| `test_profile_change.py` | 14 | Stale marking, debounce, no-concurrency, endpoint hooks, document skill categorisation |
| `test_source_qualification.py` | 32 | Yield-not-appearance, stale-label bug, inactive rows lose `qualified`, manual bucket never crawled, two strikes, diagnosis mapping, country-agnostic sweep, duplicate rows, one HTTP identity |
| `test_storage_junk_filter.py` | 28 | Whole-token junk rules; career words and /home/ never junk; structured sources skip the scraper heuristic; posting markers in DE/FR/EN; the storage path itself |
| `test_listing_links.py` | 11 | Postings are the repeated link shape: filters, actions, articles, home pages, button labels, description links; structure first with the keyword pass kept |
| `test_source_rediscovery.py` | 46 | Propose-never-rewrite, candidate ranking, link counting, dedup, sweep scope |
| `test_job_liveness.py` | 53 | Closure tiers 0-4, two-strike retirement, UNKNOWN never means dead |
| `test_llm_governance.py` | 27 | Closed provider set, daily cap, loop detection, issue registry, banner endpoint |
| `test_posting_capture.py` | 25 | Snippet-is-not-a-description, API payloads kept, date confidence, capture persistence |
| `test_background_tasks.py` | 22 | Task lifecycle, progress, failure recording |
| `test_text_boilerplate.py` | 13 | Repetition-not-blocklist, per-source templates, refuses to gut a posting, sentence splitting |
| `test_job_refinement.py` | 32 | Provenance ranking, assumptions never filter, Pensum axes, city scoping, IDF keywords |
| `test_job_structure.py` | 25 | Salary extraction guards, date/revenue/bounty false positives, capture re-derivation is fill-only |
| `test_job_retirement.py` | 14 | Per-source gating, two strikes, applied-job protection, revive |
| `test_job_room.py` | 40 | job-room ads resolve to their real channel; API status drives liveness; ATS detection is by host |
| `test_auto_apply_background.py` | 23 | Apply is a background task; one apply browser per user; nothing left stuck in `applying`; resume relaunches with the answer; the suite cannot reach production |
| `test_headless_autoapply.py` | 32 | Headless by default, intervention evidence captured before teardown, screenshot authenticated and owner-scoped |
| `test_mass_assignment.py` | 17 | No column is writable from a request body unless the endpoint names it; the grounding gate has no client off-switch |
| `test_upload_security.py` | 33 | No static mount, ownership on every file route, extension/magic-byte/size gates, filename sanitisation |
| `test_applying_engine.py` | 5 | Application preparation |
| `test_profile_driven_matching.py` | 30 | §0.15/§0.17: no one's career in governance or the matrix fallback; one L1–L4 scale; graduate ineligible for a director; assistant/deputy guards; headline tags are not disciplines |
| `test_document_consistency.py` | 8 | §0.16: wrong role named and repeated achievements block; no personal facts in the generator; no fixed persona |
| `test_application_status.py` | 10 | §0.18: `closed` vs `rejected`; batch, inbox, apply 409, backfill, Prepare spends nothing on a dead posting |
| `test_portal_answers.py` | 52 | §0.13 answers from the profile only; permit by nationality; probe oscillation guard; every PageState has a probe branch |
| `test_portal_account_mode.py` | 8 | §0.14.7: account mode derived from evidence |
| `test_hidden_widgets.py` | 18 | Native controls behind styled widgets; questions labelled in a preceding row; a gender group identified by its options; each education row on its own ISCED level; a confirmation toast is success |
| `test_settings_ownership.py` | 12 | Gender/salutation saved to the profile; no password in the settings payload; reveal only with consent, withdrawable; portal passwords encrypted at rest; LinkedIn and e-mail passwords verified when stored; no personal fact is a default |
| `test_event_loop_isolation.py` | 2 | The server loop keeps answering during isolated CPU-heavy work; no background loop runs alignment, a crawl or LinkedIn inline |
| `test_linkedin_capture.py` | 10 | Tiered capture with provenance; critical/degraded/layout-changed escalation and self-clearing; extraction records its tiers in a browser |
| `test_linkedin_flow.py` | 21 | LinkedIn scheduled daily; stale and failed sessions on the banner; rejected credentials never retried; unchanged credentials keep the session; evidence never in scratch/ |
| `test_letter_language.py` | 8 | Letter salutation, labels and date in the letter's language; DSGVO grounded by GDPR, revDSG not; orchestrator run state outside run() |
| `test_confirmation_window.py` | 2 | Confirmation e-mails only inside the run's time window, matched to the employer |
| `test_portal_capture.py` | 7 | jobs.ch paged until caught up; lookalike boards not routed to the jobs.ch API; a slow paged capture keeps what it read |
| `test_job_store.py` | 19 | No write lock held while scoring or refining; one creation site; refinement at storage; teasers queued for capture; the gate for every caller; never a teaser over a body; fast lane and LinkedIn use the store; no full text → not matched or shown; job-room text from the API; age never closes a job; market corpus keeps recently closed real jobs; fresh first in My Matches; incomplete retirement; purge off by default and never an applied job |
| `test_posting_text.py` | 14 | D7: extracts, teasers, navigation and bot checks are not bodies; short genuine postings are; no role phrase never holds; UTF-8 without charset; summary loses to the page; better text only; stale clean copy dropped; captured once, held first; job-room extracts not stored |
| `test_portal_reader.py` | 33 | List and menu told apart; nested fields and split texts; page size, rewind, offset names; own organisation only; fullest list wins; refusal respected and public-portal fallback; learned on evidence, not too soon; web components; sitemap keeps known postings listed |
| `test_job_sections.py` | 10 | D8: company/offer text out of role text in DE/EN/FR; flattened headings; lower-case words are not headings; employer section ends at a role sentence; half-cap; title sentence kept; escaped markdown; scoring reads role text |
| `test_career_sites.py` | 26 | Country not city; foreign named country excludes; Workday empty-board fallback; SF feed market filter; bad SmartRecruiters URL is not a zero; locale dedupe; local-site rule; category pages; recruiter never the employer; scraper still runs on nothing |

`tests/test_e2e_pipeline.py` reports **2 errors under pytest and always has** —
it is a manual script whose functions take positional args (`user_id`, `app_id`)
that pytest tries to resolve as fixtures. Not a regression.

### Conventions

- **Test the defect, not the function.** Every test in the job finder suite pins
  a bug that actually shipped. Name it after the wrong behaviour
  (`test_director_is_not_read_as_executive`) and state the production symptom in
  the docstring, so a future reader knows what breaks if it fails.
- **A green suite proves nothing until a mutation proves it can fail.** Before
  claiming a fix is validated, revert the fix and confirm the matching test
  fails. Passing on first write is a reason for suspicion, not confidence.
- **Verify the mutation actually applied.** A silently failed string replacement
  reports a passing run and looks like a coverage gap. Assert the anchor was
  found before trusting the result.
- **Coverage is not implied by a passing suite.** Before citing tests as
  validation of a change, grep the suite for the symbols you touched. A suite
  that does not import your code cannot validate it.
- **The suite must not reach production, and `conftest.py` seals the doors it
  has used.** `task_runner.launch()` and `reap_orphans()` open their own
  `SessionLocal` (the real DB); `_run_playwright_in_thread` drives a real
  browser; and test user #1 shares the owner's id, so relative writes under
  `uploads/1/` land in the owner's folder. All three happened. Any new helper
  that opens its own session, starts a browser, or writes files gets a seal —
  and a patch must target the name the code under test *actually looks up*
  (`app.main.AutoApplyAgent`, not `agents.auto_apply_agent.AutoApplyAgent`).
- **Patch one name with one mechanism.** An autouse fixture used
  `patch.object` while tests overrode the same function with `monkeypatch`;
  their undo ran out of order, the stub was "restored" over the real function and
  leaked into later tests. Autouse stubs use `monkeypatch`, so every override
  undoes in strict LIFO order.
- **Import `app.main` before blanking the environment.** It runs
  `load_dotenv(override=True)`; its first import inside a test restored the real
  Telegram token after the seal, so the first test of every run was unsealed.
  Guard: `test_the_first_test_of_a_run_is_sealed`, in a fresh process.
- Never `importlib.reload()` a settings module in a test: it replaces the
  shared object and makes unrelated tests order-dependent.
- Fixtures live in `tests/conftest.py` (`db`, `test_user`, `client`,
  `auth_headers`, `job_source`, `job_opportunity`). `pytest.ini` sets
  `asyncio_mode = auto`.

---
*Created for user pair-programming and developer reference.*
