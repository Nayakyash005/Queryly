from collections.abc import Generator
from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import auth, schema_indexer
from app.auth import get_current_user
from app.main import app
from app.models import (
    DatabaseSchemaResponse,
    SchemaColumn,
    SchemaForeignKey,
    SchemaPrimaryKey,
    SchemaRelationship,
    SchemaTable,
)

HMAC_KEY = "test-schema-index-hmac-key-with-32-bytes-minimum"


@pytest.fixture
def composite_schema() -> DatabaseSchemaResponse:
    return DatabaseSchemaResponse(
        tables=[
            SchemaTable(
                name="parent",
                schema_name="sales",
                columns=[
                    SchemaColumn(name="tenant_id", data_type="INTEGER", nullable=False, primary_key=True),
                    SchemaColumn(name="record_id", data_type="INTEGER", nullable=False, primary_key=True),
                ],
                primary_key=SchemaPrimaryKey(
                    name="parent_pkey",
                    # Deliberately differs from physical column order.
                    columns=["record_id", "tenant_id"],
                ),
                foreign_keys=[],
                relationships=[],
            ),
            SchemaTable(
                name="child",
                schema_name="sales",
                columns=[
                    SchemaColumn(name="tenant_ref", data_type="INTEGER", nullable=False, primary_key=False),
                    SchemaColumn(name="record_ref", data_type="INTEGER", nullable=False, primary_key=False),
                ],
                primary_key=SchemaPrimaryKey(name=None, columns=[]),
                foreign_keys=[
                    SchemaForeignKey(
                        name="child_parent_fk",
                        columns=["tenant_ref", "record_ref"],
                        referred_schema="sales",
                        referred_table="parent",
                        referred_columns=["tenant_id", "record_id"],
                        on_delete="CASCADE",
                    )
                ],
                relationships=[
                    SchemaRelationship(
                        from_columns=["tenant_ref", "record_ref"],
                        to_schema="sales",
                        to_table="parent",
                        to_columns=["tenant_id", "record_id"],
                    )
                ],
            ),
        ]
    )


class FakeRpcCall:
    def __init__(self, result: dict, calls: list) -> None:
        self.result = result
        self.calls = calls

    def execute(self):
        self.calls.append("execute")
        return SimpleNamespace(data=self.result)


class FakeSupabaseClient:
    def __init__(self, result: dict, calls: list) -> None:
        self.result = result
        self.calls = calls
        self.postgrest = SimpleNamespace(aclose=lambda: calls.append("postgrest_closed"))
        self.auth = SimpleNamespace(close=lambda: calls.append("auth_closed"))

    def rpc(self, name: str, params: dict) -> FakeRpcCall:
        self.calls.append((name, params))
        return FakeRpcCall(self.result, self.calls)


