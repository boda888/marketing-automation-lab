# R1 · Supabase as the ops DB: max rows, bulk-upsert defaults, client retries, plan limits (2026-12-29)

## Question
Open since 2026-11-13 (R1 Supabase note): what is the Data API's default max rows, is there
a REST rate limit, and what do Free / Pro cost and include? Also: what does a bulk upsert
from Clay, n8n or `supabase-js` do with rows whose keys differ, and does the official client
retry a failed write?

## Findings
Method: `supabase.com`, `api.supabase.com` (proxy 403), `docs.clay.com`, `docs.apollo.io`,
`airtable.com`, `ai-ark.com` and `moltsets.com` were all blocked this run, so the first-party
pages were not reachable. I read Supabase's **own docs and pricing source** in its monorepo
(`supabase/supabase` `master` via raw.githubusercontent.com): `apps/docs/spec/supabase_py_v2.yml`,
`apps/docs/content/guides/api/securing-your-api.mdx`, `packages/shared-data/plans.ts` (the data
behind the pricing page). I also read the official `@supabase/postgrest-js` 2.121.0 package
(npm, `src/`) and the PostgREST docs (`PostgREST/postgrest` `main`). Nothing was run against a
live project.

**Max rows: 1,000 by default on Supabase, unlimited in PostgREST itself.**
- Supabase reference (`select()` notes): "By default, Supabase projects return a maximum of
  1,000 rows. This setting can be changed in your project's API settings … keep it low."
  Paginate with `range()` (`Range` / `offset` + `limit`).
- PostgREST `db-max-rows` default is `∞`, so the 1,000 is a Supabase platform setting. A
  self-hosted PostgREST behaves differently.
- Effect on the n8n Supabase node (R1 2026-11-13: it keeps paging only while a page returns
  ≥ 1,000 rows): at the default, Return All works. If someone lowers max rows in the dashboard
  (as the docs recommend), Return All silently stops after page one.

**Rate limits: none on the Data API by plan, a DIY one in Postgres.**
- The Free plan lists "Unlimited API requests" (`plans.ts`).
- `securing-your-api.mdx` tells you to build per-IP / per-user limits yourself with a
  `pgrst.db_pre_request` function. Its example rejects more than 100 writes per IP in 5
  minutes with **HTTP 420** "Enhance Your Calm" (`raise sqlstate 'PGRST'`). It can limit only
  POST / PUT / PATCH / DELETE, because GET / HEAD run read-only and may be served by read
  replicas. If such a check is installed, an n8n / Clay sync sees 420, a code most retry
  settings don't treat as retryable.

**Plans (pricing source `plans.ts`, read 2026-12-29):**

| Plan | Price | Included | Notes |
|---|---|---|---|
| Free | $0 | unlimited API requests, 500 MB DB (shared CPU, 500 MB RAM), 5 GB egress + 5 GB cached egress, 1 GB file storage, 50,000 MAU | "paused after 1 week of inactivity", max 2 active projects |
| Pro | from $25 / month | one project on Micro compute; 8 GB disk / project then $0.125 / GB; 250 GB egress then $0.09 / GB; 250 GB cached egress then $0.03 / GB; 100 GB storage; 100,000 MAU; daily backups 7 days; 7-day logs | extra projects from $10 / month; no pausing on paid plans (`billing-on-supabase.mdx`) |
| Team | from $599 / month | — | — |
| Enterprise | custom | — | — |

This confirms the $25 Pro figure that the 2026-11-13 note had only from a search summary.

**Bulk upsert defaults in the official client (`postgrest-js` 2.121.0 source):**
- `upsert(rows, { onConflict, ignoreDuplicates = false, count, defaultToNull = true })` sends
  `Prefer: resolution=merge-duplicates` (or `ignore-duplicates`) and `?on_conflict=<cols>`.
  It returns no rows unless you chain `.select()`.
- For an array, it sets `?columns=` to the **union of keys across all rows**. With the default
  `defaultToNull = true`, a row that lacks one of those keys sends it as `null`. PostgREST
  docs: "any missing columns in the payload will be inserted as `null` value by default. To
  use the `DEFAULT` column value instead, use the `Prefer: missing=default` header."
  The client's docs say `defaultToNull` "only applies when inserting new rows, not when
  merging with existing rows". **Inference, not run:** a key one row lacks is in `columns`
  for the whole statement, so on a merge it is written from that row's `null`. A Clay /
  n8n chunk where some rows lack `phone` could then blank `phone` on leads that already had
  one. Confirm on a live project before relying on either reading.
