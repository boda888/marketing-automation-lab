# R7 · Modelling outbound in the CRM: custom objects, pipelines and stages over the API (2026-12-14)

## Question
Which outbound facts get their own records, and which are properties on a contact or
company? Facts here are signals, sequence enrolments, call outcomes and the meeting → deal
hand-off. How does each CRM let an integration create stages and keep stage history?
And which API traps change how the lab's 08 CRM sync must write?

## Findings
Method: developers.hubspot.com, knowledge.hubspot.com, docs.attio.com,
developers.pipedrive.com and twenty.com were refused by this run's network policy (proxy
403). I read, without calling any API, the vendor-generated clients:
- HubSpot: the official Python client `hubspot-api-client` 13.0.0 (PyPI, 2026-11-02).
- Pipedrive: the official `pipedrive` 37.0.0 (npm, 2026-11-25, v2 models).
- Twenty: the vendor's `twenty-sdk` 2.71.0 (npm, 2026-12-07, `dist/define`).
- Attio: the OpenAPI copy inside the third-party `attio-js` 0.1.1, dated April 2025 and
  possibly stale.

Tier gating and HubSpot's native intent properties come from two web searches. Those are
search summaries; I did not open the pages behind them.

**What each CRM gives an outbound integration:**

| | HubSpot | Attio | Pipedrive | Twenty |
|---|---|---|---|---|
| Own object for events (signals, enrolments) | custom object schema: `POST /crm-object-schemas/v3/schemas` with `name`, `labels`, `properties[]`, `required_properties`, `searchable_properties`, `primary_display_property`, `associated_objects`. Enterprise only (search summary) | custom object `POST /v2/objects` (scope `object_configuration:read-write`) | **none**: leads, deals, persons, orgs, activities only; extra facts are custom fields keyed by **random 40-char hashes** | app-defined object (`defineObject`: `nameSingular` / `namePlural`, `fields[]`, `universalIdentifier` UUID, `isUICreatable` / `isUIEditable`) |
| Idempotent key on that object | a property with `has_unique_value: true`, which "can't be changed" once set. It can then be the batch-upsert `idProperty` | unique attribute + assert `PUT …/records?matching_attribute=` (2026-10-29 note) | none; search then create | object `duplicateCriteria` (2026-10-29 note) |
| Stages | `/crm/v3/pipelines/{objectType}`; the SDK text says pipelines support `deals` and `tickets`. Deal stages **require** `metadata.probability` 0.0–1.0 in 0.1 steps. Custom-object pipelines are capped **across all custom objects combined** (search summary) | **status attribute** on an object or a list: `POST /v2/{target}/{id}/attributes/{attr}/statuses` with `title`, `celebration_enabled`, `target_time_in_status` (ISO-8601 duration). Statuses are archived, not deleted | `POST /api/v2/stages`: `pipeline_id`, `deal_probability`, `is_deal_rot_enabled`, `days_to_rotten` | `SELECT` field with options (kanban views) |
| Stage history | per pipeline / stage **audit** endpoints (`…/{pipelineId}/audit`, `…/stages/{stageId}/audit`) cover configuration changes, not record moves (read from the endpoint names) | values carry `active_from` / `active_until`; `GET …/entries/{id}/attributes/{attr}/values?show_historic=true` returns past statuses | not read this run | not read this run |
| "One row per account in a process" | association labels (v4): `USER_DEFINED` label with `inverse_label`; `max_to_object_ids` caps how many targets one record may hold under a label | **lists**: `PUT /v2/lists/{list}/entries` asserts **one entry per parent record** (updates it if found); `POST` allows several entries for one record; several matches → `MULTIPLE_MATCH_RESULTS` | lead → deal (`POST /api/v2/leads/{id}/convert/deal`) and back, both **async jobs** | relation fields (`RELATION`, `MORPH_RELATION`) |
| Source of a record | — | — | deal `origin_id` ("which API integration created this deal"), `channel` + `channel_id` | — |

**Details that change how a sync must write:**
- **Pipedrive conversion changes the id.** Converting a lead to a deal returns a
  `conversion_id` (UUID). `GET …/convert/status/{conversion_id}` moves through
  `not_started` → `running` → `completed` / `failed` / `rejected`, and only `completed`
  carries the new `deal_id` (or `lead_id` the other way). On success the **source is
  marked deleted**; notes, files, emails and activities move to the new record, while
  invoices and history stay behind on a converted deal. A sync that keeps writing to the
  lead id after converting writes to a deleted record.
- **HubSpot unique property is a one-way door.** Creating a `signal_event_key` or
  `enrolment_key` property with `has_unique_value: true` makes the CRM itself refuse
  duplicates, but the flag cannot be removed. Choose the key format before creating it.
- **HubSpot pipeline deletes can be validated first.** `DELETE` / `PUT` / `PATCH` on a
  pipeline take `validateReferencesBeforeDelete` and `validateDealStageUsagesBeforeDelete`.
  A stage-config script should set both so it cannot strand live deals.
