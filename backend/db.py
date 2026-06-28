"""Database layer backed by Azure Managed PostgreSQL.

Uses ``asyncpg`` to maintain a connection pool, create the schema on startup,
and read/write users and analysis history. This covers step (4) of the request
flow (persisting analysis results).

Configuration (via environment / .env):
    DATABASE_URL  PostgreSQL connection string, e.g.
                  postgresql://user:pass@my-server.postgres.database.azure.com:5432/dbname
    DATABASE_SSL  "require" (default) or "disable". Azure Managed PostgreSQL
                  requires SSL; set to "disable" only for a local Postgres.

The module is tolerant of a missing ``DATABASE_URL``: in that case the database
features are simply disabled (``is_enabled()`` returns False) and the rest of
the API keeps working, so the server can still boot for local development.
"""

from __future__ import annotations

import json
import os
import ssl as ssl_module
from typing import Any

try:
    import asyncpg
except ImportError:  # pragma: no cover - surfaced clearly at call time.
    asyncpg = None  # type: ignore[assignment]


# Email used for the seeded placeholder account. A real auth flow (future work)
# would replace this with proper per-user accounts.
DEMO_USER_EMAIL = "demo@cost-detective.local"

# Module-level state for the shared pool and the resolved demo user id.
_pool: "asyncpg.Pool | None" = None
_default_user_id: int | None = None


_CREATE_USERS_TABLE = """
CREATE TABLE IF NOT EXISTS users (
    id            SERIAL PRIMARY KEY,
    email         TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""

_CREATE_ANALYSES_TABLE = """
CREATE TABLE IF NOT EXISTS analyses (
    id                SERIAL PRIMARY KEY,
    user_id           INTEGER REFERENCES users(id) ON DELETE CASCADE,
    resource_group    TEXT NOT NULL,
    resources_scanned INTEGER NOT NULL DEFAULT 0,
    issues_found      INTEGER NOT NULL DEFAULT 0,
    estimated_savings TEXT,
    analysis_result   JSONB,
    status            TEXT NOT NULL DEFAULT 'completed',
    created_at        TIMESTAMPTZ NOT NULL DEFAULT now()
);
"""


def is_enabled() -> bool:
    """Return True if the database pool is initialized and usable."""
    return _pool is not None


def _build_ssl(dsn: str) -> "ssl_module.SSLContext | bool":
    """Decide on the SSL configuration for the connection.

    Azure Managed PostgreSQL mandates SSL. We default to an encrypted
    connection but skip certificate verification to keep local/dev setups
    frictionless. Set DATABASE_SSL=disable (or sslmode=disable in the DSN) to
    turn SSL off entirely for a plain local Postgres.
    """
    mode = os.getenv("DATABASE_SSL", "require").strip().lower()
    if mode == "disable" or "sslmode=disable" in dsn:
        return False

    context = ssl_module.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl_module.CERT_NONE
    return context


async def init_db() -> None:
    """Create the connection pool and ensure the schema + demo user exist.

    Safe to call when ``DATABASE_URL`` is unset: the database is left disabled
    and the function returns without raising.
    """
    global _pool, _default_user_id

    dsn = os.getenv("DATABASE_URL")
    if not dsn:
        print("[db] DATABASE_URL not set - database features are disabled.")
        return

    if asyncpg is None:
        print("[db] 'asyncpg' is not installed - database features are disabled.")
        return

    try:
        _pool = await asyncpg.create_pool(
            dsn=dsn,
            ssl=_build_ssl(dsn),
            min_size=1,
            max_size=10,
            command_timeout=60,
        )
    except Exception as exc:  # noqa: BLE001 - log and degrade gracefully.
        print(f"[db] Failed to connect to PostgreSQL: {exc}")
        _pool = None
        return

    async with _pool.acquire() as conn:
        await conn.execute(_CREATE_USERS_TABLE)
        await conn.execute(_CREATE_ANALYSES_TABLE)

    _default_user_id = await _ensure_demo_user()
    print("[db] PostgreSQL connected and schema ready.")


async def close_db() -> None:
    """Close the connection pool, if open."""
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


async def _ensure_demo_user() -> int | None:
    """Create the placeholder demo user if needed and return its id."""
    if _pool is None:
        return None

    async with _pool.acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (email, password_hash)
            VALUES ($1, $2)
            ON CONFLICT (email) DO NOTHING
            """,
            DEMO_USER_EMAIL,
            "!",  # unusable placeholder hash until real auth is added.
        )
        row = await conn.fetchrow(
            "SELECT id FROM users WHERE email = $1", DEMO_USER_EMAIL
        )
    return row["id"] if row else None


async def get_default_user_id() -> int | None:
    """Return the seeded demo user's id (fallback when no JWT is supplied)."""
    global _default_user_id
    if _default_user_id is None and is_enabled():
        _default_user_id = await _ensure_demo_user()
    return _default_user_id


async def create_user(email: str, password_hash: str) -> dict[str, Any]:
    """Insert a new user and return its id/email/created_at.

    Raises:
        ValueError: If a user with the same email already exists.
        RuntimeError: If the database is disabled.
    """
    if _pool is None:
        raise RuntimeError("Database is not configured.")

    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO users (email, password_hash)
            VALUES ($1, $2)
            ON CONFLICT (email) DO NOTHING
            RETURNING id, email, created_at
            """,
            email,
            password_hash,
        )

    if row is None:
        raise ValueError("A user with that email already exists.")
    return dict(row)


async def get_user_by_email(email: str) -> dict[str, Any] | None:
    """Return the user record (including password_hash) for ``email``."""
    if _pool is None:
        return None

    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            "SELECT id, email, password_hash, created_at FROM users WHERE email = $1",
            email,
        )
    return dict(row) if row else None


async def save_analysis(
    *,
    user_id: int | None,
    resource_group: str,
    resources_scanned: int,
    issues_found: int,
    estimated_savings: str,
    analysis_result: dict[str, Any],
    status: str = "completed",
) -> int | None:
    """Persist a completed analysis and return its new row id.

    Returns ``None`` when the database is disabled (the caller can still return
    the analysis to the client without history persistence).
    """
    if _pool is None:
        return None

    async with _pool.acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO analyses (
                user_id, resource_group, resources_scanned, issues_found,
                estimated_savings, analysis_result, status
            )
            VALUES ($1, $2, $3, $4, $5, $6::jsonb, $7)
            RETURNING id
            """,
            user_id,
            resource_group,
            resources_scanned,
            issues_found,
            estimated_savings,
            json.dumps(analysis_result),
            status,
        )
    return row["id"] if row else None


async def get_history(
    user_id: int | None, limit: int = 50
) -> list[dict[str, Any]]:
    """Return past analyses for the given user, newest first.

    When ``user_id`` is None, all analyses are returned (useful before auth is
    in place).
    """
    if _pool is None:
        return []

    async with _pool.acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, resource_group, resources_scanned, issues_found,
                   estimated_savings, analysis_result, status, created_at
            FROM analyses
            WHERE ($1::int IS NULL OR user_id = $1)
            ORDER BY created_at DESC
            LIMIT $2
            """,
            user_id,
            limit,
        )

    history: list[dict[str, Any]] = []
    for row in rows:
        record = dict(row)
        raw_result = record.get("analysis_result")
        if isinstance(raw_result, str):
            try:
                record["analysis_result"] = json.loads(raw_result)
            except json.JSONDecodeError:
                record["analysis_result"] = None
        history.append(record)
    return history
