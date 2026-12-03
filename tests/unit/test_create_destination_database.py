"""ADR-017 decision #6, amendment 2026-11-26 (owner: "5. b"): a job created
with `create_destination_database: true` may CREATE its missing destination
database at verify time; the default stays false and keeps the manual path.

Negative on old code: `database_exists() == False` raised unconditionally
(no flag, no create path), and the request field did not exist.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from cryptography.fernet import Fernet
from normapi.pg_persistence import PgPersistence
from normapi.schemas import CloneJobCreateRequest
from normio.connector import ColumnInfo

from normapi import clone_executor


class _Source:
    def list_tables(self) -> list[str]:
        return ["t"]

    def get_primary_key(self, table: str) -> list[str]:
        return []

    def get_columns(self, table: str) -> list[Any]:
        return [ColumnInfo(name="c", native_type="text")]

    def close(self) -> None:
        pass


class _Dest:
    """The destination server: the database is missing until created."""

    def __init__(self) -> None:
        self.created: list[str] = []

    def database_exists(self, database: str) -> bool:
        return database in self.created

    def create_database(self, database: str) -> None:
        self.created.append(database)

    def close(self) -> None:
        pass


_PLAN_KEYS = {
    "typed_columns": {},
    "currency_columns": {},
    "code_columns": {},
    "bounds_columns": {},
    "region_columns": {},
    "key_normalized_columns": {},
}


@pytest.fixture
def env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[PgPersistence, _Dest]:
    monkeypatch.setenv("NORM_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(clone_executor, "build_source_connector", lambda *a: _Source())
    monkeypatch.setattr(clone_executor, "plan_one_table", lambda *a, **k: dict(_PLAN_KEYS))
    monkeypatch.setattr(clone_executor, "_create_or_reuse_destination_table", lambda *a, **k: None)
    dest = _Dest()
    monkeypatch.setattr(clone_executor, "build_destination_writer", lambda conn: dest)
    store = PgPersistence(f"sqlite:///{tmp_path}/m.db")
    store.ensure_schema()
    store.save_connection("src", engine="postgres", host="h", port=1, username="u", password="p")
    return store, dest


def _create(store: PgPersistence, **extra: Any) -> dict[str, Any]:
    request = CloneJobCreateRequest(
        source_connection_id="src",
        source_database="db",
        destination_connection_id="src",
        destination_database="out",
        field_configs={},
        **extra,
    ).model_dump(mode="json")
    return clone_executor.create_clone_job(store, request=request, registry=None)


def test_the_request_default_is_off() -> None:
    assert CloneJobCreateRequest.model_fields["create_destination_database"].default is False


def test_the_flag_is_recorded_on_the_job(env: tuple[PgPersistence, _Dest]) -> None:
    store, _dest = env
    assert _create(store)["create_destination_database"] is False
    assert _create(store, create_destination_database=True)["create_destination_database"] is True


def test_verify_still_refuses_a_missing_database_by_default(
    env: tuple[PgPersistence, _Dest],
) -> None:
    store, dest = env
    job = _create(store)
    with pytest.raises(clone_executor.CloneJobStateError) as exc:
        clone_executor.verify_and_create_schema(store, job["job_id"])
    assert dest.created == []
    # The error now also names the new way out, so the operator is not stuck.
    assert "create_destination_database: true" in str(exc.value)


def test_opted_in_verify_creates_the_database_and_continues(
    env: tuple[PgPersistence, _Dest],
) -> None:
    store, dest = env
    job = _create(store, create_destination_database=True)
    done = clone_executor.verify_and_create_schema(store, job["job_id"])
    assert dest.created == ["out"]
    assert done["status"] == "SCHEMA_READY"
