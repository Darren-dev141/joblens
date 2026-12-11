# JobLens — Is this job posting still real?

**In one breath:** JobLens checks whether a job posting is still real. It follows each listing back to the employer's own website and writes down what it finds — a working apply link, an expired post, or an honest "couldn't verify." Missing evidence is never dressed up as proof of a fake job.

**Live demo:** the dashboard in this repo (`index.html`) runs entirely in your browser — no server, no tracking, works offline. It now carries two datasets: the pipeline's current verified feed and the founding hand audit. Click any posting to see its evidence trail.

## Where it stands (October 27, 2026)

What began as a 10-posting hand audit is now a running verification pipeline behind a real job search. Every figure below is counted from the pipeline's own files — the file and date are named with each number, because that is the whole point of the tool.

| Figure | Count | Source |
|---|---|---|
| Postings screened & classified | **1,510** | Master list, October 26, 2026 |
| — verified open on the employer's own page | 22 | Master list status counts |
| — not yet checked / unverifiable / excluded / dead | 1,298 / 101 / 83 / 6 | Master list status counts |
| Verified live in the current feed | **80** | Feed refresh Run 55, October 27, 2026 |
| Applications with a confirmed submission | **187** of 232 recorded | Application ledger snapshot, October 25, 2026 |

The feed's churn is part of the evidence: at the Run 55 refresh, 4 postings carried in the previous feed were absent from their employers' open lists and were dropped, and 4 new verified postings took their place.

