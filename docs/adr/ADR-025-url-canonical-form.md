# ADR-025: Website Values Are Stored in One Canonical Form — `http`, `www.` on Bare Registrable Hosts

## Status

Accepted — 2026-12-03, owner decision. Supersedes the bare-host/`AMBIGUOUS` policy of
`docs/archive/plans/defects/HANDOFF.md` (PART1 N3) and the "scheme is preserved" behaviour of
`URLNormalizer` up to and including v0.1.5. Implementation: `normalizers/url.py` 0.2.0,
`tests/unit/test_url_normalizer.py` (`TestCanonicalForm`), golden
`tests/unit/test_url_psl_acceptance.py`.

## Context

The app's name is normalization: a normalized field holds one shape per value. The URL
normalizer preserved the declared scheme and `www`, so one company's website could be stored as
`https://acme.ir`, `http://www.acme.ir` and `acme.ir` in three rows of one column — three keys
for one site in every join, dedup and downstream export. 97% of a measured 1.27M-row website
column was bare hosts; those stored as `AMBIGUOUS` at confidence 0.5 because choosing a scheme
was a guess.

The owner's decision, after reviewing the case table (bare hosts, subdomains, multi-part
suffixes, IP hosts, ports, paths, IDN): normalization means the stored value, not only the
comparison key. Forcing `http` is acceptable because the browser resolves the redirect; the
"lossy" objection was weighed and declined — this is a copy pipeline, the source database keeps
every original value and `structured.declared_scheme` keeps what each value stated.

## Decision

**The canonical rule**, applied to `http`/`https` URLs and bare hosts only:

| Part | Rule |
| --- | --- |
| scheme | becomes `http`; declared scheme kept in `structured.declared_scheme` |
| `www.` | added exactly when the host IS the bare registrable domain (PSL); never doubled |
| subdomains | `de.wikipedia.org` stays `de.wikipedia.org` — no host is invented |
| hosts the PSL abstains on | IPs, `localhost`, single labels, unknown suffixes: never get `www.` |
| ports | default port of the DECLARED scheme drops (`:80`, `:443`, `:21`); any other port stays |
| path | case preserved, never stripped; an empty path becomes `/` |
| query/fragment | untouched; tracking params still flagged, never removed |
| IDN | punycode first, then the canonical rule |
| bare host | `acme.ir` → `http://www.acme.ir/`, `NORMALIZED`, 0.9, flagged `PARSER_FALLBACK` — a stated policy, disclosed, not a guess |
| other schemes | `ftp://`, anything else: pass through exactly as before |

**The rule is a stored-value rewrite.** The destination column holds the canonical form; the
review/lineage records keep `original`. `AMBIGUOUS` no longer exists for URL values.

## Consequences

- One shape per website field in every destination, export, join and benchmark; the no-scheme
  `AMBIGUOUS` class disappears from type-quality scoring.
- The destination no longer shows which host declared `https`. The signal is preserved in
  `structured.declared_scheme` and, per run, in the source database. Re-clone is the rollback.
- The naive one-liner (`s|^|http://www.|`) is NOT the rule: the case table above is
  implemented against the bundled PSL snapshot and is pinned case-by-case in the tests. A host
  the PSL does not know never gets `www.` (no guessing, ADR-018 spirit intact).
- `Normalizer.version()` moves 0.1.0 → 0.2.0 and the gold corpus expectations move with it;
  re-normalizing a destination under the new rule is a profile-version-visible change, not a
  silent one.
