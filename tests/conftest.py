import uuid
from datetime import date, datetime, timedelta, timezone
from typing import AsyncGenerator
from unittest.mock import AsyncMock, patch

import httpx
import pytest
import pytest_asyncio
from fastapi_users_db_sqlalchemy.generics import GUID
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

# Align fastapi-users GUID (hyphenated string) with SQLAlchemy Uuid/PG_UUID (32-char hex) on SQLite
_orig_guid_bind = GUID.process_bind_param


def _sqlite_hex_guid_bind(self, value, dialect):
    if dialect.name == "sqlite" and value is not None:
        if isinstance(value, uuid.UUID):
            return value.hex
        return uuid.UUID(str(value)).hex
    return _orig_guid_bind(self, value, dialect)


GUID.process_bind_param = _sqlite_hex_guid_bind

# Ensure all SQLAlchemy models are registered on Base.metadata
import app.models.complaint_model  # noqa: F401
import app.models.agreement_model  # noqa: F401
import app.models.audit_log_model  # noqa: F401
import app.models.cooperative_investment_model  # noqa: F401
import app.models.disbursement_model  # noqa: F401
import app.models.farmer_model  # noqa: F401
import app.models.notification_model  # noqa: F401
import app.models.package_model  # noqa: F401
import app.models.profile_model  # noqa: F401
import app.models.settlement_model  # noqa: F401
import app.models.user_model  # noqa: F401
import app.models.wallet_model  # noqa: F401

from app import app as app_module
from app.db import get_async_session
from app.models.base import Base
from app.models.farmer_model import Farmer, FarmerVerificationStatus, Gender
from app.models.package_model import PackageCategory, PackageType
from app.models.profile_model import CooperativeProfile
from app.models.user_model import User, UserRole, VerificationStatus
from app.routers import auth_route
from app.schemas.farmer_schema import FarmingCategory
from app.users import password_hash
from app.utils import emails


