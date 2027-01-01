from types import SimpleNamespace
from uuid import UUID

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from app import schema_retriever
from app.auth import get_current_user
from app.main import app

USER = "user-a"
CONNECTION = UUID("aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa")
OTHER_CONNECTION = UUID("bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb")
TABLE_PARENT = "10000000-0000-4000-8000-000000000001"
TABLE_CHILD = "10000000-0000-4000-8000-000000000002"


def _tables():
    return [
        {"id": TABLE_PARENT, "user_id": USER, "connection_id": str(CONNECTION), "table_name": "account", "schema_name": "sales", "description": None},
        {"id": TABLE_CHILD, "user_id": USER, "connection_id": str(CONNECTION), "table_name": "entry", "schema_name": "sales", "description": "rows"},
        {"id": "10000000-0000-4000-8000-000000000003", "user_id": USER, "connection_id": str(OTHER_CONNECTION), "table_name": "account", "schema_name": "archive", "description": None},
        {"id": "10000000-0000-4000-8000-000000000004", "user_id": "user-b", "connection_id": str(CONNECTION), "table_name": "account", "schema_name": "private", "description": None},
    ]


def _columns():
    return [
        {"id": "20000000-0000-4000-8000-000000000001", "table_id": TABLE_PARENT, "column_name": "tenant_id", "data_type": "integer", "description": None, "is_nullable": False, "is_primary_key": True, "ordinal_position": 1, "primary_key_position": 2, "primary_key_name": "account_pk"},
        {"id": "20000000-0000-4000-8000-000000000002", "table_id": TABLE_PARENT, "column_name": "account_id", "data_type": "integer", "description": None, "is_nullable": False, "is_primary_key": True, "ordinal_position": 2, "primary_key_position": 1, "primary_key_name": "account_pk"},
        {"id": "20000000-0000-4000-8000-000000000003", "table_id": TABLE_CHILD, "column_name": "tenant_id", "data_type": "integer", "description": None, "is_nullable": False, "is_primary_key": False, "ordinal_position": 1, "primary_key_position": None, "primary_key_name": None},
        {"id": "20000000-0000-4000-8000-000000000004", "table_id": TABLE_CHILD, "column_name": "account_id", "data_type": "integer", "description": None, "is_nullable": False, "is_primary_key": False, "ordinal_position": 2, "primary_key_position": None, "primary_key_name": None},
    ]


def _relationships():
    return [
        {"id": "30000000-0000-4000-8000-000000000001", "source_table_id": TABLE_CHILD, "source_column": "account_id", "target_table_id": TABLE_PARENT, "target_column": "account_id", "constraint_name": "entry_account_fk", "on_delete": "CASCADE", "ordinal_position": 2},
        {"id": "30000000-0000-4000-8000-000000000002", "source_table_id": TABLE_CHILD, "source_column": "tenant_id", "target_table_id": TABLE_PARENT, "target_column": "tenant_id", "constraint_name": "entry_account_fk", "on_delete": "CASCADE", "ordinal_position": 1},
    ]


class FakeQuery:
    def __init__(self, client, table):
        self.client, self.name = client, table
        self.filters = []
        self.offset = 0
        self.end = 499

    def select(self, _columns, **_kwargs):
        return self

    def eq(self, key, value):
        self.filters.append(("eq", key, value))
        return self

    def in_(self, key, values):
        self.filters.append(("in", key, set(values)))
        return self

    def order(self, *_args, **_kwargs):
        return self

    def range(self, start, end):
        self.offset, self.end = start, end
        return self

    def execute(self):
        self.client.calls.append((self.name, tuple(self.filters), self.offset, self.end))
        if self.client.fail:
            raise RuntimeError("private response detail")
        rows = list(self.client.rows[self.name])
        for kind, key, value in self.filters:
            if kind == "eq":
                rows = [row for row in rows if row.get(key) == value]
            else:
                rows = [row for row in rows if row.get(key) in value]
        return SimpleNamespace(data=rows[self.offset : self.end + 1], count=len(rows))


