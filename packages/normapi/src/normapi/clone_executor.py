"""DB-clone-and-normalize feature — Phase 1 (schema clone) and Phase 2
(stream + normalize + populate) execution.

Phase 1 (`verify_and_create_schema`) runs synchronously from the route
handler — one DDL statement per table, fast even for many tables. Phase 2
(`start_phase2`) runs on a daemon `threading.Thread`, same process, same
`app.state`-held dispatcher/cache — see the corner-cut comment at the
actual `threading.Thread(...)` call site below for the reasoning (no
task-queue dependency exists in this codebase, and none is justified for
2 engines / one deployment).

Normalization reuses `DistinctValuePlanner.distinct_value_results`
directly (not `normalize_column_to_arrow`) — the same distinct-value-first
call `InMemoryStore._normalize_deduped` already makes for real runs. The
Arrow-native `normalize_column_to_arrow` shortcut only carries display/
comparison/search/ascii/normalization_status/confidence (see
`normexec.planner._JOIN_COLUMNS`); it drops each value's `.errors` list,
which decision #9 ("completely give full detail report") needs verbatim
in `normalization_clone_job_errors.error` — `distinct_value_results`
returns full `NormalizedValue` objects, so this path keeps the detail
that method would silently lose, for the identical dispatcher-call cost
(one call per distinct value either way).
"""

from __future__ import annotations

import dataclasses
import datetime as dt
import functools
import json
import multiprocessing
import os
import re
import threading
import uuid
from collections import Counter
from concurrent.futures import ProcessPoolExecutor
from importlib import resources
from typing import TYPE_CHECKING, Any

import psycopg
import sqlalchemy as sa
from normalizers.date import column_date_evidence
from normalizers.language import column_language_evidence
from normalizers.numeric import column_decimal_evidence
from normalizers.phone import PhoneNormalizer
from normalizers.postcode_validation import country_from_postcode_format
from normanalysis.type_detection import TypeSuggestion, suggest_semantic_type
from normexec.planner import DistinctValuePlanner
from normio.connectors import (
    ClickHouseConnector,
    ClickHouseDestination,
    PostgresConnector,
    PostgresDestination,
)
from normio.connectors._sql_base import DESTINATION_INSERT_CHUNK_ROWS, SOURCE_READ_BATCH_ROWS
from normio.connectors.postgres_destination import build_postgres_dsn

from normanalysis import disguised_missing
from normapi import lineage, secrets
from normapi.address_policy import AddressPolicyError, checked_addresses, resolve_and_check
from normapi.adjudication import Adjudication, source_identity
from normapi.scaffold_profile import SCAFFOLD_PROFILE
from normcore import (
    CloneJobStatus,
    ErrorPolicy,
    FieldSemanticType,
    MissingKind,
    NormalizationContext,
    NormalizationStatus,
    NormalizedValue,
)
from normio import storage_types

if TYPE_CHECKING:
    from collections.abc import Callable, Collection, Iterator, Mapping, Sequence

    from normcore.dispatch import NormalizerRegistry
    from normexec.cache import NormalizationCache

    from normapi.pg_persistence import PgPersistence
    from normcore import Dispatcher


class CloneJobNotFoundError(LookupError):
    pass


class CloneJobStateError(RuntimeError):
    """Raised when an action is attempted against a clone job that isn't in
    the state it requires — e.g. verify-database on a job that already
    passed Phase 1, or (decision #6) on a job whose destination database
    the user hasn't run `CREATE DATABASE` for yet. Routes.py maps every
    case to the same 409, so this is one exception, not one per case."""


def create_database_sql(database: str) -> str:
    """Decision #6's one-liner — not a method, not a class. Valid verbatim
    DDL text on both Postgres and ClickHouse: both read a double-quoted
    identifier with `""` as an escaped quote (checked live on both)."""
    quoted = database.replace('"', '""')
    return f'CREATE DATABASE "{quoted}";'


def bootstrap_database(engine: str) -> str:
    """The database used only to *open* a connection for list_databases()
    (decision #1) — before the user has picked a real database, some
    always-present database is needed just to connect. Never written to,
    never returned to the caller."""
    return "postgres" if engine == "postgres" else "default"


def build_source_connector(
    conn: dict[str, Any], database: str, schema: str | None = None
) -> PostgresConnector | ClickHouseConnector:
    """`schema` is Postgres-only and names the namespace inside `database`
    that table names are relative to. ClickHouse has no layer between
    database and table, so its `database` argument already is this."""
    password = secrets.decrypt(conn["encrypted_password"])
    # ADR-022: checked on every use, and the connection goes to the checked address.
    hostaddr = resolve_and_check(conn["host"])
    if conn["engine"] == "postgres":
        dsn = build_postgres_dsn(
            conn["host"], conn["port"], conn["username"], password, database, hostaddr=hostaddr
        )
        return PostgresConnector(conn["connection_id"], dsn, schema)
    if conn["engine"] == "clickhouse":
        return ClickHouseConnector(
            conn["connection_id"],
            conn["host"],
            port=conn["port"],
            username=conn["username"],
            password=password,
            database=database,
            hostaddr=hostaddr,
        )
    msg = f"Unsupported engine: {conn['engine']!r}"
    raise ValueError(msg)


def build_destination_writer(conn: dict[str, Any]) -> PostgresDestination | ClickHouseDestination:
    # ponytail: a two-branch if/else, not a DestinationConnector Protocol
    # — this is the only call site that ever touches destination writers,
    # and it already knows the engine from the saved connection. Add a
    # Protocol only when a 3rd engine (MySQL) makes this a three-way
    # branch.
    password = secrets.decrypt(conn["encrypted_password"])
    hostaddr = resolve_and_check(conn["host"])  # ADR-022
    if conn["engine"] == "postgres":
        return PostgresDestination(conn["host"], conn["port"], conn["username"], password, hostaddr)
    if conn["engine"] == "clickhouse":
        return ClickHouseDestination(
            conn["host"], conn["port"], conn["username"], password, hostaddr
        )
    msg = f"Unsupported engine: {conn['engine']!r}"
    raise ValueError(msg)


# R23: a job's error is shown to anyone who reads the job. A database or
# conversion error can quote the row it failed on, so only these keep their text.
_ERRORS_WITHOUT_VALUES = (RuntimeError, OSError, AddressPolicyError, psycopg.OperationalError)


def _job_error_text(exc: Exception) -> str:
    cause = exc.orig if isinstance(exc, sa.exc.DBAPIError) else exc
    if isinstance(cause, _ERRORS_WITHOUT_VALUES):
        return str(cause)
    return (
        f"{type(cause).__name__}: message withheld because it can quote source values. "
        "Read the source or destination database's own log for this job's time."
    )


# --- automatic field-type detection ---------------------------------------
#
# Without this, a column the operator did not explicitly list in
# `field_configs` is cloned verbatim, so the quality of a clone is capped
# by how exhaustively somebody hand-wrote its configuration. On a real
# 13-table source, a hand-written config covered 10 columns out of 114;
# every boolean, every date outside those 10, and every URL outside them
# was copied unnormalized even though this codebase has had working
# normalizers for all three the whole time.
#
# `suggest_semantic_type` (normanalysis, §61) already does the detection and
# already checks its own guess against real values. This calls it for the
# columns nobody configured and records the result as a SUGGESTION
# (`suggested_field_types`, shown per column by the plan). Applying it is
# opt-in, per job or per column (fix/robustness: applied by default it
# corrupted whole columns on real data, see `create_clone_job`). When opted in:
#   - an explicit config ALWAYS wins; inference only fills gaps,
#   - only a guess confirmed by real sampled values clears the threshold,
#   - what was inferred is written to the job as `inferred_field_configs`,
#     so the decision is inspectable rather than silent (§85).
def _env_seconds(name: str, default: int) -> int:
    try:
        value = int(os.environ[name])
    except (KeyError, ValueError):
        return default
    return value if value > 0 else default


_AUTODETECT_MIN_CONFIDENCE = float(os.environ.get("NORM_CLONE_AUTODETECT_MIN_CONFIDENCE", "0.9"))
_AUTODETECT_SAMPLE_ROWS = int(os.environ.get("NORM_CLONE_AUTODETECT_SAMPLE_ROWS", "200"))

# FREE_TEXT is the "nothing matched" fallback, and applying it would rewrite
# arbitrary prose (punctuation folding, whitespace collapse) in every column
# nobody configured — far too broad to do on a guess. An operator who wants
# it can still ask for it explicitly.
_NEVER_INFERRED = frozenset({FieldSemanticType.FREE_TEXT, FieldSemanticType.UNKNOWN})
_REPORTED = frozenset(t.value for t in FieldSemanticType) - {t.value for t in _NEVER_INFERRED}

# Detection only applies to columns the SOURCE stores as text. A column the
# source already types as timestamp/boolean/numeric/uuid has no
# normalization problem to solve — the database itself guarantees the
# format — and configuring one is actively harmful, because a configured
# column's destination type becomes TEXT unless it is one of the natively
# typed NUMERIC/MONEY/BOOLEAN (normio.storage_types), so auto-detecting
# `created_at` would silently downgrade a real timestamp column to a string.
# An operator can still force a semantic type onto any column explicitly;
# this only governs what is inferred.
#
# An allow-list of substrings rather than a deny-list of typed names, so an
# unrecognised type fails toward "leave it alone" instead of toward
# rewriting it. Covers postgres text/varchar/char, ClickHouse
# String/Nullable(String)/LowCardinality(String), MySQL longtext, etc.
_TEXTUAL_NATIVE_TYPE_MARKERS = ("char", "text", "string", "clob", "enum", "json")

# The second structural exclusion: a column in the table's own KEY is never
# given an inferred semantic type.
#
# Normalization is many-to-one by design — `GB`, `uk` and `Great Britain`
# all become `United Kingdom` — and applying that to a key silently merges
# rows that were distinct. On ClickHouse the merge is not even visible:
# `ReplacingMergeTree` deduplicates by the sorting key, so two keys folded
# into one become ONE ROW. Measured on a real source, autodetect confidently
# mapped `PersonContact.freeMails` to EMAIL at 0.95 — and `freeMails` is
# that table's entire sorting key. Every join to the rest of the database
# goes through these columns too.
#
# Read from the source's structure (`get_primary_key` /
# `get_table_engine_info`), never from names: `_version` and `created_at`
# are excluded because the source types them, not because of what they are
# called. An operator can still configure a key column explicitly — an
# explicit `field_config` is checked before this and always wins.


def _is_textual(native_type: str) -> bool:
    lowered = native_type.lower()
    return any(marker in lowered for marker in _TEXTUAL_NATIVE_TYPE_MARKERS)


def _is_native_date(native_type: str) -> bool:
    """The source's own day-precision type (D31): `date`, `Date32`, `Nullable(Date)`."""
    return re.fullmatch(r"(nullable\()?date(32)?\)?", native_type.lower()) is not None


def _key_columns(source: Any, table: str) -> list[str]:
    """The table's own key, read from the source's structure.

    One function because two callers need the same answer and must not
    disagree about it: `plan_one_table` (which refuses to give a key column
    a native destination type) and `_infer_field_configs` (which refuses to
    infer a semantic type for one at all).
    """
    if isinstance(source, ClickHouseConnector):
        return list(source.get_table_engine_info(table)[1])
    return list(source.get_primary_key(table))


def _source_text(value: object) -> str | None:
    """A source value as the string a normalizer reads, or None when it is
    not text at all. Normalizers are defined over strings; a typed source
    column (numeric -> Decimal, a timestamp, an int) configured with a
    semantic type used to reach the cache key as a Decimal and fail the
    whole job. Bytes are decoded as UTF-8 (a ClickHouse String holding
    invalid UTF-8 arrives as bytes, see ClickHouseConnector); bytes that do
    not decode are not text, so None here."""
    if value is None or isinstance(value, str):
        return value
    if isinstance(value, bytes):
        try:
            return value.decode("utf-8")
        except UnicodeDecodeError:
            return None
    return str(value)


def _sample_column_values(source: Any, table: str, columns: list[str]) -> dict[str, list[str]]:
    """First batch only — one bounded read per table, not a scan."""
    try:
        for batch in source.read_table(table, columns=columns, batch_size=_AUTODETECT_SAMPLE_ROWS):
            # Arrow hands back native types (datetime, int, bool) for
            # non-text columns; `suggest_semantic_type` is defined over the
            # string form a normalizer would actually see.
            return {
                column: [
                    t
                    for v in batch.column(column).to_pylist()
                    if (t := _source_text(v)) is not None
                ]
                for column in columns
            }
    except Exception:
        # cannot sample simply falls back to name-only evidence, which is
        # exactly what happens for an empty table anyway. Never fail job
        # creation because a sample read did not work.
        return {}
    return {}


def _suggest_field_types(
    source: Any,
    tables: list[str],
    explicit: dict[str, dict[str, str | None]],
    registry: NormalizerRegistry,
    *,
    country: str | None = None,
    locale: str | None = None,
) -> dict[str, dict[str, dict[str, Any]]]:
    """What detection would pick for every unconfigured textual column,
    with the evidence: `validated_share` is the share of the sampled
    values the suggested type's own validator accepts, under the job's
    country and locale. A suggestion only; nothing here writes a value.

    Every column gets an entry, FREE_TEXT included: the job keeps only the
    real suggestions (`_REPORTED`), the FREE_TEXT sweep needs the rest."""
    suggested: dict[str, dict[str, dict[str, Any]]] = {}
    for table in tables:
        configured = explicit.get(table, {})
        keys = set(_key_columns(source, table))
        columns = source.get_columns(table)
        native_dates = {c.name for c in columns if _is_native_date(c.native_type)}
        unconfigured = [
            c.name
            for c in columns
            if not configured.get(c.name)
            and (_is_textual(c.native_type) or c.name in native_dates)
            and c.name not in keys
        ]
        if not unconfigured:
            continue
        samples = _sample_column_values(source, table, unconfigured)
        for column in unconfigured:
            sample = samples.get(column)
            if column in native_dates:
                candidates = [
                    TypeSuggestion(
                        semantic_type=FieldSemanticType.DATE,
                        confidence=1.0,
                        reason="the source column's own type is a date",
                    )
                ]
            else:
                candidates = suggest_semantic_type(
                    column, sample_values=sample, registry=registry, country=country, locale=locale
                )
            best = candidates[0]
            # A reviewer who thinks the top guess is wrong should see what
            # else the evidence supported, ranked — not just "reject it and
            # type by hand". Same engine list, next two real candidates;
            # the FREE_TEXT/UNKNOWN fallbacks are never alternatives.
            alternatives = [
                {
                    "semantic_type": alt.semantic_type.value,
                    "confidence": alt.confidence,
                    "validated_share": _validated_share(
                        registry, alt.semantic_type, sample or [], country, locale
                    ),
                    "reason": alt.reason,
                }
                for alt in candidates[1:]
                if alt.semantic_type not in _NEVER_INFERRED
            ][:2]
            suggested.setdefault(table, {})[column] = {
                "semantic_type": best.semantic_type.value,
                "confidence": best.confidence,
                "validated_share": _validated_share(
                    registry, best.semantic_type, sample or [], country, locale
                ),
                "sampled": len(sample or []),
                "reason": best.reason,
                "alternatives": alternatives,
            }
    return suggested


