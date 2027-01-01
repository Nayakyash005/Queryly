"""Retrieve persisted schema metadata using the caller's Supabase identity."""

import logging
from typing import Any, Callable
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials

from app.auth import (
    bearer_scheme,
    create_request_scoped_supabase_client,
    get_current_user,
)
from app.models import (
    PersistedSchemaColumn,
    PersistedSchemaRelationship,
    PersistedSchemaResponse,
    PersistedSchemaTable,
)

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/connections", tags=["connections"])
PAGE_SIZE = 500
ID_BATCH_SIZE = 400


class SchemaMetadataError(ValueError):
    """Persisted metadata is incomplete or internally inconsistent."""


def _fetch_all_pages(query_factory: Callable[[], Any], page_size: int | None = None) -> list[dict[str, Any]]:
    """Read every PostgREST page; never interpret a full page as the end."""
    if page_size is None:
        page_size = PAGE_SIZE
    if page_size < 1:
        raise ValueError("page_size must be positive")
    rows: list[dict[str, Any]] = []
    offset = 0
    total_count: int | None = None
    seen_ids: set[str] = set()
    while True:
        response = query_factory().range(offset, offset + page_size - 1).execute()
        page = getattr(response, "data", None)
        count = getattr(response, "count", None)
        if not isinstance(page, list) or any(not isinstance(row, dict) for row in page):
            raise SchemaMetadataError("Supabase returned an invalid metadata page.")
        if len(page) > page_size:
            raise SchemaMetadataError("Supabase returned an oversized metadata page.")
        if type(count) is not int or count < 0:
            # A short page alone cannot prove completeness because a project's
            # PostgREST max_rows setting may be below the requested range size.
            raise SchemaMetadataError("Supabase did not provide a reliable metadata count for pagination.")
        if total_count is None:
            total_count = count
        elif total_count != count:
            raise SchemaMetadataError("Schema metadata changed while it was being paginated.")
        for row in page:
            row_id = row.get("id")
            if row_id is not None and str(row_id) in seen_ids:
                raise SchemaMetadataError("Supabase returned overlapping metadata pages.")
            if row_id is not None:
                seen_ids.add(str(row_id))
        rows.extend(page)
        offset += len(page)
        if offset == total_count:
            return rows
        if offset > total_count:
            raise SchemaMetadataError("Supabase returned more metadata rows than its exact count.")
        if not page:
            raise SchemaMetadataError("Supabase pagination ended before all metadata rows were returned.")


def _chunks(items: list[str], size: int = ID_BATCH_SIZE) -> list[list[str]]:
    return [items[index : index + size] for index in range(0, len(items), size)]