def _settings(**overrides):
    values = {
        "schema_index_hmac_key": HMAC_KEY,
        "supabase_url": "https://queryly-test.supabase.co",
        "supabase_anon_key": "test-publishable-key",
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _rpc_result(connection_id: UUID, **overrides) -> dict:
    result = {
        "success": True,
        "connection_id": str(connection_id),
        "table_count": 2,
        "column_count": 4,
        "relationship_count": 2,
        "deleted_table_count": 0,
    }
    result.update(overrides)
    return result


def test_hmac_connection_id_is_stable_across_password_changes_and_normalizes_host() -> None:
    first = "postgresql+psycopg://alice:first-pass@DB.Example.COM:5432/warehouse?sslmode=require"
    reconnected = "postgresql+psycopg://alice:second-pass@db.example.com/warehouse?sslmode=verify-full"

    assert schema_indexer.generate_connection_id(first, "user-1", HMAC_KEY) == schema_indexer.generate_connection_id(
        reconnected, "user-1", HMAC_KEY
    )
    assert schema_indexer.generate_connection_id(
        "postgres://alice:other-pass@db.example.com/warehouse", "user-1", HMAC_KEY
    ) == schema_indexer.generate_connection_id(
        "postgresql://alice:pass@db.example.com:5432/warehouse", "user-1", HMAC_KEY
    )


def test_hmac_connection_id_separates_users_and_database_identities() -> None:
    base = "postgresql+psycopg://alice:secret@db.example.com:5432/warehouse"
    original = schema_indexer.generate_connection_id(base, "user-1", HMAC_KEY)

    assert schema_indexer.generate_connection_id(base, "user-2", HMAC_KEY) != original
    assert schema_indexer.generate_connection_id(
        "postgresql+psycopg://alice:secret@other.example.com:5432/warehouse", "user-1", HMAC_KEY
    ) != original
    assert schema_indexer.generate_connection_id(
        "postgresql+psycopg://alice:secret@db.example.com:5432/other_db", "user-1", HMAC_KEY
    ) != original
    assert schema_indexer.generate_connection_id(
        "postgresql+psycopg://another_user:secret@db.example.com:5432/warehouse", "user-1", HMAC_KEY
    ) != original
    assert schema_indexer.generate_connection_id(
        "postgresql+psycopg://alice:secret@db.example.com:5433/warehouse", "user-1", HMAC_KEY
    ) != original


def test_schema_rpc_payload_preserves_composite_key_and_foreign_key_order(
    composite_schema: DatabaseSchemaResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_id = "user-1"
    connection_url = "sqlite+pysqlite:///:memory:"
    connection_id = schema_indexer.generate_connection_id(connection_url, user_id, HMAC_KEY)
    calls: list = []
    client = FakeSupabaseClient(_rpc_result(connection_id), calls)
    monkeypatch.setattr(schema_indexer, "get_settings", lambda: _settings())
    monkeypatch.setattr(schema_indexer, "inspect_database_schema", lambda _url: composite_schema)
    monkeypatch.setattr(schema_indexer, "create_request_scoped_supabase_client", lambda token: client)

    result = schema_indexer.index_database_schema(connection_url, user_id, "verified-user-jwt")

    rpc_name, params = calls[0]
    payload = params["p_schema"]
    parent, child = payload["tables"]
    assert rpc_name == "refresh_schema_index"
    assert params["p_connection_id"] == str(connection_id)
    assert "schema_name" in parent and "schema" not in parent
    assert [column["name"] for column in parent["columns"]] == ["tenant_id", "record_id"]
    assert parent["primary_key"]["columns"] == ["record_id", "tenant_id"]
    assert child["foreign_keys"][0]["columns"] == ["tenant_ref", "record_ref"]
    assert child["foreign_keys"][0]["referred_columns"] == ["tenant_id", "record_id"]
    assert child["foreign_keys"][0]["on_delete"] == "CASCADE"
    assert result.success is True
    assert result.relationship_count == 2
    assert "postgrest_closed" in calls and "auth_closed" in calls


def test_reconnection_reuses_id_and_refreshes_again(
    composite_schema: DatabaseSchemaResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection_url = "mysql+pymysql://reporter:one-pass@mysql.example.com:3306/ledger"
    changed_password_url = "mysql+pymysql://reporter:new-pass@mysql.example.com:3306/ledger"
    connection_id = schema_indexer.generate_connection_id(connection_url, "user-1", HMAC_KEY)
    first_calls: list = []
    second_calls: list = []
    clients = iter(
        [
            FakeSupabaseClient(_rpc_result(connection_id), first_calls),
            FakeSupabaseClient(_rpc_result(connection_id), second_calls),
        ]
    )
    monkeypatch.setattr(schema_indexer, "get_settings", lambda: _settings())
    monkeypatch.setattr(schema_indexer, "inspect_database_schema", lambda _url: composite_schema)
    monkeypatch.setattr(schema_indexer, "create_request_scoped_supabase_client", lambda _token: next(clients))

    first = schema_indexer.index_database_schema(connection_url, "user-1", "jwt")
    second = schema_indexer.index_database_schema(changed_password_url, "user-1", "jwt")

    assert first.connection_id == second.connection_id
    assert first_calls[0][1]["p_connection_id"] == second_calls[0][1]["p_connection_id"]
    assert len([call for call in first_calls if call == "execute"]) == 1
    assert len([call for call in second_calls if call == "execute"]) == 1


def test_missing_hmac_configuration_fails_before_inspection(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(schema_indexer, "get_settings", lambda: _settings(schema_index_hmac_key="short"))
    monkeypatch.setattr(
        schema_indexer,
        "inspect_database_schema",
        lambda _url: pytest.fail("database inspection should not run without the HMAC key"),
    )

    with pytest.raises(HTTPException) as error:
        schema_indexer.index_database_schema("sqlite:///:memory:", "user-1", "jwt")

    assert error.value.status_code == 503


def test_failed_rpc_does_not_report_success_and_logs_only_exception_class(
    composite_schema: DatabaseSchemaResponse,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    connection_url = "sqlite+pysqlite:///:memory:"
    connection_id = schema_indexer.generate_connection_id(connection_url, "user-1", HMAC_KEY)
    calls: list = []

    class FailedRpcClient(FakeSupabaseClient):
        def rpc(self, name: str, params: dict):
            calls.append((name, params))
            raise RuntimeError("sensitive database or schema detail")

    monkeypatch.setattr(schema_indexer, "get_settings", lambda: _settings())
    monkeypatch.setattr(schema_indexer, "inspect_database_schema", lambda _url: composite_schema)
    monkeypatch.setattr(
        schema_indexer,
        "create_request_scoped_supabase_client",
        lambda _token: FailedRpcClient(_rpc_result(connection_id), calls),
    )

    with pytest.raises(HTTPException) as error:
        schema_indexer.index_database_schema(connection_url, "user-1", "jwt")

    assert error.value.status_code == 502
    assert "sensitive database" not in str(error.value)
    assert "RuntimeError" in caplog.text
    assert "sensitive database" not in caplog.text
    assert "postgrest_closed" in calls and "auth_closed" in calls


def test_request_scoped_supabase_client_forwards_user_jwt(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(auth, "get_settings", lambda: _settings())

    client = auth.create_request_scoped_supabase_client("verified-user-jwt")
    try:
        assert client.postgrest.headers["Authorization"] == "Bearer verified-user-jwt"
    finally:
        client.postgrest.aclose()
        client.auth.close()



def test_index_endpoint_requires_authentication() -> None:
    with TestClient(app) as client:
        response = client.post(
            "/api/connections/schema/index",
            json={"connection_url": "sqlite+pysqlite:///:memory:"},
        )
    assert response.status_code == 401


def test_index_endpoint_uses_verified_claims_and_reports_rpc_counts(
    composite_schema: DatabaseSchemaResponse,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    connection_url = "sqlite+pysqlite:///:memory:"
    connection_id = schema_indexer.generate_connection_id(connection_url, "verified-user", HMAC_KEY)
    calls: list = []
    client_stub = FakeSupabaseClient(_rpc_result(connection_id), calls)
    monkeypatch.setattr(schema_indexer, "get_settings", lambda: _settings())
    monkeypatch.setattr(schema_indexer, "inspect_database_schema", lambda _url: composite_schema)

    def request_client(token: str):
        calls.append(("verified_token", token))
        return client_stub

    monkeypatch.setattr(schema_indexer, "create_request_scoped_supabase_client", request_client)
    app.dependency_overrides[get_current_user] = lambda: {"sub": "verified-user"}
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/connections/schema/index",
                headers={"Authorization": "Bearer verified-user-jwt"},
                json={"connection_url": connection_url},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["success"] is True
    assert body["connection_id"] == str(connection_id)
    assert body["table_count"] == 2
    assert body["column_count"] == 4
    assert body["relationship_count"] == 2
    assert body["schema"]["tables"][0]["primary_key"]["columns"] == ["record_id", "tenant_id"]
    assert ("verified_token", "verified-user-jwt") in calls


def test_index_endpoint_rejects_body_user_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app.dependency_overrides[get_current_user] = lambda: {"sub": "verified-user"}
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/connections/schema/index",
                headers={"Authorization": "Bearer verified-user-jwt"},
                json={"connection_url": "sqlite+pysqlite:///:memory:", "user_id": "attacker"},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)

    assert response.status_code == 422
    assert "attacker" not in response.text