The application ledger is kept under the same discipline. Of its 232 records, 158 are stamped confirmed and 29 confirmed-then-rejected (a rejection is an employer's answer to a submitted application — the confirmation text is in the ledger). The remaining 45 are **not** counted as confirmed applications here: 27 are recorded as unconfirmed, 3 as incomplete, and 15 carry no outcome stamp. (The ledger snapshot predates the feed by two days; applications submitted after October 25 are not in this file and are not in this count.)

## The current feed (80 postings, October 27, 2026)

Each feed record was re-verified at the employer's own source during the Run 55 refresh:

- **78 postings** — employer's ATS open-list API (Greenhouse / Ashby / Lever / SmartRecruiters) contains the posting ID with a matching title.
- **2 postings** — employer's own posting page opened live with title match and an apply path (employers not on an open-list API).

The verification note recorded by the pipeline is shown verbatim in each record's evidence trail. Feed records are machine-verified; none are independently human-reviewed — a different evidence class from the founding audit, and the dashboard labels them as such.

## The founding pilot (10 postings, October 22, 2026)

| Evidence class | Count | Meaning |
|---|---|---|
| Employer apply link observed | 2 / 10 | The employer's own site had a live apply path at snapshot time |
| Expired on the board | 1 / 10 | The job board itself marked the post expired |
| Employer requisition unavailable | 1 / 10 | No matching requisition found on the employer's system |
| Employer match, apply unresolved | 2 / 10 | Employer listing/index matched; the apply flow could not be confirmed |
| Employer status unresolved | 4 / 10 | Not enough employer-side evidence to classify — reported as unverified |

Half the sample (5 of 10 rows) was independently re-checked by a second reviewer against the original sources. One row stays **unverified** even though a third-party board showed it live, because the employer's own portal never resolved — that discipline is the point of the tool. The pilot dataset is preserved in the dashboard exactly as shipped, next to the feed.

## The JobLens pipeline (v2.3): one wrapper, one ledger

JobLens is an open-source job-pipeline wrapper: source postings, prove they're live, dedup against a ledger, check each against your hard-stop policy, score coverage against a profile, and record everything with tamper-evident receipts. Python standard library only; no keys or paid services required (Firecrawl is optional). Nothing in the repo is specific to any person: lanes, policy and profiles are config you own.

```
 sources                         joblens ingest
 ───────                         ──────────────
 Firecrawl / local Fire-stack ─┐
 URL list                      ├─► 1 live-only ─► 2 ledger ─► 3 ATS ─────► 4 coverage ─► 5 upsert
 JSON file (your own scraper)  ┘   ATS gate       dedup       pre-flight    score         jobs.db
                                   LIVE / CLOSED  canonical   PASS /        matched /     + receipt
                                   EXPIRED / ...  URL, role   HARD_STOP /   partial /
                                                  key; applied MANUAL_      missing,
                                                  roles skip  REVIEW +      0..100
                                                  the fetch   apply route

 jobs.db (SQLite) = single source of truth: postings · applications · lanes · runs
 data/receipts.jsonl = hash-chained receipt for every gate and pre-flight outcome
 export-feed (JSON) / export-digest (Markdown) = derived from jobs.db, never read back
 agents ──► joblens mcp (7 tools) ──► the same ledger and receipts
```

**Quickstart**

```bash
python3 -m joblens init .                          # jobs.db + joblens.json + profile.example.json (all generic; edit them)
python3 -m joblens ingest --url https://boards.greenhouse.io/<company>/jobs/<id> --profile profile.example.json
python3 -m joblens ingest --lane example           # uses the lane's queries (needs FIRECRAWL_BASE_URL / FIRECRAWL_API_KEY)
python3 -m joblens status                          # ledger summary + verified-live active set, best coverage first
python3 -m joblens preflight 1                     # re-run the hard-stop policy on ledger posting 1
python3 -m joblens score 1 --profile profile.example.json   # per-requirement coverage with a gap list
python3 -m joblens applied 1 --lane example --confirmation ABC-123   # record what you did; it is never served again
python3 -m joblens export-digest --lane example --new-only --out digest.md
python3 -m joblens export-feed --out feed.json
```

**The ledger is the record.** `jobs.db` (SQLite) holds `postings`, `applications`, `lanes` and `runs`. Feed JSON and digests are *derived exports* regenerated from it; editing one changes nothing. Dedup runs against the ledger itself, so there is no separate "seen list" that can drift: a posting with any non-plan application (`APPLIED`, `CONFIRMED`, `REJECTED`, `SKIPPED`, ...) is skipped *before it is fetched* and never appears in a digest or feed. Applications are per lane; an application with no lane counts for every lane. The same role posted at a second URL is caught by its employer + title + location key. `jobs.db` is git-ignored.

**Lanes** are user-defined search profiles stored in the ledger: `joblens lane add <name> --filters-json '{"queries": [...], "include_keywords": [...], "exclude_keywords": [...], "work_modes": ["remote","hybrid"], "locations": [...], "profile": "profile.json", "policy": {...}}'`. A lane's filters shape its digest and feed, and its policy overrides the global one. Use one lane per role family, location or person.

**ATS Pre-Flight** (`joblens/preflight.py`) evaluates posting text *before* any apply step and returns `PASS`, `HARD_STOP` or `MANUAL_REVIEW` with each triggered rule and the text that triggered it. Configure it in `joblens.json` (`"policy"`) or with `--policy preflight.json`:

| Rule | Default | Effect |
|---|---|---|
| `block_clearance` | on | security-clearance wording (an explicit "no clearance required" is not a hit) -> `HARD_STOP` |
| `max_min_years_experience` | 5 (`null` disables) | a *required* minimum above the cap -> `HARD_STOP` (preferred years are ignored; ranges use the lower bound) |
| `block_false_attestations` | on | apply flow asks you to attest to a license, citizenship, clearance or credential -> `HARD_STOP` unless the label is in `attestations_ok` |
| `require_reference_contacts_stop` | on | asks for references' contact details -> `HARD_STOP` (needs a human and third-party consent) |
| `allowed_work_modes` | any | mode outside the list -> `HARD_STOP`; unstated mode with a restriction -> `MANUAL_REVIEW` |
| `blocked_ats` | none | listed ATS -> `HARD_STOP` |
| `ats_routes` | greenhouse / lever / ashby -> `browser_wave`; workday / icims / custom -> `manual` | the apply lane returned with a `PASS`; `HARD_STOP` routes to `none`, `MANUAL_REVIEW` to `manual` |

These are text heuristics that flag; they are not legal or eligibility determinations, and a human owns the call. Every verdict writes a receipt.

**Coverage scorer** (`joblens/scorer.py`) is deliberately not a black box. Requirement lines are pulled from the posting (bullets under requirement-style headings; preferred / nice-to-have lines count half), each is judged `matched` / `partial` / `missing` against a profile, and the score is the weighted average of those judgements (matched = 1, partial = 0.5, missing = 0). Years requirements are checked against `years` per skill or `years_experience`. Output lists each requirement with its matched and missing terms plus a gap list. Profile JSON (see `profile.example.json`): `skills`, `tools`, `domains`, `years_experience`, `years`, `aliases`. Skill recognition uses a built-in vocabulary of common technologies plus your own profile terms; a requirement with no recognisable terms falls back to word overlap, which is coarser.

**MCP** (`python3 -m joblens mcp`; database from `$JOBLENS_DB` or `./jobs.db`, discovery index from `$JOBLENS_INDEX` or `./discover.db`): `joblens_ingest_and_verify`, `joblens_preflight`, `joblens_score`, `joblens_ledger_status`, the v2.2 `joblens_discover_boards`, `joblens_search_discovered`, `joblens_tailor`, `joblens_prep_apply`, the v2.3 `joblens_scrape_jobs`, plus the original `joblens_check_url`, `joblens_search` (Firecrawl web search), `joblens_verify_receipts`.

### v2.3: public job-board scraping and 7-ATS discovery

```bash
python3 -m joblens scrape "data engineer" --location "United States" [--remote] [--sources remotive,jobicy,hn,ats_index,linkedin] [--limit 50] [--ingest] [--json]
python3 -m joblens discover --boards builtin      # now Greenhouse, Lever, Ashby, SmartRecruiters, Recruitee, Workable, Workday
```

- **Scraping** (`joblens/scrape.py`, MCP `joblens_scrape_jobs`): keyword + location search across public, unauthenticated job APIs that publish jobs for reuse (Remotive, Remote OK, Arbeitnow, Jobicy, Himalayas), the Hacker News "Who is hiring?" thread (public Algolia API) and the local discovery index (`ats_index`). Sources run concurrently; a 403 / 429 / broken source is reported per source (`ok`, `blocked`, `rate_limited`, `error`) and never stops the run. Rows are normalized to `url, title, employer, location, source, posted_at, snippet`, deduplicated across boards by canonical URL and by (employer, title) with suffix-insensitive employer names and a small fuzzy title match, filtered by query words in the title and by location (city / state / country, remote roles open to that country count), and roles the ledger says you applied to are dropped. Each source writes one hash-chained `SCRAPE` receipt. `--ingest` writes the rows into the FTS5 index and sends them through the live-gated ledger pipeline. Remotive is cached for 6 hours (it asks to be polled sparingly); sources that ask for credit keep their URL and `source` on every row.
- **LinkedIn (v2.3.1):** `scrape` also queries LinkedIn's unauthenticated public guest search (`/jobs-guest/jobs/api/seeMoreJobPostings/search`; no login, cookies or credentials). Cards are parsed into canonical `https://www.linkedin.com/jobs/view/<job_id>` URLs (tracking parameters dropped; slug URLs like `/jobs/view/<slug>-<job_id>` canonicalize to the same posting) and go through the same cross-source dedup, local-first ranking, applied-skip, FTS5 ingestion and `SCRAPE` receipts. It is **rate-limited** (HTTP 429): pages are fetched one at a time with a 1 s pause, a 429 is retried twice with backoff, and if a later page is still refused the rows already fetched are kept with state `partial`. Be aware that LinkedIn's robots.txt disallows `/jobs-guest/` and its User Agreement prohibits scraping; leave it out with `--sources remotive,remoteok,arbeitnow,jobicy,himalayas,hn,ats_index` (or the MCP `sources` list) if that matters for your use.
- **Not scraped:** Indeed (403 bot wall for a plain client), USAJOBS (needs an API key). JobSpy covers those sites; JobLens does not.
- **Discovery** adds SmartRecruiters (paged by 100, ETag), Recruitee, Workable and Workday (CXS POST API, paged by 20, capped at 1,000 roles per board; no ETag, so unchanged boards are skipped by body hash). Workday slugs look like `tenant.wd5/SiteName`; slugs are validated so a board list cannot point requests at another host.

### v2.2: concurrency, discovery, tailoring (stdlib only, no keys)

```bash
python3 -m joblens check <url> ... --workers 12 --per-host 6      # concurrent gate; receipts still written in input order
python3 -m joblens ingest --file postings.json --workers 12        # fetches run concurrently; every decision and write stays sequential
python3 -m joblens discover [--boards builtin|boards.json|boards.csv] [--workers 24] [--content] [--force]
python3 -m joblens search "machine learning engineer" [--ats lever] [--apply-preflight --profile profile.json]
python3 -m joblens search --web "data engineer baltimore"          # the v2.1 Firecrawl search (was plain `search`)
python3 -m joblens tailor <ledger_id> --profile profile.json [--export-prompt] [--out brief]
python3 -m joblens prep-apply <ledger_id> --profile profile.json [--force] [--out packet]
```

- **Concurrency** (`joblens/concurrency.py`): a bounded thread pool with a per-host cap, and a single-flight board cache so concurrent checks of one Ashby org share one download. Only network fetches run in parallel; dedup, pre-flight, scoring, ledger writes and the hash-chained receipts happen afterwards in input order, so a concurrent run writes the same rows and the same receipt chain as a sequential one (tested). `--workers 1` is the old sequential path.
- **Discovery** (`joblens/discover.py`): syncs public Greenhouse, Lever and Ashby board APIs into a local SQLite FTS5 index (`title, employer, location, ats, url, snippet, updated_at`). Warm syncs send the stored `ETag` / `Last-Modified` back, so an unchanged board is a 304 with no body; a server that ignores them is skipped on an identical body hash. Roles that leave a board are marked inactive. `search` ranks with bm25, dedups by employer|title|location, and drops postings your ledger says you applied to; `--apply-preflight` sends the hits through the full ingest (live gate, pre-flight, score, ledger). The built-in registry (`joblens/boards_registry.py`) is ~50 public tech / AI boards; bring your own list as JSON (`[{"ats","slug","company"}]` or `"ats:slug"`) or CSV (`ats,slug,company`).
- **Tailoring Brief** (`joblens/tailor.py`, `tailor`): for a verified `LIVE` posting, the posting's own requirement lines split into matched / partial / missing, prioritized keyword gaps (required > preferred, weighted by mentions), a bullet-alignment map against the profile's `projects` / `experience` bullets (a gap with no evidence is labelled "do not claim it"), the stored pre-flight verdict, and an optional prompt block for any LLM. Deterministic; Markdown + JSON with `--out`.
- **Application-Fill Packet** (`prep-apply`): copy-ready values for the standard Greenhouse / Lever / Ashby fields (name, email, phone, links, location, work authorization, sponsorship), role-specific question prompts, and a checklist of what only a human may fill (resume upload, EEO self-ID, custom questions, the Submit button). **Hard gate:** it refuses (exit 7, MCP `refused: true`) a posting that is not `LIVE` (CLOSED, EXPIRED, NOT_FOUND, ...), is pre-flight `HARD_STOP`, or is already applied to, unless `--force`; refusals and packets both write hash-chained receipts (`PREP_APPLY_REFUSED` / `PREP_APPLY`, a forced run records what it overrode). It never touches the network and never submits anything. Profile extras for these commands: `name`, `email`, `phone`, `location`, `links` {`linkedin`, `github`, `portfolio`}, `work_authorization`, `requires_sponsorship`, `answers` {key: draft}, `projects` / `experience` [{`name`, `bullets`}]. Profiles are runtime input only; nothing personal lives in this repo.

Settings precedence: flag > environment (`JOBLENS_DB`, `JOBLENS_RECEIPTS`, `FIRECRAWL_*`) > `joblens.json` > default.

### The building blocks (v2.0)

The dashboard above is unchanged. Alongside it, JobLens now ships a small Python toolkit (standard library only, Python 3.9+) that does the verifying the dashboard displays.

**1. Live-only gate** (`joblens/liveness.py`). Every URL is classified before it can be surfaced:

| Status | Meaning | Surfaced? |
|---|---|---|
| `LIVE` | HTTP 200, no closed/expired wording, enough real page text, expected title found (if given) | yes |
| `NOT_FOUND` | 404 / 410 | no |
| `CLOSED` / `EXPIRED` | page says filled/closed/expired, or ATS redirects to its closed-job error page | no |
| `REDIRECTED_AWAY` | bounced to a generic careers index | no |
| `BLOCKED` | 401/403/429 — cannot tell | no |
| `UNVERIFIED` | 200 but no positive evidence (empty/JS shell, title mismatch, unlisted Ashby job) | no |
| `ERROR` | network failure, 5xx, bad URL | no |

A non-answer is never promoted to `LIVE`. The fetcher refuses non-http(s) and private/loopback targets (set `JOBLENS_ALLOW_PRIVATE=1` to allow them).

**2. Firecrawl / local Fire-stack adapter** (`joblens/firecrawl.py`). Search and scrape through Firecrawl, configured only by environment variables:

```bash
export FIRECRAWL_BASE_URL=http://localhost:3002   # self-hosted / local Fire-stack (omit for api.firecrawl.dev)
export FIRECRAWL_API_KEY=...                      # optional for self-hosted, required for the cloud API
export FIRECRAWL_API_VERSION=v1                   # or v2
```

With neither variable set the adapter is "unconfigured": `check` still works over plain HTTP, and `search` exits with a clear message. If a Firecrawl scrape errors, the gate falls back to plain HTTP.

**3. Provenance receipts** (`joblens/receipts.py`). Every check — live or not — appends one line to `data/receipts.jsonl` with source, UTC timestamp, query, status, HTTP status, final URL, SHA-256 of the readable page text, plus a hash chain (`prev` / `receipt_hash`). Editing, deleting, or reordering any earlier line breaks verification.

**4. MCP server** (`joblens/mcp_server.py`) so agents can call JobLens as a tool (the three stateless tools plus the four ledger-backed ones above). Example client config (Claude Code / Cursor style):

```json
{"mcpServers": {"joblens": {"command": "python3", "args": ["-m", "joblens", "mcp"],
  "cwd": "/path/to/joblens", "env": {"FIRECRAWL_BASE_URL": "http://localhost:3002"}}}}
```

### Stateless commands (no ledger)

```bash
python3 -m joblens check <url> [<url> ...] [--title "Data Engineer"]   # exit 2 if any URL is not LIVE
python3 -m joblens search --web "data engineer baltimore" --out feed.json   # Firecrawl search -> gate -> live-only feed
python3 -m joblens verify-receipts data/receipts.jsonl                # exit 1 if the chain is broken
python3 -m joblens mcp                                                # MCP stdio server
python3 -m unittest discover -s tests -t . -v                         # offline tests, no network, no keys
```

`feed.json` uses the same record shape as the dashboard's verified feed (`FEED_LIVE` plus an evidence entry), with each record's `receipt_hash` pointing back to its receipt. It is not auto-loaded into `index.html`.

Known limits: a 200 page with the right words is evidence, not proof the apply flow works; the private-address guard resolves DNS before fetching, so it does not defend against DNS rebinding; the ATS closed-page wording list is English-only.

## How it works

1. **Collect** — postings are recorded with source URL and timestamp.
2. **Trace** — each posting is followed to the employer's own careers system (the board's word is never taken at face value).
3. **Classify** — deterministic evidence classes (above), never vibes: a posting is only called expired when the board or employer says so, and only called live when the employer's own system says so.
4. **Show the trail** — every row in the dashboard opens its sources and observer notes; the displayed dataset exports to CSV.
5. **Re-verify or drop** — the feed is rebuilt every refresh; a posting that stops verifying is removed, and the removal is recorded.