def _validated_share(
    registry: NormalizerRegistry,
    semantic_type: FieldSemanticType,
    sample: list[str],
    country: str | None,
    locale: str | None,
) -> float | None:
    normalizer = registry.get(semantic_type)
    if normalizer is None or not sample:
        return None
    ctx = NormalizationContext(
        field_name="__suggestion__", semantic_type=semantic_type, country=country, locale=locale
    )
    return sum(1 for v in sample if normalizer.validate(v, ctx).is_valid) / len(sample)


def _inherited_field_configs(
    persistence: PgPersistence, identity: str, tables: list[str]
) -> tuple[dict[str, dict[str, str]], dict[str, dict[str, str]]]:
    """D (owner 2026-12-03): the types a human already picked for THIS
    source, so re-running a clone tomorrow does not ask for every type
    again. Keyed on the source identity (server+database[+schema]) that
    verdicts are keyed on (ADR-018), never the connection id — deleting and
    re-adding a connection must not make yesterday's choices vanish.

    Later jobs overwrite earlier ones, per column. Only human decisions are
    inherited: a column that came from an earlier job's OWN inference is a
    machine guess wearing an explicit coat, and a stale machine guess must
    not outrank fresh evidence. Returns (configs, origins) where `origins`
    names the job each choice came from.
    """
    configs: dict[str, dict[str, str]] = {}
    origins: dict[str, dict[str, str]] = {}
    prior = [job for job in persistence.list_clone_jobs() if job.get("source_identity") == identity]
    prior.sort(key=lambda job: job.get("created_at") or "")  # ascending: later wins
    for job in prior:
        inferred_before = job.get("inferred_field_configs", {})
        for table, columns in job.get("field_configs", {}).items():
            if table not in tables:
                continue
            for column, semantic_type in columns.items():
                if not semantic_type or column in inferred_before.get(table, {}):
                    continue
                configs.setdefault(table, {})[column] = semantic_type
                origins.setdefault(table, {})[column] = job["job_id"]
    return configs, origins


def _applied_types(
    suggested: Mapping[str, Mapping[str, Mapping[str, Any]]],
    *,
    autodetect: bool,
    fallback_free_text: bool,
) -> dict[str, dict[str, str]]:
    """Which suggestions become field configs. With `autodetect` off (the
    default) none do; `fallback_free_text` sweeps every column not given a
    type into FREE_TEXT: unicode normalization, zero-width strip,
    whitespace collapse, punctuation folding. Also off by default because
    folding is lossy — an en dash becomes a hyphen, and `(2018-present)` was
    not wrong to begin with — so it is an operator's call, not a guess this
    can make."""
    applied: dict[str, dict[str, str]] = {}
    for table, columns in suggested.items():
        for column, s in columns.items():
            if (
                autodetect
                and s["confidence"] >= _AUTODETECT_MIN_CONFIDENCE
                and s["semantic_type"] in _REPORTED
            ):
                applied.setdefault(table, {})[column] = s["semantic_type"]
            elif fallback_free_text:
                applied.setdefault(table, {})[column] = FieldSemanticType.FREE_TEXT.value
    return applied


def _infer_field_configs(
    source: Any,
    tables: list[str],
    explicit: dict[str, dict[str, str | None]],
    registry: NormalizerRegistry,
    *,
    fallback_free_text: bool = False,
    country: str | None = None,
    locale: str | None = None,
) -> dict[str, dict[str, str]]:
    """What an opted-in job (`autodetect_field_types: true`) applies."""
    suggested = _suggest_field_types(
        source, tables, explicit, registry, country=country, locale=locale
    )
    return _applied_types(suggested, autodetect=True, fallback_free_text=fallback_free_text)


def _require_tables(source: Any, tables: list[str], request: Mapping[str, Any]) -> None:
    """A clone of nothing is a failure, not a success.

    With no tables the whole pipeline runs to `COMPLETED` having created an
    empty database — the most expensive kind of wrong answer, because
    nothing anywhere says so. It is one guard here rather than a fix aimed
    at any single cause, because every cause arrives at the same place:
    the wrong database, no SELECT grants, a genuinely empty source, or the
    one measured below.

    Postgres table lookups are relative to a SCHEMA, and the default one is
    `public`. A real 13-table source kept every table in a named schema, so
    `list_tables()` returned `[]`, the job was created with no tables, and
    it reported COMPLETED having copied nothing.

    The schema is NOT guessed, even when exactly one candidate has tables:
    picking for the operator is the kind of plausible answer this project
    refuses everywhere else, and with two populated schemas it would pick
    arbitrarily. The message names the candidates instead.
    """
    if tables:
        return
    where = f"database {request['source_database']!r}"
    schema = request.get("source_schema")
    if schema:
        where += f", schema {schema!r}"
    hint = ""
    if not schema and hasattr(source, "list_schemas"):
        populated = [s for s in source.list_schemas() if s != "public"]
        if populated:
            hint = (
                f" Tables were found in {', '.join(repr(s) for s in populated)} — "
                "set `source_schema` to the one you want (one schema per job, "
                "so that the clone's table names stay unqualified)."
            )
    msg = f"No tables to clone in {where}.{hint}"
    raise CloneJobStateError(msg)


def create_clone_job(
    persistence: PgPersistence,
    *,
    request: dict[str, Any],
    registry: NormalizerRegistry | None = None,
) -> dict[str, Any]:
    """Creates the job PENDING_DB_CREATE (decision #6). The table list is
    captured NOW, at creation — every table in the chosen origin database
    (decision #3), or the ones `request["tables"]` names — so it is a
    snapshot of `list_tables()`, not re-derived at Phase 1/2 time."""
    source_conn = persistence.get_connection(request["source_connection_id"])
    if source_conn is None:
        msg = f"No such connection: {request['source_connection_id']}"
        raise CloneJobNotFoundError(msg)
    dest_conn = persistence.get_connection(request["destination_connection_id"])
    if dest_conn is not None:
        _require_separate_copy(request, source_conn, dest_conn)
    source = build_source_connector(
        source_conn, request["source_database"], request.get("source_schema")
    )
    destination_connection_id = request["destination_connection_id"]
    destination_database = request["destination_database"]
    explicit_configs = request["field_configs"]
    # Keyed before anything can fail: the identity is what verdicts (D) and
    # inherited types are keyed on — server+database, never connection id.
    identity = source_identity(
        source_conn, request["source_database"], request.get("source_schema")
    )
    inherited_configs: dict[str, dict[str, str]] = {}
    inherited_from: dict[str, dict[str, str]] = {}
    suggested: dict[str, dict[str, dict[str, Any]]] = {}
    try:
        tables = list(source.list_tables())
        _require_tables(source, tables, request)
        chosen = request.get("tables")
        if chosen is not None:
            unknown = sorted(set(chosen) - set(tables))
            if unknown:
                msg = (
                    f"The origin has no table {unknown} in database "
                    f"{request['source_database']!r}. Choose from its table list."
                )
                raise CloneJobStateError(msg)
            tables = [table for table in tables if table in chosen]
        # D (owner 2026-12-03): yesterday's human decisions for this exact
        # source come back automatically — "I do not want the user to pick
        # all the types again; reuse same as before", and the reviewer can
        # still change any of them in the plan (an explicit request value
        # or a later PATCH overrides an inherited one).
        inherited_configs, inherited_from = _inherited_field_configs(persistence, identity, tables)
        # Inherited columns already have a human's answer: the detector
        # only judges what still lacks a decision.
        ask_detector_explicit = {
            table: {**inherited_configs.get(table, {}), **explicit_configs.get(table, {})}
            for table in set(inherited_configs) | set(explicit_configs)
        }
        if registry is not None:
            suggested = _suggest_field_types(
                source,
                tables,
                ask_detector_explicit,
                registry,
                # The job's own country/locale, so a column is judged by
                # the same context that will normalize it. Without them a
                # real PHONE column is demoted for holding phones a
                # region-less parser cannot read.
                country=request.get("country"),
                locale=request.get("locale"),
            )
    finally:
        source.close()
    # Off by default. Applied to whole columns, a confident wrong guess
    # rewrote every value with no error row and no original kept: on real
    # data 499,985 of 500,000 French SIRENs became phone numbers, US state
    # `al` became Albania, marital status S/M became the currencies SOS/LSL.
    # Detection still runs and the plan shows each suggestion with its
    # evidence; a column is normalized only by an explicit type (in the
    # request, or set from the plan via PATCH .../plan) or by opting the
    # whole job in.
    inferred_configs = _applied_types(
        suggested,
        autodetect=request.get("autodetect_field_types", False),
        fallback_free_text=request.get("normalize_unconfigured_text", False),
    )

    # Explicit always wins, per column — an inherited human decision beats
    # inference, and this request's explicit values beat both.
    inherited_applied = {
        table: {
            column: semantic_type
            for column, semantic_type in columns.items()
            if not explicit_configs.get(table, {}).get(column)
        }
        for table, columns in inherited_configs.items()
    }
    field_configs = {
        table: {
            **inferred_configs.get(table, {}),
            **inherited_applied.get(table, {}),
            **explicit_configs.get(table, {}),
        }
        for table in set(inferred_configs) | set(inherited_applied) | set(explicit_configs)
    }

    job_id = str(uuid.uuid4())
    job = {
        "job_id": job_id,
        "status": CloneJobStatus.PENDING_DB_CREATE.value,
        # Inheritance orders "later wins" by this; older jobs without it
        # sort first (treated as oldest).
        "created_at": dt.datetime.now(dt.UTC).isoformat(),
        "source_connection_id": request["source_connection_id"],
        # What verdicts are keyed on (ADR-018): the server and database, so
        # re-adding the connection (a new id) keeps every decision.
        "source_identity": identity,
        "source_database": request["source_database"],
        # Saved, not just used at creation: Phase 1 and Phase 2 reopen the
        # source from the JOB, and a schema that reached only the discovery
        # read let the tables be found and then not exist. Live run: Phase 1
        # raised `NoSuchTableError: company` from the destination DDL's key
        # lookup, after the job had been created listing all 13 tables.
        "source_schema": request.get("source_schema"),
        "destination_connection_id": destination_connection_id,
        "destination_database": destination_database,
        # Decision #6 amendment (owner 2026-11-26, "5. b"): when true, the
        # verify step may CREATE the missing database itself; false keeps
        # the manual path — the app then never writes database-level DDL.
        "create_destination_database": bool(request.get("create_destination_database", False)),
        "tables": tables,
        "field_configs": field_configs,
        "inferred_field_configs": inferred_configs,
        # D: which choices came from an earlier job on this same source,
        # and from which job — so the plan can say so, and so a later
        # override is visibly EXPLICIT again, not mislabelled INHERITED.
        "inherited_field_configs": {
            table: {
                column: {"semantic_type": semantic_type, "from_job": origins[column]}
                for column, semantic_type in columns.items()
            }
            for table, columns in inherited_applied.items()
            if (origins := inherited_from.get(table))
        },
        "suggested_field_types": {
            table: {c: v for c, v in columns.items() if v["semantic_type"] in _REPORTED}
            for table, columns in suggested.items()
        },
        "typed_destination_columns": request.get("typed_destination_columns", True),
        "country": request.get("country"),
        "locale": request.get("locale"),
        "max_new_null_rate": request.get("max_new_null_rate"),
        "confirmed_missing": request.get("confirmed_missing") or {},
        "calibrated_abstention": bool(request.get("calibrated_abstention")),
        "cross_table_entity_key": request.get("cross_table_entity_key"),
        "progress": {
            "current_table": None,
            "tables_completed": [],
            "rows_done": 0,
            "checkpoints": {},
        },
        "error": None,
    }
    persistence.create_clone_job(job_id, job)
    return job


# A MONEY column normalizes to a bare amount so the column can be summed;
# its currency would otherwise be dropped on the floor exactly the way
# NUMERIC used to drop it. It goes in a companion column instead.
_CURRENCY_SUFFIX = "_currency"

# Same problem, same fix, for `comparison`. For these types `comparison` is
# a stable machine key — an ISO 3166 alpha-2, a BCP-47 subtag, an E.164
# number — and `display` is a human rendering of the same fact ("United
# States", "German", "+1 650-253-0000"). The destination only ever got
# `display`, so the key was computed and thrown away: that is how a column
# named CountryCode ended up holding "United States" and joining against
# nothing. Both are written now. The original column keeps `display`
# (a column named `Country` was not wrong before, and changing what it
# holds would break every existing consumer of a clone); the companion
# gets the key.
_CODE_SUFFIX = "_code"
# ADR-020: typed first/last day of a DATE or DATETIME value's stated period.
_BOUND_SUFFIXES = ("__from", "__to")
# A configured key column keeps the source value, so two keys can never
# collide (`A@B.com`, `a@b.com`); its normalized value goes here (D32).
_NORMALIZED_SUFFIX = "_normalized"
# What a companion column may describe: an answer, including an applied
# verdict a person must confirm (NEEDS_REVIEW, ADR-018). AMBIGUOUS or INVALID
# text states no period, no currency, no region.
_ANSWER_STATUSES = frozenset(
    {
        NormalizationStatus.NORMALIZED,
        NormalizationStatus.PARSED,
        NormalizationStatus.REPAIRED,
        NormalizationStatus.UNCHANGED,
        NormalizationStatus.NEEDS_REVIEW,
    }
)
_BOUNDED_TYPES = frozenset({FieldSemanticType.DATE.value, FieldSemanticType.DATETIME.value})
# D10: E.164 alone does not re-render or re-parse a number (+1 is US, CA and
# 22 more); libphonenumber's region is stored beside it.
_REGION_SUFFIX = "_region"
_CODE_TYPES = frozenset(
    {
        FieldSemanticType.COUNTRY.value,
        FieldSemanticType.LANGUAGE.value,
        FieldSemanticType.PHONE.value,
    }
)

# CURRENCY is deliberately absent: its `display` already IS the ISO 4217
# code, so a companion would duplicate the column.

# A job whose PROCESS dies — OOM kill, container restart, SIGKILL — never
# runs the `except` that would mark it FAILED, so it sits in RUNNING
# forever and is indistinguishable from a job that is simply slow.
# Phase 2 already writes the job row once per chunk for the resume
# checkpoint, so stamping the time there costs nothing extra and makes
# "still working" observable rather than assumed.
HEARTBEAT_TIMEOUT_SECONDS = _env_seconds("NORM_CLONE_HEARTBEAT_TIMEOUT_SECONDS", 900)


