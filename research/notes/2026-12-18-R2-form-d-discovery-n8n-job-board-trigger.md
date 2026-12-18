# R2 · Finding new Form D filings by date, and what an n8n job-board trigger gets wrong (2026-12-18)

## Question
1. How does a weekly n8n / Python job find **new** Form D filings for a date window: which
   EDGAR endpoint, query shape, `User-Agent` rule and rate limit, and how do errors look?
   (Open since R2 2026-11-14.)
2. Practitioners now wire hiring signals with a ready-made n8n community node
   (`n8n-nodes-job-boards`, Greenhouse + Ashby polling triggers, published 2026-12-13). Does
   its "new jobs" output match the first-seen diff the lab planned, or does it lose or invent
   hiring events?

The vendor hosts were blocked again from this session (proxy 403 / DNS:
`efts.sec.gov`, `www.sec.gov`, `boards-api.greenhouse.io`, `api.lever.co`,
`api.ashbyhq.com`, `developers.greenhouse.io`, `developers.ashbyhq.com`, `apify.com`,
`api.apify.com`, `docs.firecrawl.dev`, `api.builtwith.com`). Everything below comes from
package source code read from PyPI / npm and from the Greenhouse docs source on GitHub.
**Nothing was run against EDGAR or a live job board.**

## Findings

### 1. Form D by date: EDGAR full-text search (EFTS), as edgartools 6.7.0 calls it
Source: `edgar/search/efts.py`, `edgar/exceptions.py`, `edgar/current_filings.py`,
`edgar/httpclient.py` in edgartools 6.7.0 (wheel uploaded 2026-12-17). Several comments in
that code record measurements the maintainers made against the live service (dated in the
comments). They are the maintainers' claims, not re-measured here.

- **Endpoint and query:** `GET https://efts.sec.gov/LATEST/search-index` with
  `q` (may be empty `""` when other filters are set), `forms=D`, `dateRange=custom`,
  `startdt=YYYY-MM-DD`, `enddt=YYYY-MM-DD`, optional `ciks` (10-digit, zero-padded), paging
  with `from`.
- **Both dates or none.** A comment dated 2026-10-16 says EFTS applies the custom range only
  when it gets *both* `startdt` and `enddt`. With one of them it silently searches all years
  (`startdt` alone returned 10,000+ hits led by 2010 and 2003 filings). edgartools always
  fills the missing end with *tomorrow*, because EFTS dates filings in US Eastern time.
- **Errors come back as HTTP 200.** A bad date (`2024-13-01`) or `from` past the window
  returns `{"errorType": "ResponseError", "errorMessage": …}` with status 200 and no `hits`.
  A client reading `.get("hits", {})` sees an empty week. edgartools now raises on a body
  without `hits`.
- **Paging cap:** 100 hits per request whatever `size` says, and `from + 100 > 10,000` is
  rejected. A window with more than 10,000 Form D hits cannot be paged to the end, so query
  one filing day at a time. The code gives the cap; how many Form Ds a day produces was not
  checked.
- **Amendments:** `forms=D` already matches `D/A`. Adding `D/A` to a list makes EFTS return
  *only* amendments for every form in that list. To find new rounds, send `forms=D` and
  separate originals from amendments by the hit's `form` (or `isAmendment` in the filing
  XML).
- **Hit fields used** (`_source`): `adsh` (accession), `form`, `file_date`, `display_names`
  (name plus `"  (TICKER)  (CIK …)"` decoration, to strip), `ciks`, `sics`, `biz_states`,
  `biz_locations`, `inc_states`. `_id` is `accession:document_filename`, so one filing can
  produce several hits. **Dedupe on `adsh`.**
- **Text search, not a key lookup:** a filing that *quotes* another filing's accession number
  matches a quoted-accession query. edgartools filters hits on `adsh` for that reason.
