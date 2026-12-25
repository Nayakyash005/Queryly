"""Persist inspected schema metadata through the authenticated Supabase RPC."""

import hashlib
import hmac
import ipaddress
import json
import logging
import os
from pathlib import Path
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.security import HTTPAuthorizationCredentials
from sqlalchemy.engine import make_url

from app.auth import (
    bearer_scheme,
    create_request_scoped_supabase_client,
    get_current_user,
)
from app.config import get_settings
from app.models import ConnectionTestRequest, SchemaIndexResponse
from app.schema_inspector import inspect_database_schema

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/connections", tags=["connections"])


def _connection_identity_payload(connection_url: str, user_id: str) -> bytes:
    """Normalize non-secret database coordinates into deterministic bytes."""
    parsed = make_url(connection_url.strip())
    dialect = parsed.get_backend_name().lower()
    if dialect == "postgres":
        dialect = "postgresql"
    identity: dict[str, Any] = {"user_id": user_id, "dialect": dialect}

    if dialect == "sqlite":
        database = parsed.database or ":memory:"
        if database != ":memory:":
            database = os.path.normcase(str(Path(database).expanduser().resolve()))
        identity["database"] = database
    else:
        host = (parsed.host or "").rstrip(".")
        try:
            host = ipaddress.ip_address(host).compressed
        except ValueError:
            host = host.encode("idna").decode("ascii").lower()
        identity.update(
            {
                "host": host,
                "port": parsed.port or {"postgresql": 5432, "mysql": 3306}.get(dialect),
                "database": parsed.database or "",
                # SQLAlchemy URL parsing decodes the username. Passwords and
                # URL query parameters are deliberately excluded.
                "username": parsed.username or "",
            }
        )

    return json.dumps(
        identity,
        ensure_ascii=True,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def generate_connection_id(connection_url: str, user_id: str, hmac_key: str) -> UUID:
    """Return a stable per-user UUID; changing a password keeps the identity."""
    if len(hmac_key.encode("utf-8")) < 32:
        raise ValueError("SCHEMA_INDEX_HMAC_KEY must contain at least 32 bytes.")
    message = b"queryly-schema-connection-v1\0" + _connection_identity_payload(
        connection_url, user_id
    )
    digest = hmac.new(hmac_key.encode("utf-8"), message, hashlib.sha256).digest()
    return UUID(bytes=digest[:16])


def _validate_rpc_result(data: Any, connection_id: UUID) -> dict[str, int]:
    if not isinstance(data, dict) or data.get("success") is not True:
        raise ValueError("The schema refresh RPC returned an invalid result.")
    if data.get("connection_id") != str(connection_id):
        raise ValueError("The schema refresh RPC returned an unexpected connection identity.")

    count_fields = (
        "table_count",
        "column_count",
        "relationship_count",
        "deleted_table_count",
    )
    counts: dict[str, int] = {}
    for field in count_fields:
        value = data.get(field)
        if type(value) is not int or value < 0:
            raise ValueError("The schema refresh RPC returned incomplete counts.")
        counts[field] = value
    return counts


def index_database_schema(
    connection_url: str,
    user_id: str,
    access_token: str,
) -> SchemaIndexResponse:
    """Inspect the database and refresh its Supabase index in one RPC call."""
    settings = get_settings()
    if len(settings.schema_index_hmac_key.encode("utf-8")) < 32:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Schema indexing is not configured. Set a strong SCHEMA_INDEX_HMAC_KEY on the backend.",
        )
    if not settings.supabase_url or not settings.supabase_anon_key:
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Supabase schema persistence is not configured on this server.",
        )

    # This remains the single inspection implementation and applies the same
    # connection URL, DNS/IP, TLS, timeout, and SQLite restrictions as before.
    schema = inspect_database_schema(connection_url)
    try:
        connection_id = generate_connection_id(
            connection_url,
            user_id,
            settings.schema_index_hmac_key,
        )
    except (TypeError, ValueError, UnicodeError):
        logger.warning("Schema indexing could not derive a connection identity.")
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="Schema indexing could not derive a connection identity. Check backend configuration.",
        ) from None

    # The RPC expects `schema_name`, ordered columns, ordered PK columns, and
    # aligned ordered FK arrays. Pydantic preserves each inspector list order.
    rpc_schema = schema.model_dump(mode="json", by_alias=False)
    client = None
    try:
        client = create_request_scoped_supabase_client(access_token)
        response = client.rpc(
            "refresh_schema_index",
            {
                "p_connection_id": str(connection_id),
                "p_schema": rpc_schema,
            },
        ).execute()
        counts = _validate_rpc_result(getattr(response, "data", None), connection_id)
    except Exception as exc:
        # PostgREST/HTTP exceptions may contain request details; log only class.
        logger.warning("Supabase schema refresh failed (%s).", type(exc).__name__)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Schema indexing failed. The existing index was not confirmed as refreshed; please retry.",
        ) from None
    finally:
        if client is not None:
            try:
                client.postgrest.aclose()
            except Exception as exc:
                logger.warning("Supabase schema RPC client cleanup failed (%s).", type(exc).__name__)
            try:
                client.auth.close()
            except Exception as exc:
                logger.warning("Supabase Auth client cleanup failed (%s).", type(exc).__name__)

    return SchemaIndexResponse(
        success=True,
        connection_id=str(connection_id),
        **counts,
        database_schema=schema,
    )


@router.post("/schema/index", response_model=SchemaIndexResponse)
def refresh_schema_index(
    payload: ConnectionTestRequest,
    credentials: HTTPAuthorizationCredentials | None = Depends(bearer_scheme),
    claims: dict[str, Any] = Depends(get_current_user),
) -> SchemaIndexResponse:
    """Index schema metadata for the user authenticated by Supabase."""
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
    return index_database_schema(
        payload.connection_url.get_secret_value(),
        user_id,
        credentials.credentials,
    )