def _save_progress(
    persistence: PgPersistence,
    job_id: str,
    job: dict[str, Any],
    queued: list[dict[str, Any]] | None = None,
) -> None:
    """Persist progress and stamp the heartbeat in one step, so the two
    can never drift apart — a saved checkpoint with a stale timestamp
    would read as a dead job that is in fact working. Adjudication queue
    rows ride the same transaction (ADR-018): what a checkpoint covers is
    exactly what has been counted."""
    job["heartbeat_at"] = dt.datetime.now(tz=dt.UTC).isoformat()
    if queued:
        persistence.save_clone_job_and_enqueue(job_id, job, queued)
    else:
        persistence.save_clone_job(job_id, job)


def is_stale(job: Mapping[str, Any], *, now: dt.datetime | None = None) -> bool:
    """True when a RUNNING job has not checkpointed recently enough to
    still be believable.

    Deliberately advisory: it never rewrites the job's status. Claiming
    already allows RUNNING -> RUNNING so a stale job can just be started
    again, and a job that was merely paused by a slow source should not
    be declared dead by a background sweeper that cannot know better.
    """
    if job.get("status") != CloneJobStatus.RUNNING.value:
        return False
    stamp = job.get("heartbeat_at")
    if not stamp:
        # Pre-heartbeat job, or one that crashed before its first chunk.
        # Unknowable rather than stale: saying "dead" here would mislabel
        # every job written by an older version of this code.
        return False
    try:
        beat = dt.datetime.fromisoformat(stamp)
    except ValueError:
        return False
    now = now or dt.datetime.now(tz=dt.UTC)
    return (now - beat).total_seconds() > HEARTBEAT_TIMEOUT_SECONDS


_MONEY = FieldSemanticType.MONEY.value
_COUNTRY = FieldSemanticType.COUNTRY.value


def _country_from_country(result: NormalizedValue) -> str | None:
    return result.structured.get("alpha2")


def _country_from_phone(result: NormalizedValue) -> str | None:
    """Only when the NUMBER said so. `region_source` is `number_prefix`
    when the value carried its own +CC, and `explicit`/`default_region`
    when the region came from context — trusting those would feed a
    country back to itself. Measured on a real source: 247,469 of
    1,021,941 phone numbers (24.2%) carry their own country code."""
    if result.structured.get("region_source") != "number_prefix":
        return None
    region = result.structured.get("region")
    return region if isinstance(region, str) else None


def _country_from_postcode(result: NormalizedValue) -> str | None:
    """`comparison` is the uppercased form the format rules expect. Returns
    a country only where exactly one country's postcode format fits, so a
    bare five-digit number (valid in 56 countries) yields nothing."""
    if result.comparison is None:
        return None
    return country_from_postcode_format(result.comparison)


# What a normalized value of each semantic type can say about which country
# its row is in. One table so a new signal is one entry, not a fourth place
# that knows how to read `structured`.
#
# Deliberately NOT here:
#   - URL/domain ccTLD. No authoritative source separates national from
#     generic ccTLD use, and a two-letter TLD looked up as an alpha-2 puts
#     `.io` in the British Indian Ocean Territory, `.co` in Colombia (6,281
#     domains on one real source), `.me` in Montenegro, `.tv` in Tuvalu and
#     `.ai` in Anguilla. The alternative is a hand-written exclusion list
#     that grows one found example at a time, which is what this codebase
#     prefers authoritative data over.
#   - ADDRESS. libpostal does return a country, but as a raw string
#     ("USA", "united states") needing a second normalization pass. Cheap
#     to add here once that is worth a dispatcher call per distinct
#     address.
_COUNTRY_FROM: dict[FieldSemanticType, Callable[[NormalizedValue], str | None]] = {
    FieldSemanticType.COUNTRY: _country_from_country,
    FieldSemanticType.PHONE: _country_from_phone,
    FieldSemanticType.POSTCODE: _country_from_postcode,
}
_SIGNAL_TYPE_VALUES = frozenset(t.value for t in _COUNTRY_FROM)
_TEXT_TYPE = {"postgres": "TEXT", "clickhouse": "String"}


def _key_normalized_columns(
    semantic_types: Mapping[str, str], key_columns: Collection[str]
) -> dict[str, str]:
    """Each configured key column -> the companion for its normalized value."""
    return {c: f"{c}{_NORMALIZED_SUFFIX}" for c in semantic_types if c in key_columns}


def _destination_plan(
    semantic_types: Mapping[str, str],
    engine: str,
    key_columns: Collection[str],
    *,
    typed: bool,
) -> tuple[dict[str, str], dict[str, str], dict[str, str]]:
    """(column_overrides, extra_columns, typed_columns) for one table.

    `key_columns` (the primary key / sorting key) are never given a native
    type: ClickHouse refuses a nullable sorting key, so a value that
    failed to cast would have nowhere to go — and a key column is the one
    place a NULL is least acceptable anyway.
    """
    overrides: dict[str, str] = {}
    extras: dict[str, str] = {}
    typed_columns: dict[str, str] = {}
    text_type = _TEXT_TYPE.get(engine, "TEXT")
    for column, semantic_type in semantic_types.items():
        if semantic_type == _MONEY:
            extras[f"{column}{_CURRENCY_SUFFIX}"] = text_type
        if semantic_type in _CODE_TYPES:
            extras[f"{column}{_CODE_SUFFIX}"] = text_type
        if semantic_type == FieldSemanticType.PHONE.value:
            extras[f"{column}{_REGION_SUFFIX}"] = text_type
        if not typed or column in key_columns:
            continue
        bound_type = storage_types.bound_type(engine)
        if semantic_type in _BOUNDED_TYPES and bound_type is not None:
            for suffix in _BOUND_SUFFIXES:
                extras[f"{column}{suffix}"] = bound_type
        sql_type = storage_types.sql_type(semantic_type, engine)
        if sql_type is not None:
            overrides[column] = sql_type
            typed_columns[column] = semantic_type
    return overrides, extras, typed_columns


def _require_connection(persistence: PgPersistence, connection_id: str) -> dict[str, Any]:
    """A saved connection a job already references must still exist.

    Returning None here used to flow straight into the connector builders
    as an untyped None and fail several frames later with no mention of
    the connection id."""
    connection = persistence.get_connection(connection_id)
    if connection is None:
        msg = f"No such connection: {connection_id}"
        raise CloneJobNotFoundError(msg)
    return connection


def plan_one_table(
    source: Any,
    dest_engine: str,
    table: str,
    job: Mapping[str, Any],
) -> dict[str, Any]:
    """Everything Phase 1 needs to know about one table before it writes
    any DDL, and everything a reviewer needs to see to know what it will
    write.

    Both callers go through here rather than each deriving it, because a
    preview that merely resembles the DDL is worse than no preview: it
    invites sign-off on something else. The only thing Phase 1 adds is
    executing it.
    """
    semantic_types = {
        column: semantic_type
        for column, semantic_type in job["field_configs"].get(table, {}).items()
        if semantic_type
    }
    table_engine: str | None = None
    sort_key_sql: list[str] | None = None
    if isinstance(source, ClickHouseConnector):
        sort_key = source.get_sort_key(table)
        table_engine, sort_key_sql = sort_key.engine, sort_key.sql
    key_columns = _key_columns(source, table)
    overrides, extras, typed_columns = _destination_plan(
        semantic_types,
        dest_engine,
        key_columns,
        typed=job.get("typed_destination_columns", True),
    )
    key_normalized = _key_normalized_columns(semantic_types, key_columns)
    extras.update(dict.fromkeys(key_normalized.values(), _TEXT_TYPE.get(dest_engine, "TEXT")))
    columns = source.get_columns(table)
    clashes = sorted(set(extras) & {c.name for c in columns})
    if clashes:
        msg = (
            f"Table {table!r}: the source already has a column named {clashes}, which this "
            "clone needs for a companion column. Rename that column in the origin, or remove "
            "the semantic type that adds the companion."
        )
        raise CloneJobStateError(msg)
    return {
        "columns": columns,
        "semantic_types": semantic_types,
        # A key column keeps its source type, whatever normalizes it.
        "ddl_semantic_types": {c: t for c, t in semantic_types.items() if c not in key_columns},
        "key_normalized_columns": key_normalized,
        "key_columns": key_columns,
        "table_engine": table_engine,
        "sort_key_sql": sort_key_sql,
        "column_overrides": overrides,
        "extra_columns": extras,
        "typed_columns": typed_columns,
        "currency_columns": {
            column: f"{column}{_CURRENCY_SUFFIX}"
            for column, st in semantic_types.items()
            if st == _MONEY
        },
        "code_columns": {
            column: f"{column}{_CODE_SUFFIX}"
            for column, st in semantic_types.items()
            if st in _CODE_TYPES
        },
        "region_columns": {
            column: f"{column}{_REGION_SUFFIX}"
            for column, st in semantic_types.items()
            if st == FieldSemanticType.PHONE.value
        },
        "bounds_columns": {
            column: [f"{column}{suffix}" for suffix in _BOUND_SUFFIXES]
            for column in semantic_types
            if f"{column}{_BOUND_SUFFIXES[0]}" in extras
        },
    }


def plan_job(persistence: PgPersistence, job_id: str) -> dict[str, Any]:
    """The whole plan, per table and per column, WITHOUT executing any of
    it — what autodetect decided, where each decision came from, what
    native type each column will get, and which companion columns will
    appear.

    This exists because detection is the part of a clone nobody could see.
    On a real 13-table source it claimed 8 columns out of 114 and missed
    the two highest-value ones, and the only trace was a JSON blob on the
    job. Signing off on a clone meant running it and reading the result.

    Read-only: it opens the SOURCE (as the read-only credential) and reads
    the destination's ENGINE off the saved connection row without
    connecting — the destination database need not exist yet, which is the
    whole point of reviewing before `CREATE DATABASE`.
    """
    job = persistence.get_clone_job(job_id)
    if job is None:
        raise CloneJobNotFoundError(job_id)
    dest_conn = _require_connection(persistence, job["destination_connection_id"])
    source_conn = _require_connection(persistence, job["source_connection_id"])
    source = build_source_connector(source_conn, job["source_database"], job.get("source_schema"))
    inferred = job.get("inferred_field_configs", {})
    inherited = job.get("inherited_field_configs", {})
    suggested = job.get("suggested_field_types", {})
    tables = []
    try:
        for table in job["tables"]:
            plan = plan_one_table(source, dest_conn["engine"], table, job)
            companions = {**plan["currency_columns"], **plan["code_columns"]}
            tables.append(
                {
                    "table": table,
                    "destination_table": table,
                    "table_engine": plan["table_engine"],
                    "key_columns": list(plan["key_columns"]),
                    "columns": [
                        {
                            "column": column.name,
                            "source_type": column.native_type,
                            "semantic_type": plan["semantic_types"].get(column.name),
                            # EXPLICIT beats INFERRED beats nothing — the
                            # distinction a reviewer is actually here for.
                            # INHERITED (D) only while the applied type is
                            # still the inherited one: an override after it
                            # is the reviewer's own decision again.
                            "decided_by": _decided_by(
                                column.name,
                                plan["semantic_types"],
                                inferred.get(table, {}),
                                inherited.get(table, {}),
                            ),
                            # Detection's guess and its evidence, never applied
                            # unless opted in: copy it into field_configs to use it.
                            "suggestion": suggested.get(table, {}).get(column.name),
                            "destination_type": plan["column_overrides"].get(column.name),
                            "companion_column": companions.get(column.name),
                        }
                        for column in plan["columns"]
                    ],
                    "extra_columns": plan["extra_columns"],
                }
            )
    finally:
        source.close()
    return {
        "job_id": job_id,
        "status": job["status"],
        "amendable": job["status"] == CloneJobStatus.PENDING_DB_CREATE.value,
        "country": job.get("country"),
        "locale": job.get("locale"),
        "typed_destination_columns": job.get("typed_destination_columns", True),
        "cross_table_entity_key": job.get("cross_table_entity_key"),
        "max_new_null_rate": job.get("max_new_null_rate"),
        "tables": tables,
    }


def _decided_by(
    column: str,
    semantic_types: Mapping[str, str],
    inferred: Mapping[str, str],
    inherited: Mapping[str, Mapping[str, Any]],
) -> str | None:
    if column not in semantic_types:
        return None
    if column in inferred:
        return "INFERRED"
    entry = inherited.get(column)
    if entry is not None and entry["semantic_type"] == semantic_types[column]:
        return "INHERITED"
    return "EXPLICIT"


def amend_clone_job(
    persistence: PgPersistence, job_id: str, changes: Mapping[str, Any]
) -> dict[str, Any]:
    """Apply a reviewer's changes to a job that has not built anything yet.

    Only before Phase 1: after it, the DDL has been executed and the
    destination's columns are what they are, so changing the plan would
    make the job's own record disagree with the tables it already created.

    `field_configs` MERGES per table and per column, so amending one column
    does not silently drop the other 113 that autodetect got right. An
    explicit null clears a column back to passthrough, which is the only
    way to say "do not normalize this one" — omitting it means "leave it as
    planned".
    """
    job = persistence.get_clone_job(job_id)
    if job is None:
        raise CloneJobNotFoundError(job_id)
    if job["status"] != CloneJobStatus.PENDING_DB_CREATE.value:
        msg = (
            f"Clone job {job_id} is {job['status']}; the plan can only be amended while it is "
            f"{CloneJobStatus.PENDING_DB_CREATE.value}, before any table has been created."
        )
        raise CloneJobStateError(msg)

    field_configs = changes.get("field_configs")
    if field_configs is not None:
        merged = {table: dict(columns) for table, columns in job["field_configs"].items()}
        for table, columns in field_configs.items():
            merged.setdefault(table, {}).update(columns)
            # A null means passthrough; keeping the key would make Phase 2
            # try to build a FieldSemanticType out of None.
            merged[table] = {c: t for c, t in merged[table].items() if t}
        job["field_configs"] = merged

    for field in _AMENDABLE_FIELDS:
        if field in changes:
            job[field] = changes[field]

    persistence.save_clone_job(job_id, job)
    return job


# Everything a review can change. Deliberately excludes the connections,
# the databases and the table list: those are what the job IS,
# and a job pointed somewhere else is a different job — cheap to create,
# since nothing has been built yet.
_AMENDABLE_FIELDS = (
    "country",
    "locale",
    "typed_destination_columns",
    "max_new_null_rate",
    "cross_table_entity_key",
    "confirmed_missing",
    "calibrated_abstention",
)


