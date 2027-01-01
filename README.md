# Queryly: AI-powered Text-to-SQL Agent

Queryly is a React + TypeScript (Vite) application with a FastAPI backend. Users authenticate with Supabase, connect a database, inspect its schema, ask questions in plain language, review SQL, and execute read-only queries. Supported database types are SQLite, PostgreSQL, and MySQL. Queryly does not persist database connection credentials.

## Project layout

```text
backend/app/                 FastAPI routes and modular database/agent services
backend/scripts/              Local development scripts
backend/data/sample.db        Seeded SQLite database for local testing
backend/tests/                Backend test suite
frontend/src/                 React pages, workspace, API client, Supabase client
frontend/vercel.json          SPA rewrite for direct routes and OAuth callback
.env.example                  Backend environment template
frontend/.env.example         Frontend Vite environment template
```

## Requirements

- Python 3.10 or newer
- Node.js 20.19+ or 22.12+
- A Supabase project for authentication
- A Groq API key and model for SQL generation, repair, and the full agent workflow

## Environment configuration

Copy the root `.env.example` to `.env`. Backend settings load that root file by an absolute path, so starting Uvicorn from `backend/` does not change which `.env` is read. Environment variables configured by a host such as Render take precedence in deployment.

Set these backend values:

| Variable | Purpose |
| --- | --- |
| `SUPABASE_URL` | Supabase project URL used to validate access tokens |
| `SUPABASE_ANON_KEY` | Supabase publishable key (legacy anon key is also accepted) for backend Auth verification |
| `SCHEMA_INDEX_HMAC_KEY` | Required for persistent schema indexing; use a random secret of at least 32 bytes and keep it stable across deployments |
| `GROQ_API_KEY` | Groq API key; required for SQL generation, repair, and Ask Queryly |
| `GROQ_MODEL` | Groq model identifier |
| `FRONTEND_ORIGIN` | Exact deployed frontend origin, for example `https://your-app.vercel.app` (no trailing slash) |
| `QUERY_TIMEOUT_SECONDS` | Optional query timeout; defaults to 5 seconds |
| `MAX_QUERY_ROWS` | Optional result limit; defaults to 500 rows |
| `SQLITE_ALLOWED_DIRECTORY` | Optional absolute directory for allowed SQLite files; defaults to `backend/data` |

`DATABASE_URL` is optional and is not used for user-supplied database connections. Queryly creates a temporary engine per operation and disposes it afterwards.

Generate the schema identity key once with `python -c "import secrets; print(secrets.token_hex(32))"`. Set the same value in local backend configuration and Render. Changing it later generates different connection IDs, so existing schema indexes will no longer be selected by reconnections.

Copy `frontend/.env.example` to `frontend/.env.local` and set:

| Variable | Purpose |
| --- | --- |
| `VITE_SUPABASE_URL` | Same Supabase project URL |
| `VITE_SUPABASE_PUBLISHABLE_KEY` | Supabase publishable key (legacy anon key is also accepted) |
| `VITE_API_BASE_URL` | Backend origin; defaults to `http://localhost:8000` locally |

Vite variables are visible in the browser bundle. Never put a Supabase secret/service-role key, Groq key, database password, or other private credential in a `VITE_*` variable.

## Supabase authentication setup

In Supabase **Authentication > URL Configuration**, set the local Site URL to `http://localhost:5173`. Add the following Redirect URLs:

- `http://localhost:5173/auth/callback`
- `http://localhost:5173/reset-password`
- The production frontend equivalents, such as `https://your-app.vercel.app/auth/callback` and `https://your-app.vercel.app/reset-password`
- If using `http://127.0.0.1:5173`, add its callback and reset URLs too

The app uses `/auth/callback` for OAuth and email confirmation and `/reset-password` for recovery. The callback handles the Supabase PKCE code and returns authenticated users to `/app`. Vercel's `frontend/vercel.json` rewrites direct route requests to the SPA entry point.

### Google OAuth

1. Create a **Web application** OAuth client in Google Cloud Console.
2. Add local and production frontend origins under **Authorized JavaScript origins**.
3. In Supabase **Authentication > Providers > Google**, enable Google and enter the Google client ID and client secret.
4. Copy Supabase's callback URI shown in the Google provider settings (typically `https://<project-ref>.supabase.co/auth/v1/callback`) into Google's **Authorized redirect URIs**.