## What's in this repo

- `index.html` — the standalone dashboard (dark edition): two datasets (verified feed + founding audit), search, evidence-status filters, per-posting evidence trail, CSV export. Zero dependencies.
- `joblens-v1.1-light-original.html` — the original light-theme v1.1 file, preserved as shipped.
- `RELEASE-NOTES-v1.1.md` — provenance, classification detail, and the release gate the founding snapshot passed.
- `RELEASE-NOTES-v1.2.md` — what changed in this update, where every number came from, and how the feed dataset was built.
- `RELEASE-NOTES-v1.2.1.md` — the CSS-only visual polish pass; data and behavior unchanged.
- `joblens/` — the pipeline: `liveness` (gate), `ashby` (public posting API verification for JS-shell Ashby pages), `concurrency` (bounded parallel fetching), `discover` + `boards_registry` (7-ATS board sync and FTS5 search), `scrape` (public job-board scraping), `tailor` (Tailoring Brief and Application-Fill Packet), `firecrawl` (adapter), `receipts` (hash chain), `ledger` (jobs.db), `preflight` (policy), `scorer` (coverage), `pipeline` (wrapper), `cli`, `mcp_server`; `tests/` — its offline unit tests; `.github/workflows/tests.yml` — CI.
- `LICENSE` — MIT.
- `tools/build_feed_dataset.py` — the generator that converts a pipeline feed snapshot into the dashboard's feed dataset. Every field is copied or mechanically derived from the snapshot; nothing is hand-entered.