def _require_separate_copy(
    job: dict[str, Any], source_conn: dict[str, Any], dest_conn: dict[str, Any]
) -> None:
    """ADR-013: the origin is never written. Refuses a job whose destination is the origin: the
    same saved connection, or two saved connections to one engine, port and checked address, with
    the same database name, under any host names. Checked at create and on every phase, so a job
    stored before the check existed cannot write to its origin."""
    if job["source_database"] != job["destination_database"]:
        return
    same_server = source_conn["connection_id"] == dest_conn["connection_id"] or (
        (source_conn["engine"], source_conn["port"]) == (dest_conn["engine"], dest_conn["port"])
        and (
            source_conn["host"].lower() == dest_conn["host"].lower()
            or not set(checked_addresses(source_conn["host"])).isdisjoint(
                checked_addresses(dest_conn["host"])
            )
        )
    )
    if same_server:
        msg = (
            f"This clone job would write into its origin ({job['source_database']!r}). "
            "Create a new job with another destination database."
        )
        raise CloneJobStateError(msg)


def _require_matching_destination_table(
    dest: Any,
    database: str,
    table: str,
    *,
    columns: Sequence[Any],
    key_columns: Sequence[str],
    semantic_types: Mapping[str, str],
    column_overrides: Mapping[str, str],
    extra_columns: Mapping[str, str],
    order_by: Sequence[str] | None = None,
) -> None:
    """Reuse-or-fail for a destination table that already exists (a
    crashed run's leftover, or a re-created job over the same database).

    The comparison is NOT a heuristic: `expected_columns` is the very
    mapping `create_table` uses, and a match means a table identical to
    the one this job would have built — so phase 2's checkpoint-skip plus
    `ON CONFLICT DO NOTHING` make continuing safe (an identical empty
    table just refills; an identical filled table re-runs as a no-op).
    Any difference — extra/missing columns, a different type, a
    different key — is a table from a DIFFERENT plan; cloning into it
    would mix shapes, so it fails with exactly what differs (names and
    types only, never row values).
    """
    existing = dest.table_columns(database, table) or {}
    if order_by is None:
        expected = dest.expected_columns(
            columns,
            semantic_types=semantic_types,
            column_overrides=column_overrides,
            extra_columns=extra_columns,
        )
        expected_key = list(key_columns)
        existing_key = dest.primary_key_columns(database, table)
    else:
        expected = dest.expected_columns(
            order_by=order_by,
            columns=columns,
            semantic_types=semantic_types,
            column_overrides=column_overrides,
            extra_columns=extra_columns,
        )
        expected_key = [c.strip() for c in order_by]
        existing_key = [c.strip() for c in dest.primary_key_columns(database, table)]
    problems: list[str] = []
    for name, want in expected.items():
        got = existing.get(name)
        if got is None:
            problems.append(f"column {name!r} is missing")
        elif _normalise_dest_type(got) != _normalise_dest_type(want):
            problems.append(f"column {name!r} is {got}, the plan expects {want}")
    for name in existing:
        if name not in expected:
            problems.append(f"column {name!r} exists but the plan does not create it")
    if [k.lower() for k in existing_key] != [k.lower() for k in expected_key]:
        problems.append(
            f"key is ({', '.join(existing_key)}), the plan expects ({', '.join(expected_key)})"
        )
    if problems:
        msg = (
            f"Destination table {table!r} already exists in {database!r} and does not "
            f"match this job's plan: {'; '.join(problems)}. Drop it in the destination "
            "database (or choose another one) and start the job again."
        )
        raise CloneJobStateError(msg)


def _normalise_dest_type(type_name: str) -> str:
    """Type-name equality across the DDL-reporting spaces: lowercase,
    whitespace-free (`Nullable(String)` == `nullable (string)`), with
    Postgres' `character varying` and ClickHouse's plain names
    untouched — each engine compares inside its own namespace."""
    return "".join(type_name.lower().split())


def _create_or_reuse_destination_table(
    source: Any,
    dest: Any,
    job: dict[str, Any],
    table: str,
    plan: dict[str, Any],
) -> None:
    """Phase 1's one table: create it, reuse an identical leftover, or
    fail with what differs. Extracted from `verify_and_create_schema`
    (the engine pairings were its last two branch pairs)."""
    shared = {
        "semantic_types": plan["ddl_semantic_types"],
        "column_overrides": plan["column_overrides"],
        "extra_columns": plan["extra_columns"],
    }
    exists = dest.table_columns(job["destination_database"], table) is not None
    # isinstance, not `engine == "postgres"`: the two branches call
    # methods that exist on only one connector/destination each, and the
    # engine string is opaque to the type checker even though it does
    # decide which pair was built.
    if isinstance(source, PostgresConnector) and isinstance(dest, PostgresDestination):
        if exists:
            # A table left behind by an earlier crashed/failed run of
            # this same clone (live incident: every re-run died on
            # `CREATE TABLE ... already exists` with a withheld, useless
            # message). Reuse it when its structure is exactly what
            # create_table would have built — phase 2 then skips finished
            # tables and ON CONFLICT DO NOTHING makes re-inserted chunks
            # no-ops, which IS the resume story. A different structure is
            # a different job's table: fail with the names, never guess.
            _require_matching_destination_table(
                dest,
                job["destination_database"],
                table,
                columns=plan["columns"],
                key_columns=plan["key_columns"],
                semantic_types=plan["ddl_semantic_types"],
                column_overrides=plan["column_overrides"],
                extra_columns=plan["extra_columns"],
            )
        else:
            dest.create_table(
                job["destination_database"],
                table,
                plan["columns"],
                primary_key=plan["key_columns"],
                **shared,
            )
    elif isinstance(source, ClickHouseConnector) and isinstance(dest, ClickHouseDestination):
        if exists:
            _require_matching_destination_table(
                dest,
                job["destination_database"],
                table,
                columns=plan["columns"],
                key_columns=plan["key_columns"],
                semantic_types=plan["ddl_semantic_types"],
                column_overrides=plan["column_overrides"],
                extra_columns=plan["extra_columns"],
                order_by=plan["key_columns"],
            )
        else:
            dest.create_table(
                job["destination_database"],
                table,
                plan["columns"],
                order_by=plan["key_columns"],
                sort_key_sql=plan["sort_key_sql"],
                engine=plan["table_engine"],
                **shared,
            )
    else:
        msg = (
            f"Source {type(source).__name__} and destination "
            f"{type(dest).__name__} are different engines; a clone "
            "replicates schema in place and cannot translate between them."
        )
        raise CloneJobStateError(msg)


def verify_and_create_schema(persistence: PgPersistence, job_id: str) -> dict[str, Any]:
    """Phase 1 (decision #5): verifies the user has run the returned
    `CREATE DATABASE` command, then creates every table completely empty
    (schema clone only, no rows yet).

    The origin is never written (ADR-013): the destination is always a
    separate database.
    """
    job = persistence.get_clone_job(job_id)
    if job is None:
        raise CloneJobNotFoundError(job_id)
    if job["status"] != CloneJobStatus.PENDING_DB_CREATE.value:
        msg = f"Clone job {job_id} is {job['status']}, expected {CloneJobStatus.PENDING_DB_CREATE}"
        raise CloneJobStateError(msg)

    dest_conn = _require_connection(persistence, job["destination_connection_id"])
    _require_separate_copy(
        job, _require_connection(persistence, job["source_connection_id"]), dest_conn
    )
    dest = build_destination_writer(dest_conn)
    try:
        if not dest.database_exists(job["destination_database"]):
            if job.get("create_destination_database"):
                # Decision #6 amendment (owner 2026-11-26): the job was
                # created with the opt-in; the destination account must
                # hold CREATEDB — a permission error surfaces as the job's
                # error, naming the database, never silent.
                dest.create_database(job["destination_database"])
            else:
                msg = (
                    f"Destination database {job['destination_database']!r} does not exist yet — "
                    "run the CREATE DATABASE command returned by POST /clone-jobs and retry, "
                    "or create the job with create_destination_database: true."
                )
                raise CloneJobStateError(msg)

        source_conn = _require_connection(persistence, job["source_connection_id"])
        source = build_source_connector(
            source_conn, job["source_database"], job.get("source_schema")
        )
        destination_plan: dict[str, dict[str, dict[str, str]]] = {}
        try:
            for table in job["tables"]:
                plan = plan_one_table(source, dest_conn["engine"], table, job)
                _create_or_reuse_destination_table(source, dest, job, table, plan)
                # Recorded, not recomputed in Phase 2: the INSERT must
                # agree with the DDL that was actually executed here, even
                # if the source's keys or the job's flags changed since.
                destination_plan[table] = {
                    "typed_columns": plan["typed_columns"],
                    "currency_columns": plan["currency_columns"],
                    "code_columns": plan["code_columns"],
                    "bounds_columns": plan["bounds_columns"],
                    "region_columns": plan["region_columns"],
                    "key_normalized_columns": plan["key_normalized_columns"],
                }
        finally:
            source.close()
    finally:
        dest.close()

    job["destination_plan"] = destination_plan
    job["status"] = CloneJobStatus.SCHEMA_READY.value
    persistence.save_clone_job(job_id, job)
    return job


# --- Phase 2 --------------------------------------------------------------

# Guards against starting a second in-process thread for a job that's
# already running (a "resume" is just clicking start again on an
# orphaned-but-still-RUNNING job — this makes that idempotent within one
# process). Not a cross-process lock: see the module docstring's
# threading.Thread ponytail note.
_active_threads: dict[str, threading.Thread] = {}
_threads_lock = threading.Lock()


def start_phase2(
    persistence: PgPersistence,
    dispatcher: Dispatcher,
    cache: NormalizationCache | None,
    job_id: str,
) -> bool:
    """Claims the job (SCHEMA_READY|RUNNING|FAILED -> RUNNING) and starts Phase 2
    on a daemon thread. Returns False without starting a new thread if
    either the claim fails (wrong state — 409 at the route level) or a
    thread for this job is already alive in this process. Raises
    `CloneJobStateError` when the job's destination is its origin (checked
    before the claim, so the job is left as it was)."""
    job = persistence.get_clone_job(job_id)
    if job is not None:
        # A missing connection is left to Phase 2, which names it; only identity is checked here.
        source_conn = persistence.get_connection(job["source_connection_id"])
        dest_conn = persistence.get_connection(job["destination_connection_id"])
        if source_conn is not None and dest_conn is not None:
            _require_separate_copy(job, source_conn, dest_conn)
    if not persistence.claim_clone_job(job_id):
        return False
    with _threads_lock:
        existing = _active_threads.get(job_id)
        if existing is not None and existing.is_alive():
            return True
        # ponytail: threading.Thread, not Celery/RQ — no task-queue
        # dependency exists in this codebase and none is justified for 2
        # engines / one deployment. A crashed process loses the in-flight
        # thread, but the job resumes from its last committed chunk
        # (checkpointed every chunk-commit), so correctness survives;
        # only "auto-restart on crash" doesn't. Upgrade to a real task
        # queue only if this needs to survive across multiple app
        # replicas.
        thread = threading.Thread(
            target=_run_phase2, args=(persistence, dispatcher, cache, job_id), daemon=True
        )
        _active_threads[job_id] = thread
        thread.start()
    return True


# --- Parallel normalization (process pool) --------------------------------
#
# Phase 2 was one thread doing read -> normalize -> write serially, and
# after the cache was dropped normalization is ~80% of wall clock
# (measured stage breakdown: normalize 79.6%, err_write 9.6%, insert
# 6.8%). That work is CPU-bound Python, so it needs PROCESSES, not
# threads — the GIL makes a thread pool worthless here.
#
# MEMORY IS THE BINDING CONSTRAINT, not CPU. The container this runs in
# is capped (compose.yaml api.mem_limit) and has already been OOM-killed
# once by an unbounded cache. Three things keep this bounded:
#   1. `NORM_CLONE_WORKERS` caps worker count. Each worker is a full
#      interpreter with its own normalizer registry and dictionaries.
#      MEASURED (real testzoominfo.Company values, COMPANY_NAME, inside a
#      4096MB container, cgroup memory.peak so parent AND workers count):
#
#        workers   peak     throughput    speedup
#          1       217MB    18,732/s      -          (serial baseline)
#          2       573MB    22,167/s      1.18x
#          3       744MB    29,751/s      1.59x
#          4       911MB    34,717/s      1.85x
#
#      That is a flat ~175MB per worker. The default of 3 is 18% of a 4g
#      container, leaving ~3.3GB for the DuckDB cap (512MB), the Arrow
#      read block, and the per-chunk row dicts. Raise it only after
#      measuring your own container the way DEFAULT_MAX_RUN_ROWS was —
#      note the speedup is sublinear (46% efficiency at 4), so the memory
#      buys less than it looks like it should.
#   2. Each task carries at most one chunk's distinct values for ONE
#      column (<= SOURCE_READ_BATCH_ROWS strings), and returns that many
#      NormalizedValues. Nothing accumulates across chunks in a worker.
#   3. The pool is created per job and shut down in `_run_phase2`'s
#      finally, so an idle app holds no worker processes at all.
#
# "spawn", not "fork": the parent is a live multi-threaded uvicorn
# process with open DB connections and httpx clients. Forking that copies
# locks other threads may hold, which deadlocks the child. spawn costs a
# fresh interpreter per worker (hence the memory note above) and is the
# only safe option here.
# Also capped by CPU count: more workers than cores buys nothing and
# costs ~175MB each, which is the exact trade this whole block exists to
# avoid getting wrong.
_WORKER_COUNT = min(int(os.environ.get("NORM_CLONE_WORKERS", "3")), os.cpu_count() or 1)

# Below this many distinct values, the pickle round-trip costs more than
# the normalization it parallelizes. A full chunk of a high-cardinality
# column is ~SOURCE_READ_BATCH_ROWS values, so this only skips genuinely small
# batches (low-cardinality columns, or the tail chunk of a table).
_PARALLEL_MIN_VALUES = 500

_worker_planner: DistinctValuePlanner | None = None


def _init_clone_worker(env_id: str) -> None:
    """ProcessPoolExecutor initializer — runs once per worker process.

    Builds the registry via `build_normalizer_registry()` with no
    arguments so the worker resolves the SAME dictionaries dir and
    libpostal URL from the environment that the parent did, instead of
    carrying a second copy of that logic. Imported inside the function
    because it is only ever needed in a worker.
    """
    # C5: reason=pre-guard baseline; approved=user, 2026-10-24; review=2027-10-24
    global _worker_planner  # noqa: PLW0603 - the pool initializer contract is a module global
    # C5: reason=pre-guard baseline; approved=user, 2026-10-24; review=2027-10-24
    from normapi.app import build_dispatcher  # noqa: PLC0415 - worker-only import

    _worker_planner = DistinctValuePlanner(build_dispatcher(env_id=env_id), None)


