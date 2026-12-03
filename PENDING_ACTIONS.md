# Pending Actions — Career Revolution

Living backlog. Every known outstanding item lives here so nothing is lost
between sessions. **Do not delete completed items** — move them to §Done with
the date, so the record of what changed and why survives.

Conventions:
- Each open item states its **consequence**, so leaving it is a visible decision
  rather than an oversight (CLAUDE.md §0.3).
- `F#` numbers refer to findings in the 19 Aug 2026 audit report.
- An item appears in exactly one section. Recommended order is §Next up.

Last updated: **2026-11-26** (twenty-second pass — end-to-end security and multi-tenancy audit; criticals, REG-1, APP-1, MT-3, AA-RESUME-1 and APP-2 fixed)

---

## Source reliability plan (agreed direction pending, 2026-12-03)

Portal reader live (CLAUDE.md §5 "The portal reader"). Remaining, in order:

| ID | Item | Consequence if left |
|---|---|---|
| SR1 | Scheduled open-check of every live job, oldest evidence first | 1,200 live jobs without evidence for 7 days |
| SR2 | One identity per job across sources (title + employer + city), repost detection | ~9% of new jobs stored twice |
| SR3 | Daily scorecard with pass marks (core runs, confirmed open, duplicates, reason per broken source) | "Robust" stays an opinion |
| SR4 | Propose employers seen in portal ads that have no source | New sources found by hand only |
| SR5 | Correct or retire rows that cannot work (moved, unreachable, refused, no listing) | Silent rows hide real breakage |
| SR6 | Correct addresses for Swissquote, Avaloq, SGS; retire 126 (31 works) | Those employers come from portals only |

---

## Next up — recommended order

Ranked by impact on the user's actual outcome, not by effort.

| # | Item | Why in this position |
|---|---|---|
| 1 | **JR-SWEEP — retire the dead job-room ads (needs your go-ahead)** | ~1,950 of 5,345 live job-room jobs are CANCELLED or ARCHIVED at the source (random sample: 36.5%; the oldest 120: 66.7%). One command, dry-run by default with a backup before `--apply`: `scripts\\sweep_job_liveness.py --host job-room.ch`. Until it runs, My Matches carries them. |
| 2 | **APP-3 — jobscout24.ch and jobup.ch adapters** | Where job-room actually sends people: 33% and 12% of still-published ads. jobup.ch runs on the same JobCloud platform as jobs.ch, so the existing jobs.ch strategy may transfer — measure before building. |
| 3 | **AM1 — evidence-normalised scoring + evidence badge** | Design agreed in principle 2026-08-24. Removes the defect where a missing salary/work mode ranks a job as a poor one. No dependency, ships alone. Design: https://claude.ai/code/artifact/54753cd6-132a-403a-b129-0553cde77647 |
| 4 | **AM2 — city recovery from description text** | 88% of jobs are located "Switzerland" (crawl fallback); the city is in the text for 658 of them. Unblocks location as a real gate and a commute adjustment. |
| 5 | **AM3 — FTS5 + BM25 over title/description** | Verified available in the running SQLite (3.50.4). Replaces the boolean keyword hit, where one match scores like fifteen. |
| 6 | **AM4 — profile → query set, role synonyms generated once per profile** | One DeepSeek call per profile change. Removes the hardcoded `["Head of IT", "Director IT"]` fallback that pins matching to one career. |
| 7 | **AM5 — city proximity / commute distance** | User marked non-priority 2026-08-25. Needs a distance model between the user's location and the 38% of postings with a city. Bonus only — never a filter. |
| 8 | **SM1 — decide the semantic-matching mechanism** | Raised 2026-08-24. Blocks SM2-SM7, and those subsume much of the remaining scoring work. One decision from you unblocks it. |
| 9 | **AL2 — rate ~50 jobs so the scorer can be validated** | `job_ratings.csv` is exported and waiting. Until it is filled in, every weight remains a judgement and no change can be shown to improve anything. This one needs you, not me. |
| 10 | **B4 + LI1 — put LinkedIn on the weekly schedule** | A top-quality source, 13 days stale unless clicked by hand. B4 first: an unattended authenticated session must surface its own expiry. |
| 11 | **PD6 — audit the rest of Prepare Docs** | The integrity gate is in, but CV markdown assembly, the PDF templates and the tailoring path are still unreviewed — and this is the highest-impact output. |
| 12 | **JS2 — adapters for the big zero-yield recruiters** | Hays, Experis, Nigel Frank, Swisslinx, Harvey Nash are major Swiss IT recruiters the generic scraper cannot read at all. |

---

## Matching decisions — settled 2026-08-25

Recorded so they are not re-litigated. These are the user's calls.

| Decision | Consequence for the design |
|---|---|
| **No location filtering at all.** Every source is Swiss, so the catalogue is Swiss — measured: exactly 3 of 2,583 postings are positively foreign. | Location is never a gate in this market. It becomes one when UAE or global LinkedIn sources land. |
| **City is a proximity bonus only**, on the 38% of postings that state one. Distance/commute calculation is explicitly **non-priority** → AM5. | No job is ever hidden for lacking a city. |
| **Experience level is used where defined, never filtered on.** | Drop the seniority ladder from the query filter; it becomes a scoring signal only. |
| **Description keywords and employment type are trusted** as primary and secondary inputs respectively. | Both now derive from cleaned text. |
| **Alignment applies wherever decision keywords map**, regardless of the sparse fields. | Confirms AM1: secondary signals adjust, never gate. |

Everything below is the full inventory, grouped by area.

---

## Prepare Docs — integrity of generated applications

**Highest-impact open area.** Reviewed 19 Aug. The writing quality is genuinely
strong — specific, quantified, well structured, correctly pulling real
achievements (Dufry, WDFG/Nuance, CHF 120M synergies, ServiceNow). The problem is
that nothing stops it inventing experience to fit the job description.

| ID | Item | Consequence if left |
|---|---|---|
| PD6 | **The rest of Prepare Docs is unaudited.** Only the fluff sanitiser and the audit blind spot have been examined. CV markdown assembly, the PDF templates, and the `completeness_score` → tailoring path are unreviewed. | Unknown defects in the highest-impact output |
| PD7 | Old records still contain a trailing "Sincerely, <name>" that the HTML template also renders. The strip runs on new generations only. | Duplicate sign-off on previously generated documents |

---

## Profile freshness

PF1-PF3 landed 19 Aug — see §Done. Every profile mutation now requests a
debounced background re-align and marks matches stale until it completes.

---

## Alignment & Tailoring Audit (AL) — requested 2026-08-19

**Not started.** A dedicated audit of the two judgement-heavy paths that decide
what the user sees and what gets sent in their name:

1. **Alignment** — how a job's description and inferred metadata are matched
   against the user profile to produce an eligibility verdict and a 0-100 score.
2. **Tailoring** — how that job plus the profile become a customised CV and cover
   letter fit for submission.

Everything else audited so far has been *mechanical* — is the data captured, is
the call metered, does the filter exclude wrongly. These two paths are
**judgement**, and their behaviour lives in numbers and word lists that were
mostly chosen without evidence. Nobody has ever checked whether the weights are
right, only that they are applied consistently.

| ID | Item | Consequence if left |
|---|---|---|
| AL2 | **Validate the score against ground truth.** There is no labelled set. Take ~50 jobs, have the user rate them good/marginal/bad, and measure whether the score separates them. Until then every weight is a guess and every "improvement" is unfalsifiable. | Tuning is done by intuition; a change cannot be shown to help |
| AL3 | **Audit the eligibility gate's precision and recall.** It rejects on positive evidence (unrelated domain, hands-on role for a leadership target). How many good jobs does it reject, and how many bad ones does it let through? 97 of 1,919 are currently ineligible — is that the right number? | A silent false-reject removes a job the user would have wanted, permanently |
| AL4 | **Audit metadata inference.** `job_type`, `work_mode` and `experience_level` are guessed from posting text and drive user-facing filters. Nobody has measured the hit rate against the actual postings. Seniority is taken from the title only — deliberately, but unverified. | Filters silently mis-file jobs; NULL-tolerance hides the error rate |
| AL5 | **Audit governance tier derivation.** `tier1` (titles) comes from a `TITLE_SYNONYMS` lookup with a hardcoded fallback of `["Head of IT", "Director IT"]`; `tier2` from industry/sector text; `tier3` from the first 10 skills only (see PF2). These three lists are the whole basis of matching and none is validated. | The matching vocabulary is arbitrary and partly hardcoded to one career |
| AL6 | **Audit the tailoring prompt chain end to end.** Four LLM calls per preparation (analyse → generate → audit → refine), each with hand-written instructions and thresholds nobody has evaluated: approval needs `score >= 8`, refinement gets `max_attempts = 2`, the cover letter is cut at 350 words. Why those numbers? | Output quality rests on unexamined constants |
| AL7 | **Audit the fluff sanitiser's word list.** Seven hardcoded phrase replacements. Are they the right seven? Does replacing "proven track record" with "demonstrated experience" actually read better, or just differently? | A cosmetic layer nobody has evaluated, applied to every document |
| AL8 | **Measure the claim-grounding gate's false-positive and false-negative rate** across many real documents. It is calibrated against exactly one letter (see the inventory below). A gate tuned on one sample is tuned on noise. | Either it blocks good documents or it misses bad ones, and we would not know which |
| AL9 | **Decide what "customised" should mean.** Tailoring currently rewrites the summary, reorders experience bullets and writes a letter. It does not reorder skills by relevance, drop irrelevant experience, or adjust seniority framing. Is that the intended scope? | The product's central promise is undefined, so it cannot be judged met |

### Calibration inventory — every tuned value in these two paths

Recorded here because it is currently scattered across five files, and an audit
cannot begin without it. **Every number below was chosen by judgement, not
measurement.** Where a value has a real justification, it is noted.

**Alignment scoring** — `app/config.py`