- PostgREST bulk insert expects "a JSON array of objects having **uniform keys**". With
  `?columns=` PostgREST passes the JSON straight to Postgres, which is faster, and ignores
  any key not listed.

**Client retries: reads only.** `PostgrestBuilder` retries are on by default but only "for
idempotent requests (GET, HEAD, OPTIONS)" that fail on a network error or HTTP 503 / 520:
backoff 1 s, 2 s, 4 s, at most 3 attempts. **POST upserts are never retried by the client.**
The caller has to retry them, which is safe only because a merge-duplicates upsert on a
UNIQUE key is idempotent; a plain insert is not. URLs over ~8,000 characters (large
`.in('id', [...])` filters) cause aborts or header-overflow errors; use an RPC instead.

## Apply
- Make every ops-table upsert chunk **uniform**: build each row with the same key set
  (n8n Set node "Keep only set fields" with every column, or one Clay HTTP body template).
  Either send only the columns you mean to write in `?columns=`, or leave a key out of
  every row in the chunk. A key that is missing in some rows is written as `null`.
- On writes that must not wipe data (phone, owner, stage), send `Prefer: missing=default`
  (`defaultToNull: false` in `supabase-js`). Better still, split "insert new lead" and
  "update known fields" into two calls. Test once on a scratch row before a real sync.
- Leave the project's max rows at 1,000 if n8n's Supabase Get Many uses Return All. If you
  lower it, page with an HTTP Request node (`offset` + `limit` + `order=id.asc`) instead.
- Put n8n's Retry On Fail (or your own retry) on Supabase **upsert** HTTP calls and include
  420 and 503 in the retry set. `supabase-js` won't retry a POST for you. Don't retry
  plain inserts.
- Budget: Free is fine for a pilot but pauses after 7 quiet days. A client-facing ops DB is
  Pro, $25 / month including one Micro project, plus $10 / month for each extra project
  (e.g. a staging copy).

## Lab impact
None new: the planned 09 ops-table writer already lists Supabase / PostgREST with per-chunk
dedupe and bisect-on-failure (R1 2026-11-13). This note adds two constraints to that
existing `next_steps` item: every chunk is sent with uniform keys and an explicit `columns`,
and 420 / 503 are retried for upserts only.

## Sources
- https://raw.githubusercontent.com/supabase/supabase/master/apps/docs/spec/supabase_py_v2.yml — opened 2026-12-29 (`select()` notes: max 1,000 rows by default)
- https://raw.githubusercontent.com/supabase/supabase/master/apps/docs/content/guides/api/securing-your-api.mdx — opened 2026-12-29 (pre-request rate limit, HTTP 420, writes only)
- https://raw.githubusercontent.com/supabase/supabase/master/packages/shared-data/plans.ts — opened 2026-12-29 (Free / Pro / Team prices and inclusions)
- https://raw.githubusercontent.com/supabase/supabase/master/apps/docs/content/guides/platform/billing-on-supabase.mdx — opened 2026-12-29 (no pausing on paid plans)
- https://raw.githubusercontent.com/supabase/supabase/master/apps/docs/content/guides/platform/compute-and-disk.mdx — opened 2026-12-29 (Micro ≈ $10 / month; 60 connections / 200 pooler clients unchanged)
- https://registry.npmjs.org/@supabase/postgrest-js/-/postgrest-js-2.121.0.tgz — opened 2026-12-29 (`src/PostgrestQueryBuilder.ts` upsert, `src/PostgrestBuilder.ts` retry / URL length)
- https://raw.githubusercontent.com/PostgREST/postgrest/main/docs/references/api/preferences.rst — opened 2026-12-29 (`missing=default`)
- https://raw.githubusercontent.com/PostgREST/postgrest/main/docs/references/api/tables_views.rst — opened 2026-12-29 (bulk insert uniform keys, `columns`)
- https://raw.githubusercontent.com/PostgREST/postgrest/main/docs/references/configuration.rst — opened 2026-12-29 (`db-max-rows` default ∞)
- https://supabase.com/docs , https://supabase.com/pricing , https://api.supabase.com — blocked (proxy 403), not opened