class FakeClient:
    def __init__(self, fail=False):
        self.rows = {"schema_tables": _tables(), "schema_columns": _columns(), "schema_relationships": _relationships()}
        self.fail = fail
        self.calls = []
        self.postgrest = SimpleNamespace(aclose=lambda: self.calls.append(("closed_postgrest",)))
        self.auth = SimpleNamespace(close=lambda: self.calls.append(("closed_auth",)))

    def table(self, name):
        return FakeQuery(self, name)


def test_retrieval_scopes_user_and_connection_preserves_metadata_and_paginates(monkeypatch):
    monkeypatch.setattr(schema_retriever, "PAGE_SIZE", 1)
    client = FakeClient()
    response = schema_retriever.retrieve_schema_metadata(client, USER, CONNECTION)

    assert [table.table_name for table in response.tables] == ["account", "entry"]
    assert response.tables[0].schema_name == "sales"
    assert response.tables[0].primary_key_name == "account_pk"
    assert response.tables[0].primary_key_columns == ["account_id", "tenant_id"]
    assert len(response.relationships) == 2
    table_query_filters = [call[1] for call in client.calls if call[0] == "schema_tables"]
    assert all(("eq", "user_id", USER) in filters for filters in table_query_filters)
    assert all(("eq", "connection_id", str(CONNECTION)) in filters for filters in table_query_filters)
    assert any(call[2] == 1 for call in client.calls if call[0] == "schema_tables")
    assert not any(row.table_name == "account" and row.schema_name == "archive" for row in response.tables)


def test_empty_connection_index_returns_empty_metadata():
    client = FakeClient()
    client.rows = {name: [] for name in client.rows}
    response = schema_retriever.retrieve_schema_metadata(client, USER, CONNECTION)
    assert response.tables == []
    assert response.relationships == []
    assert len(client.calls) == 1


def test_retrieval_rejects_cross_connection_relationship_endpoint():
    client = FakeClient()
    client.rows["schema_relationships"][0]["target_table_id"] = "10000000-0000-4000-8000-000000000004"
    with pytest.raises(schema_retriever.SchemaMetadataError, match="endpoint"):
        schema_retriever.retrieve_schema_metadata(client, USER, CONNECTION)


def test_retrieval_rejects_missing_composite_primary_key_order():
    client = FakeClient()
    for column in client.rows["schema_columns"][:2]:
        column["primary_key_position"] = None
    with pytest.raises(schema_retriever.SchemaMetadataError, match="ordering"):
        schema_retriever.retrieve_schema_metadata(client, USER, CONNECTION)


def test_supabase_failure_is_sanitized_and_clients_are_closed(monkeypatch):
    client = FakeClient(fail=True)
    monkeypatch.setattr(schema_retriever, "create_request_scoped_supabase_client", lambda _token: client)
    with pytest.raises(HTTPException) as error:
        schema_retriever.retrieve_user_schema_index(USER, "secret-jwt", CONNECTION)
    assert error.value.status_code == 502
    assert "private response detail" not in str(error.value)
    assert ("closed_postgrest",) in client.calls
    assert ("closed_auth",) in client.calls


def test_retrieval_endpoint_uses_verified_user_and_requires_auth(monkeypatch):
    app.dependency_overrides[get_current_user] = lambda: {"sub": USER}
    client = FakeClient()
    monkeypatch.setattr(schema_retriever, "create_request_scoped_supabase_client", lambda token: client)
    try:
        with TestClient(app) as http:
            unauthorized = http.get(f"/api/connections/schema/index/{CONNECTION}")
            response = http.get(
                f"/api/connections/schema/index/{CONNECTION}",
                headers={"Authorization": "Bearer verified-jwt"},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert unauthorized.status_code == 401
    assert response.status_code == 200, response.text
    assert response.json()["connection_id"] == str(CONNECTION)
    assert response.json()["tables"][0]["id"] == TABLE_PARENT


def test_invalid_connection_id_is_rejected_by_api():
    app.dependency_overrides[get_current_user] = lambda: {"sub": USER}
    try:
        with TestClient(app) as http:
            response = http.get(
                "/api/connections/schema/index/not-a-uuid",
                headers={"Authorization": "Bearer verified-jwt"},
            )
    finally:
        app.dependency_overrides.pop(get_current_user, None)
    assert response.status_code == 422
