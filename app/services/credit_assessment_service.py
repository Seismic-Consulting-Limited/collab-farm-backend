import uuid
from typing import Optional

from fastapi import HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.credit.cooperative_assessment import assess_cooperative
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.farmer_model import Farmer, FarmerVerificationStatus
from app.models.package_model import Package, PackageReviewStatus, PackageStatus
from app.models.profile_model import CooperativeProfile
from app.models.settlement_model import Settlement, SettlementStatus
from app.models.user_model import User, UserRole, VerificationStatus
from app.schemas.credit_assessment_schema import (
    AssessmentComponentRead,
    CompletenessCheckRead,
    CooperativeCreditAssessmentListResponse,
    CooperativeCreditAssessmentRead,
)

HARVEST_COVERAGE_NOTE = (
    "Uses package expected-return estimates as a proxy. "
    "This is not verified harvest revenue."
)


class CreditAssessmentService:
    def __init__(self, session: AsyncSession):
        self.session = session

    async def _build_assessment(
        self,
        cooperative: User,
        package: Optional[Package] = None,
    ) -> CooperativeCreditAssessmentRead:
        profile = cooperative.cooperative_profile
        cooperative_name = (
            profile.cooperative_name
            if profile and profile.cooperative_name
            else cooperative.full_name
        )

        # Load all packages for this cooperative to compute performance & repayment history
        pkg_stmt = (
            select(Package)
            .where(Package.cooperative_id == cooperative.id)
            .options(selectinload(Package.investments))
        )
        all_packages = (await self.session.execute(pkg_stmt)).scalars().all()
        package_ids = [p.id for p in all_packages]

        # Load settlements for all cooperative packages
        settlements_by_pkg: dict[uuid.UUID, list[Settlement]] = {}
        if package_ids:
            stl_stmt = select(Settlement).where(Settlement.package_id.in_(package_ids))
            for stl in (await self.session.execute(stl_stmt)).scalars().all():
                settlements_by_pkg.setdefault(stl.package_id, []).append(stl)

        # Load farmers & farms for completeness checks
        farmer_stmt = (
            select(Farmer)
            .where(Farmer.cooperative_id == cooperative.id)
            .options(selectinload(Farmer.farms))
        )
        farmers = (await self.session.execute(farmer_stmt)).scalars().all()

        # 1. Harvest coverage inputs (scoped to target package if provided, else all coop packages)
        target_packages = [package] if package is not None else list(all_packages)
        if target_packages:
            harvest_revenue_low = round(
                sum(
                    float(p.fund_amount or 0.0)
                    * (1.0 + float(p.expected_return_min or p.expected_roi or 0.0) / 100.0)
                    for p in target_packages
                ),
                2,
            )
            amount_to_repay = round(
                sum(
                    float(p.fund_amount or 0.0)
                    * (1.0 + float(p.expected_roi or 0.0) / 100.0)
                    for p in target_packages
                ),
                2,
            )
            if amount_to_repay <= 0:
                harvest_revenue_low = None
                amount_to_repay = None
        else:
            harvest_revenue_low = None
            amount_to_repay = None

        # 2. Repayment history (settled vs overdue packages)
        settled_packages = 0
        overdue_packages = 0
        completed_packages = 0
        for p in all_packages:
            if p.status == PackageStatus.COMPLETED:
                completed_packages += 1
            pkg_stls = settlements_by_pkg.get(p.id, [])
            has_overdue_stl = any(
                s.status == SettlementStatus.OVERDUE for s in pkg_stls
            )
            has_overdue_inv = any(
                inv.status == InvestmentStatus.OVERDUE for inv in (p.investments or [])
            )
            if has_overdue_stl or has_overdue_inv:
                overdue_packages += 1
            elif p.status == PackageStatus.COMPLETED or (
                pkg_stls and all(s.status == SettlementStatus.SETTLED for s in pkg_stls)
            ):
                settled_packages += 1

        # 3. Five explicitly disclosed completeness checks
        if profile is None:
            has_reg_cert: Optional[bool] = None
            has_proof_of_addr: Optional[bool] = None
            has_bank_details: Optional[bool] = None
        else:
            has_reg_cert = bool(
                profile.registration_certificate_file
                and profile.registration_certificate_file.strip()
            )
            has_proof_of_addr = bool(
                profile.proof_of_address_file
                and profile.proof_of_address_file.strip()
            )
            has_bank_details = bool(
                profile.account_number
                and profile.account_number.strip()
                and profile.bank_name
                and profile.bank_name.strip()
            )

        has_verified_farmer = any(
            f.verification_status == FarmerVerificationStatus.APPROVED for f in farmers
        )
        has_registered_farm = any(len(f.farms or []) > 0 for f in farmers)

        completeness_checks = [
            CompletenessCheckRead(
                key="registration_certificate",
                label="Cooperative registration certificate uploaded",
                passed=has_reg_cert,
            ),
            CompletenessCheckRead(
                key="proof_of_address",
                label="Cooperative proof of address uploaded",
                passed=has_proof_of_addr,
            ),
            CompletenessCheckRead(
                key="bank_account_details",
                label="Cooperative bank account details provided",
                passed=has_bank_details,
            ),
            CompletenessCheckRead(
                key="verified_farmers",
                label="At least one admin-verified farmer onboarded",
                passed=has_verified_farmer,
            ),
            CompletenessCheckRead(
                key="registered_farms",
                label="At least one farm record registered",
                passed=has_registered_farm,
            ),
        ]

        result = assess_cooperative(
            harvest_revenue_low=harvest_revenue_low,
            amount_to_repay=amount_to_repay,
            settled_packages=settled_packages,
            overdue_packages=overdue_packages,
            completeness_inputs=tuple(c.passed for c in completeness_checks),
            cooperative_verified=(
                cooperative.verification_status == VerificationStatus.APPROVED
            ),
            completed_packages=completed_packages,
            total_packages=len(all_packages),
        )

        return CooperativeCreditAssessmentRead(
            cooperative_id=cooperative.id,
            cooperative_name=cooperative_name,
            package_id=package.id if package else None,
            package_code=package.package_code if package else None,
            package_title=package.title if package else None,
            score=result["score"],
            maximum_score=result["maximum_score"],
            rating=result["rating"],
            assessment_status=result["assessment_status"],
            components={
                k: AssessmentComponentRead(**v)
                for k, v in result["components"].items()
            },
            completeness_checks=completeness_checks,
            decision_note=result["decision_note"],
            harvest_coverage_note=HARVEST_COVERAGE_NOTE,
        )

    async def _load_cooperative(self, cooperative_id: uuid.UUID) -> User:
        stmt = (
            select(User)
            .where(User.id == cooperative_id, User.role == UserRole.COOPERATIVE)
            .options(selectinload(User.cooperative_profile))
        )
        coop = (await self.session.execute(stmt)).unique().scalar_one_or_none()
        if not coop:
            # Also support lookup by CooperativeProfile.id in case frontend passes profile ID
            profile_stmt = (
                select(User)
                .join(CooperativeProfile, CooperativeProfile.user_id == User.id)
                .where(
                    CooperativeProfile.id == cooperative_id,
                    User.role == UserRole.COOPERATIVE,
                )
                .options(selectinload(User.cooperative_profile))
            )
            coop = (await self.session.execute(profile_stmt)).unique().scalar_one_or_none()
        if not coop:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Cooperative not found.",
            )
        return coop

    async def assess(self, cooperative_id: uuid.UUID) -> Optional[dict]:
        """Backward-compatible helper returning the cooperative assessment dict."""
        stmt = (
            select(User)
            .where(User.id == cooperative_id)
            .options(selectinload(User.cooperative_profile))
        )
        coop = (await self.session.execute(stmt)).unique().scalar_one_or_none()
        if coop is None:
            return None
        res = await self._build_assessment(coop)
        return {
            **res.model_dump(),
            "cooperative_id": str(res.cooperative_id),
        }

    async def get_cooperative_assessment(
        self,
        *,
        cooperative_id: uuid.UUID,
        viewer: User,
    ) -> CooperativeCreditAssessmentRead:
        coop = await self._load_cooperative(cooperative_id)
        if viewer.role == UserRole.COOPERATIVE and viewer.id != coop.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cooperatives can only view their own credit assessment.",
            )
        return await self._build_assessment(coop)

    async def get_package_assessment(
        self,
        *,
        package_id: uuid.UUID,
        viewer: User,
    ) -> CooperativeCreditAssessmentRead:
        pkg_stmt = (
            select(Package)
            .where(Package.id == package_id)
            .options(
                selectinload(Package.cooperative).selectinload(User.cooperative_profile),
                selectinload(Package.investments),
            )
        )
        package = (await self.session.execute(pkg_stmt)).unique().scalar_one_or_none()
        if not package:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Package not found.",
            )

        if viewer.role == UserRole.COOPERATIVE and package.cooperative_id != viewer.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Cooperatives can only view credit assessments for their own packages.",
            )
        if (
            viewer.role == UserRole.INVESTOR
            and package.review_status != PackageReviewStatus.APPROVED
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Package not found.",
            )

        return await self._build_assessment(package.cooperative, package=package)

    async def list_cooperative_assessments(
        self,
        *,
        viewer: User,
    ) -> CooperativeCreditAssessmentListResponse:
        stmt = (
            select(User)
            .where(User.role == UserRole.COOPERATIVE)
            .options(selectinload(User.cooperative_profile))
            .order_by(User.created_at.desc())
        )
        if viewer.role == UserRole.COOPERATIVE:
            stmt = stmt.where(User.id == viewer.id)
        elif viewer.role == UserRole.INVESTOR:
            stmt = stmt.where(User.verification_status == VerificationStatus.APPROVED)

        coops = (await self.session.execute(stmt)).unique().scalars().all()
        items = [await self._build_assessment(coop) for coop in coops]
        return CooperativeCreditAssessmentListResponse(total=len(items), items=items)
