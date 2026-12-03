# D (owner 2026-12-03): a new clone reuses the types a human already chose
# for the SAME source — keyed on server+database (the ADR-018 identity), not
# the connection id, so re-adding a connection loses nothing. Explicit
# request values still win; a prior job's OWN inferences are never treated
# as human decisions.
from __future__ import annotations

import uuid
from pathlib import Path
from typing import Any, ClassVar

import pyarrow as pa
import pytest
from cryptography.fernet import Fernet
from normapi.clone_executor import _decided_by, create_clone_job
from normapi.pg_persistence import PgPersistence
from normapi.schemas import CloneJobCreateRequest
from normio.connector import ColumnInfo

from normapi import clone_executor


class _Src:
    columns: ClassVar[dict[str, list[str]]] = {"a": ["x"], "b": ["y"], "c": ["z"]}

    def list_tables(self) -> list[str]:
        return ["t"]

    def get_primary_key(self, table: str) -> list[str]:
        return []

    def get_columns(self, table: str) -> list[ColumnInfo]:
        return [ColumnInfo(name=n, native_type="text") for n in self.columns]

    def read_table(self, table: str, *, columns: list[str], batch_size: int = 200) -> Any:
        yield pa.RecordBatch.from_arrays(
            [pa.array(self.columns[c]) for c in columns], names=list(columns)
        )

    def close(self) -> None:
        pass


@pytest.fixture
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> PgPersistence:
    monkeypatch.setenv("NORM_SECRET_KEY", Fernet.generate_key().decode())
    monkeypatch.setattr(clone_executor, "build_source_connector", lambda *a: _Src())
    store = PgPersistence(f"sqlite:///{tmp_path}/m.db")
    store.ensure_schema()
    store.save_connection("src1", engine="postgres", host="h", port=1, username="u", password="p")
    # The same server re-added under a NEW id: same engine/host/port.
    store.save_connection("src2", engine="postgres", host="h", port=1, username="u", password="p")
    # A different server.
    store.save_connection(
        "other", engine="postgres", host="other-host", port=1, username="u", password="p"
    )
    return store


def _create(
    store: PgPersistence, *, conn: str = "src1", db: str = "db", **extra: Any
) -> dict[str, Any]:
    request = CloneJobCreateRequest(
        source_connection_id=conn,
        source_database=db,
        destination_connection_id="src1",
        destination_database=f"out_{uuid.uuid4().hex[:6]}",
        **extra,
    ).model_dump(mode="json")
    # registry=None: detection off, inheritance untouched by it either way.
    return create_clone_job(store, request=request, registry=None)


def _seed_job(
    store: PgPersistence, *, identity_extra: str = "db", configs: dict, inferred: dict, created: str
) -> str:
    job_id = f"seed-{uuid.uuid4().hex[:8]}"
    # create_clone_job INSERTs; save_clone_job only UPDATES.
    store.create_clone_job(
        job_id,
        {
            "status": "COMPLETED",
            "source_identity": f"postgres://h:1/{identity_extra}",
            "created_at": created,
            "tables": ["t"],
            "field_configs": configs,
            "inferred_field_configs": inferred,
        },
    )
    return job_id


class TestInheritance:
    def test_a_second_job_on_the_same_source_reuses_the_human_types(
        self, store: PgPersistence
    ) -> None:
        first = _create(store, field_configs={"t": {"a": "PHONE"}})
        second = _create(store)
        assert second["field_configs"]["t"]["a"] == "PHONE"
        entry = second["inherited_field_configs"]["t"]["a"]
        assert entry["semantic_type"] == "PHONE" and entry["from_job"] == first["job_id"]

    def test_re_adding_the_connection_under_a_new_id_keeps_the_choices(
        self, store: PgPersistence
    ) -> None:
        _create(store, field_configs={"t": {"a": "COUNTRY"}})
        again = _create(store, conn="src2")
        assert again["field_configs"]["t"]["a"] == "COUNTRY"
        assert again["source_connection_id"] == "src2"

    def test_a_different_database_on_the_same_server_inherits_nothing(
        self, store: PgPersistence
    ) -> None:
        _create(store, field_configs={"t": {"a": "PHONE"}})
        other = _create(store, db="other_db")
        assert other["field_configs"] == {}

    def test_the_requests_own_value_beats_the_inherited_one(self, store: PgPersistence) -> None:
        _create(store, field_configs={"t": {"a": "PHONE"}})
        override = _create(store, field_configs={"t": {"a": "EMAIL"}})
        assert override["field_configs"]["t"]["a"] == "EMAIL"
        assert "a" not in override["inherited_field_configs"].get("t", {})

    def test_an_earlier_jobs_own_inference_is_never_inherited(self, store: PgPersistence) -> None:
        # A machine guess from yesterday must not masquerade as a human
        # decision today (the SIREN→PHONE class of accident).
        _seed_job(
            store,
            configs={"t": {"a": "PHONE", "b": "CURRENCY"}},
            inferred={"t": {"b": "CURRENCY"}},
            created="2026-12-01T00:00:00+00:00",
        )
        job = _create(store)
        assert job["field_configs"]["t"]["a"] == "PHONE"
        assert "b" not in job["field_configs"].get("t", {})

    def test_the_later_job_wins_per_column(self, store: PgPersistence) -> None:
        _seed_job(
            store, configs={"t": {"a": "PHONE"}}, inferred={}, created="2026-12-01T00:00:00+00:00"
        )
        newer = _seed_job(
            store, configs={"t": {"a": "EMAIL"}}, inferred={}, created="2026-12-02T00:00:00+00:00"
        )
        job = _create(store)
        assert job["field_configs"]["t"]["a"] == "EMAIL"
        assert job["inherited_field_configs"]["t"]["a"]["from_job"] == newer

    def test_a_different_server_inherits_nothing(self, store: PgPersistence) -> None:
        _create(store, field_configs={"t": {"a": "PHONE"}})
        elsewhere = _create(store, conn="other")
        assert elsewhere["field_configs"] == {}


class TestDecidedBy:
    def test_inherited_label_only_while_the_type_stands(self) -> None:
        inherited = {"a": {"semantic_type": "PHONE", "from_job": "j1"}}
        assert _decided_by("a", {"a": "PHONE"}, {}, inherited) == "INHERITED"
        # The reviewer overrode it: that decision is theirs again.
        assert _decided_by("a", {"a": "EMAIL"}, {}, inherited) == "EXPLICIT"
        # Inference never claims the inherited label.
        assert _decided_by("a", {"a": "PHONE"}, {"a": "PHONE"}, inherited) == "INFERRED"