- **Last 24 hours instead:** `https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=D&count=100&start=0&owner=include&output=atom`
  is an Atom feed of filings accepted today and over roughly the past 24 hours, updated every
  few minutes. `count` must be 10 / 20 / 40 / 80 / 100. It suits a daily run, and EFTS covers
  back-fills.
- **Identity and rate:** every request needs a `User-Agent` that names the caller
  ("Name email"). edgartools refuses to send without one. The SEC limit is quoted as
  **10 requests / second**; edgartools defaults to 9 (`EDGAR_RATE_LIMIT_PER_SEC`). Going
  over gets the IP blocked (the library assumes about 10 minutes), and retrying during the
  block "will EXTEND it". So a 429 must stop the run, not trigger an n8n Retry On Fail.
  edgartools links `sec.gov/os/webmaster-faq#developers` for both rules (not opened:
  host blocked).
- The Form D parser in 6.7.0 still reads `isAmendment` as "is an amendment" and inverts it
  where it uses `is_new` (gh #1192), and still has `dateOfFirstSale` via `child_value`.
  Nothing changed for the fields listed in the 2026-11-14 note.

### 2. `n8n-nodes-job-boards` 0.2.3: Greenhouse / Ashby nodes and polling triggers
Source: npm tarball `n8n-nodes-job-boards-0.2.3` (MIT, published 2026-12-13): `README.md`,
`dist/nodes/*/…Trigger.node.js`, `dist/nodes/*/helpers.js`, `dist/nodes/shared/filters.js`.
Keyless, no runtime dependencies, `usableAsTool: true`, and a "100% no-code" daily monitor
in its README. It is the kind of node an owner might install for a hiring-signal Clay or
n8n flow. Reading the trigger code shows:

| Behaviour | What the code does | Effect on a hiring signal |
|---|---|---|
| First activated poll | `seenIds` starts empty and every current matching job is "new" | activating it on 50 boards emits the whole backlog as "just posted" |
| Limit | the diff writes **all** current ids into `seenIds`, *then* slices new jobs to `Limit` | new jobs beyond the limit are marked seen and never emitted: lost events |
| Filters | only jobs that pass the keyword / location / department filter are diffed and stored | editing the filter, or a retitled job that starts to match, emits old roles as new |
| Failed board | with more than one board `ignoreBoardErrors` defaults to **true**: a 404 / 5xx board is skipped silently | no item and no error, so a board that moved ATS just goes quiet. Its old ids stay in `seenIds`, so at least it does not re-emit when back |
| Seen-id cap | `DEFAULT_MAX_SEEN_IDS = 5000`, oldest-first eviction, ids not seen this poll kept first | over 5,000 tracked jobs across the trigger's boards, evicted ids come back as new |
| Dates | Greenhouse `publishedAt = first_published ?? updated_at`; the list endpoint the trigger calls (`/jobs?content=true`) shows only `updated_at` in Greenhouse's own docs example (`first_published` appears in the single-job response) | the "published" date is in practice the last edit |
| Ashby unlisted | `fetchAshbyBoardJobs` returns `response.jobs` as is; no `isListed` filter | unlisted (hidden) Ashby postings are emitted too; `@absolutejs/job-sources` drops them |
| Keys | `${board}:${id}` (Ashby `id`, Greenhouse numeric `id`) | fine as long as Ashby ids stay stable (not guaranteed by Ashby's docs, per job-sources) |
| State | n8n workflow static data of the trigger node | state lives inside n8n: a re-imported or duplicated workflow starts empty → backlog again |

Lever is not covered by this node.

### 3. Lever `createdAt`: still not first-party
Lever's own `postings-api` README (re-read today via raw.githubusercontent.com) lists posting
fields without any date. A web search (summary, pages not opened) finds third-party Apify
actors and blogs that read a `createdAt` on live postings, described as epoch ms by one and
as an ISO string by others. **Open:** treat `createdAt` as optional provenance if it shows
up, never as the event date, and never depend on it.

## Apply
- **Form D in n8n:** use Schedule (daily) → HTTP Request to
  `efts.sec.gov/LATEST/search-index?q=&forms=D&dateRange=custom&startdt={{yesterday}}&enddt={{today}}`
  with a Header Auth credential carrying `User-Agent: <Company> ops@<your-domain>`.
  Batching 1 request / 200 ms, **no Retry On Fail on 429**. Then IF "`hits` exists": with
  no `hits`, stop and alert with `errorMessage`, never "0 filings". Then split
  `hits.hits`, dedupe on `_source.adsh`, and keep `form == "D"` for new rounds (`D/A` →
  update the existing round). Always send both dates.
- **If you already use `n8n-nodes-job-boards` triggers:** before activating, run one
  production poll into a No-Op (or set the filter to match nothing new) so the backlog is
  absorbed and nothing goes out. Leave `Limit` empty on the trigger and cap later with a
  Limit node (jobs past the trigger's limit are lost). Turn **Ignore Board Errors off** and
  give each board its own trigger, or alert when a board returns zero jobs twice in a row.
  Keep the trigger unfiltered and filter in a later node, so a filter change doesn't replay
  old roles as new. For Ashby add a Filter `isListed == true` (Simplify off to see it).
- **Copy rule stays:** no "you just posted X" from this node's `publishedAt`. For Greenhouse
  it is `updated_at` (last edit) unless you call the single-job endpoint.
- Measure: how many first-week "new jobs" a trigger emitted per board vs the board size. If
  they are equal, the backlog leaked into outreach.

## Lab impact
- Edits the existing 03 signal-sources ROADMAP item and the 02/03 `next_steps` entry: the
  ATS adapter's **first complete pull is a baseline that produces no events**. The diff runs
  on the **unfiltered** board, with ICP / keyword filters applied to events afterwards, and
  no limit is applied before the seen set is written. Hidden Ashby rows (`isListed: false`)
  are dropped. The Form D source discovers filings through EFTS per filing day (both dates
  always sent; a body without `hits` is a failed pull → `Unknown`, never "no funding";
  dedupe on `adsh`; `forms=D` only, originals vs `D/A` by `form`). It also needs a
  `User-Agent` identity setting and stops on 429.
- No code change in this commit (research run with a budget of 1).

## Sources
- https://pypi.org/pypi/edgartools/json → https://files.pythonhosted.org/packages/27/54/c90971a2b0279b829ffa7168e2200081f0b9ae635291a70cb1d2f191b210/edgartools-6.7.0-py3-none-any.whl — opened 2026-12-18 (`edgar/search/efts.py`, `edgar/exceptions.py`, `edgar/current_filings.py`, `edgar/httpclient.py`, `edgar/offerings/exempt/formd.py`)
- https://registry.npmjs.org/n8n-nodes-job-boards/-/n8n-nodes-job-boards-0.2.3.tgz — opened 2026-12-18 (README, trigger + helper + filters source)
- https://registry.npmjs.org/@absolutejs/job-sources/-/job-sources-0.2.2.tgz — opened 2026-12-18 (CHANGELOG: 0.2.1 / 0.2.2 change only license + build; behaviour as in the 2026-11-14 note)
- https://raw.githubusercontent.com/grnhse/greenhouse-api-docs/master/source/includes/job-board/_jobs.md — opened 2026-12-18 (list example: `updated_at` only; retrieve-a-job example: `first_published`)
- https://raw.githubusercontent.com/lever/postings-api/master/README.md — opened 2026-12-18 (no date field documented)
- https://registry.npmjs.org/-/v1/search?text=lever+postings (also `ashby+job+board`, `greenhouse+lever+ashby`, `ats+job+scraper`) — opened 2026-12-18, package discovery only
- Lever `createdAt` on live postings (dev.to/zsevic/integration-with-lever-public-jobs-api-2mnn, apify.com Lever actor pages) — search summary, not opened
- https://www.sec.gov/os/webmaster-faq#developers — linked from edgartools, not opened (host blocked)
