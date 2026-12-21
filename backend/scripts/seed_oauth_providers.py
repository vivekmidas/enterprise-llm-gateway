"""
Idempotent migration + seed for system-level OAuth providers (`google`, `microsoft`, `yahoo`).

1. Adds missing nullable columns to `oauth_providers` and `credentials` if absent.
2. Seeds `DEFAULT_MAIL_OAUTH_PROVIDERS` rows into `oauth_providers` (without overwriting existing client_id/client_secret).

Usage:
  cd backend
  .venv/bin/python scripts/seed_oauth_providers.py
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from sqlalchemy import select, text  # noqa: E402

from app.api.admin.oauth import DEFAULT_MAIL_OAUTH_PROVIDERS  # noqa: E402
from app.core.database import AsyncSessionLocal  # noqa: E402
from app.models.db_models import OAuthProviderDB  # noqa: E402


async def _ensure_column(db, table: str, column: str, ddl: str) -> bool:
    cols = (await db.execute(text(f"SHOW COLUMNS FROM {table}"))).fetchall()
    existing = {row[0] for row in cols}
    if column in existing:
        return False
    await db.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}"))
    return True


async def seed() -> dict:
    added_cols = []
    seeded = []
    async with AsyncSessionLocal() as db:
        for table, col, ddl in [
            ("oauth_providers", "client_id", "VARCHAR(500) NULL"),
            ("oauth_providers", "client_secret", "TEXT NULL"),
            ("oauth_providers", "is_enabled", "BOOLEAN NOT NULL DEFAULT TRUE"),
            ("credentials", "provider_name", "VARCHAR(100) NULL"),
            ("credentials", "customer_id", "VARCHAR(36) NULL"),
        ]:
            if await _ensure_column(db, table, col, ddl):
                added_cols.append(f"{table}.{col}")

        for preset in DEFAULT_MAIL_OAUTH_PROVIDERS:
            existing = (
                await db.execute(select(OAuthProviderDB).where(OAuthProviderDB.name == preset["name"]))
            ).scalar_one_or_none()
            if not existing:
                db.add(OAuthProviderDB(**preset, is_enabled=True))
                seeded.append(preset["name"])
            else:
                if existing.is_enabled is None:
                    existing.is_enabled = True

        await db.commit()

    return {"added_columns": added_cols, "seeded_providers": seeded}


if __name__ == "__main__":
    print(json.dumps(asyncio.run(seed()), indent=2))