The Google client secret remains in Supabase; it is not added to the frontend or this API. Enable email confirmation under Supabase's Email provider if required. Configure SMTP for production email delivery; Supabase's built-in mail service is intended for development and has delivery limits.

## Run locally

From the repository root, start the backend in one terminal:

```powershell
cd backend
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
uvicorn app.main:app --reload
```

On macOS/Linux, activate with `source .venv/bin/activate` instead. Then start the frontend in another terminal:

```powershell
cd frontend
Copy-Item .env.example .env.local
# Edit .env.local with your Supabase values
npm install
npm run dev
```

Open `http://localhost:5173`. The API health endpoint is `http://localhost:8000/health`; API documentation is at `http://localhost:8000/docs`.

For a Render deployment, configure the backend environment variables in the Render dashboard. Set `FRONTEND_ORIGIN` to the exact deployed Vercel origin without a trailing slash, and set the frontend's `VITE_API_BASE_URL` to the deployed API origin. CORS permits that configured origin plus local Vite origins. Redeploy the frontend after changing Vite environment variables.

## Database workflow

The authenticated workspace supports:

1. **Connect, inspect, and index**: tests the connection, then the protected `POST /api/connections/schema/index` endpoint inspects and transactionally refreshes schema tables, columns, primary keys, and foreign-key relationships in Supabase. The endpoint returns indexing counts; failures are reported instead of claiming success. The existing `POST /api/connections/schema` inspection endpoint remains available.
2. **Retrieve indexed schema**: `GET /api/connections/schema/index/{connection_id}` reads one user's saved tables, columns, keys, and relationships through that user's Supabase JWT and existing RLS policies. It does not reconnect to the external database. PostgREST responses are paginated, and an incomplete composite-key ordering or cross-connection relationship is reported as an error.
3. **Traverse and expand the in-memory schema graph**: `backend/app/schema_graph.py` builds table nodes keyed by metadata table ID and directed foreign-key edges from retrieved metadata. `get_neighbors()` returns neighbor nodes with each exact relationship; `find_shortest_path()` uses BFS in either direction and returns a deterministic shortest route plus a compact predecessor DAG containing all equal-length alternatives; `find_tables_within_depth()` returns minimum hop distances. `expand_selected_tables()` greedily connects selected tables in stable ID order using shortest paths, with per-path hop and total bridge-table limits. It preserves every selected table, reports graph-disconnected selections separately from selections blocked by limits, deduplicates used edges, and retains ambiguity through each path's predecessor DAG rather than enumerating every route. The expansion is a bounded heuristic and is not a globally optimal minimum connecting tree. Ordinary traversal is O(V + E) for its visited graph region; multi-selection expansion performs repeated shortest-path searches and is bounded by the selected-table count and configured limits. Edges with unnamed constraints remain available for structural traversal, but are marked as not proven to contain a complete SQL join condition. These are structural results only and do not prove a join is semantically right for a question.
4. **Generate SQL**: asks Groq for one schema-grounded query and explanation; this action does not execute it.
5. **Run query**: executes the SQL currently shown in the editor after backend validation. Repairable SQL errors can trigger up to three repair attempts when the question is available. Every repaired query is validated before it can run.
6. **Ask Queryly**: streams progress stages while the agent inspects the schema, drafts SQL, validates, executes, and repairs eligible SQL errors (up to three repair attempts).
7. **Export results**: after a successful query returns rows, **Download as Excel** exports the returned columns and rows to an `.xlsx` file. If the backend row limit truncated results, the export contains only the rows returned by the API.

Query execution is read-only and restricted to one `SELECT` statement. SQL is validated against the inspected schema before execution. Query timeouts and maximum returned rows are configurable as described above.

Schema index identity is an HMAC-derived UUID scoped to the authenticated user. It includes the normalized database dialect and identity coordinates (host, port, database, username; or the canonical SQLite path) and excludes the password. Password changes reuse the index. Changing host, port, database, username, or SQLite path creates a separate connection index; old indexes remain associated with the prior identity. The HMAC key must remain stable across backend instances. Supabase persistence uses the caller's verified JWT with the already-applied `public.refresh_schema_index(uuid, jsonb)` RPC and its user-scoped RLS policies. Queryly does not store the connection URL or database credentials.

