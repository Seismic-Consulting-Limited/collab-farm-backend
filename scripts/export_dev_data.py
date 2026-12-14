"""
Export all CollabFarm dev/test database tables into:
  1. A single unified relational CSV file (`collabfarm_dev_data.csv`) containing
     every record across all tables with resolved foreign-key relationships
     (IDs + human-readable names/codes) and full JSON attributes.
  2. A combined JSON file (`collabfarm_dev_data.json`).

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
import shutil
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

UNIFIED_CSV_COLUMNS = [
    "entity_type",
    "entity_id",
    "reference",
    "title_or_name",
    "status",
    "amount",
    "category_or_type",
    "description",
    "user_id",
    "user_email",
    "user_name",
    "user_role",
    "cooperative_id",
    "cooperative_name",
    "cooperative_email",
    "investor_id",
    "investor_name",
    "investor_email",
    "farmer_id",
    "farmer_name",
    "farmer_nin",
    "package_id",
    "package_code",
    "package_title",
    "investment_id",
    "milestone_id",
    "tranche_number",
    "tranche_name",
    "disbursement_id",
    "wallet_id",
    "complaint_id",
    "created_at",
    "updated_at",
    "relationships_json",
    "attributes_json",
]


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


def _user_full_name(user: dict[str, Any] | None) -> str:
    if not user:
        return ""
    name = f"{user.get('first_name') or ''} {user.get('last_name') or ''}".strip()
    return name or (user.get("email") or "")


def build_unified_rows(
    exported_data: dict[str, list[dict[str, Any]]],
) -> list[dict[str, Any]]:
    """Flatten all tables into one relational dataset with resolved foreign keys."""
    users_by_id = {r["id"]: r for r in exported_data.get("users", []) if r.get("id")}
    coop_profiles_by_user = {
        r["user_id"]: r
        for r in exported_data.get("cooperative_profiles", [])
        if r.get("user_id")
    }
    farmers_by_id = {
        r["id"]: r for r in exported_data.get("farmers", []) if r.get("id")
    }
    packages_by_id = {
        r["id"]: r for r in exported_data.get("packages", []) if r.get("id")
    }
    investments_by_id = {
        r["id"]: r for r in exported_data.get("investments", []) if r.get("id")
    }
    milestones_by_id = {
        r["id"]: r
        for r in exported_data.get("disbursement_milestones", [])
        if r.get("id")
    }
    disbursements_by_id = {
        r["id"]: r for r in exported_data.get("disbursements", []) if r.get("id")
    }
    wallets_by_id = {
        r["id"]: r for r in exported_data.get("wallets", []) if r.get("id")
    }
    complaints_by_id = {
        r["id"]: r for r in exported_data.get("complaints", []) if r.get("id")
    }

    def coop_info(coop_id: str | None) -> tuple[str, str, str]:
        if not coop_id:
            return "", "", ""
        user = users_by_id.get(coop_id)
        prof = coop_profiles_by_user.get(coop_id)
        name = (prof or {}).get("cooperative_name") or _user_full_name(user)
        email = (user or {}).get("email") or ""
        return coop_id, name, email

    def user_info(uid: str | None) -> tuple[str, str, str, str]:
        if not uid:
            return "", "", "", ""
        user = users_by_id.get(uid)
        if not user:
            return uid, "", "", ""
        return (
            uid,
            user.get("email") or "",
            _user_full_name(user),
            str(user.get("role") or ""),
        )

    unified: list[dict[str, Any]] = []

    for table, rows in exported_data.items():
        for rec in rows:
            out: dict[str, Any] = {col: "" for col in UNIFIED_CSV_COLUMNS}
            out["entity_type"] = table
            out["entity_id"] = rec.get("id") or ""
            out["created_at"] = rec.get("created_at") or ""
            out["updated_at"] = rec.get("updated_at") or ""

            # Resolve common direct or indirect foreign keys
            raw_user_id = (
                rec.get("user_id")
                or rec.get("actor_id")
                or rec.get("submitted_by_id")
                or rec.get("recipient_id")
                or (rec.get("id") if table == "users" else None)
            )
            raw_wallet_id = rec.get("wallet_id") or (
                rec.get("id") if table == "wallets" else None
            )
            if raw_wallet_id and not raw_user_id:
                w = wallets_by_id.get(raw_wallet_id)
                if w:
                    raw_user_id = w.get("user_id")

            raw_complaint_id = rec.get("complaint_id") or (
                rec.get("id") if table == "complaints" else None
            )
            raw_disb_id = rec.get("disbursement_id") or (
                rec.get("id") if table == "disbursements" else None
            )
            raw_ms_id = rec.get("milestone_id") or (
                rec.get("id") if table == "disbursement_milestones" else None
            )
            raw_inv_id = rec.get("investment_id") or (
                rec.get("id") if table == "investments" else None
            )
            raw_farmer_id = rec.get("farmer_id") or (
                rec.get("id") if table == "farmers" else None
            )
            raw_pkg_id = rec.get("package_id") or (
                rec.get("id") if table == "packages" else None
            )
            raw_coop_id = rec.get("cooperative_id")
            raw_investor_id = rec.get("investor_id")

            # Follow indirect relationships so every row is richly linked
            if raw_disb_id and raw_disb_id in disbursements_by_id:
                d = disbursements_by_id[raw_disb_id]
                raw_pkg_id = raw_pkg_id or d.get("package_id")
                raw_farmer_id = raw_farmer_id or d.get("farmer_id")
                raw_coop_id = raw_coop_id or d.get("cooperative_id")
                raw_ms_id = raw_ms_id or d.get("milestone_id")
            if raw_ms_id and raw_ms_id in milestones_by_id:
                ms = milestones_by_id[raw_ms_id]
                raw_pkg_id = raw_pkg_id or ms.get("package_id")
                raw_coop_id = raw_coop_id or ms.get("cooperative_id")
            if raw_inv_id and raw_inv_id in investments_by_id:
                inv = investments_by_id[raw_inv_id]
                raw_pkg_id = raw_pkg_id or inv.get("package_id")
                raw_investor_id = raw_investor_id or inv.get("investor_id")
            if raw_complaint_id and raw_complaint_id in complaints_by_id:
                cmp = complaints_by_id[raw_complaint_id]
                raw_pkg_id = raw_pkg_id or cmp.get("package_id")
                raw_user_id = raw_user_id or cmp.get("submitted_by_id")
            if raw_farmer_id and raw_farmer_id in farmers_by_id:
                raw_coop_id = raw_coop_id or farmers_by_id[raw_farmer_id].get(
                    "cooperative_id"
                )
            if raw_pkg_id and raw_pkg_id in packages_by_id:
                raw_coop_id = raw_coop_id or packages_by_id[raw_pkg_id].get(
                    "cooperative_id"
                )
            if table == "users" and str(rec.get("role") or "").upper() == "COOPERATIVE":
                raw_coop_id = rec.get("id")
            if table == "users" and str(rec.get("role") or "").upper() == "INVESTOR":
                raw_investor_id = rec.get("id")
            if table == "cooperative_profiles":
                raw_coop_id = rec.get("user_id")
            if table in ("individual_profiles", "group_profiles"):
                raw_investor_id = rec.get("user_id")

            # Populate resolved relationship columns
            uid, uemail, uname, urole = user_info(raw_user_id)
            out["user_id"] = uid
            out["user_email"] = uemail
            out["user_name"] = uname
            out["user_role"] = urole

            cid, cname, cemail = coop_info(raw_coop_id)
            out["cooperative_id"] = cid
            out["cooperative_name"] = cname
            out["cooperative_email"] = cemail

            iid, iemail, iname, _ = user_info(raw_investor_id)
            out["investor_id"] = iid
            out["investor_name"] = iname
            out["investor_email"] = iemail

            if raw_farmer_id:
                f = farmers_by_id.get(raw_farmer_id) or {}
                out["farmer_id"] = raw_farmer_id
                out["farmer_name"] = f.get("full_name") or ""
                out["farmer_nin"] = f.get("nin") or ""

            if raw_pkg_id:
                p = packages_by_id.get(raw_pkg_id) or {}
                out["package_id"] = raw_pkg_id
                out["package_code"] = p.get("package_code") or ""
                out["package_title"] = p.get("title") or ""

            out["investment_id"] = raw_inv_id or ""
            out["milestone_id"] = raw_ms_id or ""
            out["disbursement_id"] = raw_disb_id or ""
            out["wallet_id"] = raw_wallet_id or ""
            out["complaint_id"] = raw_complaint_id or ""

            # Tranche metadata (from row itself or linked milestone/disbursement)
            tranche_num = rec.get("tranche_number")
            tranche_name = rec.get("tranche_name")
            if tranche_num is None and raw_disb_id in disbursements_by_id:
                tranche_num = disbursements_by_id[raw_disb_id].get("tranche_number")
                tranche_name = tranche_name or disbursements_by_id[raw_disb_id].get(
                    "tranche_name"
                )
            if tranche_num is None and raw_ms_id in milestones_by_id:
                tranche_num = milestones_by_id[raw_ms_id].get("tranche_number")
                tranche_name = tranche_name or milestones_by_id[raw_ms_id].get(
                    "tranche_name"
                )
            out["tranche_number"] = "" if tranche_num is None else tranche_num
            out["tranche_name"] = tranche_name or ""

            # Populate generic summary columns for quick filtering in Excel/pandas
            out["reference"] = (
                rec.get("reference")
                or rec.get("transaction_reference")
                or rec.get("package_code")
                or rec.get("loan_code")
                or rec.get("registration_number")
                or rec.get("nin")
                or ""
            )
            out["title_or_name"] = (
                rec.get("title")
                or rec.get("subject")
                or rec.get("action")
                or rec.get("cooperative_name")
                or rec.get("company_name")
                or rec.get("full_name")
                or rec.get("name")
                or (_user_full_name(rec) if table == "users" else "")
                or ""
            )
            out["status"] = (
                rec.get("status")
                or rec.get("verification_status")
                or rec.get("review_status")
                or ""
            )
            amount_val = (
                rec.get("amount")
                if rec.get("amount") is not None
                else rec.get("fund_amount")
                if rec.get("fund_amount") is not None
                else rec.get("allocated_amount")
                if rec.get("allocated_amount") is not None
                else rec.get("tranche_amount")
                if rec.get("tranche_amount") is not None
                else rec.get("amount_settled")
                if rec.get("amount_settled") is not None
                else rec.get("available_balance")
            )
            out["amount"] = "" if amount_val is None else amount_val
            out["category_or_type"] = (
                rec.get("category")
                or rec.get("farming_category")
                or rec.get("type")
                or rec.get("package_type")
                or rec.get("role")
                or ""
            )
            out["description"] = (
                rec.get("description")
                or rec.get("short_description")
                or rec.get("notes")
                or rec.get("message")
                or rec.get("agreement_summary")
                or ""
            )

            # Build explicit structured relationships_json
            rels: dict[str, Any] = {}
            if out["user_id"]:
                rels["user"] = {
                    "id": out["user_id"],
                    "email": out["user_email"],
                    "name": out["user_name"],
                    "role": out["user_role"],
                }
            if out["cooperative_id"]:
                rels["cooperative"] = {
                    "id": out["cooperative_id"],
                    "name": out["cooperative_name"],
                    "email": out["cooperative_email"],
                }
            if out["investor_id"]:
                rels["investor"] = {
                    "id": out["investor_id"],
                    "name": out["investor_name"],
                    "email": out["investor_email"],
                }
            if out["farmer_id"]:
                rels["farmer"] = {
                    "id": out["farmer_id"],
                    "name": out["farmer_name"],
                    "nin": out["farmer_nin"],
                }
            if out["package_id"]:
                rels["package"] = {
                    "id": out["package_id"],
                    "code": out["package_code"],
                    "title": out["package_title"],
                }
            if out["investment_id"]:
                inv_obj = investments_by_id.get(out["investment_id"]) or {}
                rels["investment"] = {
                    "id": out["investment_id"],
                    "reference": inv_obj.get("transaction_reference") or "",
                    "amount": inv_obj.get("amount"),
                }
            if out["milestone_id"]:
                rels["milestone"] = {
                    "id": out["milestone_id"],
                    "tranche_number": out["tranche_number"],
                    "tranche_name": out["tranche_name"],
                }
            if out["disbursement_id"]:
                d_obj = disbursements_by_id.get(out["disbursement_id"]) or {}
                rels["disbursement"] = {
                    "id": out["disbursement_id"],
                    "reference": d_obj.get("transaction_reference") or "",
                    "amount": d_obj.get("amount"),
                }
            if out["wallet_id"]:
                rels["wallet"] = {"id": out["wallet_id"]}
            if out["complaint_id"]:
                c_obj = complaints_by_id.get(out["complaint_id"]) or {}
                rels["complaint"] = {
                    "id": out["complaint_id"],
                    "reference": c_obj.get("reference") or "",
                }

            out["relationships_json"] = json.dumps(rels, ensure_ascii=False)
            out["attributes_json"] = json.dumps(rec, ensure_ascii=False)
            unified.append(out)

    return unified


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
        # Remove legacy per-table csv folder if present so only one CSV exists
        legacy_csv_dir = output_dir / "csv"
        if legacy_csv_dir.exists() and legacy_csv_dir.is_dir():
            shutil.rmtree(legacy_csv_dir)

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
                    if isinstance(raw_val, str) and raw_val.startswith(("{", "[")):
                        try:
                            raw_val = json.loads(raw_val)
                        except json.JSONDecodeError:
                            pass
                    row_dict[c] = serialize_value(raw_val)
                serialized_rows.append(row_dict)

            exported_data[table] = serialized_rows
            row_counts[table] = len(serialized_rows)

        # 1. Write single unified relational CSV
        unified_rows = build_unified_rows(exported_data)
        csv_path = output_dir / "collabfarm_dev_data.csv"
        with csv_path.open("w", newline="", encoding="utf-8") as f:
            writer = csv.DictWriter(f, fieldnames=UNIFIED_CSV_COLUMNS)
            writer.writeheader()
            writer.writerows(unified_rows)

        # 2. Write combined JSON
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

        print("Export complete!")
        print(f"  Single CSV: {csv_path.resolve()} ({len(unified_rows)} total rows)")
        print(f"  JSON:       {json_path.resolve()}")
        print("Row counts by entity_type:")
        for table, count in row_counts.items():
            if count > 0:
                print(f"  - {table}: {count}")
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Export CollabFarm dev database into a single relational CSV and JSON."
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("EXPORT_DATABASE_URL"),
        help="Target PostgreSQL URL (or set EXPORT_DATABASE_URL env var).",
    )
    parser.add_argument(
        "--output-dir",
        default="exports/dev_data",
        help="Directory to write collabfarm_dev_data.csv and collabfarm_dev_data.json",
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