## Honest limitations

- The founding pilot sample is small and nonrandom (10 postings, one metro area, one day). It demonstrates a method, not a job-market statistic.
- The feed is a snapshot as of the Run 55 refresh (October 27, 2026) — "verified live" means verified then. Four of the previous feed's 80 postings were already gone by this refresh; expect the same churn after it.
- The master-list counts describe one person's search funnel (one metro focus, one profile), not the job market.
- The pipeline (the v2.0 toolkit plus the v2.1 ledger, pre-flight and scorer) is new; its tests are mocked/offline plus a local-HTTP smoke run, and it has not yet been run against a live local Fire-stack or a paid Firecrawl key. Pre-flight rules and requirement extraction are regex heuristics: JS-only pages arrive as `UNVERIFIED` unless rendered via Firecrawl, and unusual phrasing can slip past or over-trigger a rule, so read `PASS` as "no rule fired", not "safe to auto-apply". The older companion collector/classifier CLI (13/13 unit tests, headless-browser smoke) is still not part of this repo; the dashboard and its embedded datasets are the reviewed artifact — a second reviewer re-checked the founding data and executed the shipped app independently.

- **v2.1.1 (December 11, 2026)** patched the four gaps a live 29-URL benchmark found in v2.1.0: requirement extraction leaking pay/EEO/form/blurb lines, pre-flight clearance wording and "N+ years in …" phrasing, scorer OR-groups and ambiguous words ("go"), and page metadata (placeholder/entity-laden titles, missing location). Each has offline regression tests in `tests/test_v211_*.py`. Extraction and pre-flight remain heuristics; see the benchmark before/after notes for measured numbers.