The persisted relationship table stores one source/target column pair per row. Named composite constraints can be grouped by constraint name and ordinal position. If a source database reports an unnamed composite foreign key, the current persisted shape has no reliable constraint grouping ID; graph construction retains those rows as separate one-column edges instead of guessing which rows belong together. They may help structural expansion find connectivity, but must not be treated as complete join predicates.

### Supported connections and safeguards

- **SQLite**: in-memory mode is a temporary, empty connectivity check. It is disposed after the check and is not suitable for querying persistent sample data. File mode accepts only existing database files inside `SQLITE_ALLOWED_DIRECTORY` (default `backend/data`) and opens them read-only.
- **PostgreSQL**: SQLAlchemy `psycopg` driver, public host validation, DNS address pinning, TLS required, connection and statement timeouts.
- **MySQL**: SQLAlchemy `mysql+pymysql` driver, public host validation, DNS address pinning, TLS required, and connection/query timeouts.

PostgreSQL and MySQL connections reject loopback, private, local, and reserved IP addresses. The backend validates DNS results and pins the selected public address to reduce DNS-rebinding risk. When DNS has both IPv4 and IPv6 results, it prefers IPv4; IPv6-only hosts require a runtime that can reach IPv6. For example, a Supabase direct PostgreSQL endpoint is IPv6 by default; use Supabase's shared session pooler from IPv4-only hosting such as Render.

These checks are local-development safeguards, not a complete production network boundary. A deployed service should also use outbound firewall rules and an explicit database-host allowlist. Do not persist user credentials until a dedicated secret-storage design is in place.

### Seed the sample SQLite database

The seed script creates `backend/data/sample.db` with fictional customers, products, orders, and order items, plus primary keys, foreign keys, constraints, and indexes. It is safe to rerun and refreshes the deterministic sample records.

From the repository root:

```powershell
python backend/scripts/create_sample_db.py
```

In Queryly, choose SQLite > Existing file and enter `sample.db` (the file path is relative to the configured SQLite data directory). The sample file is for local development and is not a production data source.

## API overview

All endpoints below except `/health` require `Authorization: Bearer <Supabase access token>`:

| Method | Path | Purpose |
| --- | --- | --- |
| `GET` | `/health` | Liveness check |
| `GET` | `/api/auth/me` | Return basic information from the verified Supabase user claims |
| `POST` | `/api/connections/test` | Test a database connection with `SELECT 1` |
| `POST` | `/api/connections/schema` | Inspect the database schema |
| `POST` | `/api/connections/schema/index` | Inspect and transactionally refresh the authenticated user's persistent schema index |
| `GET` | `/api/connections/schema/index/{connection_id}` | Retrieve one authenticated user's persisted schema metadata without connecting to the source database |
| `POST` | `/api/query/generate` | Generate SQL only |
| `POST` | `/api/query/execute` | Validate and run a read-only query; can repair eligible SQL errors when a question is supplied |
| `POST` | `/api/query/execute/stream` | Stream Run Query validation, execution, and repair progress events |
| `POST` | `/api/query/agent` | Stream the full Ask Queryly workflow and final results |

## Tests and production build

Backend tests:

```powershell
cd backend
pip install -r requirements-dev.txt
python -m pytest
```

Frontend TypeScript check and production build:

```powershell
cd frontend
npm install
npm run build
```

## Security notes

- Supabase Auth manages passwords and users; Queryly does not store plaintext passwords or manually insert users.
- The frontend uses only a Supabase publishable/anon key. Never expose a service-role or secret key in frontend code or environment variables.
- FastAPI verifies bearer tokens with Supabase Auth before protected API operations. User IDs in request bodies are not used as proof of identity.
- Database connection URLs are treated as secrets, are not logged in full, are not persisted, and temporary SQLAlchemy engines are disposed after use.
- Keep `.env`, `frontend/.env`, and `frontend/.env.local` out of version control.