def _normalize_slice(
    payload: tuple[list[str], FieldSemanticType, NormalizationContext, Any],
) -> dict[str, Any]:
    """Runs in a worker. Goes through the planner (not the dispatcher
    directly) so a slice still gets the planner's `prepare_batch` hook —
    an ADDRESS slice makes one batched libpostal call for its own values
    rather than one HTTP round-trip per address."""
    values, semantic_type, context, profile = payload
    if _worker_planner is None:
        # Cannot happen while the pool is built with our initializer, but
        # a bare RuntimeError beats an AttributeError here: the caller
        # catches it and finishes the batch serially.
        msg = "clone worker used before _init_clone_worker ran"
        raise RuntimeError(msg)
    return _worker_planner.distinct_value_results(values, semantic_type, context, profile)


def _normalize_distinct(
    pool: ProcessPoolExecutor | None,
    planner: DistinctValuePlanner,
    distinct_values: list[str],
    *,
    semantic_type: FieldSemanticType,
    context: NormalizationContext,
    profile: Any,
) -> dict[str, Any]:
    """Distinct-value normalization, remembered across the job's chunks and
    fanned across the pool when there is enough work to pay for the IPC.

    The planner dedups within a chunk only, so a column with few distinct
    values paid for each of them again in every chunk: OnTime's WheelsOn
    has 1,441 distinct values in 1.6M rows, ~937 per 2,000-row chunk, each
    ~0.16 s in dateparser (cProfile), about 800 times over. Results are
    kept per (type, context, profile) up to one read batch of distinct
    values, the size one chunk already holds; past that the memo starts
    over, so a high-cardinality column costs what it did before and memory
    stays bounded."""
    memo = planner.memo.setdefault((semantic_type, context.context_hash, profile.version), {})
    hits = {v: memo[v] for v in distinct_values if v in memo}
    computed = _compute_distinct(
        pool,
        planner,
        [v for v in distinct_values if v not in memo],
        semantic_type=semantic_type,
        context=context,
        profile=profile,
    )
    if len(memo) + len(computed) > SOURCE_READ_BATCH_ROWS:
        memo.clear()
    if len(computed) <= SOURCE_READ_BATCH_ROWS:
        memo.update(computed)
    return {**hits, **computed}


def _compute_distinct(
    pool: ProcessPoolExecutor | None,
    planner: DistinctValuePlanner,
    distinct_values: list[str],
    *,
    semantic_type: FieldSemanticType,
    context: NormalizationContext,
    profile: Any,
) -> dict[str, Any]:
    """Falls back to the in-process planner for a missing pool, a small
    batch, or ANY worker failure — a pool problem must degrade this job to
    "slower", never to "failed"."""
    if not distinct_values:
        return {}
    if pool is None or len(distinct_values) < _PARALLEL_MIN_VALUES:
        return planner.distinct_value_results(distinct_values, semantic_type, context, profile)

    workers = _WORKER_COUNT
    size = (len(distinct_values) + workers - 1) // workers
    slices = [distinct_values[i : i + size] for i in range(0, len(distinct_values), size)]
    try:
        merged: dict[str, Any] = {}
        for part in pool.map(
            _normalize_slice, [(sl, semantic_type, context, profile) for sl in slices]
        ):
            merged.update(part)
    except Exception:  # see docstring: degrade to serial, never fail the job
        return planner.distinct_value_results(distinct_values, semantic_type, context, profile)
    return merged


def _make_pool(env_id: str) -> ProcessPoolExecutor | None:
    if _WORKER_COUNT <= 1:
        return None
    try:
        return ProcessPoolExecutor(
            max_workers=_WORKER_COUNT,
            mp_context=multiprocessing.get_context("spawn"),
            initializer=_init_clone_worker,
            initargs=(env_id,),
        )
    except (OSError, ValueError):
        # No process pool available (restricted container, fd limits).
        # Serial normalization is correct, just slower.
        return None


def _apply_column(
    pending: list[tuple[int, dict[str, Any]]],
    *,
    column: str,
    semantic_type: FieldSemanticType,
    table: str,
    source_id: str,
    pool: Any,
    planner: DistinctValuePlanner,
    typed_as: str | None,
    companion: str | None,
    code_column: str | None,
    country: str | None,
    bounds: list[str] | None = None,
    region_column: str | None = None,
    confirmed_missing: Collection[str] = (),
    calibrated_abstention: bool = False,
    proven: Mapping[str, tuple[str, int]] | None = None,
    locale: str | None,
    signals: dict[int, tuple[str, str]] | None,
    country_is_derived: bool,
    stats: _ColumnStats,
    errors_buffer: list[dict[str, Any]],
    adjudication: Adjudication | None = None,
    engine: str,
) -> None:
    """Normalize one column across one chunk, in place.

    Tallies into `stats` for the column-level findings.

    Extracted from `_run_phase2` so that adding the pre-insert cast and
    the MONEY companion column did not push an already-oversized function
    further past the branch limit.
    """
    ctx = NormalizationContext(
        field_name=column,
        semantic_type=semantic_type,
        table=table,
        source=source_id,
        country=country,
        locale=locale,
        **(proven or {}),
        error_policy=ErrorPolicy.RETURN_ORIGINAL,
        # This loop reads the projections the destination has columns
        # for (`.display`, `.comparison`, the MONEY currency out of
        # `.structured`) plus `.errors` for the decision #9 report, and
        # throws the rest away, including the per-step trace. The trace
        # is 36% of COMPANY_NAME normalize time (cProfile, real data), so
        # building it here is pure waste. Every interactive path keeps
        # it: the default is True, only bulk clone opts out.
        include_trace=False,
    )
    undecodable = _decode_column(pending, column)
    distinct_values = list({row[column] for _, row in pending if row[column] is not None})
    # D4: values a person confirmed are disguised nulls in this column are
    # MISSING, never dispatched (the original stays in the error row).
    confirmed = {v: _confirmed_missing(v, ctx) for v in distinct_values if v in confirmed_missing}
    distinct_values = [v for v in distinct_values if v not in confirmed]
    # ADR-018 resolve stage: a value someone already decided is answered
    # from its verdict and never dispatched.
    adjudicated = (
        adjudication.resolve(
            distinct_values,
            semantic_type=semantic_type,
            context=ctx,
            renormalize=lambda values: _normalize_distinct(
                pool,
                planner,
                values,
                semantic_type=semantic_type,
                context=ctx,
                profile=SCAFFOLD_PROFILE,
            ),
        )
        if adjudication is not None
        else {}
    )
    by_value = _normalize_distinct(
        pool,
        planner,
        [v for v in distinct_values if v not in adjudicated],
        semantic_type=semantic_type,
        context=ctx,
        profile=SCAFFOLD_PROFILE,
    )
    if country is not None and country_is_derived:
        _drop_rejected_country(
            by_value,
            pool=pool,
            planner=planner,
            ctx=ctx,
            country=country,
        )
    _check_idempotent(by_value, pool=pool, planner=planner, ctx=ctx, stats=stats)
    below = _calibrate(by_value, semantic_type, stats, abstain=calibrated_abstention)
    if adjudication is not None:
        ambiguous = Counter(
            row[column]
            for _, row in pending
            if row[column] is not None
            and row[column] in by_value
            and by_value[row[column]].normalization_status is NormalizationStatus.AMBIGUOUS
        )
        adjudication.collect(
            {v: by_value[v] for v in ambiguous}, ambiguous, semantic_type=semantic_type, context=ctx
        )
    by_value.update(adjudicated)
    by_value.update(confirmed)
    for offset, row in pending:
        original = row[column]
        if original is None:
            continue
        result = by_value[original]
        if result.normalization_status is NormalizationStatus.INVALID:
            stats.record_invalid(original)
        if original in below:
            stats.below_threshold += 1
        # An empty string arriving as NULL is the same absence in a better
        # representation, not a value normalization destroyed — counting it
        # would inflate every text column's rate and could fail a job on
        # `max_new_null_rate` for no real loss. A value that MEANS missing
        # ("maybe", "N/A") is counted: that one really was information.
        counted = result.original_kind is not MissingKind.EMPTY_STRING
        stats.total += counted
        if counted:
            # The SAME gate `total` uses. Counting statuses for every row
            # while counting `total` for only some produced a report whose
            # own categories exceeded its own denominator.
            stats.record_status(result.normalization_status)
            if result.original_kind is None and result.normalization_status.value in _CONFORMING:
                stats.conforming += 1
        errors = _apply_value(
            row,
            result,
            column=column,
            typed_as=typed_as,
            companion=companion,
            code_column=code_column,
            bounds=bounds,
            region_column=region_column,
            engine=engine,
        )
        # After the cast, not before it: a value that normalized fine and
        # then would not fit its native column is the loss this counts.
        if counted and row[column] is None:
            stats.nulled += 1
        if signals is not None:
            _record_country_signal(signals, offset, column, result, errors)

        if errors:
            errors_buffer.append(
                {
                    "row_index": offset,
                    "table_name": table,
                    "field": column,
                    "original": original,
                    "error": "; ".join(errors),
                }
            )
    _restore_undecodable(
        pending,
        undecodable,
        column=column,
        table=table,
        typed_as=typed_as,
        errors_buffer=errors_buffer,
    )


def _decode_column(pending: list[tuple[int, dict[str, Any]]], column: str) -> dict[int, bytes]:
    """Non-text source values become the string a normalizer reads, in
    place. Bytes that are not UTF-8 are set aside (returned by offset) and
    not normalized at all; `_restore_undecodable` puts them back."""
    undecodable: dict[int, bytes] = {}
    for offset, row in pending:
        raw = row[column]
        if raw is not None and not isinstance(raw, str):
            row[column] = _source_text(raw)
            if row[column] is None:
                undecodable[offset] = raw
    return undecodable


def _restore_undecodable(
    pending: list[tuple[int, dict[str, Any]]],
    undecodable: Mapping[int, bytes],
    *,
    column: str,
    table: str,
    typed_as: str | None,
    errors_buffer: list[dict[str, Any]],
) -> None:
    """The cell keeps the source bytes (NULL in a typed column, which
    cannot hold them) and the error report says why, with the bytes shown
    backslash-escaped."""
    kept = "stored as NULL" if typed_as is not None else "kept unchanged"
    for offset, row in pending:
        raw = undecodable.get(offset)
        if raw is None:
            continue
        row[column] = None if typed_as is not None else raw
        errors_buffer.append(
            {
                "row_index": offset,
                "table_name": table,
                "field": column,
                "original": raw.decode("utf-8", "backslashreplace"),
                "error": f"value is not valid UTF-8; {kept}",
            }
        )


@functools.cache
def _calibration_table() -> dict[str, dict[str, Any]]:
    """The committed per-type table (ADR-019, `normcli calibrate --out-table`): {} if absent."""
    path = resources.files("normapi") / "data" / "calibration.json"
    if not path.is_file():
        return {}
    types: dict[str, dict[str, Any]] = json.loads(path.read_text(encoding="utf-8"))["types"]
    return types


def _calibrate(
    by_value: dict[str, NormalizedValue],
    semantic_type: FieldSemanticType,
    stats: _ColumnStats,
    *,
    abstain: bool,
) -> set[str]:
    """The answers below the type's risk-controlled threshold (what the report counts). Opted
    in, each becomes AMBIGUOUS with the original kept, so it goes to the review queue; otherwise
    nothing changes (ADR-019)."""
    entry = _calibration_table().get(semantic_type.value)
    if entry is None:
        return set()
    stats.calibration = {k: entry[k] for k in ("threshold", "abstain_on_everything", "n")}
    threshold = entry["threshold"]
    below: set[str] = set()
    for value, result in by_value.items():
        conf = result.confidence
        if (
            conf is None
            or result.original_kind is not None
            or result.normalization_status.value not in _CONFORMING
            or (threshold is not None and conf >= threshold)
        ):
            continue
        below.add(value)
        if abstain:
            by_value[value] = result.model_copy(
                update={
                    "display": result.original,
                    "comparison": None,
                    "search": None,
                    "normalization_status": NormalizationStatus.AMBIGUOUS,
                    "validation_status": "AMBIGUOUS",
                    "errors": [
                        *result.errors,
                        f"stated confidence {conf} is below the calibrated threshold for "
                        f"{semantic_type.value}; kept for review",
                    ],
                }
            )
    return below


def _confirmed_missing(value: str, ctx: NormalizationContext) -> NormalizedValue:
    return NormalizedValue(
        original=value,
        original_kind=MissingKind.UNKNOWN_VALUE,
        normalization_status=NormalizationStatus.NORMALIZED,
        validation_status="MISSING",
        confidence=1.0,
        warnings=["confirmed as a disguised missing value for this column"],
        profile_version=SCAFFOLD_PROFILE.version,
        env_id="",
        semantic_type=ctx.semantic_type,
        context_hash=ctx.context_hash,
    )


def _apply_value(
    row: dict[str, Any],
    result: NormalizedValue,
    *,
    column: str,
    typed_as: str | None,
    companion: str | None,
    code_column: str | None,
    engine: str,
    bounds: list[str] | None = None,
    region_column: str | None = None,
) -> list[str]:
    """One row, one column: write every projection the destination has a
    home for, and hand back whatever needs reporting."""
    original = row[column]
    row[column] = result.display
    errors = list(result.errors)

    # Companions describe an answer. An INVALID or AMBIGUOUS cell keeps its
    # original, and its comparison key (an E.164 for a number libphonenumber
    # calls invalid) is no fact about it: NULL beside it (found live, D8-D12).
    answered = result.normalization_status in _ANSWER_STATUSES
    if companion is not None:
        row[companion] = result.structured.get("currency") if answered else None
    if code_column is not None:
        row[code_column] = result.comparison if answered else None
    if region_column is not None:
        row[region_column] = result.structured.get("region") if answered else None
    if bounds is not None and answered:
        for column_name, value in zip(
            bounds, storage_types.date_bounds(result.structured), strict=True
        ):
            row[column_name], bound_error = storage_types.coerce_bound(value, engine)
            if bound_error is not None and bound_error not in errors:
                errors.append(bound_error)

    # A non-empty source value the normalizer read as MISSING lands as
    # NULL with nothing anywhere to say so. `display` is None for
    # MissingKind.UNKNOWN_VALUE, and the status is NORMALIZED, so
    # neither decision #8's raw-string fallback nor the cast below
    # records anything: a BOOLEAN column of "maybe"/"N/A" arrives 100%
    # NULL and reads as a column that was simply empty at source.
    # NULL and EMPTY_STRING are not reported — those need no
    # explanation — and this is checked before the cast so it fires in
    # untyped mode too, where the loss is identical.
    if row[column] is None and result.original_kind is MissingKind.UNKNOWN_VALUE:
        errors.append(f"value {original!r} means missing; stored as NULL")

    # Decision #8 puts the ORIGINAL raw string in the cell when
    # normalization fails, which a natively typed column cannot hold.
    # Cast here and send a value that will not fit down the same
    # error-report path, rather than letting the database reject the
    # whole chunk (and with it the error rows that would have
    # explained why).
    if typed_as is not None:
        cast_value, cast_error = storage_types.coerce(typed_as, row[column], engine)
        row[column] = cast_value
        if cast_error is not None:
            errors.append(cast_error)
    return errors


