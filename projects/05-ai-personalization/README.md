# 05 · AI research + first-line personalisation

**The pain:** one bad model response ships to the whole list. A first line that cites a
signal nobody gave the model, a two-year-old funding round, the company's HQ country
instead of the campaign's, or a link a scraped page told the model to add, goes out to
hundreds of people before anyone reads it.

Status: 0.0.1 (2026-11-29) — library only, offline tests, no live LLM call, no API or n8n
workflow yet.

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

## Run it

```bash
python -m pip install -e ".[dev]"
python -m pytest -q
```

## Limits

- The guard checks citations structurally; it does not check that the line *says* what the
  cited fact says. That is the reviewer stage (next).
- Geography in the line is caught only for names on the campaign's `other_geographies`
  watch list.
- No LLM client yet (fake or live), no prompt ↔ schema consistency check, no eval set.
