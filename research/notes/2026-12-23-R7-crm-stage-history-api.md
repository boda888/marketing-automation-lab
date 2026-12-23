# R7 · Reading record stage moves back out of the CRM over the API (2026-12-23)

## Question
The 2026-12-14 note left this open: are **record** stage moves readable over the API, or
only pipeline configuration changes? The moves in question are deal / lead entering
"Meeting booked", "Proposal" or "Won", with time and who or what moved it. Without them a
funnel cannot show meeting → deal conversion or time in stage, and cannot tell a move by
the outbound integration from a move by a rep.

## Findings
Method: developers.hubspot.com, knowledge.hubspot.com, community.hubspot.com,
developers.pipedrive.com, pipedrive.readme.io, devcommunity.pipedrive.com and
docs.attio.com were again refused by this run's network policy (proxy 403). I read the
vendor-generated clients without calling any API:
- HubSpot: the official Python client `hubspot-api-client` 13.0.0 (PyPI, 2026-11-02).
  This is still the latest release; the files read were `crm/deals` and `crm/objects`
  `basic_api` / `batch_api` and the models.
- Pipedrive: the official `pipedrive` 43.0.2 (npm). It is newer than the 37.0.0 read on
  2026-12-14. The files read were `dist/versions/v1` `deals-api` and the changelog models,
  and the `dist/versions/v2` deal model.
- Twenty: the vendor's `twenty-sdk` 2.74.0 (npm), `dist/define` and `dist/logic-function`.

Two web searches added context. Those are labelled as search summaries below.

**Where a record's stage history lives:**

| | Read call | What one history item carries | Bulk? | Who moved it |
|---|---|---|---|---|
| HubSpot | `propertiesWithHistory=dealstage` (or `hs_pipeline_stage` on tickets / custom objects) on `GET /crm/v3/objects/{type}/{id}`, on the list `GET …/{type}` and in the batch-read **body** (`POST …/batch/read`: `inputs`, `properties`, `propertiesWithHistory`, `idProperty`) | `value`, `timestamp`, `sourceType`, `sourceId`, `sourceLabel`, `updatedByUserId` (`ValueWithTimestamp`) | list and batch read yes; **search no**: `PublicObjectSearchRequest` has only `query`, `limit`, `after`, `sorts`, `properties`, `filterGroups` | `sourceType` / `sourceId` / `updatedByUserId` per value |
| Pipedrive | `GET /v1/deals/{id}/changelog` ("List updates about deal field values"; `cursor`, `limit`) and `GET /v1/deals/{id}/flow` (`items=dealChange,…`, `all_changes=1` adds custom-field changes) | `field_key` (e.g. `stage_id`), `old_value`, `new_value`, `actor_user_id`, `time`, `change_source` ("app", "mobile", "api", …), `change_source_user_agent`, `is_bulk_update_flag` | **per deal only**; v2 deal list gives just `stage_change_time` (last move) | `change_source` + user agent separate API moves from reps |
| Attio | `GET …/entries/{id}/attributes/{status}/values?show_historic=true` (2026-12-14 note) | value with `active_from` / `active_until` | per entry | not checked this run |
| Twenty | standard `timelineActivity` object (`target`, `timelineActivityTypeId`, `happensAt`, `properties`); an app can `defineTimelineActivityType` with `emit: { on: "updated", objectUniversalIdentifier, through: { triggerFieldUniversalIdentifiers } }`, i.e. an activity on a given field's update | `happensAt` + free `properties` | read as records | not visible from the types |

**Traps that change how a reader must be built:**
- **HubSpot history is not searchable.** "Deals that entered Meeting this week" cannot be
  one search call. The cheapest correct path is to search or list ids by
  `hs_lastmodifieddate`, then batch read them with `propertiesWithHistory=dealstage`. The
  SDK warns that asking for history "will reduce the maximum number of objects that can be
  read by a single request". The exact cap is not in the SDK; a community post puts batch
  read at 50 inputs (search summary, about contacts). Size batches as configuration and
  split on a 400 response, rather than hard-coding 100.
- **HubSpot moves by your own integration are recognisable.** Every history value carries
  `sourceType` / `sourceId`, so the funnel can mark a stage as set by the pipeline rather
  than by a rep. The enum values are not listed in the SDK, so read them from a real
  record before mapping.