def retrieve_schema_metadata(
    client: Any,
    user_id: str,
    connection_id: UUID,
) -> PersistedSchemaResponse:
    """Load one user's indexed schema without contacting the source database.

    Child records are fetched in bounded batches rather than one request per
    table. PostgREST pagination is explicit for every table and child query.
    """
    table_columns = "id,user_id,connection_id,table_name,schema_name,description"
    column_columns = (
        "id,table_id,column_name,data_type,description,is_nullable,is_primary_key,"
        "ordinal_position,primary_key_position,primary_key_name"
    )
    relationship_columns = (
        "id,source_table_id,source_column,target_table_id,target_column,"
        "constraint_name,on_delete,ordinal_position"
    )

    tables_raw = _fetch_all_pages(
        lambda: client.table("schema_tables")
        .select(table_columns, count="exact")
        .eq("user_id", user_id)
        .eq("connection_id", str(connection_id))
        .order("id")
    )
    table_ids = [str(row["id"]) for row in tables_raw]
    if len(table_ids) != len(set(table_ids)):
        raise SchemaMetadataError("Supabase returned duplicate table metadata IDs.")

    columns_raw: list[dict[str, Any]] = []
    relationships_raw: list[dict[str, Any]] = []
    for batch in _chunks(table_ids):
        columns_raw.extend(
            _fetch_all_pages(
                lambda batch=batch: client.table("schema_columns")
                .select(column_columns, count="exact")
                .in_("table_id", batch)
                .order("ordinal_position")
                .order("id")
            )
        )
        # Source IDs scope the relationship rows. The target is validated below
        # against this same connection's table IDs, so cross-index edges fail.
        relationships_raw.extend(
            _fetch_all_pages(
                lambda batch=batch: client.table("schema_relationships")
                .select(relationship_columns, count="exact")
                .in_("source_table_id", batch)
                .order("source_table_id")
                .order("ordinal_position")
                .order("id")
            )
        )

    grouped_columns: dict[str, list[dict[str, Any]]] = {table_id: [] for table_id in table_ids}
    for row in columns_raw:
        table_id = str(row.get("table_id", ""))
        if table_id not in grouped_columns:
            raise SchemaMetadataError("A column references a table outside the requested connection.")
        grouped_columns[table_id].append(row)

    tables: list[PersistedSchemaTable] = []
    for row in tables_raw:
        table_id = str(row["id"])
        raw_columns = grouped_columns[table_id]
        raw_columns.sort(key=lambda column: (column.get("ordinal_position", 0), str(column.get("id", ""))))
        try:
            columns = [PersistedSchemaColumn.model_validate(column) for column in raw_columns]
        except Exception as exc:
            raise SchemaMetadataError("Supabase returned incomplete column metadata.") from exc

        pk_columns = [column for column in columns if column.is_primary_key]
        positions = [column.primary_key_position for column in pk_columns]
        if len(pk_columns) > 1:
            if any(position is None for position in positions):
                raise SchemaMetadataError("Composite primary-key ordering is missing from persisted metadata.")
            if sorted(positions) != list(range(1, len(pk_columns) + 1)):
                raise SchemaMetadataError("Composite primary-key positions are inconsistent.")
        if pk_columns:
            pk_columns.sort(
                key=lambda column: column.primary_key_position
                if column.primary_key_position is not None
                else 1
            )
        pk_names = {column.primary_key_name for column in pk_columns if column.primary_key_name}
        if len(pk_names) > 1:
            raise SchemaMetadataError("Primary-key constraint metadata is inconsistent.")

        tables.append(
            PersistedSchemaTable(
                id=table_id,
                table_name=row["table_name"],
                schema_name=row.get("schema_name"),
                description=row.get("description"),
                primary_key_name=next(iter(pk_names), None),
                primary_key_columns=[column.column_name for column in pk_columns],
                columns=columns,
            )
        )

    relationships: list[PersistedSchemaRelationship] = []
    known_ids = set(table_ids)
    for row in relationships_raw:
        source_id = str(row.get("source_table_id", ""))
        target_id = str(row.get("target_table_id", ""))
        if source_id not in known_ids or target_id not in known_ids:
            raise SchemaMetadataError("A relationship endpoint is outside the requested connection.")
        try:
            relationships.append(PersistedSchemaRelationship.model_validate(row))
        except Exception as exc:
            raise SchemaMetadataError("Supabase returned incomplete relationship metadata.") from exc

    return PersistedSchemaResponse(
        connection_id=str(connection_id),
        tables=tables,
        relationships=relationships,
    )


def _close_client(client: Any) -> None:
    try:
        client.postgrest.aclose()
    except Exception as exc:
        logger.warning("Supabase schema retrieval PostgREST cleanup failed (%s).", type(exc).__name__)
    try:
        client.auth.close()
    except Exception as exc:
        logger.warning("Supabase schema retrieval Auth cleanup failed (%s).", type(exc).__name__)


def retrieve_user_schema_index(
    user_id: str,
    access_token: str,
    connection_id: UUID,
) -> PersistedSchemaResponse:
    """Retrieve metadata under the verified user's JWT and existing RLS."""
    client = None
    try:
        client = create_request_scoped_supabase_client(access_token)
        return retrieve_schema_metadata(client, user_id, connection_id)
    except SchemaMetadataError as exc:
        logger.warning("Persisted schema metadata validation failed (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="The saved schema index is incomplete or inconsistent. Refresh the schema index and try again.",
        ) from None
    except Exception as exc:
        logger.warning("Persisted schema retrieval failed (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Could not retrieve the saved schema index. Please try again.",
        ) from None
    finally:
        if client is not None:
            _close_client(client)


@router.get("/schema/index/{connection_id}", response_model=PersistedSchemaResponse)
def get_schema_index(
    connection_id: UUID,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    claims: dict[str, Any] = Depends(get_current_user),
) -> PersistedSchemaResponse:
    """Return one authenticated user's persisted schema for one connection."""
    if credentials is None or credentials.scheme.lower() != "bearer":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    user_id = claims.get("sub")
    if not isinstance(user_id, str) or not user_id:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="A valid access token is required.",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return retrieve_user_schema_index(user_id, credentials.credentials, connection_id)