| Constant | Value | Basis |
|---|---|---|
| `BASE_SCORE` | 25 | Arbitrary. Load-bearing though: it makes `0` unreachable, so `NULL` can mean "unscored". |
| `TITLE_MATCH` | 30 | Arbitrary. Largest single weight — the root of AL1. |
| `TITLE_PARTIAL_MATCH` | 15 | Arbitrary. Was previously equal to `TITLE_MATCH`, which made a single-word overlap score as highly as an exact title. |
| `SENIORITY_MATCH` | 15 | Arbitrary. Title-derived only, deliberately. |
| `LOCATION_MATCH` | 15 | Arbitrary. Weak in practice — most jobs still record only the country (D2). |
| `INDUSTRY_MATCH` | 15 | Arbitrary. |
| `SKILLS_MATCH` | 20 | Arbitrary. Whole-token matched via `_kw_hit()`. |
| `DESCRIPTION_MATCH` | 25 | Arbitrary. Was near-useless when 8% of jobs had text; now 85% do, so it is under-weighted. |
| `ALIGNMENT_SCORE_FLOOR` | 50 | Arbitrary. Controls what appears in My Matches — the single most user-visible number in the app. |
| Experience-level ladder | widens one level down | Reasoned: an exact match hid 17 of 21 Director-level jobs from a Director target. |
| Attribute filters | NULL-tolerant | Reasoned: unknown is not known-not-matching (§5 invariant 2). |
| `tier3` skills | first 10 only | **Unjustified** — arbitrary and order-dependent on a 44-skill profile (PF2). |

**Document tailoring** — `agents/job_preparation_agent.py`

| Constant | Value | Basis |
|---|---|---|
| Approval threshold | `score >= 8` of 10 | Arbitrary, and self-assessed by the same model that wrote the text. |
| `max_attempts` | 2 | Arbitrary. Determines how many chances the model gets to remove a bad claim. |
| Cover-letter length guard | 350 words | Arbitrary. |
| Bullet fail-safe | requires `-` or `*` | Reasoned: a letter with no bullets scans badly. |
| Fluff replacements | 7 hardcoded phrases | Arbitrary (AL7). |
| LLM calls per preparation | 4 | Not budgeted per-task — see L9. |

**Claim grounding** — `app/services/claim_grounding.py`

| Decision | Setting | Basis |
|---|---|---|
| Blocking severities | `credential` + `expansion` only | **Calibrated on one document.** The first version made every ungrounded acronym blocking and produced 11 findings on a broadly accurate letter; a gate that blocks everything gets switched off. |
| Advisory severities | `acronym` + `phrase` | Same single-document calibration. |
| `KNOWN_CREDENTIAL_TERMS` | ~30 named standards | Hand-picked. |
| Deliberate exclusions | `basel`, `six`, `safe`, `iso`, `pci` | Reasoned: each produced a false positive — the user lives near Basel, "six" matches the bare number, "safe" is ordinary English, "iso" needs its number. |
| Phrase rule | flag only if NO meaningful word is grounded | Reasoned: the stricter "all words must be grounded" flagged "German Language", a true statement. |
| Employer downgrade | applies to acronyms, never credentials | Reasoned: a regulation in the posting is a requirement, not evidence the candidate holds it. |
| `_STOPWORDS` / `_ACRONYM_ALLOWLIST` | hand-written | Arbitrary; grown from observed false positives. |

**Profile freshness** — `app/services/profile_change.py`

| Constant | Value | Basis |
|---|---|---|
| `REALIGN_DEBOUNCE` | 90s | Arbitrary. Should exceed a typical burst of profile edits. |
| Stale banner severity | `info` | Judgement: stale matches are a nuisance, not a fault. |

**Adjacent values these two paths depend on** (audited elsewhere, listed for completeness): `ABSENCE_STRIKES_TO_RETIRE` 2 and `MIN_STRIKE_INTERVAL` 3 days (reasoned — see the 714-job over-retirement in §Done); `STRIKES_TO_RETIRE` 2 for liveness; `DATA_STALE_AFTER_DAYS` 10 (reasoned — just over two weekly cycles); `DAILY_CALL_CAP` 200 per provider (set by direction).

---

## Job Sources — coverage

Audited 19 Aug for the first time. **Weakest area of the system.**

### Measured failure modes (24-source sample of the 158 dead, 19 Aug)

This **corrects an earlier claim** that the dead sources were "mostly
JavaScript-rendered recruiter sites". They are not. The largest cause is link rot:

| Failure mode | Share | Fix required |
|---|---|---|
| **HTTP 404 — the URL is simply dead** | 33% | reachability check + URL rediscovery |
| No job links in the returned HTML | 21% | wrong URL depth, or selector gap |
| JS-rendered SPA shell (Syngenta, PwC, admin.ch) | 12% | render with Playwright |
| Only 1-2 links found | 12% | selector gap |
| Redirects to an ATS (Oracle Cloud, Workday) | 8% | ATS adapter |
| **Has job links but still yields nothing** | 8% | **our own bug** — links found, then dropped |
| Unreachable / connection error | 4% | retry, then demote |

Verified the 404s are genuinely dead rather than user-agent blocking: every site
root returns 200. Hays' root even exposes 3 job links, so the site works and only
the registered path is stale. Computer Futures redirects to `/de-de/` — a locale
change, which is the country-specific-portal problem in miniature.

Two measured signals to build on:

- **A country/location query parameter predicts success.** 45% productive with one
  (42 sources) versus 29% without (189). The working Roche URL carries
  `?qcountry=Sw...` and the working Novartis one `?field_job_locat...`; their
  zero-yield siblings are the same search page without the filter.
- **Workday is 0 for 5.** SmartRecruiters is 3 of 4. ATS platform, not company
  size, decides whether the generic scraper can read a page.

### The qualification pipeline (JS1)

Replace "looks like a job board" with six ordered gates. Each records *why* it
failed, so a dead source can explain itself instead of merely being dead.

| ID | Gate | What it decides |
|---|---|---|
| JS1.2 | **Page identity** — is this a job *listing*, or a company homepage / careers landing page? | The user's core point: a source must be the job portal, not the website. Note URL shape alone is a weak predictor (26-38% productive across every shape), so this must read the page, not the URL. |
| JS1.3 | **ATS fingerprint** — from the URL, the *final* redirect target, and the page HTML | Routes to an adapter instead of the generic scraper. Only 10 of 231 reveal an ATS in the URL, but redirects expose more. |
| JS1.4 | **Country scoping** — does the source resolve to a country-specific listing? | For multinationals the generic career search returns global results that our CH filter then discards. Where the ATS supports it, derive the country-filtered URL rather than storing the unfiltered one. |
| JS1.5 | **Extractability** — can we obtain ≥N job links, escalating static → JS-rendered → API? | Separates "the page has no jobs" from "we cannot read this page". |

| ID | Item | Consequence if left |
|---|---|---|
| JS1.10 | **19 dead sources got no proposal** (NonStop, Antal, City of Zurich and others). Their navigation exposes no recognisable careers link and the common paths 404. Needs either a rendered fetch or manual repair. | 44% of dead sources stay dead |
| JS1.8 | **ATS adapters, ordered by registry count.** Workday first (0 of 5 productive, and it has a documented JSON search API), then Oracle Cloud / Taleo, then SAP SuccessFactors. Swiss-specific platforms (refline, ostendis, prospective.ch) need a survey — none currently detected, which is itself suspicious for a Swiss registry. | Whole platforms yield nothing regardless of how many companies use them |
| JS1.9 | **Investigate the "has job links but zero yield" case** — Tech-Jobs.ch returned 20 job links and produced nothing. This is our pipeline discarding usable results, not a bad source. Likely the quality filters or `_parse_job_links` normalisation. | We blame sources for our own defects, and the true coverage is understated |
| JS2 | **Triage the remaining dead sources by value once JS1 reports honestly.** Hays, Experis, Nigel Frank, Swisslinx, Harvey Nash are significant Swiss IT recruiters — but at least Hays is a dead URL, not a scraping problem, so triage must follow diagnosis rather than precede it. | Effort spent writing scrapers for sources that only needed a corrected URL |
| JS3 | **Coverage is concentrated.** 42% of all jobs come from the top 5 sources (Jobscout24, Jobs.ch, Syngenta, Alpha-Jobs, Michael Page). An employer posting only to its own JS-driven site is invisible. | One portal changing its markup removes a fifth of the catalogue |
| JS4 | **Registry hygiene.** Five LinkedIn entries exist, one a fake source named "Manual Applications" pointing at `linkedin.com/jobs/`. | Junk rows distort source counts and consume crawl time |
| JS5 | **228 sources are inactive and unassessed.** Nobody knows whether they were disabled deliberately or failed once and were forgotten. | Half the registry sits in an undefined state |
| JS6 | Surface per-source yield in the Job Sources tab — jobs found last run, last productive run — so a dead source is visible without a DB query. | Diagnosing coverage requires SQL |

---

## Source coverage — are we exhaustive? (requested 2026-08-20)

**Not started.** Everything so far has made the *existing* registry honest. It has
never asked the prior question: **is the registry the right set of sources at
all?** 459 rows accumulated by unknown means, and nobody has checked them against
what a Swiss IT leadership candidate would actually search.

