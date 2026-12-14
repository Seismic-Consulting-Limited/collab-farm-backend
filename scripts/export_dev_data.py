"""
Export all CollabFarm dev/test database tables to a combined JSON file and
per-table CSV files for AI/analytics handoff.

Sensitive authentication columns (hashed_password, email_otp,
email_otp_expires_at) and internal migration tables (alembic_version,
oauth_account) are automatically excluded.

Usage:
    $env:EXPORT_DATABASE_URL="postgresql://..."
    python scripts/export_dev_data.py --output-dir exports/dev_data
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import json
import os
import sys
from datetime import date, datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
from uuid import UUID

import asyncpg

EXCLUDED_TABLES = {"alembic_version", "oauth_account"}
EXCLUDED_COLUMNS_BY_TABLE = {
    "users": {"hashed_password", "email_otp", "email_otp_expires_at"},
}


def normalize_asyncpg_url(raw_url: str) -> str:
    """Normalize a Postgres URL for asyncpg.connect()."""
    url = raw_url.strip().strip("'\"")
    if url.startswith("postgresql+asyncpg://"):
        url = "postgresql://" + url[len("postgresql+asyncpg://") :]
    elif url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://") :]

    parts = urlsplit(url)
    cleaned_query: list[tuple[str, str]] = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if k.lower() == "channel_binding":
            continue
        if k.lower() == "sslmode":
            cleaned_query.append(("ssl", v))
        else:
            cleaned_query.append((k, v))

    return urlunsplit(
        (parts.scheme, parts.netloc, parts.path, urlencode(cleaned_query), parts.fragment)
    )


def serialize_value(val: Any) -> Any:
    """Convert Postgres/Python types to JSON-serializable primitives."""
    if val is None:
        return None
    if isinstance(val, UUID):
        return str(val)
    if isinstance(val, Decimal):
        return float(val)
    if isinstance(val, (datetime, date)):
        return val.isoformat()
    if isinstance(val, (dict, list)):
        return val
    return val


def csv_value(val: Any) -> str:
    """Format a serialized value for CSV output."""
    if val is None:
        return ""
    if isinstance(val, (dict, list)):
        return json.dumps(val, ensure_ascii=False)
    return str(val)


async def export_database(database_url: str, output_dir: Path) -> None:
    conn = await asyncpg.connect(normalize_asyncpg_url(database_url))
    try:
        table_rows = await conn.fetch(
            """
            SELECT table_name
            FROM information_schema.tables
            WHERE table_schema = 'public'
              AND table_type = 'BASE TABLE'
            ORDER BY table_name
            """
        )
        tables = [
            r["table_name"]
            for r in table_rows
            if r["table_name"] not in EXCLUDED_TABLES
        ]

        output_dir.mkdir(parents=True, exist_ok=True)
        csv_dir = output_dir / "csv"
        csv_dir.mkdir(parents=True, exist_ok=True)

        exported_data: dict[str, list[dict[str, Any]]] = {}
        row_counts: dict[str, int] = {}

        for table in tables:
            excluded_cols = EXCLUDED_COLUMNS_BY_TABLE.get(table, set())
            col_rows = await conn.fetch(
                """
                SELECT column_name
                FROM information_schema.columns
                WHERE table_schema = 'public' AND table_name = $1
                ORDER BY ordinal_position
                """,
                table,
            )
            columns = [
                r["column_name"]
                for r in col_rows
                if r["column_name"] not in excluded_cols
            ]
            if not columns:
                continue

            col_sql = ", ".join(f'"{c}"' for c in columns)
            records = await conn.fetch(f'SELECT {col_sql} FROM "{table}"')

            serialized_rows: list[dict[str, Any]] = []
            for rec in records:
                row_dict = {}
                for c in columns:
                    raw_val = rec[c]
                    # asyncpg returns json/jsonb as str unless codec registered
                    if isinstance(raw_val, str) and raw_val.startswith(("{", "[")):
                        try:
                            raw_val = json.loads(raw_val)
                        except json.JSONDecodeError:
                            pass
                    row_dict[c] = serialize_value(raw_val)
                serialized_rows.append(row_dict)

            exported_data[table] = serialized_rows
            row_counts[table] = len(serialized_rows)

            csv_path = csv_dir / f"{table}.csv"
            with csv_path.open("w", newline="", encoding="utf-8") as f:
                writer = csv.writer(f)
                writer.writerow(columns)
                for row in serialized_rows:
                    writer.writerow([csv_value(row[c]) for c in columns])

        combined_payload = {
            "exported_at": datetime.now(timezone.utc).isoformat(),
            "excluded_tables": sorted(EXCLUDED_TABLES),
            "excluded_columns": {
                t: sorted(cols) for t, cols in EXCLUDED_COLUMNS_BY_TABLE.items()
            },
            "row_counts": row_counts,
            "data": exported_data,
        }

        json_path = output_dir / "collabfarm_dev_data.json"
        with json_path.open("w", encoding="utf-8") as f:
            json.dump(combined_payload, f, indent=2, ensure_ascii=False)

        print(f"Export complete!")
        print(f"  JSON: {json_path.resolve()}")
        print(f"  CSVs: {csv_dir.resolve()} ({len(exported_data)} files)")
        print("Row counts:")
        for table, count in row_counts.items():
            print(f"  - {table}: {count}")
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export CollabFarm dev database tables to JSON and CSV."
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("EXPORT_DATABASE_URL"),
        help="Target PostgreSQL URL (or set EXPORT_DATABASE_URL env var).",
    )
    parser.add_argument(
        "--output-dir",
        default="exports/dev_data",
        help="Directory to write collabfarm_dev_data.json and csv/*.csv",
    )
    args = parser.parse_args()

    if not args.database_url:
        print(
            "Error: Provide --database-url or set EXPORT_DATABASE_URL.",
            file=sys.stderr,
        )
        sys.exit(1)

    asyncio.run(export_database(args.database_url, Path(args.output_dir)))


if __name__ == "__main__":
    main()