@pytest_asyncio.fixture()
async def db_session() -> AsyncGenerator[AsyncSession, None]:
    """Provide an isolated in-memory async SQLite database per test."""
    engine = create_async_engine(
        "sqlite+aiosqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.drop_all)
    await engine.dispose()


@pytest.fixture()
def sent_emails():
    return []


@pytest.fixture()
def paystack_payouts():
    return []


@pytest_asyncio.fixture()
async def async_client(
    db_session: AsyncSession, sent_emails: list, paystack_payouts: list
) -> AsyncGenerator[httpx.AsyncClient, None]:
    """FastAPI AsyncClient backed by the isolated in-memory DB with external I/O mocked."""
    session_factory = async_sessionmaker(
        db_session.bind, expire_on_commit=False
    )

    async def _override_get_async_session() -> AsyncGenerator[AsyncSession, None]:
        async with session_factory() as session:
            yield session

    async def _fake_send_brevo_email(
        email_to: str,
        subject: str,
        html_content: str,
        recipient_name: str | None = None,
        reply_to: str | None = None,
    ) -> None:
        sent_emails.append(
            {
                "to": email_to,
                "subject": subject,
                "html": html_content,
                "recipient_name": recipient_name,
                "reply_to": reply_to,
            }
        )

    async def _fake_upload_kyc(file, folder_path: str) -> dict:
        return {
            "secure_url": f"https://res.cloudinary.com/demo/raw/private/{folder_path}/{file.filename}",
            "public_id": f"{folder_path}/{uuid.uuid4().hex[:8]}",
        }

    async def _fake_resolve_account(account_number: str, bank_code: str) -> dict:
        return {
            "account_number": account_number,
            "account_name": f"VERIFIED ACCT {account_number}",
            "bank_code": bank_code,
        }

    async def _fake_create_recipient(name: str, account_number: str, bank_code: str) -> str:
        return f"RCP_{account_number}_{bank_code}"

    async def _fake_initiate_transfer(
        amount_kobo: int, recipient_code: str, reason: str = ""
    ) -> dict:
        code = f"TRF_{uuid.uuid4().hex[:10].upper()}"
        record = {
            "amount_kobo": amount_kobo,
            "recipient_code": recipient_code,
            "reason": reason,
            "transfer_code": code,
            "status": "success",
        }
        paystack_payouts.append(record)
        return record

    app_module.app.dependency_overrides[get_async_session] = _override_get_async_session
    prev_auth_limiter = auth_route.limiter.enabled
    prev_app_limiter = app_module.limiter.enabled
    auth_route.limiter.enabled = False
    app_module.limiter.enabled = False

    with (
        patch.object(emails, "_send_brevo_email", side_effect=_fake_send_brevo_email),
        patch(
            "app.services.profile_service.upload_kyc_document",
            side_effect=_fake_upload_kyc,
        ),
        patch(
            "app.services.disbursement_service.upload_kyc_document",
            side_effect=_fake_upload_kyc,
        ),
        patch(
            "app.utils.cloudinary.upload_kyc_document",
            side_effect=_fake_upload_kyc,
        ),
        patch(
            "app.utils.paystack.resolve_account_number",
            side_effect=_fake_resolve_account,
        ),
        patch(
            "app.utils.paystack.create_transfer_recipient",
            side_effect=_fake_create_recipient,
        ),
        patch(
            "app.utils.paystack.initiate_paystack_transfer",
            side_effect=_fake_initiate_transfer,
        ),
        patch(
            "app.services.wallet_service.resolve_account_number",
            side_effect=_fake_resolve_account,
        ),
        patch(
            "app.services.wallet_service.create_transfer_recipient",
            side_effect=_fake_create_recipient,
        ),
        patch(
            "app.services.wallet_service.initiate_paystack_transfer",
            side_effect=_fake_initiate_transfer,
        ),
    ):
        transport = httpx.ASGITransport(app=app_module.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test"
        ) as client:
            yield client

    app_module.app.dependency_overrides.clear()
    auth_route.limiter.enabled = prev_auth_limiter
    app_module.limiter.enabled = prev_app_limiter


async def create_user_in_db(
    session: AsyncSession,
    *,
    email: str,
    password: str = "StrongPass123!",
    role: UserRole,
    first_name: str = "Test",
    last_name: str = "User",
    verification_status: VerificationStatus = VerificationStatus.APPROVED,
    is_verified: bool = True,
) -> User:
    user = User(
        email=email,
        hashed_password=password_hash.hash(password),
        role=role,
        first_name=first_name,
        last_name=last_name,
        phone_number="08012345678",
        is_active=True,
        is_superuser=(role == UserRole.ADMIN),
        is_verified=is_verified,
        verification_status=verification_status,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user


async def create_cooperative_profile_in_db(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    cooperative_name: str = "Kano Agro Growers Coop",
    account_number: str = "0123456789",
    bank_name: str = "Access Bank",
    account_name: str = "Kano Agro Growers Coop Ltd",
) -> CooperativeProfile:
    profile = CooperativeProfile(
        user_id=user_id,
        cooperative_name=cooperative_name,
        year_established=2018,
        registration_number=f"COOP-{uuid.uuid4().hex[:6].upper()}",
        phone_number="08033334444",
        address="22 Zaria Road, Kano",
        lga="Tarauni",
        state="Kano",
        registration_certificate_file="https://res.cloudinary.com/demo/cert.pdf",
        proof_of_address_file="https://res.cloudinary.com/demo/poa.pdf",
        account_number=account_number,
        bank_name=bank_name,
        account_name=account_name,
    )
    session.add(profile)
    await session.commit()
    await session.refresh(profile)
    return profile


async def login_headers(
    client: httpx.AsyncClient, email: str, password: str = "StrongPass123!"
) -> dict[str, str]:
    res = await client.post(
        "/auth/login",
        data={"username": email, "password": password},
    )
    assert res.status_code == 200, res.text
    token = res.json()["access_token"]
    return {"Authorization": f"Bearer {token}"}


async def create_farmer_in_db(
    session: AsyncSession,
    *,
    cooperative_id: uuid.UUID,
    full_name: str = "Musa Ibrahim",
    nin: str = "12345678901",
) -> Farmer:
    farmer = Farmer(
        cooperative_id=cooperative_id,
        full_name=full_name,
        first_name=full_name.split()[0],
        last_name=full_name.split()[-1],
        date_of_birth=date(1990, 6, 15),
        email=f"{uuid.uuid4().hex[:6]}@farmer.com",
        nin=nin,
        phone_number="08098765432",
        account_number="0123456789",
        account_name=full_name,
        bank_name="GTBank",
        gender=Gender.MALE,
        farming_category=FarmingCategory.CROP_FARMING,
        years_of_experience=5,
        terms_accepted=True,
        verification_status=FarmerVerificationStatus.APPROVED,
    )
    session.add(farmer)
    await session.commit()
    await session.refresh(farmer)
    return farmer


def build_package_payload(farmer_id: uuid.UUID, **overrides) -> dict:
    today = datetime.now(timezone.utc).date()
    funding_closes = today + timedelta(days=30)
    start_dt = today + timedelta(days=40)
    end_dt = today + timedelta(days=220)
    payload = {
        "title": "Kaduna Ginger Cycle 2026",
        "package_type": PackageType.STARTER.value,
        "category": PackageCategory.CROP_FARMING.value,
        "fund_amount": 500000.0,
        "start_date": start_dt.isoformat(),
        "end_date": end_dt.isoformat(),
        "funding_closes_on": funding_closes.isoformat(),
        "minimum_funding_target": 250000.0,
        "maximum_investment": 500000.0,
        "minimum_investment": 100000.0,
        "expected_output": "15 tons of fresh ginger",
        "expected_return_min": 14.0,
        "expected_return_max": 20.0,
        "farming_cycle": "Rainy Season 2026",
        "short_description": "Structured input package for vetted Kaduna ginger farmers.",
        "tenure_months": 6,
        "expected_roi": 18.0,
        "cooperative_share": 3.0,
        "whats_included": [
            {"item": "Improved Ginger Seedlings", "amount": 300000.0},
            {"item": "Organic Fertilizer", "amount": 200000.0},
        ],
        "farmers": [
            {"farmer_id": str(farmer_id), "allocated_amount": 500000.0},
        ],
    }
    payload.update(overrides)
    return payload