| ID | Item | Consequence if left |
|---|---|---|
| SC1 | **Measure coverage against a known-good sample.** Take 30-50 real roles the user would want (from LinkedIn, from a recruiter, from the press) and check how many our registry would have found. That number is the actual coverage figure; everything else is a proxy. | We measure the health of what we have, never what we are missing |
| SC2 | **Audit the registry's provenance.** Where did 459 sources come from — seeded, discovered, hand-added? 228 are inactive with no recorded reason. Sources nobody chose deliberately are unlikely to be the right ones. | Half the registry is in an undefined state and cannot be reasoned about |
| SC3 | **Identify the structural gaps.** Known missing categories for the Swiss market: cantonal job portals beyond Geneva/Vaud, university and ETH-domain boards, executive search firms (Egon Zehnder, Heidrick, Korn Ferry), industry associations, and the big ATS-hosted employers whose careers pages we hold but cannot read. | Whole classes of employer are invisible regardless of how healthy the rest looks |
| SC4 | **Decide the aggregator-vs-direct policy.** 42% of jobs come from 5 aggregators. Aggregators give breadth cheaply but duplicate each other, lag the employer, and often strip the employer name. Direct company pages give authority and freshness at much higher maintenance cost. There is no stated position on the mix. | Coverage strategy is an accident of what happened to be added |
| SC5 | **A discovery loop for new sources.** `source_discovery.py` exists and is wired to nothing on a schedule. A registry that is only ever pruned shrinks. Adding must be as routine as validating. | The registry can only decay; monthly validation guarantees it |
| SC6 | **Per-source expected-yield baselines.** A portal that normally returns 300 jobs and now returns 3 is broken, but currently passes the yield gate on those 3. Coverage regressions inside a "qualified" source are invisible. | A source can quietly collapse by 99% and still be labelled healthy |

---

## Semantic matching — replacing enumerated keywords (raised 2026-08-24)

**Not started. Needs a decision before work begins.**

The observation: a role published as "IT Director" may equally appear as
"Technology Lead", "CIO", "Chief of IT", "Head of Digital". No hand-written list
can be exhaustive, so every list is a permanent source of silent misses. Measured
across runtime code: **570 enumerated terms at module level plus 897 in 160
inline lists — about 1,467 hand-written strings**, of which 128 sit inside the
job finder deciding what the user sees.

**Not all of these are the same problem**, and conflating them would waste effort:

| Kind | Examples | Enumeration verdict |
|---|---|---|
| **Structural / syntactic** — a finite, knowable set | URL shapes, HTML patterns, closure phrases, locale codes, ATS fingerprints | **Keep.** Finite, cheap, testable. A `<script type="ld+json">` block is not open-ended. |
| **Semantic / open-ended** — an unbounded space of ways to say the same thing | role equivalence, skill equivalence, domain relevance, seniority | **Hopeless.** Every list is a guess about how employers write. |

| ID | Item | Consequence if left |
|---|---|---|
| EX1c | **`experience_level` is capped at ~37%, not ~100%.** Measured across every available route (title, years-of-experience requirement, salary band): 63.4% of postings carry no seniority evidence at all. Not a parser gap — a property of what employers publish. Recorded because it is the strongest argument for AM1. | Any design assuming dense seniority data is built on sand |
| EX1b | **`skills_required` is still 0%.** Deliberately not filled by EX1: deciding that "led the Azure migration" evidences Azure is a semantic judgement, and a hand-written vocabulary would bake in exactly the brittleness SM1 exists to remove. Folded into SM. | Skill matching still runs on the profile side only |
| EX2 | **Captured descriptions contain raw HTML** (`<p>`, entities). Visible in the Inspect view. Feeds markup into scoring and into LLM prompts. Same root as D1. | Wasted tokens, noisy matching |
| EX3 | **Mojibake in imported skills** — "ITIL V3 professional â€“ IT Service Management". UTF-8 bytes read as latin-1 somewhere in document import. 2 rows affected. | Corrupt text reaches generated CVs |
| SM1 | **Decide the semantic-matching mechanism** (see options below). Everything else here depends on it. | Matching accuracy stays capped by how many synonyms someone thought of |
| SM2 | **Role/title similarity** — replace `TITLE_SYNONYMS` (21 terms, 5 roles) and `DISCIPLINE_SYNONYMS` (~60) with a similarity measure. This is where the user's example bites: "Technology Lead" and "Chief of IT" are invisible today. | The primary ranking signal misses most real phrasings |
| SM3 | **Description-derived matching** — 84% of live jobs now have real body text and scoring barely uses it (one binary signal that fires on 2 shared long words). Extract the requirements from the description and compare against the whole profile, not the target title. | The richest data captured is nearly unused |
| SM4 | **Skill equivalence** — `SKILLS_MATCH` is a binary whole-token hit, so "Kubernetes" ≠ "K8s" and matching 1 skill scores the same as matching 15. | Skill overlap is barely informative |
| SM5 | **Domain relevance for eligibility** — `UNRELATED_DOMAINS` (37 terms) rejects by naming bad domains, which cannot generalise to a domain nobody listed. | Wrong-field jobs slip through, right-field jobs get rejected |
| SM6 | **Keep a deterministic fallback.** Whatever replaces the lists must degrade to something explainable when the model is unavailable, and the score must stay auditable (`explain_alignment_score`). | An opaque similarity number cannot be debugged or trusted |
| SM7 | **Re-validate against AL2 labels after the change.** The whole point of the ratings is to show a change helped; switching mechanism without measuring repeats the original sin. | "Better matching" stays unfalsifiable |

**Mechanism options, with what each actually costs:**

| Option | Cost | Trade-off |
|---|---|---|
| **Gemini embeddings** (`gemini-embedding-001`, provider already configured) | ~1 embedding call per job, once, cached | Cheapest to build. **Conflicts with the stated "Gemini = vision only" policy** — needs an explicit decision, since embeddings are neither chat nor vision. |
| **Local ONNX embeddings** (`fastembed`, ~50-100MB) | one-off dependency, then free and offline | No per-call cost, no budget impact, no policy change. Adds a dependency; nothing ML-related is installed today (not even numpy). |
| **DeepSeek structured extraction**, cached per job | 1 chat call per new job (~650/week) | Richest output, but **exceeds the 200/day cap** on a weekly capture and needs batching or a raised cap. |

---

## Second market — UAE

| ID | Item | Consequence if left |
|---|---|---|
| UAE1 | **Register UAE job sources.** The country layer now resolves UAE / AE / Dubai / Abu Dhabi and the validation sweep accepts `--country UAE` (returns exit 3 today: no sources registered). Needs a seed list — Bayt, GulfTalent, Naukrigulf, LinkedIn UAE, plus the big Dubai/Abu Dhabi employers. | The multi-country claim is untested in practice |
| UAE2 | **Verify the finder end to end for a non-Swiss market**: capture, sweep, eligibility, alignment. The pipeline reads country from the registry throughout, but that has only ever been exercised with one value. | "Global by default" remains an aspiration rather than a measured property |
| UAE3 | **Check `_detect_location` and the city map for UAE** before trusting region filters there. Same root defect as D2. | Region filtering would be as weak in the UAE as it is in Switzerland |

---

## LinkedIn

| ID | Item | Consequence if left |
|---|---|---|
| LI1 | **Add LinkedIn to the weekly run.** `weekly_capture.py` has zero LinkedIn references, so the authenticated fetch runs only when clicked; data was 13 days stale at review. Depends on **B4**. | The best-quality source silently ages unless the user remembers |
| LI2 | **Remove or fix the unauthenticated LinkedIn source rows.** The weekly crawl does hit `linkedin.com` through the generic scraper, which LinkedIn gates, so those entries contribute nothing while consuming crawl budget. | Crawl time spent on a source that structurally cannot yield |
| LI3 | The authenticated path captures `posted_at_text` ("3 hours ago") but never parses it into `posted_at`. | LinkedIn jobs default to `estimated` dates while the real one is on screen |

---

## Job Finder — scoring and retirement

| ID | Item | Consequence if left |
|---|---|---|
| R1 | **Watch the first genuinely weekly retirement cycle** (Mon 24 Aug). Today's two runs were 23 minutes apart, which is what exposed the over-retirement bug. The corrected logic — two time-separated strikes plus a confirming liveness fetch — has not yet run with real week-long spacing. | The fix is verified by tests but not yet by a real cycle |
| R2 | **Consider excluding paginated portals from the sweep.** Jobscout24, Jobs.ch and Alpha-Jobs show only recent results, so their postings always eventually "vanish". Liveness confirmation now protects them, but sweeping them costs a fetch per suspect for no signal. | Wasted liveness fetches every week on jobs that were never withdrawn |

---

## LLM cost governance

| ID | Item | Consequence if left |
|---|---|---|
| L6 | Audit every existing LLM call site against the tier policy — MICRO unless vision is genuinely required. | Cheap tasks silently run on expensive tiers |
| L7 | **Remove the legacy provider dropdown** from the Dashboard UI and the `llm_provider` column on `auto_apply_credentials`. The backend ignores it; the UI still offers "Gemini / Claude". | UI promises a choice that does nothing |
| L8 | `.env.example` still lists `ANTHROPIC_API_KEY` / `LLM_PROVIDER`. Remove; document `DEEPSEEK_API_KEY`. | New environments get configured for a provider that no longer exists |
| L9 | Per-task call ceiling, distinct from the per-day cap: one capture or apply run should not be able to consume the whole daily allowance. | One runaway task starves everything else for the day |
| L10 | **Gemini token accounting is missing.** Call count is metered (which is what the cap enforces) but `tokens_in`/`tokens_out` stay 0 for Gemini — the SDK response is never read for usage. | Spend visibility is call-count only on the vision provider |

---

## Admin banner

| ID | Item | Consequence if left |
|---|---|---|
| B4 | Wire the **LinkedIn session invalid/expired** condition. The state is already computed in `linkedin_browser`; it needs to raise the issue. **Blocks LI1.** | Session expiry presents as fetches that quietly return nothing |
| B5 | Show **LLM budget remaining** on the Dashboard — the endpoint already returns it — rather than only warning at exhaustion. | Operator learns about the cap only when it bites |

---

## Automation & Batch Apply Pipeline