- **Pipedrive has no bulk stage history.** History is per deal (`changelog` or `flow`).
  Practitioners backfill deal by deal and keep the history going forward from webhooks v2,
  whose `deal` change events carry `data` plus `previous` (search summary). The cheap
  path: list deals with `updated_since`, compare `stage_change_time` with your stored
  value, and call `changelog` only for deals whose value moved.
- **Pipedrive history does not follow a conversion.** History stays behind on a lead → deal
  conversion (2026-12-14 note), so the converted deal's changelog starts at conversion.
  The ops store must keep the lead's own moves under the alias.
- **Twenty records history only if you ask for it.** The SDK shows that an app can declare
  "emit an activity when this field updates". Whether the built-in update activities carry
  before / after values in `properties` is not visible from the types, so a lab reader
  would define its own stage activity type.

## Apply
- HubSpot + n8n (weekly funnel): a Schedule node, then a search on deals with
  `hs_lastmodifieddate` ≥ last run, returning ids only. Next, an HTTP Request
  `POST /crm/v3/objects/deals/batch/read` with `propertiesWithHistory: ["dealstage"]` in
  batches of 50. Write one row per history value (deal id, stage, timestamp, sourceType)
  to a sheet or table. Meeting → deal rate and days in stage then come from rows, not from
  the current stage.
- Pipedrive + n8n: keep a `deal_id → stage_change_time` table. Each run, list deals with
  `updated_since` and call `GET /v1/deals/{id}/changelog` only where `stage_change_time`
  changed. Filter `field_key = stage_id` and keep `change_source`, so "moved by api"
  (your automation) and "app" (a rep) show as separate funnel lines.
- Do not report "deals that reached Proposal" from the current stage field in any CRM. A
  deal that moved on to Won or back to Lost disappears from the count. Count entries from
  history rows.

## Lab impact
- 08 CRM sync, lifecycle / stage item: add a stage-history reader per CRM that returns
  `StageMove(record_id, from_stage, to_stage, at, source, actor)`. HubSpot comes from
  batch-read `propertiesWithHistory` (search used only for ids, configurable batch size).
  Pipedrive comes from `changelog` gated by `stage_change_time`, with `change_source`
  kept. Attio comes from `show_historic`. Moves by the lab's own writer are marked from
  `sourceType` / `change_source`. Added to ROADMAP 08 and `next_steps`.
- 10 reporting: meeting → deal and time in stage come from `StageMove` rows only, never
  from the current stage.

## Sources
- https://pypi.org/pypi/hubspot-api-client/json → `hubspot_api_client-13.0.0-py3-none-any.whl`
  (`crm/deals/api/basic_api.py`, `batch_api.py`; models `value_with_timestamp`,
  `batch_read_input_simple_public_object_id`, `public_object_search_request`) — opened 2026-12-23
- https://registry.npmjs.org/pipedrive/-/pipedrive-43.0.2.tgz (`dist/versions/v1/api/deals-api`,
  `models/get-changelog-response-all-of-data-inner`; `dist/versions/v2/models/deal`) — opened 2026-12-23
- https://registry.npmjs.org/twenty-sdk/-/twenty-sdk-2.74.0.tgz (`dist/define/index.d.ts`
  timeline activity types, `dist/logic-function/index.d.ts` `createTimelineActivity`) — opened 2026-12-23
- https://community.hubspot.com/t/hubspot-get-contact-entity-api-request-returns-431/167310,
  https://pipedream.com/community/t/why-is-the-hubspot-contact-property-change-workflow-hitting-the-maximum-input-limit-in-a-batch-request-and-not-sending-error-notifications/8944
  (batch read 50 inputs; history via batch-read body) — search summary, not opened
- https://devcommunity.pipedrive.com/t/get-all-deals-stages-history/4686,
  https://pipedrive.readme.io/docs/guide-for-webhooks-v2 (no bulk stage history; webhooks v2
  `data` + `previous`) — search summary, not opened
- not reachable 2026-12-23 (proxy 403): developers.hubspot.com, knowledge.hubspot.com,
  community.hubspot.com, developers.pipedrive.com, pipedrive.readme.io,
  devcommunity.pipedrive.com, docs.attio.com
