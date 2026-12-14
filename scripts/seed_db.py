"""
Idempotent database seed script for CollabFarm testing / dev environments.

Usage:
    python scripts/seed_db.py --database-url "postgresql://..." --confirm
    # or set SEED_DATABASE_URL env var:
    SEED_DATABASE_URL="postgresql://..." python scripts/seed_db.py --confirm

Safety:
    - Never reads DATABASE_URL from .env automatically so production cannot be
      seeded by accident.
    - Requires --confirm to execute.
    - Safe to re-run multiple times (checks unique keys before inserting).
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

# Ensure project root is on sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from fastapi_users.password import PasswordHelper
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models.agreement_model import InvestmentAgreement
from app.models.audit_log_model import AuditLog
from app.models.complaint_model import (
    Complaint,
    ComplaintCategory,
    ComplaintStatus,
)
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.disbursement_model import (
    Disbursement,
    DisbursementMilestone,
    DisbursementStatus,
    MilestoneStatus,
)
from app.models.farmer_model import (
    Farm,
    Farmer,
    FarmerVerificationStatus,
    FarmStatus,
    Gender,
)
from app.models.package_model import (
    FarmerPackageStatus,
    Package,
    PackageCategory,
    PackageFarmer,
    PackageReviewStatus,
    PackageStatus,
    PackageType,
)
from app.models.profile_model import CooperativeProfile, IndividualProfile
from app.models.settlement_model import Settlement, SettlementStatus
from app.models.user_model import InvestorType, User, UserRole, VerificationStatus
from app.models.wallet_model import (
    Transaction,
    TransactionStatus,
    TransactionType,
    Wallet,
)
from app.schemas.farmer_schema import FarmingCategory
from app.services.admin_dashboard_service import AdminDashboardService

DEFAULT_TEST_PASSWORD = "TestPass123!"


def normalize_asyncpg_url(raw_url: str) -> str:
    """Convert a standard PostgreSQL URL to an asyncpg-compatible URL."""
    url = raw_url.strip().strip("'\"")
    if url.startswith("postgres://"):
        url = "postgresql+asyncpg://" + url[len("postgres://") :]
    elif url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://") :]

    parts = urlsplit(url)
    query_pairs = parse_qsl(parts.query, keep_blank_values=True)
    cleaned_query: list[tuple[str, str]] = []
    for k, v in query_pairs:
        if k.lower() == "channel_binding":
            continue
        if k.lower() == "sslmode":
            cleaned_query.append(("ssl", v))
        else:
            cleaned_query.append((k, v))

    return urlunsplit(
        (
            parts.scheme,
            parts.netloc,
            parts.path,
            urlencode(cleaned_query),
            parts.fragment,
        )
    )


async def get_or_create_user(
    session: AsyncSession,
    *,
    email: str,
    first_name: str,
    last_name: str,
    phone_number: str,
    role: UserRole,
    verification_status: VerificationStatus,
    hashed_password: str,
    investor_type: InvestorType | None = None,
    is_superuser: bool = False,
) -> User:
    result = await session.execute(select(User).where(User.email == email))
    user = result.unique().scalar_one_or_none()
    if user:
        return user

    user = User(
        email=email,
        hashed_password=hashed_password,
        first_name=first_name,
        last_name=last_name,
        phone_number=phone_number,
        role=role,
        investor_type=investor_type,
        verification_status=verification_status,
        is_active=True,
        is_verified=True,
        is_superuser=is_superuser,
    )
    session.add(user)
    await session.flush()
    return user


async def get_or_create_wallet(
    session: AsyncSession,
    *,
    user_id,
    available_balance: Decimal,
    locked_funds: Decimal = Decimal("0.00"),
    actively_distributed: Decimal = Decimal("0.00"),
) -> Wallet:
    result = await session.execute(select(Wallet).where(Wallet.user_id == user_id))
    wallet = result.scalar_one_or_none()
    if wallet:
        return wallet

    wallet = Wallet(
        user_id=user_id,
        available_balance=available_balance,
        locked_funds=locked_funds,
        actively_distributed=actively_distributed,
    )
    session.add(wallet)
    await session.flush()
    return wallet


async def get_or_create_transaction(
    session: AsyncSession,
    *,
    wallet_id,
    reference: str,
    amount: Decimal,
    description: str,
    tx_type: TransactionType,
    status: TransactionStatus = TransactionStatus.COMPLETED,
) -> Transaction:
    result = await session.execute(
        select(Transaction).where(Transaction.reference == reference)
    )
    tx = result.scalar_one_or_none()
    if tx:
        return tx

    tx = Transaction(
        wallet_id=wallet_id,
        reference=reference,
        amount=amount,
        description=description,
        type=tx_type,
        status=status,
    )
    session.add(tx)
    await session.flush()
    return tx


async def get_or_create_coop_profile(
    session: AsyncSession,
    *,
    user_id,
    cooperative_name: str,
    year_established: int,
    registration_number: str,
    phone_number: str,
    address: str,
    lga: str,
    state: str,
    account_number: str,
    bank_name: str,
    account_name: str,
) -> CooperativeProfile:
    result = await session.execute(
        select(CooperativeProfile).where(CooperativeProfile.user_id == user_id)
    )
    profile = result.scalar_one_or_none()
    if profile:
        return profile

    profile = CooperativeProfile(
        user_id=user_id,
        cooperative_name=cooperative_name,
        year_established=year_established,
        registration_number=registration_number,
        phone_number=phone_number,
        address=address,
        lga=lga,
        state=state,
        registration_certificate_file="https://cdn.collabfarm.dev/docs/cac-sample.pdf",
        proof_of_address_file="https://cdn.collabfarm.dev/docs/address-sample.pdf",
        account_number=account_number,
        bank_name=bank_name,
        account_name=account_name,
    )
    session.add(profile)
    await session.flush()
    return profile


async def get_or_create_individual_profile(
    session: AsyncSession,
    *,
    user_id,
    id_number: str,
    nationality: str,
    address: str,
) -> IndividualProfile:
    result = await session.execute(
        select(IndividualProfile).where(IndividualProfile.user_id == user_id)
    )
    profile = result.scalar_one_or_none()
    if profile:
        return profile

    profile = IndividualProfile(
        user_id=user_id,
        id_number=id_number,
        id_file="https://cdn.collabfarm.dev/docs/id-sample.pdf",
        nationality=nationality,
        address=address,
    )
    session.add(profile)
    await session.flush()
    return profile


async def get_or_create_farmer(
    session: AsyncSession,
    *,
    cooperative_id,
    first_name: str,
    last_name: str,
    nin: str,
    phone_number: str,
    gender: Gender,
    farming_category: FarmingCategory,
    verification_status: FarmerVerificationStatus,
    account_number: str,
    bank_name: str,
    farm_name: str,
    farm_location: str,
    farm_size_ha: float,
) -> Farmer:
    result = await session.execute(
        select(Farmer).where(
            Farmer.cooperative_id == cooperative_id,
            Farmer.nin == nin,
        )
    )
    farmer = result.scalar_one_or_none()
    if not farmer:
        full_name = f"{first_name} {last_name}"
        farmer = Farmer(
            cooperative_id=cooperative_id,
            full_name=full_name,
            first_name=first_name,
            last_name=last_name,
            date_of_birth=date(1988, 5, 14),
            email=f"{first_name.lower()}.{last_name.lower()}@farmers.collabfarm.dev",
            nin=nin,
            phone_number=phone_number,
            account_number=account_number,
            account_name=full_name,
            bank_name=bank_name,
            gender=gender,
            farming_category=farming_category,
            years_of_experience=7,
            terms_accepted=True,
            verification_status=verification_status,
        )
        session.add(farmer)
        await session.flush()

    farm_res = await session.execute(
        select(Farm).where(Farm.farmer_id == farmer.id, Farm.name == farm_name)
    )
    if not farm_res.scalar_one_or_none():
        session.add(
            Farm(
                farmer_id=farmer.id,
                name=farm_name,
                location=farm_location,
                size_in_hectares=farm_size_ha,
                farming_category=farming_category,
                status=FarmStatus.ACTIVE,
            )
        )
        await session.flush()

    return farmer


async def get_or_create_package(
    session: AsyncSession,
    *,
    package_code: str,
    cooperative_id,
    title: str,
    package_type: PackageType,
    category: PackageCategory,
    fund_amount: Decimal,
    expected_roi: float,
    cooperative_share: float,
    tenure_months: int,
    status: PackageStatus,
    review_status: PackageReviewStatus,
    short_description: str,
    farming_cycle: str,
    expected_output: str,
    farmer_allocations: list[tuple[Farmer, Decimal, FarmerPackageStatus, float]],
) -> Package:
    result = await session.execute(
        select(Package).where(Package.package_code == package_code)
    )
    pkg = result.scalar_one_or_none()
    today = date.today()
    if not pkg:
        pkg = Package(
            package_code=package_code,
            cooperative_id=cooperative_id,
            title=title,
            package_type=package_type,
            category=category,
            fund_amount=fund_amount,
            start_date=today - timedelta(days=30),
            end_date=today + timedelta(days=tenure_months * 30),
            funding_closes_on=today + timedelta(days=45),
            minimum_funding_target=fund_amount * Decimal("0.50"),
            maximum_investment=fund_amount,
            minimum_investment=Decimal("50000.00"),
            expected_output=expected_output,
            expected_return_min=max(expected_roi - 2.0, 5.0),
            expected_return_max=expected_roi + 2.0,
            tenure_months=tenure_months,
            expected_payback_date=today + timedelta(days=tenure_months * 30),
            expected_roi=expected_roi,
            farming_cycle=farming_cycle,
            short_description=short_description,
            cooperative_share=cooperative_share,
            status=status,
            review_status=review_status,
            whats_included=[
                "Certified seeds & farm inputs",
                "Agronomist field monitoring",
                "Crop insurance coverage",
                "Off-taker market linkage",
            ],
        )
        session.add(pkg)
        await session.flush()

    for farmer, alloc_amount, fp_status, progress in farmer_allocations:
        pf_res = await session.execute(
            select(PackageFarmer).where(
                PackageFarmer.package_id == pkg.id,
                PackageFarmer.farmer_id == farmer.id,
            )
        )
        if not pf_res.scalar_one_or_none():
            session.add(
                PackageFarmer(
                    package_id=pkg.id,
                    farmer_id=farmer.id,
                    allocated_amount=alloc_amount,
                    progress_percentage=progress,
                    tenure_months=tenure_months,
                    expected_roi=Decimal(str(expected_roi)),
                    status=fp_status,
                )
            )
    await session.flush()
    return pkg


async def get_or_create_investment_with_agreement(
    session: AsyncSession,
    *,
    investor_id,
    package_id,
    amount: float,
    expected_farmer_payout: float,
    transaction_reference: str,
    agreement_reference: str,
    status: InvestmentStatus = InvestmentStatus.ACTIVE,
) -> Investment:
    inv_res = await session.execute(
        select(Investment).where(
            Investment.transaction_reference == transaction_reference
        )
    )
    inv = inv_res.scalar_one_or_none()
    if not inv:
        inv = Investment(
            investor_id=investor_id,
            package_id=package_id,
            amount=amount,
            expected_farmer_payout=expected_farmer_payout,
            status=status,
            payment_method="wallet",
            transaction_reference=transaction_reference,
        )
        session.add(inv)
        await session.flush()

    agr_res = await session.execute(
        select(InvestmentAgreement).where(
            InvestmentAgreement.reference == agreement_reference
        )
    )
    if not agr_res.scalar_one_or_none():
        session.add(
            InvestmentAgreement(
                reference=agreement_reference,
                investor_id=investor_id,
                package_id=package_id,
                investment_id=inv.id,
                amount=amount,
                agreement_version="1.0",
                accepted_terms=True,
                accepted_risk_disclosure=True,
                acknowledged_risks=[
                    "Agricultural weather and yield variability",
                    "Market price fluctuations at harvest",
                    "Non-guaranteed returns",
                ],
                agreement_summary="Seeded investment agreement & risk disclosure acceptance.",
                ip_address="127.0.0.1",
                user_agent="CollabFarm-SeedScript/1.0",
            )
        )
        await session.flush()

    return inv


async def get_or_create_milestone(
    session: AsyncSession,
    *,
    package_id,
    cooperative_id,
    submitted_by_id,
    tranche_number: int,
    tranche_name: str,
    tranche_amount: float,
    title: str,
    description: str,
    status: MilestoneStatus,
    reviewed_by_id=None,
    review_note: str | None = None,
    reviewed_at: datetime | None = None,
    disbursed_at: datetime | None = None,
) -> DisbursementMilestone:
    res = await session.execute(
        select(DisbursementMilestone).where(
            DisbursementMilestone.package_id == package_id,
            DisbursementMilestone.tranche_number == tranche_number,
        )
    )
    ms = res.scalar_one_or_none()
    if ms:
        return ms

    ms = DisbursementMilestone(
        package_id=package_id,
        cooperative_id=cooperative_id,
        submitted_by_id=submitted_by_id,
        reviewed_by_id=reviewed_by_id,
        tranche_number=tranche_number,
        tranche_name=tranche_name,
        tranche_amount=tranche_amount,
        title=title,
        description=description,
        evidence=[
            {
                "type": "image",
                "url": "https://cdn.collabfarm.dev/evidence/field-inspection.jpg",
                "caption": f"Field inspection report for {tranche_name}",
            }
        ],
        status=status,
        review_note=review_note,
        reviewed_at=reviewed_at,
        disbursed_at=disbursed_at,
    )
    session.add(ms)
    await session.flush()
    return ms


async def get_or_create_disbursement(
    session: AsyncSession,
    *,
    loan_code: str,
    package_id,
    cooperative_id,
    farmer_id,
    recorded_by_id,
    tranche_number: int,
    tranche_name: str,
    amount: float,
    transaction_reference: str,
    status: DisbursementStatus,
    milestone_id=None,
    notes: str | None = None,
) -> Disbursement:
    res = await session.execute(
        select(Disbursement).where(
            Disbursement.transaction_reference == transaction_reference
        )
    )
    disb = res.scalar_one_or_none()
    if disb:
        return disb

    disb = Disbursement(
        loan_code=loan_code,
        package_id=package_id,
        cooperative_id=cooperative_id,
        farmer_id=farmer_id,
        recorded_by_id=recorded_by_id,
        milestone_id=milestone_id,
        tranche_number=tranche_number,
        tranche_name=tranche_name,
        amount=amount,
        transaction_reference=transaction_reference,
        status=status,
        notes=notes,
    )
    session.add(disb)
    await session.flush()
    return disb


async def get_or_create_settlement(
    session: AsyncSession,
    *,
    reference: str,
    farmer_id,
    package_id,
    disbursement_id,
    recorded_by_id,
    amount_settled: Decimal,
    status: SettlementStatus,
    returned_by_id=None,
    return_reported_at: datetime | None = None,
    return_note: str | None = None,
    receipt_verified_by_id=None,
    date_settled: datetime | None = None,
    review_note: str | None = None,
) -> Settlement:
    res = await session.execute(
        select(Settlement).where(Settlement.reference == reference)
    )
    stl = res.scalar_one_or_none()
    if stl:
        return stl

    stl = Settlement(
        reference=reference,
        farmer_id=farmer_id,
        package_id=package_id,
        disbursement_id=disbursement_id,
        recorded_by_id=recorded_by_id,
        returned_by_id=returned_by_id,
        receipt_verified_by_id=receipt_verified_by_id,
        amount_settled=amount_settled,
        status=status,
        return_reported_at=return_reported_at,
        return_note=return_note,
        review_note=review_note,
        date_settled=date_settled,
    )
    session.add(stl)
    await session.flush()
    return stl


async def get_or_create_complaint(
    session: AsyncSession,
    *,
    reference: str,
    submitted_by_id,
    package_id,
    subject: str,
    category: ComplaintCategory,
    description: str,
) -> Complaint:
    res = await session.execute(
        select(Complaint).where(Complaint.reference == reference)
    )
    cmp = res.scalar_one_or_none()
    if cmp:
        return cmp

    cmp = Complaint(
        reference=reference,
        submitted_by_id=submitted_by_id,
        package_id=package_id,
        subject=subject,
        category=category,
        description=description,
        evidence=[],
        status=ComplaintStatus.OPEN,
        acknowledgment_accepted=True,
    )
    session.add(cmp)
    await session.flush()
    return cmp


async def seed_database(database_url: str) -> None:
    async_url = normalize_asyncpg_url(database_url)
    engine = create_async_engine(async_url, echo=False)
    session_factory = async_sessionmaker(
        engine, class_=AsyncSession, expire_on_commit=False
    )

    hashed_pw = PasswordHelper().hash(DEFAULT_TEST_PASSWORD)
    now = datetime.now(timezone.utc)

    async with session_factory() as session:
        # 1. Users
        admin = await get_or_create_user(
            session,
            email="admin@collabfarm.dev",
            first_name="Adebayo",
            last_name="Admin",
            phone_number="+2348010000001",
            role=UserRole.ADMIN,
            verification_status=VerificationStatus.APPROVED,
            hashed_password=hashed_pw,
            is_superuser=True,
        )
        coop_kaduna = await get_or_create_user(
            session,
            email="coop.kaduna@collabfarm.dev",
            first_name="Musa",
            last_name="Danbaba",
            phone_number="+2348020000001",
            role=UserRole.COOPERATIVE,
            verification_status=VerificationStatus.APPROVED,
            hashed_password=hashed_pw,
        )
        coop_benue = await get_or_create_user(
            session,
            email="coop.benue@collabfarm.dev",
            first_name="Terna",
            last_name="Akaahan",
            phone_number="+2348020000002",
            role=UserRole.COOPERATIVE,
            verification_status=VerificationStatus.APPROVED,
            hashed_password=hashed_pw,
        )
        coop_pending = await get_or_create_user(
            session,
            email="coop.pending@collabfarm.dev",
            first_name="Funke",
            last_name="Adeyemi",
            phone_number="+2348020000003",
            role=UserRole.COOPERATIVE,
            verification_status=VerificationStatus.PENDING,
            hashed_password=hashed_pw,
        )
        investor1 = await get_or_create_user(
            session,
            email="investor1@collabfarm.dev",
            first_name="Chidi",
            last_name="Okafor",
            phone_number="+2348030000001",
            role=UserRole.INVESTOR,
            investor_type=InvestorType.INDIVIDUAL,
            verification_status=VerificationStatus.APPROVED,
            hashed_password=hashed_pw,
        )
        investor2 = await get_or_create_user(
            session,
            email="investor2@collabfarm.dev",
            first_name="Zainab",
            last_name="Sule",
            phone_number="+2348030000002",
            role=UserRole.INVESTOR,
            investor_type=InvestorType.INDIVIDUAL,
            verification_status=VerificationStatus.APPROVED,
            hashed_password=hashed_pw,
        )
        investor_pending = await get_or_create_user(
            session,
            email="investor.pending@collabfarm.dev",
            first_name="Tunde",
            last_name="Balogun",
            phone_number="+2348030000003",
            role=UserRole.INVESTOR,
            investor_type=InvestorType.INDIVIDUAL,
            verification_status=VerificationStatus.PENDING,
            hashed_password=hashed_pw,
        )

        # 2. Profiles
        await get_or_create_coop_profile(
            session,
            user_id=coop_kaduna.id,
            cooperative_name="Kaduna Agro Growers Cooperative",
            year_established=2018,
            registration_number="RC-KD-2018001",
            phone_number="+2348020000001",
            address="14 Ahmadu Bello Way, Kaduna",
            lga="Kaduna North",
            state="Kaduna",
            account_number="0123456789",
            bank_name="Access Bank",
            account_name="Kaduna Agro Growers Cooperative",
        )
        await get_or_create_coop_profile(
            session,
            user_id=coop_benue.id,
            cooperative_name="Benue Valley Farmers Cooperative",
            year_established=2019,
            registration_number="RC-BN-2019042",
            phone_number="+2348020000002",
            address="22 Gboko Road, Makurdi",
            lga="Makurdi",
            state="Benue",
            account_number="0234567890",
            bank_name="Guaranty Trust Bank",
            account_name="Benue Valley Farmers Cooperative",
        )
        await get_or_create_coop_profile(
            session,
            user_id=coop_pending.id,
            cooperative_name="Ogun Greenfields Cooperative",
            year_established=2022,
            registration_number="RC-OG-2022108",
            phone_number="+2348020000003",
            address="8 Abeokuta Expressway, Ota",
            lga="Ado-Odo/Ota",
            state="Ogun",
            account_number="0345678901",
            bank_name="Zenith Bank",
            account_name="Ogun Greenfields Cooperative",
        )
        await get_or_create_individual_profile(
            session,
            user_id=investor1.id,
            id_number="NIN-INV-10001",
            nationality="Nigerian",
            address="12 Victoria Island, Lagos",
        )
        await get_or_create_individual_profile(
            session,
            user_id=investor2.id,
            id_number="NIN-INV-10002",
            nationality="Nigerian",
            address="5 Wuse II, Abuja",
        )
        await get_or_create_individual_profile(
            session,
            user_id=investor_pending.id,
            id_number="NIN-INV-10003",
            nationality="Nigerian",
            address="19 Bodija Estate, Ibadan",
        )

        # 3. Wallets & Initial Transactions
        admin_wallet = await get_or_create_wallet(
            session,
            user_id=admin.id,
            available_balance=Decimal("192000.00"),
        )
        inv1_wallet = await get_or_create_wallet(
            session,
            user_id=investor1.id,
            available_balance=Decimal("5000000.00"),
            actively_distributed=Decimal("1400000.00"),
        )
        inv2_wallet = await get_or_create_wallet(
            session,
            user_id=investor2.id,
            available_balance=Decimal("3000000.00"),
            actively_distributed=Decimal("500000.00"),
        )
        await get_or_create_wallet(
            session, user_id=coop_kaduna.id, available_balance=Decimal("0.00")
        )
        await get_or_create_wallet(
            session, user_id=coop_benue.id, available_balance=Decimal("0.00")
        )

        await get_or_create_transaction(
            session,
            wallet_id=inv1_wallet.id,
            reference="DEP-DEV-INV1-001",
            amount=Decimal("6400000.00"),
            description="Initial test wallet deposit",
            tx_type=TransactionType.DEPOSIT,
        )
        await get_or_create_transaction(
            session,
            wallet_id=inv2_wallet.id,
            reference="DEP-DEV-INV2-001",
            amount=Decimal("3500000.00"),
            description="Initial test wallet deposit",
            tx_type=TransactionType.DEPOSIT,
        )
        await get_or_create_transaction(
            session,
            wallet_id=admin_wallet.id,
            reference="STL-RET-DEV-005",
            amount=Decimal("192000.00"),
            description="Verified settlement return from Kaduna Dry-Season Maize",
            tx_type=TransactionType.RETURN,
        )

        # 4. Farmers & Farms
        f_ibrahim = await get_or_create_farmer(
            session,
            cooperative_id=coop_kaduna.id,
            first_name="Ibrahim",
            last_name="Musa",
            nin="10000000001",
            phone_number="+2348050000001",
            gender=Gender.MALE,
            farming_category=FarmingCategory.CROP_FARMING,
            verification_status=FarmerVerificationStatus.APPROVED,
            account_number="1001001001",
            bank_name="Access Bank",
            farm_name="Zaria Ginger Farm",
            farm_location="Zaria, Kaduna State",
            farm_size_ha=4.5,
        )
        f_amina = await get_or_create_farmer(
            session,
            cooperative_id=coop_kaduna.id,
            first_name="Amina",
            last_name="Bello",
            nin="10000000002",
            phone_number="+2348050000002",
            gender=Gender.FEMALE,
            farming_category=FarmingCategory.CROP_FARMING,
            verification_status=FarmerVerificationStatus.APPROVED,
            account_number="1001001002",
            bank_name="Access Bank",
            farm_name="Giwa Ginger Plot",
            farm_location="Giwa, Kaduna State",
            farm_size_ha=3.2,
        )
        f_suleiman = await get_or_create_farmer(
            session,
            cooperative_id=coop_kaduna.id,
            first_name="Suleiman",
            last_name="Garba",
            nin="10000000003",
            phone_number="+2348050000003",
            gender=Gender.MALE,
            farming_category=FarmingCategory.POULTRY,
            verification_status=FarmerVerificationStatus.APPROVED,
            account_number="1001001003",
            bank_name="First Bank",
            farm_name="Chikun Poultry Estate",
            farm_location="Chikun, Kaduna State",
            farm_size_ha=2.0,
        )
        await get_or_create_farmer(
            session,
            cooperative_id=coop_kaduna.id,
            first_name="Fatima",
            last_name="Danladi",
            nin="10000000004",
            phone_number="+2348050000004",
            gender=Gender.FEMALE,
            farming_category=FarmingCategory.CROP_FARMING,
            verification_status=FarmerVerificationStatus.PENDING,
            account_number="1001001004",
            bank_name="UBA",
            farm_name="Kafanchan Maize Farm",
            farm_location="Kafanchan, Kaduna State",
            farm_size_ha=5.0,
        )
        f_terngu = await get_or_create_farmer(
            session,
            cooperative_id=coop_benue.id,
            first_name="Terngu",
            last_name="Orji",
            nin="20000000001",
            phone_number="+2348060000001",
            gender=Gender.MALE,
            farming_category=FarmingCategory.CROP_FARMING,
            verification_status=FarmerVerificationStatus.APPROVED,
            account_number="2002002001",
            bank_name="Guaranty Trust Bank",
            farm_name="Gboko Yam Fields",
            farm_location="Gboko, Benue State",
            farm_size_ha=6.0,
        )
        f_mwuese = await get_or_create_farmer(
            session,
            cooperative_id=coop_benue.id,
            first_name="Mwuese",
            last_name="Akume",
            nin="20000000002",
            phone_number="+2348060000002",
            gender=Gender.FEMALE,
            farming_category=FarmingCategory.CROP_FARMING,
            verification_status=FarmerVerificationStatus.APPROVED,
            account_number="2002002002",
            bank_name="Zenith Bank",
            farm_name="Makurdi Yam & Cassava Plot",
            farm_location="Makurdi, Benue State",
            farm_size_ha=4.0,
        )

        # 5. Packages across all lifecycle stages
        # Package 1: Active, invested, Tranche 1 disbursed, Tranche 2 milestone PENDING
        pkg1 = await get_or_create_package(
            session,
            package_code="DEV-PKG-001",
            cooperative_id=coop_kaduna.id,
            title="Kaduna Ginger Expansion 2026",
            package_type=PackageType.GROWTH,
            category=PackageCategory.CROP_FARMING,
            fund_amount=Decimal("1000000.00"),
            expected_roi=20.0,
            cooperative_share=5.0,
            tenure_months=8,
            status=PackageStatus.ACTIVE,
            review_status=PackageReviewStatus.APPROVED,
            short_description="High-yield export-grade ginger cultivation across Zaria and Giwa.",
            farming_cycle="Rainy Season 2026",
            expected_output="18 metric tonnes of fresh ginger rhizomes",
            farmer_allocations=[
                (f_ibrahim, Decimal("600000.00"), FarmerPackageStatus.DISBURSED, 40.0),
                (f_amina, Decimal("400000.00"), FarmerPackageStatus.DISBURSED, 40.0),
            ],
        )
        await get_or_create_investment_with_agreement(
            session,
            investor_id=investor1.id,
            package_id=pkg1.id,
            amount=1000000.0,
            expected_farmer_payout=1150000.0,
            transaction_reference="INV-DEV-001",
            agreement_reference="AGR-DEV-001",
        )
        d1_t1_a = await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-001-T1A",
            package_id=pkg1.id,
            cooperative_id=coop_kaduna.id,
            farmer_id=f_ibrahim.id,
            recorded_by_id=admin.id,
            tranche_number=1,
            tranche_name="T1 Project preparation & planting",
            amount=240000.0,
            transaction_reference="DISB-DEV-001-T1A",
            status=DisbursementStatus.DISBURSED,
            notes="Tranche 1 disbursed (40% of allocation)",
        )
        d1_t1_b = await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-001-T1B",
            package_id=pkg1.id,
            cooperative_id=coop_kaduna.id,
            farmer_id=f_amina.id,
            recorded_by_id=admin.id,
            tranche_number=1,
            tranche_name="T1 Project preparation & planting",
            amount=160000.0,
            transaction_reference="DISB-DEV-001-T1B",
            status=DisbursementStatus.DISBURSED,
            notes="Tranche 1 disbursed (40% of allocation)",
        )
        await get_or_create_settlement(
            session,
            reference="STL-DEV-001-A",
            farmer_id=f_ibrahim.id,
            package_id=pkg1.id,
            disbursement_id=d1_t1_a.id,
            recorded_by_id=admin.id,
            amount_settled=Decimal("276000.00"),  # 240k * 1.15
            status=SettlementStatus.ONGOING,
        )
        await get_or_create_settlement(
            session,
            reference="STL-DEV-001-B",
            farmer_id=f_amina.id,
            package_id=pkg1.id,
            disbursement_id=d1_t1_b.id,
            recorded_by_id=admin.id,
            amount_settled=Decimal("184000.00"),  # 160k * 1.15
            status=SettlementStatus.ONGOING,
        )
        ms1_t2 = await get_or_create_milestone(
            session,
            package_id=pkg1.id,
            cooperative_id=coop_kaduna.id,
            submitted_by_id=coop_kaduna.id,
            tranche_number=2,
            tranche_name="T2 Crop maintenance",
            tranche_amount=350000.0,
            title="Land cleared & ginger rhizomes planted",
            description="Both farms completed ridge preparation and planting; ready for Tranche 2.",
            status=MilestoneStatus.PENDING,
        )
        await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-001-T2A",
            package_id=pkg1.id,
            cooperative_id=coop_kaduna.id,
            farmer_id=f_ibrahim.id,
            recorded_by_id=coop_kaduna.id,
            milestone_id=ms1_t2.id,
            tranche_number=2,
            tranche_name="T2 Crop maintenance",
            amount=210000.0,
            transaction_reference="DISB-DEV-001-T2A",
            status=DisbursementStatus.REVIEWING,
            notes="Auto-requested upon Tranche 2 milestone submission",
        )
        await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-001-T2B",
            package_id=pkg1.id,
            cooperative_id=coop_kaduna.id,
            farmer_id=f_amina.id,
            recorded_by_id=coop_kaduna.id,
            milestone_id=ms1_t2.id,
            tranche_number=2,
            tranche_name="T2 Crop maintenance",
            amount=140000.0,
            transaction_reference="DISB-DEV-001-T2B",
            status=DisbursementStatus.REVIEWING,
            notes="Auto-requested upon Tranche 2 milestone submission",
        )

        # Package 2: Active, invested, Tranche 1 disbursed + coop reported settlement return (REVIEWING),
        # Tranche 2 milestone APPROVED & ready for Admin Disbursement Wallet payout!
        pkg2 = await get_or_create_package(
            session,
            package_code="DEV-PKG-002",
            cooperative_id=coop_benue.id,
            title="Benue Yam Harvest Cycle",
            package_type=PackageType.STARTER,
            category=PackageCategory.CROP_FARMING,
            fund_amount=Decimal("500000.00"),
            expected_roi=18.0,
            cooperative_share=3.0,
            tenure_months=6,
            status=PackageStatus.ACTIVE,
            review_status=PackageReviewStatus.APPROVED,
            short_description="White yam mound cultivation across Gboko and Makurdi.",
            farming_cycle="Main Yam Season 2026",
            expected_output="9 metric tonnes of ware yams",
            farmer_allocations=[
                (f_terngu, Decimal("300000.00"), FarmerPackageStatus.DISBURSED, 55.0),
                (f_mwuese, Decimal("200000.00"), FarmerPackageStatus.DISBURSED, 55.0),
            ],
        )
        await get_or_create_investment_with_agreement(
            session,
            investor_id=investor2.id,
            package_id=pkg2.id,
            amount=500000.0,
            expected_farmer_payout=575000.0,
            transaction_reference="INV-DEV-002",
            agreement_reference="AGR-DEV-002",
        )
        d2_t1_a = await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-002-T1A",
            package_id=pkg2.id,
            cooperative_id=coop_benue.id,
            farmer_id=f_terngu.id,
            recorded_by_id=admin.id,
            tranche_number=1,
            tranche_name="T1 Project preparation & planting",
            amount=120000.0,
            transaction_reference="DISB-DEV-002-T1A",
            status=DisbursementStatus.DISBURSED,
        )
        d2_t1_b = await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-002-T1B",
            package_id=pkg2.id,
            cooperative_id=coop_benue.id,
            farmer_id=f_mwuese.id,
            recorded_by_id=admin.id,
            tranche_number=1,
            tranche_name="T1 Project preparation & planting",
            amount=80000.0,
            transaction_reference="DISB-DEV-002-T1B",
            status=DisbursementStatus.DISBURSED,
        )
        await get_or_create_settlement(
            session,
            reference="STL-DEV-002-A",
            farmer_id=f_terngu.id,
            package_id=pkg2.id,
            disbursement_id=d2_t1_a.id,
            recorded_by_id=admin.id,
            returned_by_id=coop_benue.id,
            return_reported_at=now - timedelta(hours=6),
            return_note="Cooperative transferred net investor settlement (after 3% coop share).",
            amount_settled=Decimal("138000.00"),  # 120k * 1.15
            status=SettlementStatus.REVIEWING,
        )
        await get_or_create_settlement(
            session,
            reference="STL-DEV-002-B",
            farmer_id=f_mwuese.id,
            package_id=pkg2.id,
            disbursement_id=d2_t1_b.id,
            recorded_by_id=admin.id,
            returned_by_id=coop_benue.id,
            return_reported_at=now - timedelta(hours=6),
            return_note="Cooperative transferred net investor settlement (after 3% coop share).",
            amount_settled=Decimal("92000.00"),  # 80k * 1.15
            status=SettlementStatus.REVIEWING,
        )
        ms2_t2 = await get_or_create_milestone(
            session,
            package_id=pkg2.id,
            cooperative_id=coop_benue.id,
            submitted_by_id=coop_benue.id,
            reviewed_by_id=admin.id,
            tranche_number=2,
            tranche_name="T2 Crop maintenance",
            tranche_amount=175000.0,
            title="Yam vines sprouted and staking poles procured",
            description="Agronomist verified 94% germination rate across Gboko and Makurdi plots.",
            status=MilestoneStatus.APPROVED,
            review_note="Verified field photos; approved for Tranche 2 payout.",
            reviewed_at=now - timedelta(hours=3),
            disbursed_at=None,
        )
        await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-002-T2A",
            package_id=pkg2.id,
            cooperative_id=coop_benue.id,
            farmer_id=f_terngu.id,
            recorded_by_id=coop_benue.id,
            milestone_id=ms2_t2.id,
            tranche_number=2,
            tranche_name="T2 Crop maintenance",
            amount=105000.0,
            transaction_reference="DISB-DEV-002-T2A",
            status=DisbursementStatus.REVIEWING,
        )
        await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-002-T2B",
            package_id=pkg2.id,
            cooperative_id=coop_benue.id,
            farmer_id=f_mwuese.id,
            recorded_by_id=coop_benue.id,
            milestone_id=ms2_t2.id,
            tranche_number=2,
            tranche_name="T2 Crop maintenance",
            amount=70000.0,
            transaction_reference="DISB-DEV-002-T2B",
            status=DisbursementStatus.REVIEWING,
        )

        # Package 3: Approved & open for fresh investment + agreement acceptance testing
        await get_or_create_package(
            session,
            package_code="DEV-PKG-003",
            cooperative_id=coop_kaduna.id,
            title="Kaduna Broiler Poultry Batch",
            package_type=PackageType.GROWTH,
            category=PackageCategory.POULTRY,
            fund_amount=Decimal("800000.00"),
            expected_roi=22.0,
            cooperative_share=4.0,
            tenure_months=4,
            status=PackageStatus.ACTIVE,
            review_status=PackageReviewStatus.APPROVED,
            short_description="Short-cycle broiler poultry production with guaranteed off-takers.",
            farming_cycle="Q2 Poultry Cycle",
            expected_output="2,500 mature broiler birds",
            farmer_allocations=[
                (f_suleiman, Decimal("800000.00"), FarmerPackageStatus.ACTIVE, 0.0),
            ],
        )

        # Package 4: Pending Admin review
        await get_or_create_package(
            session,
            package_code="DEV-PKG-004",
            cooperative_id=coop_benue.id,
            title="Benue Cassava Processing Pool",
            package_type=PackageType.COMMERCIAL,
            category=PackageCategory.CROP_FARMING,
            fund_amount=Decimal("600000.00"),
            expected_roi=16.0,
            cooperative_share=3.0,
            tenure_months=9,
            status=PackageStatus.PENDING,
            review_status=PackageReviewStatus.PENDING_ADMIN,
            short_description="High-starch cassava tubers linked to local garri and flour mills.",
            farming_cycle="Annual Cassava Cycle",
            expected_output="25 metric tonnes of cassava tubers",
            farmer_allocations=[
                (f_mwuese, Decimal("600000.00"), FarmerPackageStatus.PENDING, 0.0),
            ],
        )

        # Package 5: Settlement verified by admin (SETTLED, investors_paid_at=None) -> ready to pay investor!
        pkg5 = await get_or_create_package(
            session,
            package_code="DEV-PKG-005",
            cooperative_id=coop_kaduna.id,
            title="Kaduna Dry-Season Maize",
            package_type=PackageType.STARTER,
            category=PackageCategory.CROP_FARMING,
            fund_amount=Decimal("400000.00"),
            expected_roi=25.0,
            cooperative_share=5.0,
            tenure_months=5,
            status=PackageStatus.ACTIVE,
            review_status=PackageReviewStatus.APPROVED,
            short_description="Irrigated dry-season yellow maize with mill off-take contract.",
            farming_cycle="Dry Season 2026",
            expected_output="10 metric tonnes of shelled yellow maize",
            farmer_allocations=[
                (f_ibrahim, Decimal("400000.00"), FarmerPackageStatus.COMPLETED, 100.0),
            ],
        )
        await get_or_create_investment_with_agreement(
            session,
            investor_id=investor1.id,
            package_id=pkg5.id,
            amount=400000.0,
            expected_farmer_payout=480000.0,
            transaction_reference="INV-DEV-005",
            agreement_reference="AGR-DEV-005",
        )
        d5_t1 = await get_or_create_disbursement(
            session,
            loan_code="FL-DEV-005-T1",
            package_id=pkg5.id,
            cooperative_id=coop_kaduna.id,
            farmer_id=f_ibrahim.id,
            recorded_by_id=admin.id,
            tranche_number=1,
            tranche_name="T1 Project preparation & planting",
            amount=160000.0,
            transaction_reference="DISB-DEV-005-T1",
            status=DisbursementStatus.DISBURSED,
        )
        await get_or_create_settlement(
            session,
            reference="STL-DEV-005-A",
            farmer_id=f_ibrahim.id,
            package_id=pkg5.id,
            disbursement_id=d5_t1.id,
            recorded_by_id=admin.id,
            returned_by_id=coop_kaduna.id,
            return_reported_at=now - timedelta(days=2),
            return_note="Harvest sold and funds returned minus 5% cooperative share.",
            receipt_verified_by_id=admin.id,
            date_settled=now - timedelta(days=1),
            review_note="Receipt verified; ready for investor wallet payout.",
            amount_settled=Decimal("192000.00"),  # 160k * 1.20 (25% ROI - 5% coop share)
            status=SettlementStatus.SETTLED,
        )

        # 6. Open Complaint
        await get_or_create_complaint(
            session,
            reference="CMP-DEV-001",
            submitted_by_id=investor1.id,
            package_id=pkg1.id,
            subject="Requesting rainfall update for Kaduna Ginger Expansion",
            category=ComplaintCategory.PACKAGE,
            description="Could the cooperative share the latest mid-month rainfall and soil moisture update?",
        )

        await session.commit()

        # 7. Populate Audit Logs idempotently via AdminDashboardService
        audit_result = await AdminDashboardService(session).generate_audit_logs(
            admin=admin
        )

        # 8. Print verification counts
        counts = {}
        for label, model in [
            ("users", User),
            ("farmers", Farmer),
            ("farms", Farm),
            ("packages", Package),
            ("investments", Investment),
            ("investment_agreements", InvestmentAgreement),
            ("disbursement_milestones", DisbursementMilestone),
            ("disbursements", Disbursement),
            ("settlements", Settlement),
            ("complaints", Complaint),
            ("audit_logs", AuditLog),
        ]:
            counts[label] = (
                await session.execute(select(func.count()).select_from(model))
            ).scalar_one()

        print("Seed complete!")
        print(
            f"Audit logs generated this run: {audit_result.generated_count} "
            f"(skipped existing: {audit_result.skipped_existing_count}, "
            f"total in DB: {audit_result.total_audit_logs})"
        )
        print("Table counts:")
        for k, v in counts.items():
            print(f"  - {k}: {v}")

    await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Idempotently seed a CollabFarm dev/test database."
    )
    parser.add_argument(
        "--database-url",
        default=os.environ.get("SEED_DATABASE_URL"),
        help="Target PostgreSQL URL (or set SEED_DATABASE_URL env var).",
    )
    parser.add_argument(
        "--confirm",
        action="store_true",
        help="Required safety flag confirming you intend to seed this database.",
    )
    args = parser.parse_args()

    if not args.database_url:
        print(
            "Error: Provide --database-url or set SEED_DATABASE_URL. "
            "(This script intentionally ignores .env DATABASE_URL for safety.)",
            file=sys.stderr,
        )
        sys.exit(1)

    if not args.confirm:
        print(
            "Error: Pass --confirm to confirm you want to seed the target database.",
            file=sys.stderr,
        )
        sys.exit(1)

    asyncio.run(seed_database(args.database_url))


if __name__ == "__main__":
    main()