| ID | Item | Consequence if left |
|---|---|---|
| SCHED-1 | **Re-install Windows Scheduled Tasks (`CareerRevolution-WeeklyCapture` and `CareerRevolution-SourceValidation`).** Both tasks are currently `Not installed` in Windows Task Scheduler on this host. | Weekly job capture and monthly source validation never fire automatically |
| A3 | **Remove or wire `/admin/sources/sync-schedule`.** It records a frequency preference nothing reads. Its response now says so explicitly, but a stub that looks like a feature is still a trap. | Operator may believe they configured a schedule when they did not |
| ~~APP-CAP~~ | ~~A fixed per-application LLM cap of 6 stopped every Workday application (8–15 pages).~~ | **Fixed 2026-11-29** (operator decision): the budget follows progress — at most `MAX_LLM_CALLS_WITHOUT_PROGRESS = 3` calls without the form reaching a new page, with `MAX_LLM_CALLS_PER_APP = 30` as a hard backstop. The 200/day cap per provider is unchanged and still raises the banner. A budget pause is labelled `[llm_app_cap]` so it reads as a budget stop, not a portal failure |
| A4 | **Alert when the schedule stops firing.** The staleness banner catches it indirectly at >10 days, but nothing distinguishes "never installed" from "failing every week". Surface the Scheduled Task's last-run state. | A silently disabled task looks identical to a healthy one until data ages |

---

## Data quality

| ID | Item | Consequence if left |
|---|---|---|
| D1 | **Strip boilerplate from captured text** — cookie banners and navigation leak in via the `_readable_text` fallback (seen on EY, LinkedIn). | Scoring reads cookie policy as job requirements; wastes prompt tokens |
| D2 | **`_detect_location` must not fall back to the crawl country** (F4). Leave `None`; recover the city during capture. | Most jobs located "Switzerland"; region filter near-useless — Basel returns 13 of 1,919 |
| D3 | Normalise city variants at write time — "Zürich"/"Zurich" are stored separately and search compensates with an explicit variant list. | Filter logic accumulates spelling special cases |
| D4 | ~190 live jobs still have employer "Unknown"; ~15% still have no real body text. | A slice of the catalogue stays unscoreable |
| D5 | Only **640 of 1,919** live jobs have a real `posted_at` (33%). Many sites, LinkedIn especially, hide `datePosted` from unauthenticated fetches. Investigate per-source date extraction. | Two thirds of ages are `estimated`, capping how precise the 7-day model can be |
| D7 | ~~"Full description" is a length test~~ **Done 2026-12-02.** Evidence verdict in `posting_text.py`, stored in `text_defect` (CLAUDE.md §5). 1,549 job-room extracts re-captured (1,542 gained their text, 194 found withdrawn); 2,620 short postings re-captured with the corrected capture (879 improved, 153 closed on evidence); 1,118 garbled texts repaired. Live 21,590, of which 20,582 have their own text; My Matches 1,361 → 1,444 (92 entered, 9 left, 0 eligibility changes). **Open:** jobs.coop.ch (479 held) and jobs.geberit.com (20) publish no readable text in the page — find where Coop keeps it, read Geberit through its builder API; company.sbb.ch information pages are stored as jobs; 1,367 live postings show no recognised role phrase (matched, mostly real). | Held Coop/Geberit jobs retire as `no_description` after 3 days |
| D8 | ~~Role text and company text are not separated~~ **Done 2026-12-02.** `company` and `offer` zones (multilingual headings as data, recognised in flattened text), sentence-level classification of untitled text, three guards (employer section ends at the first role sentence; employer text capped at half a posting; a sentence naming the job title stays). Scoring reads `role_text()`. Measured over 20,203 jobs: 6.1% of characters are employer text, 901 scores lower, 0 eligibility changes. Open: the company text is not yet fed to the company profile or the cover letter. | — |
| D9 | **Location scoring reads the body text, by accident of layout** (measured 2026-12-02). The scorer gives 15 points when the profile's desired location occurs in the posting text; with D8 the contact block no longer counts, so a job whose only address was its recruiter's contact (IT-Businesspartner HR, 59 → 40) loses them. Reading the job's location fields instead was tried and rejected: for a country-level target ("Switzerland") every job in a per-country catalogue qualifies — 14,273 scores rose, My Matches went 1,424 → 2,322 with unrelated roles (electricians, a postdoc) — and many stored locations are the crawl-country fallback (D2), not evidence. Fix: score location only at city/region granularity from structured fields once D2 is fixed; a target the whole catalogue satisfies scores neutral. **Root cause of much of D2, measured 2026-12-02:** `_detect_location` matches foreign places as substrings, and "usa" is inside "Zusammenarbeit": 1,565 of 1,674 live jobs labelled "International" match only that way. Fix with whole tokens, then re-derive. For a country-level target 2,085 of 19,669 eligible jobs get location points by wording; approximate My Matches: 1,360 today, 876 if location is neutral at 0 points, 4,456 if every job gets 15. Order is the same in the last two; the choice also sets the floor. | Location points reward wording, not place |
| D6 | **Unretrieved Playwright futures.** Capture logs `asyncio: Future exception was never retrieved / TargetClosedError` several times per crawl — browser teardown races task cancellation. | Real Playwright failures are indistinguishable from this noise |

---

## Test safety — standing rules

| ID | Item | Consequence if left |
|---|---|---|
| T2 | **Standing rule:** any service helper that falls back to `SessionLocal()` when given no session must be added to the conftest seal, or take a session explicitly. Correct for background workers, wrong for tests. Two leaks found this way already — the LLM budget and `reap_orphans`. | Silent production-database writes from the test suite |
| T3 | Consider a global conftest guard that fails any test attempting an outbound socket, rather than sealing module by module. | The next unmocked network call is found by a bill, not a test |
| T4 | `tests/test_e2e_pipeline.py` still reports 2 collection errors — a manual script whose functions take positional args pytest reads as fixtures. Documented as expected, but it trains the eye to ignore errors. | A real collection error could hide among the accepted ones |

---

## Found while fixing the audit findings — 2026-11-26

Not in the original report. Each surfaced because a test was written, which is
the argument for writing them.