def _record_country_signal(
    signals: dict[int, tuple[str, str]],
    offset: int,
    column: str,
    result: NormalizedValue,
    errors: list[str],
) -> None:
    """A resolved COUNTRY column tells every OTHER column in the same row
    which country it is in, which is precisely the `ctx.country` that
    POSTCODE, PHONE, NUMERIC, MONEY and DATE all refuse to guess without.
    Per-row and free: the value was normalized anyway, this only keeps the
    alpha-2 it already produced.

    Two country columns in one row that disagree are reported and NEITHER
    is used (the row falls back to the job-level country) — picking the
    first, or the more confident, is exactly the guess this codebase does
    not make.
    """
    alpha2 = _COUNTRY_FROM[FieldSemanticType.COUNTRY](result)
    if not alpha2:
        return
    seen = signals.setdefault(offset, (column, alpha2))
    if seen[1] and seen[1] != alpha2:
        errors.append(f"country conflict: {column} says {alpha2}, {seen[0]} says {seen[1]}")
        # Empty is sticky, so a third column cannot resurrect a
        # contradicted row.
        signals[offset] = (column, "")


def _phone_row_countries(
    pending: list[tuple[int, dict[str, Any]]], columns: list[str]
) -> dict[int, tuple[str, str]]:
    """The country each row's own phones state (D21), same shape as `signals`.
    Read with no country in context, so only a number carrying its +CC counts;
    this runs before the PHONE columns rewrite the row. Phones that disagree
    leave the sticky empty answer, as two COUNTRY columns do."""
    ctx = NormalizationContext(field_name="__row_phone__", semantic_type=FieldSemanticType.PHONE)
    normalizer = PhoneNormalizer()
    found: dict[int, tuple[str, str]] = {}
    for offset, row in pending:
        for column in columns:
            value = row.get(column)
            alpha2 = (
                _country_from_phone(normalizer.normalize(value, ctx))
                if isinstance(value, str)
                else None
            )
            if alpha2 and found.setdefault(offset, (column, alpha2))[1] != alpha2:
                found[offset] = (column, "")
    return found


_SAMPLE_VALUES_PER_COLUMN = 3
_FAILING_VALUES_KEPT = 10_000
# What counts as a conforming cell for D4's minority rule.
_CONFORMING = frozenset(
    s.value
    for s in (
        NormalizationStatus.NORMALIZED,
        NormalizationStatus.PARSED,
        NormalizationStatus.REPAIRED,
        NormalizationStatus.UNCHANGED,
    )
)


@dataclasses.dataclass
class _ColumnStats:
    """What one column of one table did, summed across every chunk.

    Every finding it feeds is about the COLUMN, not about any one row, and
    nothing in this pipeline used to say anything at that level: a column
    that arrived 34.5% NULL, and a column where 99.2% of the values are not
    the type they were mapped to, both looked from the destination exactly
    like a column that simply held what it held.

    The per-status counts are the same tally read the other way round — what
    the column achieved rather than what went wrong with it. They cost
    nothing extra to keep (the status of every value is already in hand) and
    they are the one thing that previously had to be reconstructed by
    querying the destination column by column after the fact.
    """

    total: int = 0
    nulled: int = 0
    invalid: int = 0
    unstable: int = 0
    checked_stable: int = 0
    # Keyed by NormalizationStatus VALUE, counted for every status there is
    # rather than for a chosen few. Hand-picking three of the nine members
    # of `NormalizationStatus` silently dropped the rest: measured on a real
    # column, 48,416 of 50,000 values were UNCHANGED (already clean) and the
    # report simply did not mention them, so its own numbers did not add up
    # to the column's. A Counter also cannot fall behind a status added
    # later.
    statuses: Counter[str] = dataclasses.field(default_factory=Counter)
    samples: list[str] = dataclasses.field(default_factory=list)
    failing: Counter[str] = dataclasses.field(default_factory=Counter)
    conforming: int = 0
    below_threshold: int = 0
    calibration: dict[str, Any] | None = None
    unstable_samples: list[str] = dataclasses.field(default_factory=list)

    def record_invalid(self, value: str) -> None:
        self.invalid += 1
        # Exact per-value counts for the D4 report; a column with more
        # distinct failing values than this is dirty data, not disguised
        # nulls, and the detector reports only table-named ones from it.
        # ponytail: a fixed bound on distinct values kept; a spillable
        # counter if a column's report must cover more.
        if value in self.failing or len(self.failing) < _FAILING_VALUES_KEPT:
            self.failing[value] += 1
        # A handful of real examples is what makes the finding actionable —
        # "99.2% of this column is not a COUNTRY" is a number, but
        # "Country located primarily in North America" is the answer.
        if len(self.samples) < _SAMPLE_VALUES_PER_COLUMN and value not in self.samples:
            self.samples.append(value)

    def record_status(self, status: NormalizationStatus) -> None:
        self.statuses[status.value] += 1

    def record_unstable(self, value: str, again: str) -> None:
        self.unstable += 1
        if len(self.unstable_samples) < _SAMPLE_VALUES_PER_COLUMN:
            self.unstable_samples.append(f"{value!r} -> {again!r}")

    def quality(self) -> dict[str, Any]:
        """The per-column report, as stored on the job.

        `statuses` sums to `values` by construction — that is the property
        that makes the report readable, and the first version did not have
        it.
        """
        return {
            "values": self.total,
            "statuses": dict(sorted(self.statuses.items())),
            "emptied": self.nulled,
            "checked_idempotent": self.checked_stable,
            "not_idempotent": self.unstable,
            # ADR-019: the type's calibrated threshold and how many answers fall
            # below it. No "expected wrong": the bins come from erroneous cells,
            # and their accuracy says nothing about an ordinary column.
            "calibration": None
            if self.calibration is None
            else {
                **self.calibration,
                "below_threshold": self.below_threshold,
            },
            # D4: which values are disguised nulls, with exact counts; a
            # candidate to confirm (`confirmed_missing`), never applied here.
            "disguised_missing": [
                {"value": c.value, "count": c.count, "hint": c.hint.value if c.hint else None}
                for c in disguised_missing.candidates(self.failing, self.conforming)
            ],
        }


# How many of a column's distinct NORMALIZED outputs are fed back in per
# chunk to check that normalizing them again changes nothing (§71's
# `normalize(normalize(x)) == normalize(x)`).
#
# A property test already searches for counterexamples, but only over
# GenericTextNormalizer and only over generated strings. Real data is a
# different search: it reaches every semantic type, under the job's real
# country/locale, with values no generator would produce. Bounded per chunk
# because it costs one extra normalize per value checked — and only values
# normalization actually CHANGED are worth checking, since an output equal
# to its input is a fixed point by inspection.
_IDEMPOTENCY_SAMPLE = int(os.environ.get("NORM_CLONE_IDEMPOTENCY_SAMPLE", "50"))


def _check_idempotent(
    by_value: dict[str, NormalizedValue],
    *,
    pool: Any,
    planner: DistinctValuePlanner,
    ctx: NormalizationContext,
    stats: _ColumnStats,
) -> None:
    """Feed this column's own outputs back in; a different answer is a bug.

    Only outputs normalization CHANGED are checked: an output identical to
    its input is a fixed point by inspection, so checking it would spend a
    normalize call to learn nothing. That also makes the check free for a
    column that is already clean.

    Reported, never repaired. A value that will not settle is a defect in a
    normalizer, and quietly applying the second answer would hide it while
    making the destination depend on how many times the pipeline ran.
    """
    changed = [
        result.display
        for original, result in by_value.items()
        if result.display is not None and result.display != original
    ]
    sample = sorted(set(changed))[:_IDEMPOTENCY_SAMPLE]
    if not sample:
        return
    again = _normalize_distinct(
        pool,
        planner,
        sample,
        semantic_type=ctx.semantic_type,
        context=ctx,
        profile=SCAFFOLD_PROFILE,
    )
    for value in sample:
        stats.checked_stable += 1
        settled = again.get(value)
        if settled is not None and settled.display != value:
            stats.record_unstable(value, settled.display or "")


def _drop_rejected_country(
    by_value: dict[str, NormalizedValue],
    *,
    pool: Any,
    planner: DistinctValuePlanner,
    ctx: NormalizationContext,
    country: str,
) -> None:
    """A country taken from a SIBLING TABLE is a hypothesis, not a fact.

    Where the data rejects it — the value normalized INVALID under that
    country — the hypothesis is dropped for that value and the no-country
    result stands, which is what this pipeline produced before any of this
    existed. That keeps the one guarantee cross-table inference could
    otherwise break: a wrong guess must never replace a raw value with a
    confident wrong one.

    Measured on 3,000 real (phone, sibling-table country) pairs from a
    live source: 79.3% of values gained a valid parse from the inferred
    country and 0.23% landed here, so this is the exception that makes the
    other 79% safe rather than a cost. It is only ever reached for a
    cross-table country; a country from the row's own COUNTRY column is
    evidence about that row and is never second-guessed.
    """
    rejected = [
        value
        for value, result in by_value.items()
        if result.normalization_status is NormalizationStatus.INVALID
    ]
    if not rejected:
        return
    without = _normalize_distinct(
        pool,
        planner,
        rejected,
        semantic_type=ctx.semantic_type,
        context=ctx.model_copy(update={"country": None}),
        profile=SCAFFOLD_PROFILE,
    )
    for value, result in without.items():
        if result.normalization_status is NormalizationStatus.INVALID:
            # Rejected either way, so the inferred country was not the
            # problem — a value carrying its own country code, say. Saying
            # "the inferred country does not fit" about those would be a
            # misleading report row for a decision that changed nothing.
            continue
        # A copy: results are shared across chunks (`_normalize_distinct`).
        by_value[value] = result.model_copy(
            update={
                "errors": [
                    *result.errors,
                    f"country {country} inferred from a sibling table does not fit this "
                    "value; normalized without it",
                ]
            }
        )


# A cross-table entity map is held in memory for the whole of Phase 2, one
# entry per entity. Measured at ~180 bytes per entry (dict overhead plus a
# short str key and a 2-char value), so the default cap is ~360MB worst
# case on a source with that many distinct entities — sized against
# compose.yaml's api.mem_limit, not chosen freely. Past the cap the map
# stops growing and says so: rows whose entity did not make it in simply
# get no inferred country, which is the behaviour without the feature.
_ENTITY_MAP_MAX = int(os.environ.get("NORM_CLONE_ENTITY_MAP_MAX", "2000000"))


def _build_entity_country_map(
    source: Any,
    job: dict[str, Any],
    planner: DistinctValuePlanner,
    key_column: str,
) -> tuple[dict[str, str], dict[str, int]]:
    """`entity id -> alpha-2`, read from every column that can name a
    country (`_COUNTRY_FROM`) sitting in a table that also carries
    `key_column`.

    This is the cross-table half of within-row country propagation. A
    company's country lives in its Location rows; the phone that needs a
    country to parse lives in its Company row; Phase 2 streams one table at
    a time and never holds two, so nothing could connect them.

    `key_column` is declared by the operator, never guessed. Inferring the
    join would mean picking a column that happens to appear in two tables,
    and `_version`/`created_at` appear in every table of both real sources
    this was built against — a wrong join key propagates a WRONG country,
    which is worse than none.

    Entities whose rows disagree about the country are dropped, not
    resolved: on a real 1.76M-row source, 1,565,512 entities had exactly
    one country and 741 (0.047%) had two, and picking one of those two is
    the guess this codebase does not make. "Disagree" is judged within one
    rank — see the scan ordering below.
    """
    mapping: dict[str, str] = {}
    conflicted: set[str] = set()
    stated: set[str] = set()
    alpha2_of: dict[str, str | None] = {}
    counts = {"entities": 0, "conflicts": 0, "over_cap": 0}

    scans = [
        (table, column, FieldSemanticType(semantic_type))
        for table in job["tables"]
        for column, semantic_type in job["field_configs"].get(table, {}).items()
        if semantic_type in _SIGNAL_TYPE_VALUES
    ]
    # A COUNTRY column STATES the entity's country; a phone or a postcode
    # only IMPLIES one, and a company legitimately has phone numbers in
    # several countries while having one registered country. So the stated
    # signals are read first and an implied one never overrides or
    # contradicts them — without this ordering, one +1 number in a company's
    # contact rows silently dropped its stated GB.
    scans.sort(key=lambda scan: scan[2] is not FieldSemanticType.COUNTRY)
    available: dict[str, set[str]] = {}
    for table, column, semantic_type in scans:
        if table not in available:
            available[table] = {c.name for c in source.get_columns(table)}
        if key_column not in available[table]:
            continue
        _scan_entity_countries(
            source,
            table,
            key_column=key_column,
            signal_column=column,
            semantic_type=semantic_type,
            planner=planner,
            mapping=mapping,
            conflicted=conflicted,
            stated=stated,
            alpha2_of=alpha2_of,
            counts=counts,
        )

    counts["entities"] = len(mapping)
    counts["conflicts"] = len(conflicted)
    return mapping, counts


def _scan_entity_countries(
    source: Any,
    table: str,
    *,
    key_column: str,
    signal_column: str,
    semantic_type: FieldSemanticType,
    planner: DistinctValuePlanner,
    mapping: dict[str, str],
    conflicted: set[str],
    stated: set[str],
    alpha2_of: dict[str, str | None],
    counts: dict[str, int],
) -> None:
    """One (table, signal column) pass, for any column type that can say
    which country its row is in — see `_COUNTRY_FROM`.

    The context carries no country on purpose: a PHONE must say
    `number_prefix` (the number's own +CC) to be trusted here, and handing
    it a country would make it say `explicit` instead and feed a country
    straight back to itself.

    `alpha2_of` caches the extraction per distinct raw value, across
    batches and tables — a real source had 617 distinct country strings
    and 149,261 distinct postcodes behind 1.76M rows, so the scan costs
    one dispatcher call per distinct value, not per row."""
    extract = _COUNTRY_FROM[semantic_type]
    implied = semantic_type is not FieldSemanticType.COUNTRY
    ctx = NormalizationContext(
        field_name=signal_column,
        semantic_type=semantic_type,
        table=table,
        error_policy=ErrorPolicy.RETURN_ORIGINAL,
        include_trace=False,
    )
    for batch in source.read_table(
        table, columns=[key_column, signal_column], batch_size=SOURCE_READ_BATCH_ROWS
    ):
        rows = batch.to_pylist()
        for row in rows:
            row[signal_column] = _source_text(row[signal_column])
        unseen = {
            row[signal_column]
            for row in rows
            if row[signal_column] is not None and row[signal_column] not in alpha2_of
        }
        if unseen:
            resolved = _normalize_distinct(
                None,
                planner,
                list(unseen),
                semantic_type=semantic_type,
                context=ctx,
                profile=SCAFFOLD_PROFILE,
            )
            for value, result in resolved.items():
                alpha2_of[value] = extract(result)
        for row in rows:
            key, raw = row[key_column], row[signal_column]
            if key is None or raw is None:
                continue
            alpha2 = alpha2_of.get(raw)
            if not alpha2:
                continue
            # Text: the same entity id is String in one table and
            # Nullable(Int64) in another on a real source, so the map is
            # keyed by the one form both sides agree on.
            entity = _source_text(key)
            if entity is None or entity in conflicted or (implied and entity in stated):
                continue
            seen = mapping.setdefault(entity, alpha2)
            if seen != alpha2:
                del mapping[entity]
                conflicted.add(entity)
                stated.discard(entity)
            elif len(mapping) > _ENTITY_MAP_MAX:
                del mapping[entity]
                counts["over_cap"] += 1
            elif not implied:
                stated.add(entity)


