# ADR-023: UI Scope and Technology — Five Screens, React + Mantine, Served by the API

## Status
Accepted — 2026-10-28. Implements `docs/improvement-report.md` U1 (owner decisions R5-R8, R10,
R18-R23; plan decisions Q4, Q5, Q7, Q14). Built in Phase 4 of round 2.

## Context

The old UI has 18 page files and 13 navigation items, and no page shows the review queue. The
queue and the verdict route exist (ADR-018), so the human decision for every `AMBIGUOUS` value
can be made only by calling the API by hand. The owner judged looks, navigation, page count,
wording and speed to be wrong (R7).

## Decision

**Five screens:** Connections, New clone, Jobs, Review, Quality. Overview, Profiles, Fields,
Rules, Preview, Warnings, Collisions, Dictionaries, Settings and the mode switch go (R19), with
the Playwright specs of those pages (Q14). Their API routes stay.

**Technology (R8, Q7).** React + Mantine (`@mantine/core`, `@mantine/hooks`, exact versions).
`ui/` is replaced in place (Q5); the API client and types carry over where they still fit.

**One port.** The API serves the built UI, so there is no CORS. No CDN, no web fonts, no
telemetry. `/docs` and `/redoc` are switched off, because their Swagger and ReDoc assets come
from a CDN and no allowed dependency (Q7) supplies them; `/openapi.json` stays. Owner decision
2026-11-07: "2. a" (rule `/docs` out, no new dependency).

**Review screen.** One distinct value at a time, ordered by occurrences. One key each for
accept, other value, keep ambiguous and undo, and buttons for the same. No reading is
pre-selected: people accept a shown suggestion more often, right or wrong, so "other value" and
"keep ambiguous" cost the same one key as "accept". Budget: 0.1 s per key press, 1 s per page;
the full list loads once, with no server paging (R22).

**Raw value only in review (R23).** Only the review route returns the raw value and its
candidate readings (tested: `tests/unit/test_u1_review_route.py`).

**English only; no login, no WCAG target, no dark mode (R10).**

## Limits

- **R23, refined by D16.** Owner, 2026-11-07: "R. a": a raw value appears only in the direct
  answer to the caller who sent it. So `/preview`, `/field-test` and `/suggest-profile` may echo
  their own input, and "d16. c": `disguised_missing[].value` stays raw because D4's confirm step
  needs the exact values. Job errors, `/runs/{id}/values` and the access log are masked. Stored
  error text keeps its values (the metadata database holds them anyway) and is masked by the
  route. `/runs/{id}/handoff` and `/runs/{id}/collisions` are masked too (owner,
  2026-11-09: "take your all recommendations."; "Mask + TEST-CHANGE (Recommended)"). The handoff's
  comparison, display and parsed values are masks now, so a consumer cannot compare on them
  (owner, 2026-11-09: "Accept (Recommended)").
- **New clone cannot pick tables.** Every table of the origin database is cloned, because the
  clone API has no table filter; the screen picks columns and their semantic types only. Owner
  decision 2026-11-07: "1. a" (recorded as a limit).

- Agents take no screenshots (Q4). Every screen is checked against the running stack by the
  owner (`docs/plans/round2/LOCAL_VERIFY.md`).
- The raw value is at rest in the metadata database already; the review route is the one place
  it leaves, and it relies on ADR-022's local-network-only policy.

## Consequences

`ui/` builds into the API image; `app.py` mounts it. A new route returns the unmasked queue
entry. Pages not in the list above are not rebuilt.

## Amendment 2026-11-22: New clone picks the origin schema

A teammate saw no tables for `company_intel`: the screen asked for tables without a schema, the API
then looked in `public`, and `public` held none (the tables lived in `iees` and others). The
screen now asks for the schemas that hold tables (`GET .../schemas`), shows an "Origin schema"
drop-down for Postgres, and sends `source_schema`. A job copies one schema; another schema is
another job. Owner decisions 2026-11-22: "1. a" (one schema per job, drop-down in step 1) and
"2. a" (version 0.1.1).

## Amendment 2026-11-26: /docs and /redoc are back, served from vendored assets

Owner decision 2026-11-26: "2. turn it on completely." The original objection (CDN assets, and
"no new dependency") is answered without breaking the offline rule: Swagger UI (`swagger-ui-dist`
5.36.0, Apache-2.0) and ReDoc (`redoc` 3.3.0, MIT) became `ui/` dev-dependencies; their bundles
are copied into `ui/dist/vendor/` by the build's postbuild step, and the API serves `/docs` and
`/redoc` as pages referencing only same-origin assets. No runtime CDN, one port as before. The
dist offline tests scan every file including the vendored ones for telemetry/CDN hosts; the two
heuristics that hit license comments and XML namespaces carry an annotated, dated exclusion —
per the repo's vendoring rule the vendor bytes are never edited. `/openapi.json` unchanged.

Also in this amendment: the served OpenAPI version reads normapi's `pyproject.toml` at startup
instead of a hand-bumped constant, which had drifted (it said 0.1.1 while the release was
0.1.4). `scripts/check_release_version.py` keeps the pyproject true, so the version has one
source.
