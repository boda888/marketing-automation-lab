# R2 · PDL Job Posting Search as a hiring-signal source (2026-12-30)

## Question
Can People Data Labs' Job Posting Search API stand in for (or add to) the ATS-board
first-seen diff as a weekly hiring source: which filters and dates it carries, what a call
costs, what the response reports about spend, and where its dates are weaker than our own
diff? Side question from the open BuiltWith / Wappalyzer / PDL item: what precision
`job_start_date` has.

Every vendor host tried this morning was refused by the session's proxy (403 / DNS):
`docs.peopledatalabs.com`, `docs.apollo.io`, `university.clay.com`, `community.clay.com`,
`api.lever.co`, `boards-api.greenhouse.io`, `api.ashbyhq.com`, `api.builtwith.com`,
`efts.sec.gov`, `www.clay.com`. So the Clay / Apollo job-change question and the live ATS
checks stay open. The findings come from PDL's own SDK source code (GitHub tarballs + npm)
and search summaries, which are labelled. Nothing was called live; no credits were spent.

## Findings

### The endpoint and its filters (official SDK source)
- `POST https://api.peopledatalabs.com/v5/job_posting/search`, header `X-Api-Key`, JSON
  body, `size` default **10**, allowed **1–100**, paging with `scroll_token` (JS SDK
  `src/endpoints/jobPostingSearch/index.ts`; Python model `JobPostingParamSearchModel`).
- Added to the JS SDK in **14.3.0 (2026-06-11)**: "Added new job posting endpoint"
  (`CHANGELOG.md`). Search summary (not opened): PDL calls the product **beta**, schema and
  field definitions "may continue to evolve".
- Two query forms: an Elasticsearch `query` object, or field parameters. Field parameters
  in both SDKs: `first_seen_min` / `first_seen_max`, `deactivated_date_min` / `_max`,
  `last_verified_min` / `_max` (Python types them as `date`), `is_active`, `title`,
  `title_class` / `title_role` / `title_sub_role` / `title_levels`, `company_id`,
  `company_name`, `company_website`, `company_profile`, `company_industry(_v2)`,
  `location`, `description`, salary range / currency / period, `remote_work_policy`
  (`remote` | `onsite`), `inferred_skills`.
- The SDK rejects an empty body itself ("Missing Params", 400) — no call is made.
- Response type: `{ status, data: JobPostingResponse[], scroll_token?, total }`; a record is
  typed only as `{ id?: string | null, [key: string]: unknown }` — the SDK pins **no field
  shape**, so treat every field as optional and absent ≠ false.

### Spend is reported per response, in headers
Every response is wrapped with a `rateLimit` object parsed from headers
(`src/utils/api-utils.ts`): `x-call-credits-spent`, `x-call-credits-type`,
`x-ratelimit-remaining` / `-limit` (JSON objects with `minute` / `day` / `month`),
`x-ratelimit-reset`, `x-totallimit-remaining`, `x-totallimit-purchased-remaining`,
`x-totallimit-overages-remaining`, `x-lifetime-used`. Note the SDK parses the limit
headers by replacing `'` with `"` before `JSON.parse` — the header is a Python-style dict
string, so an n8n Code node needs the same replace.

### Dates and billing (search summaries, docs not opened)
- **1 credit per job-posting record returned** in `data`, not per request — `size` is the
  spend cap per call.
- `first_seen` = PDL's estimate of when the posting went up, and it is **null when the
  posting was already live the first time PDL crawled its source**.
- `deactivated_date` is null while the posting is live; results sorted by most recent
  `first_seen`; date filters are inclusive `YYYY-MM-DD`.
- Refresh cadence of the job-posting data: **not stated** anywhere found; the changelog
  describes release diffs (added / updated / deactivated / deleted).
- `job_start_date` (person, deprecated Person Manual): a date string precise to day
  (`YYYY-MM-DD`), month (`YYYY-MM`) or year (`YYYY`); example records show `"2015-03"`.
  That answers the PDL part of the open precision question — at search-summary level.