- **v2.1.2 (December 11, 2026)** verifies Ashby job URLs (`jobs.ashbyhq.com/<org>/<job_id>`) against Ashby's public posting API (`https://api.ashbyhq.com/posting-api/job-board/<org>`) with the standard library only, so these JS shells no longer need Firecrawl or a browser: a listed job id is `LIVE` (title, location, work mode and description come from the JSON and go through the same pre-flight, extraction, scoring and receipts as Greenhouse/Lever), an absent id is `CLOSED`, an unknown board is `NOT_FOUND`, and API errors are never `LIVE`. A stored `CLOSED` is also no longer overwritten by a later network `ERROR`, `BLOCKED` or `UNVERIFIED`. Limits: Ashby's API has no company display name (the board slug is used as employer), unlisted jobs stay `UNVERIFIED`, and boards over 40 MB fall back to the page path.

- **v2.2.0 (December 11, 2026)** adds bounded concurrent fetching to `check` and `ingest` (`--workers`, `--per-host`; writes and receipts stay in input order), `discover` / `search` over a local FTS5 index of public Greenhouse / Lever / Ashby boards with ETag / Last-Modified revalidation, and the human-gated `tailor` / `prep-apply` commands. **Breaking:** plain `joblens search <query>` now searches the local index; the Firecrawl web search moved to `joblens search --web`. Limits: discovery covers only the three public board APIs (no Workday, iCIMS, LinkedIn or Indeed); Greenhouse snippets are empty unless `--content`; the tailoring map is term overlap, not semantic matching; `prep-apply` fills no forms itself.

- **v2.3.0 (December 11, 2026)** adds `scrape` (keyword + location search across public job-board APIs, the HN hiring thread and the local index, with cross-board dedup, applied-skip, per-source status and `SCRAPE` receipts) and four more ATS adapters for `discover` (SmartRecruiters, Recruitee, Workable, Workday). Limits (as released in v2.3.0; LinkedIn added in v2.3.1): no Indeed, Glassdoor or ZipRecruiter; the public APIs lean remote and European, so on-site US coverage comes mostly from the ATS index; HN rows are parsed from free text and can mislabel the title or location.

- **v2.3.1 (December 11, 2026)** adds the LinkedIn public guest search to `scrape` / `joblens_scrape_jobs` (paced, 429 backoff, `partial` state) and canonicalizes LinkedIn job URLs to `/jobs/view/<job_id>`.

## Skills demonstrated

Python · Data validation · Evidence auditing · HTML / CSS / JavaScript · Dashboard design · Technical writing

---

Built by **Darren Foote** — Information Systems (UMBC, 2026); data analysis, CRM and automation work at Constellation Energy. JobLens grew out of a real job search: when you're applying every day, knowing which postings are still real is worth real hours.

## License

MIT — see `LICENSE`.
