# 05 · AI research + first-line personalisation

**The pain:** one bad model response ships to the whole list. A first line that cites a
signal nobody gave the model, a two-year-old funding round, the company's HQ country
instead of the campaign's, or a link a scraped page told the model to add, goes out to
hundreds of people before anyone reads it.

Status: **v0.1.0** (2026-12-01) — library, eval CLI, FastAPI service and an n8n workflow,
offline tests with scripted fake LLM clients; no live LLM call, workflow never imported into
a live n8n.

## What exists

One model answer goes through `decide(text, stop_reason, facts, campaign, today=...)`:

```
model output --parse_output--> FirstLineRecord | ParseError ------------> review
                 (stop_reason must be end_turn / stop_sequence, exact keys, enum case-folded)
record --qa_check--> length, banned phrases, links / e-mails, {{placeholders}},
                     campaign_geography echoed from the campaign, no other watched geography
                     in the line ------------------------------------- fail -> review
no_hook_found ------------------------------------------------------------> segment line
record --citation_guard--> every cited id exists, has a non-homepage evidence URL, a date
                           (event date, else observation date), not future, not older than
                           campaign.max_age_days ------------------- fail -> segment line
                                                                    pass -> the line ships
```

- `FIRST_LINE_SCHEMA` is written for grammar-constrained output: all keys required,
  `additionalProperties: false`, no `minLength` / `maxLength` (unsupported there — length is
  checked in `qa`). The parser still trusts nothing: refusals and `max_tokens` cut-offs can
  break the schema, and enum casing is not guaranteed
  ([Anthropic structured outputs](https://platform.claude.com/docs/en/build-with-claude/structured-outputs),
  opened 2026-11-29). The citations API feature cannot be combined with structured output,
  so evidence is cited by fact id inside the record.
- A QA failure goes to **review**, not to the segment line: it usually means the prompt or
  campaign config is wrong for every row, and a silent fallback would hide that. A guard
  failure (no evidence) goes to the **segment line**: no evidence → no personalisation, never
  an invented one.

## Generator stage

`generate_first_line(client, facts, campaign, company=..., today=...)` wraps one model call:

```
facts --screen_facts--> dropped (no_evidence_url / undated / future_dated / stale /
                        duplicate_id / empty_text / instruction_like_text), reported per id
none usable ---------------------------------------> segment line, **no LLM call**
payload --check_contract--> every schema field and `no_hook_found` named in the system
                            prompt, every required input present ---- fail -> ContractError
client.complete(system, JSON payload, FIRST_LINE_SCHEMA) --LLMError--> review
answer --decide(usable facts only)--> line / segment / review   (+ calls, tokens)
```

- Fact text is untrusted web data: it is sent JSON-encoded inside the user turn, the system
  prompt says never to follow instructions in it, and facts that read like instructions are
  dropped before the call
  ([Anthropic: mitigate jailbreaks and prompt injections](https://platform.claude.com/docs/en/test-and-evaluate/strengthen-guardrails/mitigate-jailbreaks),
  opened 2026-11-30). Source URLs are not sent, so the model has no link to paste.
- A model that cites a dropped fact gets `unknown_fact` → segment line.
- A broken prompt ↔ schema ↔ input contract raises instead of sending: it is a config fault
  that would hit every row (a removed input once made a model emit a wrong default for a
  whole list).
- `FakeLLMClient` replays scripted `LLMResponse`s / errors and records calls;
  `anthropic_request` / `parse_anthropic_response` build and read Messages API bodies with
  `output_config.format`, but nothing in the lab sends them.

## Reviewer stage

`personalise(generator, reviewer, facts, campaign, company=..., today=...)` runs the
generator, then `review_line()` on a `line` decision:

```
numbers in the line (digits, "two".."twenty"; "one" is idiom) not in a cited fact's text
    -------------------------------------------> segment line, **no reviewer call**
reviewer(line + cited facts only, JSON) -> REVIEW_SCHEMA {verdict, unsupported_claims, reason}
    unsupported (with the claims) -------------> segment line
    refusal / max_tokens / bad or contradictory JSON / LLMError -> review
    supported ---------------------------------> the line ships
```

Counts and amounts are compared in code, never left to a model (the failure where a model
did signal arithmetic wrong and still rated every line "Strong"). Usage (calls, tokens) is
summed over both stages, so cost per row is one number.

## Eval set

[`examples/eval-first-lines.jsonl`](examples/eval-first-lines.jsonl): 20 fictional
`.example` rows, each with the outcome a person would accept and the generator / reviewer
answers to replay — happy paths, no signal, stale / homepage / future-dated evidence, an
injected instruction in scraped text, the HQ country instead of the campaign's, an invented
count, an unsupported claim, a banned phrase, refusals, truncation and a timeout.

```bash
python -m personalize.evals examples/eval-first-lines.jsonl   # JSON report, exit 1 on a fail
```

The scorer is deterministic: outcome accuracy and confusion, `shipped_bad` (a line went out
on a row that should not have shipped one), `forbidden_content` (a shipped line contains a
string the case forbids, e.g. the injected link or the HQ country), `wasted_calls` (model
calls beyond the case's budget — rows with no usable evidence have a budget of 0),
`unexpected_review_rate`, and calls / tokens per case (denominator: every case in the set).
`EvalGate` defaults: accuracy ≥ 0.95, nothing bad shipped, nothing forbidden shipped, no
wasted call, ≤ 10 % of rows wrongly sent to a person. The offline run measures the gates
and fallbacks around the models, not a model: `run_eval(cases, clients_for=...)` with live
clients measures one on the same cases. The gate runs inside `pytest`.

## API

`create_app(FirstLineService(generator, reviewer), api_token=...)` — the caller wires the
model clients; the service never picks a model on its own.

`POST /v1/first-line` (bearer token): `{row_id, company, campaign, facts, today?}` →
`{row_id, campaign_id, today, outcome, first_line, cited_fact_ids, reasons, dropped_facts,
usage: {llm_calls, input_tokens, output_tokens}}`.

| status | when | what n8n does |
|---|---|---|
| 200 | `line` / `segment` / `review` decision | Switch on `outcome` |
| 422 | the row does not fit the request model (empty company, unknown fact kind, > 50 facts) | row to review; a retry cannot fix it |
| 500 `contract` | prompt ↔ schema ↔ input contract broken (`problems` listed) | stop the batch: it would hit every row |
| 503 `no_model` | the row has usable facts but no client is configured | stop; never a silent segment line |
| 401 | missing / wrong bearer token | stop |

A row with no usable facts gets its segment line with no model call even when no client is
configured. `dropped_facts` reports every fact the gate kept from the model, with reasons, so
a research step that keeps feeding homepages or stale dates is visible per row. `today` pins
recency for replays; by default it is the service clock's UTC date. The route is a plain
`def` (runs in FastAPI's thread pool); keep the model client's timeout under the caller's.

## n8n workflow

[`n8n/first-line-batch.json`](n8n/first-line-batch.json) — called by the research /
enrichment workflow with one item per row:

```
rows -> Config -> POST /v1/first-line (no retry, neverError + fullResponse, 60 s, 5 rows / s)
     -> Decision (status + body + row_id) -> Batch gate -> Switch
        line / segment ------------> Sequencer: write first line   (sub-workflow, 06)
        review / http_422 ---------> Review queue: log row
        anything else (fallback) --> Alert -> Stop batch
     service unreachable ----------> Alert -> Stop batch
```

The **batch gate** is a Code node that runs once over every row's answer before anything is
written: a 401, a 500 `contract`, a 503 `no_model` or an outcome the workflow does not know
is a configuration fault that hits every row, so it throws and the whole batch stops (point
Workflow Settings → Error Workflow at 09's `error-alert`) instead of writing the rows that
happened to pass. No n8n retry on the model call: every answer the service gives is final
for that row, and a retry would pay for a second generation. Node parameters (batching,
`neverError`, `fullResponse`, `timeout`, Execute Workflow Trigger `inputSource:
passthrough`, Stop and Error) were read from the n8n master source on GitHub (2026-12-01;
docs.n8n.io was not reachable).

[`examples/demo-batch.json`](examples/demo-batch.json): seven fictional `.example` rows with
the answers a fake client replays and the branch each must take — a line that ships, a
homepage-only row and a stale round (segment, no call), an invented count (segment, no
reviewer call), the HQ country in the line (review), a row with an unknown fact kind (422 →
review) and an injected instruction in scraped text (dropped, segment, no call).
`tests/test_n8n.py` replays the batch through the API and the workflow's gate (its JavaScript
run under Node.js, plus a Python mirror) and Switch, and checks that a service without model clients or with a broken contract stops the batch
before any write.

## Run it

```bash
python -m pip install -e ".[dev]"   # dev includes fastapi / httpx for the API tests
python -m pytest -q
```

## Limits

- The workflow was checked structurally and by replay in Python; it has never been
  imported into a live n8n. The batch gate's JavaScript runs under Node.js in the tests with
  a minimal `$input` stand-in, not inside n8n's Code-node sandbox.
- The guard checks citations structurally; whether the line *says* what the cited fact says
  rests on the number check plus a reviewer model, whose verdict is only as good as that
  model (the eval set replays scripted verdicts; no real model has been scored). A year or number in the line that no cited fact
  contains sends the row to the segment line even when it is harmless.
- Geography in the line is caught only for names on the campaign's `other_geographies`
  watch list.
- No live LLM transport; the instruction screen is a narrow regex (a
  phrasing it does not know still reaches the model, JSON-encoded, with the policy stated).
- One call per row, no repair retry: an unusable answer goes to review.