### PDL job postings vs our own ATS first-seen diff
| | PDL Job Posting Search | Own Greenhouse / Lever / Ashby diff (R2 2026-11-14, 2026-12-18) |
|---|---|---|
| Coverage | any source PDL crawls, incl. companies not on a public ATS board | only accounts with a public board |
| Event date | `first_seen` (PDL estimate; **null** for backlog postings) | (previous complete pull, this pull] |
| "Closed" | `deactivated_date` | absent from a complete pull |
| Cost | 1 credit per returned posting | free (rate limits only) |
| Freshness | unknown refresh cadence (beta) | your schedule |
| Ids | PDL `id` | board job id |

## Apply
- **Weekly hiring pull per target list:** query by `company_website` (or `company_id`)
  with `first_seen_min` = last run's date, `is_active: true`, `title_role` for the roles
  you sell to, and a `size` you can afford — you pay per posting returned, so a broad
  query without `size` and a role filter burns credits on every intern listing. Log
  `x-call-credits-spent` and `x-totallimit-remaining` per call in your ops table.
- **Never write "you just opened X" from a null `first_seen`:** that posting was already
  live when PDL found it; treat it as "currently hiring for X" (present-tense, no date),
  or confirm on the careers page first.
- Use PDL postings for accounts **without** a public ATS board and keep the free board
  diff for the rest; when both see one role, keep one event (dedupe on company + normalised
  title + location within a few days) so hiring isn't counted twice.
- Before relying on it in a client build, run one week side by side with the board diff on
  ~50 accounts and compare `first_seen` with your own first-seen date — the lag is the
  number that decides whether PDL is good enough for a 7-day play.

## Lab impact
- 03 signal engine: a PDL job-posting mapper is a cheap way to cover non-ATS accounts.
  Rules: `first_seen` → event date at day precision; `first_seen` null → date `Unknown`
  (never the pull time); `deactivated_date` → closed; evidence = posting URL if present,
  else the PDL record id; cross-source dedupe with the ATS diff before scoring
  (PRACTICE: same event counted twice). Added to the ROADMAP 03 signal-source item.

## Sources
- https://codeload.github.com/peopledatalabs/peopledatalabs-js/tar.gz/HEAD — opened 2026-12-30 (`CHANGELOG.md`, `src/endpoints/jobPostingSearch/index.ts`, `src/types/jobPosting-types.ts`, `src/types/api-types.ts`, `src/utils/api-utils.ts`, `src/errors.ts`, `src/index.ts`, `tests/index.test.ts`)
- https://codeload.github.com/peopledatalabs/peopledatalabs-python/tar.gz/refs/heads/main — opened 2026-12-30 (`src/peopledatalabs/models/job_posting.py`, `endpoints/job_posting.py`, `README.md`; pyproject 6.4.13)
- https://registry.npmjs.org/peopledatalabs/-/peopledatalabs-14.8.0.tgz — opened 2026-12-30 (`dist/types/jobPosting-types.d.ts`; 14.6.0 and 14.7.0 tarballs checked too)
- https://docs.peopledatalabs.com/docs/faqs-job-posting-api — search summary, not opened (proxy 403): 1 credit per returned record, `first_seen` null when live at first crawl, `deactivated_date` null while live, inclusive `YYYY-MM-DD` filters, sorted by `first_seen`
- https://docs.peopledatalabs.com/docs/job-posting-data-overview — search summary, not opened: beta, schema may evolve
- https://docs.peopledatalabs.com/docs/person-manual — search summary, not opened: `job_start_date` day / month / year precision
- https://university.clay.com/docs/job-change-signal-overview and https://community.clay.com/x/support/cltsbswj9v1w/assistance-needed-for-investigating-credit-usage-i — search summary, not opened (DNS-blocked): Clay job-change signal frequency Quarterly → Daily (default Monthly), "0.2 credits per check" vs "5 credits per result" conflict, no webhook mentioned — kept open in ROADMAP