# Real rows report under their own source-row offset, which is always >= 0.
# A column-level finding belongs to the whole column, so it takes an offset
# no row can occupy — the report table's primary key is
# (job_id, row_index, table_name, field), so this is one row per column.
_COLUMN_REPORT_ROW = -1

# Below this, a column losing values is just the data being messy (an
# unparseable date here and there) and a report row per column would drown
# the per-row findings it sits beside.
_NULL_RATE_REPORT = float(os.environ.get("NORM_CLONE_NULL_RATE_REPORT", "0.05"))

# Half a column failing its own semantic type is a mapping problem; a few
# percent is dirty data, which the per-row report already covers value by
# value. Deliberately high: the finding says "you may have told us the
# wrong type", and saying that about a merely messy column is noise.
_TYPE_MISMATCH_REPORT = float(os.environ.get("NORM_CLONE_TYPE_MISMATCH_REPORT", "0.5"))

# ...and enough values for the fraction to mean anything. "50% of this
# column is not an EMAIL" off two rows is not a finding about the mapping,
# it is one bad row — and small lookup and config tables are everywhere.
# Not an env var: this is the floor below which the statistic is not a
# statistic, not a policy to tune. The null-rate finding deliberately has
# no such floor: losing values is true and worth saying at any scale, where
# accusing an operator of mis-mapping a column is not.
_TYPE_MISMATCH_MIN_VALUES = 20


def _normalize_chunk(
    pending: list[tuple[int, dict[str, Any]]],
    *,
    table: str,
    job: dict[str, Any],
    configured_columns: dict[str, FieldSemanticType],
    typed_columns: dict[str, str],
    currency_columns: dict[str, str],
    code_columns: dict[str, str],
    bounds_columns: dict[str, list[str]],
    region_columns: dict[str, str],
    key_normalized_columns: dict[str, str],
    pool: Any,
    planner: DistinctValuePlanner,
    seeded: Mapping[int, str],
    stats: dict[str, _ColumnStats],
    errors_buffer: list[dict[str, Any]],
    adjudication: Adjudication | None = None,
    engine: str,
) -> None:
    """Every configured column of one chunk, COUNTRY columns first.

    Order matters: a resolved COUNTRY column supplies `ctx.country` for
    every other column of the same row, and most normalizers refuse to
    guess without it (a POSTCODE cannot be validated against "somewhere",
    `1,234` could group or decimalise). So the country columns run against
    the job-level context, and the rest run once per country found —
    grouping, because the distinct-value dedup below is per context, and a
    per-row context would defeat it entirely.

    `seeded` carries the cross-table country for rows whose entity was
    found in the job's entity map. A COUNTRY column in the row itself
    always beats it — evidence about this row beats evidence about the
    entity — and a seeded country the data then rejects is dropped per
    value (see `_drop_rejected_country`).
    """
    # Every row must carry the same keys: bulk_insert derives the column
    # list from rows[0], so a companion column that only appears on rows
    # with a non-null amount would build an INSERT that is wrong for
    # every other row.
    for _, row in pending:
        for extra in (
            *currency_columns.values(),
            *code_columns.values(),
            *(bound for pair in bounds_columns.values() for bound in pair),
            *region_columns.values(),
            *key_normalized_columns.values(),
        ):
            row[extra] = None

    job_country = job.get("country")
    signals: dict[int, tuple[str, str]] = {}
    phone_columns = [c for c, t in configured_columns.items() if t is FieldSemanticType.PHONE]
    phone_signals = (
        _phone_row_countries(pending, phone_columns)
        if FieldSemanticType.LANGUAGE in configured_columns.values()
        else {}
    )
    country_first = sorted(
        configured_columns.items(),
        key=lambda item: item[1] is not FieldSemanticType.COUNTRY,
    )
    for column, semantic_type in country_first:
        # COUNTRY only, even though PHONE and POSTCODE can also name a
        # country (`_COUNTRY_FROM`). Those two also CONSUME one, so making
        # them within-row providers would mean normalizing them before the
        # row's own COUNTRY column is known — losing the country they
        # currently get from it, which is worth 73.8 points of E.164
        # coverage on a real source. They feed the cross-table entity map
        # instead, which is built in its own pass and has no such ordering.
        # LANGUAGE alone also takes a phone's +CC (D21), which needs no country
        # read first; the row's COUNTRY column still wins.
        provides_country = semantic_type is FieldSemanticType.COUNTRY
        row_signals = (
            {**phone_signals, **signals} if semantic_type is FieldSemanticType.LANGUAGE else signals
        )
        source_keys = (
            [row[column] for _, row in pending] if column in key_normalized_columns else []
        )
        # No country column resolved anything (or there is none), so this
        # is one group with the job-level country — identical to the
        # behaviour before signals existed, and identical in cost.
        groups = (
            {(job_country, False): pending}
            if provides_country or not (row_signals or seeded)
            else _group_by_country(pending, row_signals, seeded, job_country)
        )
        for (country, derived), group in groups.items():
            _apply_column(
                group,
                column=column,
                semantic_type=semantic_type,
                table=table,
                source_id=job["source_identity"],
                pool=pool,
                planner=planner,
                typed_as=typed_columns.get(column),
                companion=currency_columns.get(column),
                code_column=code_columns.get(column),
                bounds=bounds_columns.get(column),
                region_column=region_columns.get(column),
                confirmed_missing=job.get("confirmed_missing", {}).get(table, {}).get(column, ()),
                calibrated_abstention=bool(job.get("calibrated_abstention")),
                proven=_proven(job, table, column),
                country=country,
                locale=job.get("locale"),
                signals=signals if provides_country else None,
                country_is_derived=derived,
                stats=stats[column],
                errors_buffer=errors_buffer,
                adjudication=adjudication,
                engine=engine,
            )
        if source_keys:
            for (_, row), source_key in zip(pending, source_keys, strict=True):
                normalized = row[column]
                row[key_normalized_columns[column]] = (
                    None if normalized is None else str(normalized)
                )
                row[column] = source_key


def _proven(job: Mapping[str, Any], table: str, column: str) -> dict[str, tuple[str, int]]:
    """The context fields the column's own values prove: a day/month order or a
    decimal mark, with how many distinct values prove it."""
    evidence = job.get("column_evidence", {}).get(table, {}).get(column) or {}
    return {
        field: (evidence[key], evidence[evidence[key]])
        for key, field in (
            ("order", "column_date_order"),
            ("mark", "column_decimal_mark"),
            ("form", "column_language_form"),
        )
        if evidence.get(key)
    }


def _group_by_country(
    pending: list[tuple[int, dict[str, Any]]],
    signals: dict[int, tuple[str, str]],
    seeded: Mapping[int, str],
    default: str | None,
) -> dict[tuple[str | None, bool], list[tuple[int, dict[str, Any]]]]:
    """Partition a chunk by the country each row resolved to, and by where
    that country came from.

    Precedence: the row's own COUNTRY column, then the cross-table entity
    map, then the job-level country. A row with two country columns that
    contradicted each other has no within-row answer and falls through to
    the next source, same as a row that had none.

    The second half of the key is whether the country was inferred from
    another table. Two rows can agree on the country and still belong to
    different groups, because only the inferred one may be second-guessed
    by the data."""
    groups: dict[tuple[str | None, bool], list[tuple[int, dict[str, Any]]]] = {}
    for item in pending:
        own = signals.get(item[0], ("", ""))[1]
        inferred = seeded.get(item[0]) if not own else None
        groups.setdefault((own or inferred or default, inferred is not None), []).append(item)
    return groups


def _report_column_findings(
    persistence: PgPersistence,
    job_id: str,
    table: str,
    *,
    stats: Mapping[str, _ColumnStats],
    semantic_types: Mapping[str, FieldSemanticType],
    ceiling: float | None,
) -> None:
    """One report row per column with something to say about the column
    itself rather than about any of its rows.

    Two findings share the row because the report table is keyed by
    (job, row_index, table, field) and a column has exactly one slot:

    - **emptied** — normalization turned values into NULL. A typed
      destination column NULLs everything that will not cast, and a per-row
      finding for each one is invisible in aggregate: measured on a real
      source, typing `companyRevenue` NULLed 34.5% of it (comma-grouped
      values, with no locale to read them by) and the clone looked exactly
      like a column that was simply sparse.
    - **not this type** — the values are not what the column was mapped to.
      Measured on a real source, `location.country` held Wikidata
      *descriptions* ("Country located primarily in North America"), so
      99.2% of it came back INVALID. That is one fact about the column's
      mapping, not 3,478 independent bad rows, and reading it per row means
      reading 3,478 rows to learn it.

    AMBIGUOUS deliberately does not count toward the second. A POSTCODE
    column with no country is 100% AMBIGUOUS and perfectly well typed — the
    normalizer refused to guess, which is not the column being wrong.

    The third finding, **not idempotent**, has no threshold: §71 says
    `normalize(normalize(x)) == normalize(x)`, so ONE value that will not
    settle is a defect worth a row, not a rate to tolerate.
    """
    rows = []
    for column, stat in sorted(stats.items()):
        if not stat.total:
            continue
        findings = []
        emptied = stat.nulled / stat.total
        mistyped = stat.invalid / stat.total
        if emptied >= _NULL_RATE_REPORT:
            findings.append(
                f"normalization emptied {emptied:.1%} of this column "
                f"({stat.nulled}/{stat.total} values)"
            )
            if ceiling is not None and emptied > ceiling:
                msg = (
                    f"{table}.{column}: {findings[-1]}, over the job's "
                    f"max_new_null_rate of {ceiling}"
                )
                raise CloneJobStateError(msg)
        if stat.unstable:
            findings.append(
                f"{stat.unstable} of {stat.checked_stable} normalized values in this column "
                f"change again when normalized a second time, e.g. "
                f"{'; '.join(stat.unstable_samples)} — normalization is not converging "
                "(Source.txt §71)"
            )
        if mistyped >= _TYPE_MISMATCH_REPORT and stat.total >= _TYPE_MISMATCH_MIN_VALUES:
            examples = ", ".join(repr(v) for v in stat.samples)
            findings.append(
                f"{mistyped:.1%} of this column is not a "
                f"{semantic_types[column].value} ({stat.invalid}/{stat.total} values, "
                f"e.g. {examples}) — it may be mapped to the wrong semantic type"
            )
        if findings:
            rows.append(
                {
                    "row_index": _COLUMN_REPORT_ROW,
                    "table_name": table,
                    "field": column,
                    "original": None,
                    "error": "; ".join(findings),
                }
            )
    if rows:
        persistence.save_clone_job_errors(job_id, rows)


# The entity map is a property of the JOB, not of any table, column or
# row, so its one report row belongs to no table and no field.
_JOB_REPORT_FIELD = ""


def _report_entity_map(
    persistence: PgPersistence,
    job_id: str,
    key_column: str,
    counts: Mapping[str, int],
) -> None:
    """What the cross-table entity map actually found, recorded once.

    Worth a row even when nothing went wrong: the map silently supplying no
    countries (wrong key column, no COUNTRY column in a table that carries
    it) and the map working perfectly look identical from the destination.
    """
    message = (
        f"cross-table entity map on {key_column!r}: {counts['entities']:,} entities "
        f"with one country, {counts['conflicts']:,} dropped for disagreeing"
    )
    if counts["over_cap"]:
        message += (
            f", {counts['over_cap']:,} skipped over the "
            f"NORM_CLONE_ENTITY_MAP_MAX cap of {_ENTITY_MAP_MAX:,}"
        )
    persistence.save_clone_job_errors(
        job_id,
        [
            {
                "row_index": _COLUMN_REPORT_ROW,
                "table_name": _JOB_REPORT_FIELD,
                "field": _JOB_REPORT_FIELD,
                "original": None,
                "error": message,
            }
        ],
    )


def _seed_from_entity_map(
    pending: list[tuple[int, dict[str, Any]]],
    key_column: str,
    entity_countries: Mapping[str, str],
) -> dict[int, str]:
    """Row offset -> the country this row's ENTITY resolved to elsewhere.

    An empty key column means the feature is off for this table, which
    costs one branch per chunk."""
    if not key_column:
        return {}
    seeded = {}
    for offset, row in pending:
        key = row.get(key_column)
        if key is None:
            continue
        entity = _source_text(key)
        alpha2 = entity_countries.get(entity) if entity is not None else None
        if alpha2:
            seeded[offset] = alpha2
    return seeded


def _block_pieces(
    pending: list[tuple[int, dict[str, Any]]], block_rows: int
) -> Iterator[list[tuple[int, dict[str, Any]]]]:
    """`pending` cut wherever an offset starts a new block of `block_rows`,
    so a block is flushed with exactly its own rows, errors and queue
    entries."""
    start = 0
    for i in range(1, len(pending)):
        if pending[i][0] % block_rows == 0:
            yield pending[start:i]
            start = i
    if pending:
        yield pending[start:]


def _resume_point(
    table: str,
    *,
    source_engine: str,
    progress: dict[str, Any],
    dest: Any,
    job: dict[str, Any],
    persistence: PgPersistence,
    job_id: str,
) -> int:
    """The last committed offset to resume `table` after; -1 to start it.

    A resume skips offsets, so it is exact only if the source arrives in the
    same order twice. SQL sources do (ordered by primary key or ctid). A
    ClickHouse source does not: parts are read in parallel, and ORDER BY is
    not a total order (no key, or ties); OnTime resumed with 17,953 rows
    written twice and 17,953 never, and a total ORDER BY ran it out of
    memory (MergeSortingTransform). So an unfinished ClickHouse table
    starts over, emptied first, and its error rows go with it (their
    row_index named the earlier order's rows); finished tables are still
    skipped.

    The adjudication queue already counted the restarted table's rows in
    this job, so those counts start over too.
    """
    checkpoint: int = progress["checkpoints"].get(table, -1)
    if checkpoint < 0 or source_engine != "clickhouse":
        return checkpoint
    dest.truncate_table(job["destination_database"], table)
    persistence.delete_clone_job_errors(job_id, table)
    persistence.reset_queue_counts(job_id, table)
    progress["rows_done"] -= checkpoint + 1
    progress["checkpoints"][table] = -1
    return -1