- **Attio assert vs create on lists.** `POST` to a list happily adds a second entry for the
  same company, so a retried n8n node doubles the account in the "Outbound" board. `PUT`
  (assert by parent) is the retry-safe call. It fails loudly with `MULTIPLE_MATCH_RESULTS`
  once duplicates already exist.
- **HubSpot native intent is account-level state.** HubSpot's own intent features store
  "Intent signals active" and "Recent intent signals" (last 30 days) as **company
  properties** and log each signal as a timeline event (search summary). A third-party
  vendor's HubSpot package uses the same split: signal summaries as company properties,
  high-volume events (site visits) as a custom object associated to the company (search
  summary).

**The split practitioners converge on (my synthesis from the above, not a vendor rule):**
- current state that reps filter and workflows trigger on lives in properties: tier,
  latest signal, call state, sequence state;
- event history that the reporting needs lives in records: signals, enrolments, calls,
  meetings. Use custom-object rows (HubSpot / Attio / Twenty) or activities (Pipedrive),
  keyed by the lab's own idempotency key;
- the sales process lives in one stage field per process: a deal / lead pipeline, or an
  Attio list status;
- a pipeline is not the place for the 20 outbound micro-states.

## Apply
- HubSpot (Enterprise): create a `Signal` custom object with a unique `signal_key`
  property, set to source + event id or date, as `idProperty`. Batch-upsert signals from
  n8n, associate each to its company, and keep only `best_signal` / `tier` as company
  properties for views and workflows. On Pro (no custom objects), write the signal as a
  timeline note and keep the two properties.
- Attio: run outbound as a **list** on Companies with a status attribute, e.g. `Researching
  → Sequenced → Replied → Meeting → Disqualified`. Write it with `PUT /v2/lists/{list}/entries`
  (assert by parent), never `POST`. Set `target_time_in_status` on `Replied`, e.g. `P0Y0M2DT0H0M0S`,
  so stale replies show up.
- Pipedrive: when n8n converts a lead to a deal, poll the conversion status and
  write the new `deal_id` into your ops table / sheet **before** the next node writes
  anything. Set `origin_id` on API-created deals so you can filter "created by the
  pipeline" vs by reps. Turn on `is_deal_rot_enabled` + `days_to_rotten` on the first
  post-meeting stage.
- HubSpot stage scripts: always pass `validateDealStageUsagesBeforeDelete=true`, and give every
  deal stage a `probability`. The API requires it, so a stage-setup script without it fails.

## Lab impact
- 08 CRM sync: an IdMap entry must follow a Pipedrive lead → deal conversion. Use an
  async job with `conversion_id`, poll to a terminal status, and keep the old id as an
  alias. `failed` / `rejected` or no terminal status means review, never a write to the old
  id. Added to `next_steps` (08).
- 08 lifecycle / stage design (ROADMAP 08 second item): one stage field per process
  with history read where the CRM keeps it (Attio `show_historic`). Events go to records
  keyed by the lab's idempotency key (HubSpot unique property / Attio unique attribute).
  Attio list writes go through assert-by-parent only.

## Sources
- https://pypi.org/pypi/hubspot-api-client/json → `hubspot_api_client-13.0.0-py3-none-any.whl`
  (`crm/schemas`, `crm/pipelines`, `crm/associations/v4/schema` models and API paths) —
  opened 2026-12-14
- https://registry.npmjs.org/pipedrive/-/pipedrive-37.0.0.tgz (`dist/versions/v2`:
  add-stage-request, convert-lead-to-deal-request, get-convert-response1-data,
  add-deal-request, leads-api / deals-api docs) — opened 2026-12-14
- https://registry.npmjs.org/twenty-sdk/-/twenty-sdk-2.71.0.tgz (`dist/define/index.d.ts`
  ObjectManifest, FieldMetadataType) — opened 2026-12-14
- https://registry.npmjs.org/attio-js/-/attio-js-0.1.1.tgz (`openapi.json`: lists, list
  entries assert, statuses, historic values; third-party copy, April 2025) — opened 2026-12-14
- https://knowledge.hubspot.com/data-management/buyer-intent-intent-signals-and-custom-signals-frequently-asked-questions,
  https://knowledge.hubspot.com/data-management/create-custom-signals,
  https://support.propensity.com/hc/en-us/articles/46969681401499-Hubspot-Package-Fields —
  search summary, not opened
- https://knowledge.hubspot.com/data-management/track-crm-data-limits,
  https://developers.hubspot.com/docs/api-reference/2026-03/crm/limits-tracking/get-custom-object-types.md
  (Enterprise required for custom objects; pipeline cap shared across custom objects) —
  search summary, not opened
- not reachable 2026-12-14 (proxy 403): developers.hubspot.com, knowledge.hubspot.com,
  docs.attio.com, developers.pipedrive.com, twenty.com