| ID | Item | Consequence if left |
|---|---|---|
| ~~AA-CRASH-1~~ | ~~`_get_app_data` read `application.company_name`, `.job_title` and `.city` — **none of which are columns**. `app/main.py` assigns them onto the instance when building a response, so they exist only on rows that came back through an endpoint. On a manually added application (paste a job URL, no `job_opportunity_id`) nothing ever set them, and this raised `AttributeError` before `run_automation` reached its own try/except.~~ | **Fixed 2026-11-26.** Auto-apply 500'd for *every* manual entry — a documented feature (CLAUDE.md §2 Tab 4, "Manual Add"). Found by a test, never by a user, because the traceback never reached the UI |
| ~~AA-MODAL-1~~ | ~~`showInterventionModal` was defined and exported and **called by nothing**. The user got a toast and no way to answer, while CLAUDE.md §2 described a prompt modal that resumes the automation.~~ | **Fixed 2026-11-26** as part of MT-1. The documented human-in-the-loop handler did not exist in practice |
| AA-SHADOW-1 | The intervention field list reads the light DOM only. Verified working on a controlled form (labels, `aria-label`, `placeholder`, `required`, `filled`, hidden inputs excluded) but it returned 0 fields on job-room.ch and jobs.smartrecruiters.com, whose inputs are inside web components or hydrate later. | The screenshot still shows the page, so the diagnosis degrades rather than breaks — but a field list that is silently empty on the two biggest portals is a half-answer. Needs a shadow-root walk and a settle wait |
| ~~AA-RESUME-1~~ | ~~"Resume Automation" stored the answer and nothing read it.~~ | **Fixed 2026-11-26** with APP-1 — a resume relaunches the run; a code or activation link is used by the email-verification step, a CAPTCHA answer cannot be (a fresh browser gets a fresh CAPTCHA) |
| DQ-RETIRE-1 | **360 jobs are `is_live = False` with no `closed_reason` or `closed_at`**, all from the April 2026 crawls — retired by a path that predates the retirement invariant. 304 of them carry orphaned, never-scored `JobMatch` rows defaulting to `is_eligible = True`. Harmless to My Matches (live-only), and the empty-state counter now joins on `is_live`. Needs a dry-run-by-default backfill setting `closed_reason = 'legacy_unrecorded'`. | Any report of *why* jobs closed is wrong by 360 rows, and "retired without a reason" is indistinguishable from a bug |
| LI-LIVE-1 | LinkedIn carries **its own copy of the closure rules** (`_inspect_guest_posting_fast`'s marker list) instead of calling `job_liveness.verdict_from_response()` — invariant 12. It also retires on a single guest-API 404, at capture in `_save_jobs` and in `validate_linkedin_liveness`. The guest API 404s for nonexistent ids, which is how the test exposed REG-1; whether it also 404s under rate-limiting is unverified. | Two surfaces that can disagree about whether the same job is open, and a retirement rule with none of Stage 2's guards. Pairs with REG-3 |
| T5 | **~150 older files in `uploads/1/applications/1/`** are very likely months of the same prepare-test PDFs (test user #1 and the owner share an id), written before the suite was redirected. Today's 77 were quarantined in `scratch/quarantine_uploads_2026-11-26/`; the older ones were left for the owner to judge. Separately, `liveness_sweep_worker` has unreachable code after its `return` (`if False:` block). | Clutter in the user's real folder; dead code reads like logic |
| OPS-1 | Two processes were listening on port 8010 on 2026-11-26 (PIDs 18152 and 4996), likely one left behind by a restart. | Requests may hit the stale one, which runs old code |
| JR-INGEST-1 | Ingestion stores job-room ads without their API status and reports every company-less ad as "Swiss Employer (RAV Job-Room)", and the catalogue holds the RAV sign-up page (`/aav`, job 2210) as a job. Capture should keep `status` and the resolved apply URL it already has in hand (§0.5), so the sweep and the apply path need not re-ask. | Each apply and each sweep pays one API call the ingester could have saved; one non-job sits in the catalogue |

---

## End-to-end audit — 2026-11-26

Requested by the user before opening the app to more than one account. Every
finding below was **reproduced** against commit `83f63ec`, the running instance
on port 8010, and the live `career_revolution.db` (12,866 jobs, 9,258 live,
12,801 matches, 9 real applications) — none is inferred from reading alone.
Full report: https://claude.ai/artifact/BMPY9FTKmjaeVxSYJKUPYJ

Verified healthy, so nobody re-audits it: all 123 endpoints authenticated bar
the 7 expected public auth routes; resource lookups owner-scoped; admin guards
present on every shared-`JobSource` mutation; browser profiles per-user;
`CREDENTIAL_ENCRYPTION_KEY` fails loud.

### Critical — must land before a second account exists

| ID | Item | Consequence if left |
|---|---|---|
| ~~SEC-1~~ | ~~`/uploads` static mount served every user's CV, certificate, photo and generated application PDFs with no token.~~ | **Fixed 2026-11-26** — see §Done |
| ~~SEC-2~~ | ~~Uploads accepted any extension and any content; same-origin serving made that a stored-XSS chain into the `localStorage` bearer token.~~ | **Fixed 2026-11-26** — see §Done |
| ~~SEC-3~~ | ~~Mass assignment in `PATCH /applications/{id}` — all 16 columns writable from an unvalidated dict, including `user_id` and `grounding_flags`.~~ | **Fixed 2026-11-26** — see §Done |
| ~~MT-1~~ | ~~Auto-apply launched a non-headless browser, opening a Chromium window on the server's desktop.~~ | **Fixed 2026-11-26** — see §Done |

### High

| ID | Item | Consequence if left |
|---|---|---|
| ~~REG-1~~ | ~~304 eligible jobs with a NULL `alignment_score`, invisible in My Matches while counted as scored.~~ **Corrected:** all 304 belong to jobs that are no longer live, which My Matches already excludes — they were never hidden from the user. The real defect behind the label was in LinkedIn `align_jobs()`. | **Fixed 2026-11-26** — see §Done |
| REG-2 | **Suite is red: 7 failures** (9 at audit time; the two LinkedIn alignment failures were REG-1 and are fixed). The prepare-pipeline cluster fails with `StopAsyncIteration` — the mocks ran out of responses, meaning LLM calls per application *went up* and nobody measured by how much. | A red suite stops being evidence; a real regression hides in the accepted noise. An unmeasured call-count rise is a bill |
| ~~APP-1~~ | ~~Auto-apply ran inside the HTTP request.~~ | **Fixed 2026-11-26** — see §Done |
| ~~APP-2~~ | ~~85.5% of live jobs fell to `generic`; job-room.ch alone was 56% of the catalogue.~~ | **Fixed 2026-11-26** for job-room — see §Done. The remaining generic load moved to its real destinations: see APP-3 |
| MT-2 | **The LLM budget is global, not per user** ([app/services/llm_budget.py:154](app/services/llm_budget.py:154) takes no `user_id`). One user exhausts the 200/day cap for everybody. | The first multi-user day is the day the app stops working for everyone but the heaviest user |
| SEC-4 | **`SECRET_KEY` fallback is forgeable** — `auth.py` reads `os.getenv` at import and falls back to the dev default committed in the repo. Verified the uvicorn path *does* load the real key, so this is latent rather than currently exploitable; 3 script entry points bypass `load_dotenv`. | Any token signable by anyone with the repo, the moment load order changes. Supersedes X1 |

### Medium

| ID | Item | Consequence if left |
|---|---|---|
| SEC-5 | Wildcard CORS (`allow_origins=["*"]`, [app/main.py:104](app/main.py:104)) and a global handler returning `f"Internal Server Error: {str(exc)}"`, which leaks paths and query fragments. | Internals handed to any origin that asks |
| ~~MT-3~~ | ~~Auto-apply concurrency guard was per application, not per user.~~ | **Fixed 2026-11-26** with APP-1 |
| REG-3 | `STRIKES_TO_RETIRE = 1` ([app/services/job_liveness.py:368](app/services/job_liveness.py:368)) contradicts its own test and three CLAUDE.md sections that state two. The rationale comment is sound and the data supports it for HTTP 410 and explicit expiry — **not** for a bare 404. | Code and stated rule disagree; whichever a reader trusts, they are wrong half the time |
| ~~ENG-1~~ | ~~`max_upload_size_mb` is never read.~~ | **Fixed 2026-11-26** as part of SEC-2 |
| ENG-2 | **0 of 31 dependencies pinned**, no lockfile. | The next `pip install` is a different application |
| ENG-3 | 17 query-inside-loop sites (§0.4), synchronous `requests.*` in 11 service modules blocking the event loop, and `scripts/sweep_job_liveness.py:75` hardcodes `user_id == 1`. | Latency now; wrong results the moment user 2 exists |

---

## Security / correctness

| ID | Item | Consequence if left |
|---|---|---|
| X1 | **`SECRET_KEY` single source of truth** (F5). `auth.py` reads `os.getenv` at import and ignores `settings.secret_key`, falling back to the dev default committed in the repo. Fail fast when unset outside development. | Tokens forgeable if `.env` is missing or load order changes |
| X2 | Documented login in CLAUDE.md (`SecurePass123`) does not work. Decide the real credential story for user 1. | Onboarding and smoke tests blocked |
| X3 | Frontend hardcodes `http://localhost:8010` ([app.js:4](simple_frontend/app.js:4)). Make paths relative — FastAPI already serves the frontend from its own origin. | `deploy.sh` and `ecosystem.config.js` cannot be used |
| X4 | `datetime.utcnow()` deprecated across the codebase (thousands of warnings per suite run). | Breaks on a future Python; drowns real warnings |

---

## Product decisions open

| ID | Question |
|---|---|
| P1 | **Second country.** All sources are Swiss; the resolver offers 13. Adding Germany is a data task now, not an engineering one — but JS1/JS2 suggest fixing Swiss coverage would yield more than adding breadth. |
| P2 | **Orphaned agents** (F6). `forum_finder_agent` is complete but wired to nothing. `interview_preparation_agent` and `network_agent` are **truncated fragments that are not valid Python** and could never have been imported. Promote interview prep to a real tab, or delete? |
| P3 | **Admin UI** (F7): ~10 `/admin/*` routes have no interface; the panel sits in `simple_frontend_backup_admin`. Restore or drop? |

---

## Done

| Date | Item |
|---|---|
| 2026-11-26 | **APP-2 — job-room.ch, 56% of the catalogue, resolved to where one actually applies.** Every job-room ad went to the `generic` strategy, which drove the job-room page itself — but a job-room ad is a listing, not a form: its public API names an `applyChannel` elsewhere. Measured on a random 200 live ads before designing anything: **36.5% were CANCELLED or ARCHIVED at the source** while live in My Matches, because the HTML liveness check saw an Angular shell answering 200; of the published ones, **33% resolve to jobs.ch or a known ATS**, 33% to jobscout24.ch, 12% to jobup.ch, 20% to employer sites and 2% are e-mail/post only; and **38% of `formUrl` values had no scheme**, so every host check failed on them silently. New `app/services/job_room.py` answers "is it open?" (three-valued — an unanswered request or an unfamiliar workflow status is UNKNOWN, never closed) and "where does one apply?", once, for both callers: `JobLivenessService.check()` consults it before fetching HTML (tier TAPI), so the sweep, the just-in-time check at apply and batch apply all share one rule (invariant 12), and `run_automation` resolves the ad before any browser starts — a URL is applied at with its ATS re-detected, a withdrawn ad is retired with no browser, an e-mail/phone/post channel becomes an intervention naming it (the app does not send e-mail on the user's behalf), and an unreachable API stops rather than falling back to the job-room page. Also fixed: **`_detect_ats` matched substrings of the whole URL**, so `ictjobs.ch` was routed to the jobs.ch strategy and any tracking parameter naming a portal could misroute a link; it now matches the host. Verified live against real ads (cancelled → dead via TAPI, published → alive, each resolving to its destination). `scripts/sweep_job_liveness.py` gained `--host`; a dry run over the 120 oldest job-room jobs found 80 dead, all decided by the API. Not applied — JR-SWEEP is the owner's call. 40 tests in `tests/test_job_room.py`; 8 mutations, all detected. Stated plainly: this does not make job-room "supported"; it sends each ad to its real destination, which puts a third on proven adapters and makes the rest measurable (APP-3). |
| 2026-11-26 | **APP-1 + MT-3 + AA-RESUME-1 — auto-apply moved off the request, and the ways an application got permanently stuck.** `POST /applications/{id}/apply` awaited `run_automation()` inside the request; a multi-minute run outlived every browser and proxy timeout, so the user saw a failure for a run still going, with no id to follow. It now validates synchronously (so errors are immediate and specific), queues an `auto_apply` background task, and returns 202 with a task id; the existing status poller reports the outcome and opens the intervention modal. Around it sat the actual "stuck" mechanics: a worker that died left the row `applying`, and the endpoint refused every later run as "already running — check the browser window"; a server restart did the same, forever. Now the guard is a live task, not the status; a crashed worker releases the row with its reason; `reap_orphans()` releases rows a restart interrupted; and the poller stops on any terminal state instead of polling forever after a failure. **Resume** stored the answer and stopped — nothing read it and nothing restarted. It now relaunches, hands the answer to one run (then clears it, so a stale one-time code is never re-typed), and the email-verification step uses a code or activation link before polling the inbox. It refuses anything not actually paused, so it cannot become a side door around the §0.9 gate, and the code is not echoed into the log. **MT-3**: one apply browser per user across `auto_apply` and `batch_apply`, since they share one Chromium profile. **Found on the way: `find_active(db, user_id, ...)` ignored `user_id`**, so every per-user guard was global — one user's batch blocked everyone's and handed them its task id. Scope is now explicit: `None` for shared-table crawls, a user id for per-user work. Three agent messages that said "solve it in the open browser window" were rewritten for headless reality. **Also found: the test suite reached production.** The four old `TestAutoApply` tests, once the endpoint launched tasks, ran the real `launch()`, which opens its own `SessionLocal`: production task #1 was overwritten and the worker ran `run_automation(1)` against the user's **real application #1**, stopped only because it was `needs_review`. Separately, two liveness tests had been driving **real Chromium sessions to linkedin.com on every full run** (one patched the wrong import name, one patched nothing) — visible windows before MT-1, found because MT-1's evidence capture photographed the sign-in page into the user's folder. And test user #1 shares the owner's id, so prepare tests and the SEC-2 tests wrote 77 files into the real `uploads/1/`, including the SEC-2 XSS payload stored during a mutation run. Fixed with three conftest seals (no real `launch`, no real apply browser — which fails the offending test loudly — and uploads redirected to a temp dir) and by routing all four hardcoded `"uploads"` roots through `settings.upload_base_path`. Verified: `uploads/` stays at 378 files across a full run; production task #1 untouched since. One env-var test had been calling `importlib.reload(app.config)`, which replaced the global `settings` object and made a later test order-dependent — replaced with a throwaway `Settings()`. 23 new tests in `tests/test_auto_apply_background.py`; 6 mutations, all detected. Production damage, stated plainly: task #1's `started_at`/`finished_at`/`result` were overwritten (an August `enrich_jobs` row, bookkeeping only) and application #1's `intervention_message` was rewritten with the gate's own text; no browser ran against a real employer. |
| 2026-11-26 | **REG-1 — LinkedIn alignment reported jobs as scored while leaving them NULL, and retired jobs from inside a scoring pass.** The audit's framing was wrong and is corrected in place: the 304 NULL-score eligible rows all belong to jobs that are no longer live, which My Matches already filters out, so nothing was hidden from the user. They are April 2026 leftovers (DQ-RETIRE-1). The defect the label pointed at was real, though, and was what kept two tests red: `LinkedInBrowserService.align_jobs()` called LinkedIn's guest API for up to 20 rows, retired any job that answered 404, `continue`d past the scoring, and returned `{"scored": len(rows)}` regardless. So a **scoring** stage was retiring jobs on one HTTP response with none of Stage 2's guards, and making up to 20 blocking requests in what `request_realign()` runs after every profile edit. The tests exposed it by accident: their fake job ids 404 on the real API, so both jobs were retired mid-alignment. Alignment now fetches nothing — capture (`_save_jobs`) and `validate_linkedin_liveness` already do that work — `scored` counts scores actually written, and the two per-row queries are pre-loaded (§0.4). The empty-state counter joins on `is_live`, so a score on a retired posting can no longer tell a user scoring has happened. Production check: 0 live LinkedIn jobs had a NULL score and 0 opportunities carry the 404 closure reason, so no measurable damage had landed yet. 3 new tests; 2 mutations (network branch back, `len(rows)` back) detected by 5 tests. Suite red count 9 → 7. |
| 2026-11-26 | **MT-1 — the apply browser opened a window on the server's desktop.** `launch_persistent_context(..., headless=False)` was hardcoded, and that one argument was the whole multi-user blocker: on a hosted instance there is no desktop to open Chromium on. Worse, the instruction it produced — "check the browser window" — was already impossible to follow **locally**, because the context is torn down before the user is asked anything. Now headless by default (`settings.auto_apply_headless`, `AUTO_APPLY_HEADLESS=false` to watch a run while debugging a portal), using the same stealth flag set `linkedin_browser` has been running headless against LinkedIn for months rather than a guessed one. A mistyped value stays headless with a warning rather than raising at import — a debug flag must not take the server down, and must never be read as "open a window". **The replacement for the window**: on any intervention, `_capture_intervention_evidence` records a full-page screenshot plus the URL, title and visible editable form fields (label, type, required, filled) *before* `context.close()`, since afterwards there is nothing left to photograph. Stored under the user's own upload directory and served only through `GET /applications/{id}/intervention/screenshot`, authenticated and owner-scoped — it is a picture of a page the user was signing into. The status endpoint returns `has_screenshot`, not a path, because a path in a response is a path a client eventually fetches directly (SEC-1). Every capture is best-effort: a diagnostic may not break what it describes (§0.8), and the previous run's evidence is cleared before a new one starts, because a stale screenshot is worse than none. Both intervention exits — the orchestrator's result and the LinkedIn session failure that returns before it — go through one `_attach_evidence` helper. **That helper exists because of mutation testing**: with the decision inline in the browser session, disabling it left the suite green, and a source-level assertion could not catch it either because the same attribute name appears on the line that *clears* the screenshot. 32 tests in `tests/test_headless_autoapply.py`; 7 mutations run, 2 initially survived, both now caught behaviourally. Verified headless against live job-room.ch and jobs.smartrecruiters.com (screenshots 22 KB and 1,014 KB) and field extraction against a controlled form. Two defects fell out of writing the tests — see AA-CRASH-1 and AA-MODAL-1. |
| 2026-11-26 | **SEC-3 — mass assignment: every column of an application was writable from the request body.** `PATCH /applications/{id}` took `updates: Dict[str, Any]` and applied it with `if hasattr(application, key): setattr(...)`, so the body decided which columns changed. Two exploits, both reproduced: `{"user_id": 2}` handed the application — and its tailored CV, which names the employer — to another account; and `{"status": "prepared", "grounding_flags": null}` **cleared the §0.9 hallucination gate**, marking an unreviewed document ready to send. The second is the expensive one: that gate exists because a fabricated claim reaches a real employer, and it had a client-side off-switch. Replaced with an `ApplicationUpdate` model carrying the five fields the Applying Engine actually sends, `extra="forbid"` so an unaccepted field is a 422 naming it rather than a silent no-op, and a validated status set in which `needs_review` is a verdict the gate reaches, not a state a client assigns itself. `cv_path` and `cl_path` are no longer writable either, which matters because they are paths the new materials route *reads* — a settable one would have turned an authenticated download into arbitrary file read (the route verifies the resolved path sits under the upload root regardless). **Found a second instance the audit missed**: `PUT /profile` takes a bare `dict` through the same `setattr` loop, so `{"user_id": 2}` would have reassigned the profile row; `PROTECTED_PROFILE_FIELDS` in `profile.py` now rejects identity and audit columns at the service layer, where every caller passes through, and `profile_picture_url` is refused at the endpoint because it is read back off disk when a CV is rendered. 17 tests in `tests/test_mass_assignment.py`; 2 mutations applied and both detected, and one test that passed under mutation was found vacuous — "user_id" appears in the body of a *successful* PATCH too, so it now asserts on the error detail. |
| 2026-11-26 | **SEC-1 + SEC-2 — private files were world-readable, and any file was uploadable.** `app.mount("/uploads", StaticFiles(directory="uploads"))` served every user's CV, certificate, photo **and generated application PDFs** to anyone who could reach the port. Proven live before the fix: an unauthenticated GET returned a 233,924-byte .docx, HTTP 200. The UUID filename was the only protection and the app published it (`profile_picture_url`, and the Documents tab built the URL client-side). By count the larger half was the generated materials — **319 files** under `uploads/1/applications/<id>/` with date-stamped, guessable names; a *tailored* CV is more sensitive than the original because it names the employer. Combined with the absence of any extension or MIME check, this was a complete stored-XSS chain: upload `x.html`, fetch it from the app's own origin, read the bearer token out of `localStorage`. **The mount is gone**, with a test asserting on the app's own route table so it cannot return under another name. Three authenticated routes replace it — `GET /documents/{id}/file`, `GET /applications/{id}/materials/{cv|cover_letter}` (`which` selects a *column*, never a path), and an authenticated stand-in at the old `/uploads/{user}/{type}/{file}` shape, because `profile_picture_url` rows already hold that URL and it doubles as the on-disk path read by `_get_image_data_uri`. New `app/services/upload_validation.py` owns one table serving both halves of the same question — what may be stored, and what it is served as: an extension allowlist (honouring `settings.allowed_file_types`, which existed and was never read), **magic-byte verification** so a renamed payload is caught by its content, the `max_upload_size_mb` cap (also never read — ENG-1), `nosniff` plus `attachment` for anything not provably inert, and a served content type taken from our table rather than the caller-supplied `mime_type`. Filenames are sanitised at the boundary, which also closes the XSS via `original_filename` rendered into `innerHTML`. `save_document` carries the same guard, because scripts reach it too. Frontend: `<img>` and `<iframe>` cannot send a bearer token, so elements now carry `data-auth-src` and a MutationObserver swaps in a blob URL — nothing has to remember to call a hydrator, which is the only version of this that survives 7,000 lines of templates. 33 new tests in `tests/test_upload_security.py`; 3 mutations applied, all 3 detected (9 red). Verified live on a second instance: 401 anonymous on every path, 200 with a token, 404 cross-user. Also surfaced: 319 of 328 files on disk have no owning `user_documents` row, so they are now reachable only through the application-materials route — orphans went from public to unreachable. |
| 2026-10-30 | **AL-GAME-1 + AL-GAME-2 + PD-TAILOR-1 + PD-TAILOR-2 + AA-GATE-1 + AA-BATCH-1 + AA-BATCH-2 — alignment density, ATS CV tailoring, and batch prepare/apply pipeline with safety gate.** Removed the `.limit(10)` cap in `ProfileGovernanceService.get_user_governance` so all 41 non-language skills participate in `tier3_keywords` and expanded executive IT/Digital synonyms (`CIO`, `CTO`, `CDO`, `CISO`, `Leiter Informatik`, `Head of Digital Transformation`). Upgraded `explain_alignment_score` from binary keyword hits to graduated density scoring for both skills (1→8, 2→13, 3-4→17, 5+→20 pts) and experience-description vocabulary overlap (2-3→11, 4-6→18, 7+→25 pts), plus compiled regex caching (`_KW_PATTERN_CACHE`) and `bulk_update_mappings` so re-scoring 3,495 live jobs completes in ~4s (3,203 eligible, 424 >= 50%, 81 >= 75%). Added `_prioritize_skills_for_job` and `_select_persona_directive` to `JobPreparationAgent` so tailored CVs front-load job-matching skills while keeping 100% of grounded profile skills and dynamically weight Regulated Enterprise vs. Commercial/Advisory vs. AI/Data personas. Enforced the `needs_review` safety gate (`AA-GATE-1`) in `POST /applications/{id}/apply` (409 `grounding_review_required`) and `AutoApplyAgent.run_automation`, and promoted reviewed edits to `prepared` in `PATCH /applications/{id}`. Added `batch_prepare_worker` (`POST /applications/batch-prepare`) and `batch_apply_worker` (`POST /applications/batch-apply`) with UI buttons and progress bars on Job Finder and Applying Engine. 7 new tests in `tests/test_batch_and_tailoring_upgrades.py`. |
| 2026-08-25 | **Boilerplate removal — the posting, not the page it arrived on.** The catalogue's most common decision keywords were `provider, discovered, cookie, switzerland, opens, consent, analytics, google, linkedin` — cookie banners and navigation ranked above anything about the roles. New `text_boilerplate.py` removes it by **repetition, not by blocklist**: text appearing verbatim across many postings is not specific to any of them, which needs no maintenance and works in German and French without being told they exist. Two passes — catalogue-wide, then per-source, because a template belongs to a website ("Discovered via Michael Page IT" is 100% of that source and 1.5% of the catalogue). **1,732,506 characters removed, 17.7% of the corpus**, stored in a new `description_clean` alongside the raw text rather than replacing it, since cleaning is inference and destructive inference over the primary alignment signal cannot be undone. Three findings on the way: the captured text has **zero newlines** (capture flattens the page), so a line-based splitter saw each posting as one unique line and removed 1.6% while changing no keyword — it now splits on sentences; the 240-char length cap was *protecting* the worst offenders, a 1,259-char cookie block on 22 postings and a 2,098-char nav menu on 22 more, so length was dropped as a discriminator with `MIN_KEEP_RATIO` left to protect the one case it mattered; and cleaning **removed false attributes** — `city` 992→928 and `workload_pct` 1,125→1,089, because the "similar jobs" sidebar was donating another job's Pensum, recorded as `observed` because a sidebar states things as confidently as a posting does. `--redo` rebuilds refinement from cleaned text. Scoring and eligibility now read `_scoring_text()`. 13 tests, 6 mutations verified. |
| 2026-08-24 | **Stage 1c — refinement, with provenance.** A new pass that reads the captured body a second time and derives what the posting *implies*: seniority from a years-of-experience requirement or a salary band, a workload from a Swiss `Pensum`, the city from an address line, and the terms that discriminate this posting from the catalogue. Fetches nothing — bodies are stored, so `scripts/refine_jobs.py` sweeps 2,583 jobs in seconds and can be re-run whenever a parser improves. Measured: `experience_level` 23%→34%, `city` 0%→38%, `workload_pct` 0%→43%, `employment_type` 0%→100% (60% of it observed), `decision_keywords` 0%→94%. **The load-bearing part is `field_provenance`**: every value records whether it was `observed`, `inferred`, or `assumed`, and `GET /jobs/search` treats an assumption exactly like NULL. Without that, filling 1,805 silent postings with "Permanent" would have dropped a Contract search from 2,037 results to **245** — 1,792 jobs hidden behind a value nobody observed, which is the 791-Hybrid defect at four times the scale. Verified against the live catalogue, then pinned as a test. Also separated three axes that had been conflated: `job_type` (permanent/contract), `employment_type` (full/part-time) and `work_mode` (remote/hybrid/on-site). 31 new tests; **10 mutations run, 2 survived** and exposed tests passing for the wrong reason — one where a digit guard and a 30-year ceiling were doing the work my sentence-scope rule claimed, and one where negative IDF already buried the words my document-share cut was supposed to remove. Both replaced with cases only the rule under test can satisfy. Found and fixed a ``-written-through-a-heredoc bug for the **second** time in this codebase — it becomes a literal 0x08 byte, invisible in an editor and in grep, and made the keyword extractor return an empty dict for every input; there is now a test asserting no control characters survive in the module source. |
| 2026-08-24 | **EX1 — structure extracted from the text we already hold.** The root cause was ordering, not capability: `_detect_job_metadata` ran in Stage 1 against the listing *teaser*, the real body arrived in Stage 1b minutes later, and nothing ever re-read it — we had fetched the answer and thrown it away (§0.5). Capture now re-derives the attributes from the captured body, fill-only so a known value is never cleared by a body that simply does not repeat it (§5 invariant 2). New `app/services/job_structure.py` extracts pay deterministically — no model call, because a salary line is a number next to a currency, not a judgement. Measured over 2,583 live jobs: **`work_mode` 2.7% → 21.4%, `job_type` 5.1% → 28.8%, `salary_range` 0% → 9.3%** (241 rows, from zero). Eyeballing the first real pass caught seven wrong salaries, each now a test: a date read as pay (`Added 24/07/2026` → `EUR 2'026`), a US decimal range truncated to its low figure (`$198,800.0 - $345,400.0` → `USD 198'800`, halving the offer), 22 currency-less rows all lifted from a "similar jobs" sidebar so three unrelated postings shared one figure, a monthly bonus labelling an annual salary "/ month", a Swiss `132 000 CHF and 198 000 CHF` matching as a single figure, a £1,500 referral bounty, and a company statistic too large to be a wage. 25 new tests; 5 mutations verified, 2 of which initially survived and exposed vacuous tests — one of them a plausibility floor that `_AMOUNT` made unreachable, i.e. dead code reading as a working guard. |
| 2026-08-24 | **Fixed: frontend changes were invisible behind a stale cache.** `index.html` referenced `app.js?v=12` with the version hardcoded; nobody bumped it, so every browser that had ever loaded the app kept serving the cached copy and simply did not see new features — correct code, deployed, invisible. The Inspect button was live for an hour before this was noticed. `/` is now served by a route that rewrites `?v=` from the assets' modification times and sends `Cache-Control: no-store` on the HTML, so a version that has to be maintained by hand no longer exists. |
| 2026-08-24 | **Inspection views — job extraction and profile mapping.** New `GET /jobs/{id}/detail` and `GET /profile/mapped`, plus an "Inspect" button on each job card and "How it's mapped" on the Dashboard. The job view shows what was captured AND what was not derived, each blank field carrying the reason, alongside the score breakdown. The profile view shows what the app holds next to the much narrower set matching actually uses. Both exist to make quality visible before anyone tunes scoring against it. Immediately surfaced: 1 of 6 derived fields populated on a typical job; tier3 matching runs on 7 of 36 skills, and they are the wrong 7 (AI tooling, not IT leadership); descriptions carry raw HTML; two skills are mojibake. |
| 2026-08-24 | **AL1 — alignment scoring audit and rebuild.** Made the score explainable (`explain_alignment_score`, one implementation shared with the scorer) and measured it over 1,919 live jobs. Findings: the exact-phrase title match fired on **1 job in 1,919**, so the most heavily weighted signal contributed nothing; "HR manager", "Junior communications manager" and "Strategy consultant" all scored **98** against an IT Director target because base+location+skills+description reaches exactly 100 without any title relevance; and location scored the user's home *street address*, so it never fired. Rebuilt title matching as discipline + seniority (fixes **S4.1**: "Creative Director" 98→70, "System Engineer" 98→62, "Intern - Technology Consulting" 97→79), scaled corroborating signals by title confidence in three bands, stopped double-counting seniority, and pointed location at `desired_location`. Top 10 is now entirely genuine IT leadership roles. Also found and retired 29 rows where a source scraped whole job cards as titles (US jobs in a Swiss registry), with a guard at ingest. 14 new tests. |
| 2026-08-24 | **AL2 harness.** New `JobRating` table and `scripts/rate_jobs.py` (export → rate in Excel → import → report). The sample is stratified across the whole score range rather than the top N, because a matcher's expensive failures are the good jobs it buried. The report gives mean score per verdict and the AUC separation between good and bad, plus how many good jobs sit below the visibility floor. 50-job sample exported and waiting. |
| 2026-08-20 | **9 high-confidence URL repairs accepted.** ETH Zurich (133 job links), Canton Geneva (70), Jobup.ch (47), Michael Page IT (38), Akros (35), Jobs.nzz.ch (34), Hays (28), Ostjob.ch (23), Yellowshark (20). All verified reachable (HTTP 200) after the change; each keeps its previous URL in `validation_notes` and resets to `new`, so only the next validation run can re-qualify it on evidence of yield. 11 proposals remain for review, all low or medium confidence with their doubt named. |
| 2026-08-20 | **JS1.11 — country and domain guards on URL proposals.** A proposal scoped to a *different* country is now suppressed outright; a different registered domain or a lost country scope caps confidence at low with an explicit warning. Each guard came from an observed bad proposal: a Swiss source offered the German site, `wittigonia.com`→`.net`, and `/en-ch/it-jobs`→a US veterans page. Locale segments are parsed as `language-COUNTRY` and the country half is authoritative — reading the language half made `jobcloud.ch/c/de-ch/` look German and suppressed the best proposal in the sweep (47 links, a correct Swiss page). Result: 20 proposals — **9 high, 4 medium, 7 low** — with every low one naming its doubt. 20 new tests. |
| 2026-08-20 | **JS1.7 — URL rediscovery.** New `source_rediscovery.py` walks a dead source's site root navigation and a bounded set of well-known paths, ranks candidates on job links found, listing-shaped path, country hint and a JS-listing signal, then **proposes** a replacement — `JobSource.url` is never changed automatically, because inference applied silently to a shared registry turns a diagnosable dead source into an invisible one. Accepting keeps the old URL for reversibility and resets the source to `new` (a corrected address is not evidence of yield). **24 replacements proposed for 43 dead sources (56%): 13 high, 5 medium, 6 low confidence** — Computer Futures' correct page has 337 job links, Hays' 28. New endpoints for list/accept/reject plus an admin-triggered background sweep. 26 tests, 3 mutations verified. Found and fixed a severe bug on the way: the link-counting regex captured the path PREFIX, so `/jobs/1` and `/jobs/2` both counted as `/jobs/` and a 337-link page scored 2 — every ranking decision had been made on that number. |
| 2026-08-20 | **JS1 gates 1+6 — source qualification.** New `source_qualification.py`: `qualified` now means *produced jobs inside a 35-day window*, not *looks like a job board*. Yield is checked first and outranks the HTTP probe, so healthy sources are never probed and a monthly sweep stays cheap. Failures are diagnosed distinctly (`http_404` 38, `no_yield` 83, `unreachable` 23, `blocked` 14, `http_error` 5) because the remedies differ — a 404 needs a corrected URL, not a scraper. **The registry went from a claimed 229/231 qualified (99%) to a measured 68/231 (29%).** New `scripts/validate_sources.py` + `register_source_validation.ps1` (every 4 weeks, Sunday 05:00), installed and verified by a real Task Scheduler trigger: 231 sources in 57s, exit 0. New `GET /jobs/sources/health` with a remedy per diagnosis, and a `sources_degraded` banner below 50%. UAE added to the country resolver (resolves UAE/AE/Dubai/Abu Dhabi; "Emirates" the airline correctly does not). 25 new tests, 3 mutations verified — **including one that caught a bug I had just written**: the two-strike rule left `maturity_level` untouched on the first strike, so 78 dead sources kept a stale `qualified` and the sweep reported 63% instead of 29%. |
| 2026-08-19 | **PD1-PD3 + PD8-PD11 + PF1 — application integrity and profile freshness.** New `profile_context.py` is the single assembler for both what the writer may use and what a claim is checked against: uncategorised skills (the document importer wrote `category=NULL`), languages, certifications and education are all visible for the first time — measured coverage went 33 skills to 36 + 3 languages + 5 certifications + 7 education rows. New `claim_grounding.py` is a deterministic, model-free backstop: on the real Mandarin Oriental letter it flags GDPR, EFTA, Six Sigma and the invented "Property Management Systems (PMS)" expansion as **hard** (blocking), while correctly NOT flagging "German Language", CV headings or the employer's own name. `_audit_content()` now receives the master data (it never did, so its hallucination check was structurally impossible) and `hallucination_check` is enforced in Python rather than existing only in the prompt. A document with surviving unsupported claims is saved as `needs_review` with `grounding_flags`, never silently shipped. PF1: every profile mutation calls `request_realign()` — marks stale synchronously, launches a debounced background re-align that refuses to run beside a crawl, clears the mark on completion. Verified live: a `PUT /profile` re-scored 1,919 jobs in 8s and cleared its own banner. `add_skills()` now categorises. 47 new tests; **six** mutations verified, three of which initially slipped through and exposed weak tests. |
| 2026-08-19 | **Four-area review** answering: are all job sources searched, is LinkedIn weekly, is the Job Finder clean, is Prepare Docs audited. Report: https://claude.ai/code/artifact/1265b18a-f1da-4e43-b82f-7ccb70342628 — produced the PD*, JS* and LI* items above. |
| 2026-08-19 | **Fixed: the retirement sweep closed 714 live jobs.** Running the capture twice 23 minutes apart retired 714 postings; a liveness-checked sample found **25 of 25 still accepting applications**. Two causes: strikes counted *observations* rather than *occasions*, and "absent from a paginated portal listing" is not "withdrawn". It also violated this project's own positive-evidence rule, stated in that module's own docstring. Absence now only nominates a **suspect**; `confirm_and_retire_suspects()` fetches the posting and defers to `JobLivenessService` — ALIVE resets strikes, UNKNOWN changes nothing. Strikes require `MIN_STRIKE_INTERVAL` (3 days) separation. All 714 restored and re-scored. 5 new tests; both causes mutation-verified. |
| 2026-08-19 | **Audit** of the whole app — 9 ranked findings. Report: https://claude.ai/code/artifact/3d52807e-e8cd-4238-89cc-ec894816c394 |
| 2026-08-19 | **Scheduled task installed** — `CareerRevolution-WeeklyCapture`, Monday 06:00, verified by a real Task Scheduler trigger (not just registration). Manage with `scripts/register_weekly_capture.ps1 -Action Status|RunNow|Remove`. |
| 2026-08-19 | **Fixed two cross-process bugs found by running A1 for real.** (1) `reap_orphans()` marked a LIVE weekly capture "Interrupted by a server restart" while it went on to capture another 400 postings — the row said failed, the banner reported a failure, and the overlap guard would then have allowed a second concurrent crawl. Now scoped via `EXTERNALLY_OWNED_TASK_TYPES`. (2) The test suite's `TestClient` fires FastAPI startup, so `reap_orphans()` ran against the **production** database — same class as the LLM leak. Sealed by `_no_production_side_effects` in conftest, with a `real_reap_orphans` marker for the reaper's own tests. |
| 2026-08-19 | **A1 + A2 — weekly capture automation.** New `scripts/weekly_capture.py`: runs capture → sweep → align-for-every-active-user outside the web process, resolves/raises the banner's SystemIssues, logs to a rotating `logs/weekly_capture.log`, and returns distinct exit codes (0/1/2/3) that Task Scheduler surfaces as "Last Run Result". Overlap guard (A2) registers a `BackgroundTask` and refuses to start while any `weekly_capture` **or** manual `ingest_jobs` run is in flight — two crawls would corrupt the retirement sweep, not just duplicate work — with stale-run reaping after 6h so one crash cannot block the scheduler forever. New `scripts/register_weekly_capture.ps1` (Install/Status/Remove/RunNow, default Monday 06:00, `-StartWhenAvailable` so a sleeping laptop catches up). Also enabled SQLite **WAL + 30s busy_timeout**, without which a capture writing ~1,000 rows while the server reads raises "database is locked". `/admin/sources/sync-schedule` now states in its response that it schedules nothing. 15 new tests. |
| 2026-08-19 | **Step 3 — scoring, nomenclature, freshness (S3.1-S3.7).** `JobMatch.relevance_score` → `alignment_score` (DB, API, frontend, tests); `LinkedInJob` too; `JobOpportunity.relevance_score` **deleted**; `_calculate_heuristic_score` → `_calculate_alignment_score`; `MATCH_SCORE_FLOOR` → `ALIGNMENT_SCORE_FLOOR`. Removed `... if eligible else 0` from **five** sites (three found in the audit, two more found during the work). Dropped the 90-day alignment window entirely — alignment now scores every live job. Column made nullable; 735 ambiguous `0` rows migrated to NULL; `0` is now unreachable. Recency filter and default ordering use `COALESCE(posted_at, first_seen_at)`. `/jobs/search` returns `empty_reason`, surfaced in the UI. Frontend shows "Not scored" instead of a fabricated 75%. **Results: My Matches 447→625, jobs ≥50 453→692, "Posted within 7 days" 0→11, stranded rows 679→0, score-0 rows 735→0.** 4 new guard tests, 2 mutations verified. |
| 2026-08-19 | **LLM leak sweep (whole codebase).** Found five paths reaching a provider without the budget guard: `analyze_file()` and `validate_job_page_image()` (direct Gemini SDK), the `_get_gemini_response()` fallback (sent TEXT to Gemini on *any* bridge error — including a budget refusal, so a refused call spent money anyway), `POST /admin/test-llm` (own model + `generate_content("Ping")` on a deprecated model), and a live model handle held on `LLMAnalysisService`. All now route through `LLMBridge.multimodal()`/`text()`. New `test_llm_no_leaks.py` (18 tests) enforces this structurally by AST: no provider SDK import outside the bridge, every public bridge method metered, vision routes to Gemini. Leak reintroduction mutation-verified. Also found two **unparseable** runtime files (truncated fragments): `interview_preparation_agent.py`, `network_agent.py`. |
| 2026-08-19 | **Gemini vision confirmed working.** Live test: correctly identified colours from raw pixel data via both `vision()` (PNG) and `multimodal()` (the scanned-CV/PDF path); DeepSeek answered text; all three calls metered. DeepSeek has no vision, so this was the prerequisite check. |
| 2026-08-19 | **Fixed: fluff sanitiser bypassed by the refinement loop.** `_sanitize_executive_fluff` ran once before the audit/refine loop; `_refine_content` then replaced the payload wholesale and re-normalised dates only, so any refined CV/cover letter kept its clichés — and refinement fires on most generations. Extracted `_post_process_generated()`, applied after every generation. Found by a test that had been passing only because it called a real LLM. |
| 2026-08-19 | **LLM cost governance + admin banner (directions 1-4).** Provider set closed to DeepSeek (text) + Gemini (vision); Claude/Anthropic and `settings.llm_provider` removed; `LLMBridge` takes no provider argument. New `llm_budget.py`: 200 calls/day/provider persisted in `llm_usage`, reserve-before-call, refusals counted separately, loop detection on prompt fingerprint. New `system_issues.py` + `GET /system/issues` + `#systemIssueBanner`, polled every 60s, severity-sorted, dismiss-not-resolve. Conditions wired: LLM cap, LLM loop, provider unconfigured, capture run failed/empty, data stale. 27 new tests, 3 guards mutation-verified. |
| 2026-08-19 | **Step 2 — retirement sweep.** `job_retirement.py` closes postings absent from a *successful* source crawl: per-source gating, zero-results-is-not-success, two consecutive strikes, applied-to jobs protected, mark-never-delete, and automatic revive when a posting reappears. New `last_seen_at` / `absence_strikes` / `closed_reason` / `closed_at`. 14 new tests; all three safety guards mutation-verified. *(Superseded same day — see the 714-job fix above.)* |
| 2026-08-19 | **Step 1 — posting capture (F1).** `SearchResult` carries `description`/`posted_at`; the jobs.ch, Jobup, Greenhouse and Lever tiers keep the body and date they already received; `ingest_jobs` never stores a snippet as a description; new `posting_capture.py` gets description + date + accepting-status in **one** fetch by composing the existing liveness and enrichment parsers. Backfilled 1,024 postings in 204s. Description coverage 8%→77%, My Matches 85→447, scoring ≥50 91→453, real dates 58→275, employers +110. 25 new tests, mutation-verified. |