def _normalize_table(
    table: str,
    *,
    job: dict[str, Any],
    job_id: str,
    source: Any,
    dest: Any,
    source_engine: str,
    persistence: PgPersistence,
    planner: DistinctValuePlanner,
    pool: Any,
    progress: dict[str, Any],
    entity_countries: Mapping[str, str],
    adjudication: Adjudication | None = None,
    source_types: Mapping[str, str] | None = None,
) -> None:
    """One table, end to end: stream it, normalize every configured
    column, insert, checkpoint. `source_types` (column -> the source's
    native type) names the unconfigured text columns checked for UTF-8.

    Extracted from `_run_phase2`, which had grown to 63 statements across
    15 branches doing connection setup, the per-table work and failure
    handling all at once. Marking the table completed stays with the
    caller, which owns that set.
    """
    progress["current_table"] = table
    field_config = job["field_configs"].get(table, {})
    # FieldSemanticType, not the raw string stored in the job's
    # JSON blob — Dispatcher.normalize's `context.semantic_type
    # is not semantic_type` identity check (normcore/dispatch.py)
    # requires the actual enum member on both sides, not a
    # same-valued string (an `is` check, not `==`).
    configured_columns = {c: FieldSemanticType(t) for c, t in field_config.items() if t}
    primary_key = list(source.get_primary_key(table)) if source_engine == "postgres" else []
    # Resume (decision #10): re-stream this table from the start
    # and skip every row whose source_row_key offset is <= the
    # last committed checkpoint, until reaching it.
    # ponytail: re-stream-and-skip, not a pushdown filter (no
    # per-row filter param on read_table today) — correct, but
    # re-reads already-processed rows on resume. Add pushdown
    # filtering if resumed jobs on very large tables get costly.
    checkpoint = _resume_point(
        table,
        source_engine=source_engine,
        progress=progress,
        dest=dest,
        job=job,
        persistence=persistence,
        job_id=job_id,
    )
    table_plan = job.get("destination_plan", {}).get(table, {})
    typed_columns: dict[str, str] = table_plan.get("typed_columns", {})
    currency_columns: dict[str, str] = table_plan.get("currency_columns", {})
    code_columns: dict[str, str] = table_plan.get("code_columns", {})
    bounds_columns: dict[str, list[str]] = table_plan.get("bounds_columns", {})
    region_columns: dict[str, str] = table_plan.get("region_columns", {})
    key_normalized_columns: dict[str, str] = table_plan.get("key_normalized_columns", {})
    stats = {column: _ColumnStats() for column in configured_columns}
    _column_evidence(job, source, table, configured_columns)
    # D33: an unconfigured text column is copied as is, but bytes that are
    # not UTF-8 still get the error row a configured column gives them.
    # Text by the source's own type: a binary column's bytes are its data.
    passthrough_text = [
        column
        for column, native_type in (source_types or {}).items()
        if _is_textual(native_type) and column not in configured_columns
    ]
    # Only this table's own key column matters: a table that does not carry
    # it gets no cross-table country, which is the behaviour without the
    # feature. Empty means off for this table.
    declared_key: str = job.get("cross_table_entity_key") or ""
    key_column = (
        declared_key
        if entity_countries and declared_key in {c.name for c in source.get_columns(table)}
        else ""
    )

    # Rows go to the destination in blocks cut at offset multiples rather
    # than at source batch ends, so a checkpoint is always a block boundary
    # whatever block sizes the source streams (a ClickHouse source does not
    # keep them aligned). The size is kept on the job so a changed setting
    # cannot move the cuts mid-table.
    block_rows: int = progress.setdefault("insert_block_rows", {}).setdefault(
        table, DESTINATION_INSERT_CHUNK_ROWS
    )
    block: list[dict[str, Any]] = []
    block_errors: list[dict[str, Any]] = []
    block_last = checkpoint

    def flush() -> None:
        nonlocal checkpoint
        if not block:
            return
        # The same block gets the same token on a resume, so a block that
        # committed just before a crash is not written twice (ClickHouse).
        dest.bulk_insert(job["destination_database"], table, block, primary_key=primary_key)
        if block_errors:
            persistence.save_clone_job_errors(job_id, block_errors)
        checkpoint = block_last
        progress["checkpoints"][table] = checkpoint
        progress["rows_done"] += len(block)
        job["progress"] = progress
        _save_progress(
            persistence, job_id, job, adjudication.drain() if adjudication is not None else None
        )
        block.clear()
        block_errors.clear()

    for batch in source.read_table(table, batch_size=SOURCE_READ_BATCH_ROWS):
        offsets = ((int(r["source_row_key"].rsplit(":", 1)[1]), r) for r in batch.to_pylist())
        pending_all = [(offset, row) for offset, row in offsets if offset > checkpoint]

        for pending in _block_pieces(pending_all, block_rows):
            seeded = _seed_from_entity_map(pending, key_column, entity_countries)
            _normalize_chunk(
                pending,
                table=table,
                job=job,
                configured_columns=configured_columns,
                typed_columns=typed_columns,
                currency_columns=currency_columns,
                code_columns=code_columns,
                bounds_columns=bounds_columns,
                region_columns=region_columns,
                key_normalized_columns=key_normalized_columns,
                pool=pool,
                planner=planner,
                seeded=seeded,
                stats=stats,
                errors_buffer=block_errors,
                adjudication=adjudication,
                # Phase 1 refuses a clone across engines, so this is the destination too.
                engine=source_engine,
            )
            for column in passthrough_text:
                _restore_undecodable(
                    pending,
                    _decode_column(pending, column),
                    column=column,
                    table=table,
                    typed_as=None,
                    errors_buffer=block_errors,
                )
            for _, row in pending:
                row.pop("source_row_key", None)
                block.append(row)
            block_last = pending[-1][0]
            if (block_last + 1) % block_rows == 0:
                flush()
    flush()

    # Reported after the last block is written: a job that trips its own
    # max_new_null_rate ceiling fails here, with the copy left as written.
    _report_column_findings(
        persistence,
        job_id,
        table,
        stats=stats,
        semantic_types=configured_columns,
        ceiling=job.get("max_new_null_rate"),
    )
    # What each column achieved, not only what went wrong with it. Kept on
    # the job rather than in the error report because it is a result, not a
    # finding — and read separately from `GET /clone-jobs/{id}`, which the
    # UI polls every two seconds and should not carry a per-column table.
    job.setdefault("quality", {})[table] = {
        column: stat.quality() for column, stat in sorted(stats.items()) if stat.total
    }

    job["progress"] = progress
    _save_progress(persistence, job_id, job)


_COLUMN_EVIDENCE = {
    FieldSemanticType.DATE: column_date_evidence,
    FieldSemanticType.DATETIME: column_date_evidence,
    FieldSemanticType.NUMERIC: column_decimal_evidence,
    FieldSemanticType.MONEY: column_decimal_evidence,
    FieldSemanticType.LANGUAGE: column_language_evidence,
}


def _column_evidence(
    job: dict[str, Any],
    source: Any,
    table: str,
    configured_columns: Mapping[str, FieldSemanticType],
) -> None:
    """What each DATE/DATETIME column's values prove about its day/month order,
    each NUMERIC/MONEY column's about its decimal mark and each LANGUAGE
    column's about whether it holds codes or names, over every value,
    before the first row is written. Kept on the job, so a resume reads the
    same (ADR-008 and ADR-011 amendments)."""
    evidence = job.setdefault("column_evidence", {})
    columns = {
        c: _COLUMN_EVIDENCE[t] for c, t in configured_columns.items() if t in _COLUMN_EVIDENCE
    }
    if table in evidence or not columns:
        return
    # ponytail: one extra read of these columns, a pushdown SELECT DISTINCT if it costs
    values: dict[str, set[Any]] = {c: set() for c in columns}
    for batch in source.read_table(table, columns=list(columns), batch_size=SOURCE_READ_BATCH_ROWS):
        for row in batch.to_pylist():
            for c in columns:
                values[c].add(row.get(c))
    evidence[table] = {c: prove(values[c]) for c, prove in columns.items()}


def _destination_types(
    source: Any, table: str, job: Mapping[str, Any], engine: str, source_types: dict[str, str]
) -> dict[str, str]:
    """The destination's column types exactly as Phase 1 wrote them."""
    semantic_types = {c: t for c, t in job["field_configs"].get(table, {}).items() if t}
    key_columns = _key_columns(source, table)
    overrides, extras, _ = _destination_plan(
        semantic_types,
        engine,
        key_columns,
        typed=job.get("typed_destination_columns", True),
    )
    text_type = _TEXT_TYPE.get(engine, "TEXT")
    key_companions = dict.fromkeys(
        _key_normalized_columns(semantic_types, key_columns).values(), text_type
    )
    return {**source_types, **overrides, **extras, **key_companions}


def _entity_country_context(
    source: Any, job: dict[str, Any], planner: DistinctValuePlanner, persistence: Any, job_id: str
) -> dict[str, str]:
    """The cross-table entity -> country map, or {} when the job has no key.

    Rebuilt on resume rather than persisted: it is one bounded extra read of
    two columns per country-bearing table (617 distinct country strings
    behind 1.76M rows on a real source), and it is advisory context, not
    state a resumed job must agree with byte for byte."""
    key_column = job.get("cross_table_entity_key") or None
    if not key_column:
        return {}
    entity_countries, counts = _build_entity_country_map(source, job, planner, key_column)
    _report_entity_map(persistence, job_id, key_column, counts)
    return entity_countries


def _run_phase2(
    persistence: PgPersistence,
    dispatcher: Dispatcher,
    cache: NormalizationCache | None,
    job_id: str,
) -> None:
    # Phase 2 runs on a daemon thread, so a missing job or connection here
    # surfaces as an AttributeError deep in the first table rather than as
    # anything a caller can read. They are genuinely unexpected — the job
    # was claimed moments ago — so this is an assertion of an invariant,
    # not error handling for a case that happens.
    job = persistence.get_clone_job(job_id)
    if job is None:
        raise CloneJobNotFoundError(job_id)
    job.pop("error", None)  # a resumed FAILED job is no longer failing
    source_conn = _require_connection(persistence, job["source_connection_id"])
    # A job created before source_identity existed.
    job.setdefault(
        "source_identity",
        source_identity(source_conn, job["source_database"], job.get("source_schema")),
    )
    dest_conn = _require_connection(persistence, job["destination_connection_id"])
    _require_separate_copy(job, source_conn, dest_conn)
    source = build_source_connector(source_conn, job["source_database"], job.get("source_schema"))
    dest = build_destination_writer(dest_conn)
    # `cache` is deliberately NOT passed to the planner. The persistent
    # (DuckDB) tier stores one row per distinct value forever, which the
    # distinct-value architecture assumes is far smaller than the row count
    # (normexec/planner.py's spike: 100k rows / 500 distinct values).
    # Measured on real clone data (testzoominfo.Company, 1.27M rows):
    # website 96.4% unique, companyName 97.0%, companyPhone 79.8% — so the
    # cache stored ~1 entry per row, reached 3.87GB / 1.2M rows mid-run,
    # and bought back ~3% of dispatcher calls. Pure cost at this
    # cardinality. The planner already treats None as "no cache tiers"
    # (normexec/planner.py), and the per-chunk `set()` of distinct values
    # below still dedups within a chunk, which is where the cheap win is.
    # Low-cardinality columns are remembered across chunks in memory instead
    # (the planner's memo, bounded per column in `_normalize_distinct`): the
    # re-dispatch this used to cost showed up in OnTime's timings.
    planner = DistinctValuePlanner(dispatcher, None)
    pool = _make_pool(dispatcher.env_id)
    progress = job["progress"]
    tables_completed = set(progress["tables_completed"])
    adjudication = Adjudication(persistence, SCAFFOLD_PROFILE)

    try:
        if isinstance(source, ClickHouseConnector):
            # Before any row is read: OnTime's spool needed 169 MB on a 149 MB /tmp.
            source.check_spool_space([t for t in job["tables"] if t not in tables_completed])
        entity_countries = _entity_country_context(source, job, planner, persistence, job_id)
        lineage.complete_open_runs(persistence, job_id, tables_completed)
        for table in job["tables"]:
            if table in tables_completed:
                continue
            source_columns = source.get_columns(table)
            source_types = {c.name: c.native_type for c in source_columns}
            run = lineage.table_run(
                persistence,
                job=job,
                job_id=job_id,
                table=table,
                source_connection=source_conn,
                destination_connection=dest_conn,
                source_columns=[c.name for c in source_columns],
                source_types=source_types,
                destination_types=_destination_types(
                    source, table, job, dest_conn["engine"], source_types
                ),
                semantic_types={
                    c: FieldSemanticType(t)
                    for c, t in job["field_configs"].get(table, {}).items()
                    if t
                },
                registry=dispatcher.registry,
                profile=SCAFFOLD_PROFILE,
            )
            run.emit("START")
            try:
                _normalize_table(
                    table,
                    job=job,
                    job_id=job_id,
                    source=source,
                    dest=dest,
                    source_engine=source_conn["engine"],
                    persistence=persistence,
                    planner=planner,
                    pool=pool,
                    progress=progress,
                    entity_countries=entity_countries,
                    adjudication=adjudication,
                    source_types=source_types,
                )
            except Exception:
                run.fail()
                raise
            tables_completed.add(table)
            progress["tables_completed"] = sorted(tables_completed)
            job["progress"] = progress
            _save_progress(persistence, job_id, job)
            # After the checkpoint, not before: a resumed job skips a
            # completed table, so it can never announce it twice.
            # ponytail: a crash between the two leaves that run without a
            # COMPLETE; write both in one transaction if that ever matters.
            run.emit("COMPLETE")

        progress["current_table"] = None
        job["progress"] = progress
        job["status"] = CloneJobStatus.COMPLETED.value
        persistence.save_clone_job(job_id, job)
    except Exception as exc:
        job["status"] = CloneJobStatus.FAILED.value
        job["error"] = _job_error_text(exc)
        persistence.save_clone_job(job_id, job)
    finally:
        # Workers are real processes holding real memory — never leave
        # them alive past the job, on any exit path.
        if pool is not None:
            pool.shutdown(wait=False, cancel_futures=True)
        source.close()
        dest.close()
