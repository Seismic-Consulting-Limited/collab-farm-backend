from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.credit.cooperative_assessment import assess_cooperative
from app.models.user_model import User, VerificationStatus
from app.models.profile_model import CooperativeProfile
from app.models.farmer_model import (
    Farmer,
    Farm,
    FarmStatus,
    FarmerVerificationStatus,
)
from app.models.package_model import Package, PackageStatus
from app.models.settlement_model import Settlement, SettlementStatus


class CreditAssessmentService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def assess(self, cooperative_id):
        # 1. Get the cooperative account and profile.
        result = await self.db.execute(
            select(User)
            .options(selectinload(User.cooperative_profile))
            .where(User.id == cooperative_id)
        )
        cooperative = result.unique().scalar_one_or_none()

        if cooperative is None:
            return None

        profile = cooperative.cooperative_profile

        # 2. Get the cooperative's farmers and their farms.
        result = await self.db.execute(
            select(Farmer)
            .options(selectinload(Farmer.farms))
            .where(Farmer.cooperative_id == cooperative_id)
        )
        farmers = result.scalars().unique().all()

        approved_farmers = [
            farmer for farmer in farmers
            if farmer.verification_status == FarmerVerificationStatus.APPROVED
        ]

        active_farms = [
            farm
            for farmer in farmers
            for farm in farmer.farms
            if farm.status == FarmStatus.ACTIVE
        ]

        # 3. Get the cooperative's packages.
        result = await self.db.execute(
            select(Package).where(
                Package.cooperative_id == cooperative_id
            )
        )
        packages = result.scalars().all()

        # Exclude rejected and pending packages from performance scoring.
        eligible_packages = [
            package for package in packages
            if package.review_status.value == "APPROVED"
            and package.status != PackageStatus.PENDING
        ]

        completed_packages = sum(
            package.status == PackageStatus.COMPLETED
            for package in eligible_packages
        )

        # 4. Calculate estimated harvest coverage.
        # expected_return_min is an estimate, not verified harvest revenue.
        estimated_return = sum(
            Decimal(str(package.fund_amount))
            * (Decimal("1") + Decimal(str(package.expected_return_min)) / 100)
            for package in eligible_packages
        )

        amount_to_repay = sum(
            Decimal(str(package.fund_amount))
            * (Decimal("1") + Decimal(str(package.expected_roi)) / 100)
            for package in eligible_packages
        )

        # 5. Get settlement records for eligible packages.
        package_ids = [package.id for package in eligible_packages]

        settled_packages = 0
        overdue_packages = 0

        if package_ids:
            result = await self.db.execute(
                select(Settlement).where(
                    Settlement.package_id.in_(package_ids)
                )
            )
            settlements = result.scalars().all()

            settlements_by_package = {}

            for settlement in settlements:
                settlements_by_package.setdefault(
                    settlement.package_id, []
                ).append(settlement)

            for package in eligible_packages:
                # Only assess packages whose expected payback date has arrived.
                from datetime import date

                if package.expected_payback_date > date.today():
                    continue

                package_settlements = settlements_by_package.get(
                    package.id, []
                )

                if not package_settlements:
                    continue

                statuses = [item.status for item in package_settlements]

                # Count each package only once.
                if all(status == SettlementStatus.SETTLED for status in statuses):
                    settled_packages += 1
                elif SettlementStatus.OVERDUE in statuses:
                    overdue_packages += 1

        # 6. Evaluate the five proposed completeness checks.
        completeness_inputs = (
            profile is not None,
            bool(profile and profile.registration_certificate_file),
            bool(profile and profile.proof_of_address_file),
            len(approved_farmers) > 0,
            len(active_farms) > 0,
        )

        # 7. Run the scoring engine.
        assessment = assess_cooperative(
            harvest_revenue_low=float(estimated_return),
            amount_to_repay=float(amount_to_repay),
            settled_packages=settled_packages if settled_packages + overdue_packages else None,
            overdue_packages=overdue_packages if settled_packages + overdue_packages else None,
            completeness_inputs=completeness_inputs,
            cooperative_verified=(
                cooperative.verification_status == VerificationStatus.APPROVED
            ),
            completed_packages=completed_packages,
            total_packages=len(eligible_packages),
        )

        # Make the estimated nature of the harvest proxy explicit.
        assessment["harvest_coverage_note"] = (
            "Uses package expected-return estimates as a proxy. "
            "This is not verified harvest revenue."
        )

        return {
            "cooperative_id": str(cooperative.id),
            "cooperative_name": (
                profile.cooperative_name if profile else None
            ),
            **assessment,
        }