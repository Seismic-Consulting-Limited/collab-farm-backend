import calendar
import math
import uuid
from datetime import date, datetime, timezone
from typing import List, Optional
from fastapi import HTTPException, status
from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.cooperative_investment_model import Investment
from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.models.farmer_model import Farmer, FarmerVerificationStatus
from app.models.package_model import (
    FarmerPackageStatus,
    Package,
    PackageCategory,
    PackageCurrentStatus,
    PackageFarmer,
    PackageReviewStatus,
    PackageStatus,
    PackageType,
)
from app.models.user_model import User, UserRole
from app.utils.settlement_dates import package_settlement_date
from app.utils.funding_plan import build_funding_plan
from app.services.notification_service import add_notification
from app.services.audit_log_service import add_audit_log
from app.schemas.package_schema import (
    AssignFarmerSchema,
    PackageCreate,
    PackageDetailRead,
    PackageFarmerDetail,
    PackageFinancialSummary,
    PackageInvestorDetail,
    PackageInvestorResponse,
    PackageRead,
    PackageAdminReview,
    PackageAdminAction,
    PackageCooperativeReview,
    PaginatedPackageReviewResponse,
    PackageUpdate,
    WhatsIncludedItem,
)


def _add_months(value: date, months: int) -> date:
    month_index = value.month - 1 + months
    year = value.year + month_index // 12
    month = month_index % 12 + 1
    day = min(value.day, calendar.monthrange(year, month)[1])
    return date(year, month, day)


class PackageService:
    INVESTOR_VISIBLE_STATUSES = (PackageStatus.ACTIVE, PackageStatus.CLOSED)

    def __init__(self, db: AsyncSession):
        self.db = db

    @staticmethod
    def _approved_status_for_package(
        package: Package, today: Optional[date] = None
    ) -> PackageStatus:
        cutoff = today or datetime.now(timezone.utc).date()
        if package.funding_closes_on and package.funding_closes_on < cutoff:
            return PackageStatus.CLOSED
        return PackageStatus.ACTIVE

    @staticmethod
    async def close_expired_packages(
        db: AsyncSession,
        *,
        package_id: Optional[uuid.UUID] = None,
        today: Optional[date] = None,
    ) -> int:
        """Transition ACTIVE packages whose funding_closes_on date has passed to CLOSED."""
        cutoff = today or datetime.now(timezone.utc).date()
        stmt = (
            update(Package)
            .where(
                Package.status == PackageStatus.ACTIVE,
                Package.funding_closes_on < cutoff,
            )
            .values(status=PackageStatus.CLOSED)
        )
        if package_id is not None:
            stmt = stmt.where(Package.id == package_id)
        result = await db.execute(stmt)
        if result.rowcount:
            await db.commit()
        return result.rowcount or 0

    @staticmethod
    def _current_status(
        package_status: PackageStatus,
        review_status: Optional[PackageReviewStatus] = None,
    ) -> PackageCurrentStatus:
        if review_status == PackageReviewStatus.PENDING_COOPERATIVE:
            return PackageCurrentStatus.PENDING_COOPERATIVE
        if review_status == PackageReviewStatus.REJECTED:
            return PackageCurrentStatus.REJECTED
        if review_status == PackageReviewStatus.PENDING_ADMIN:
            return PackageCurrentStatus.UNDER_REVIEW
        if package_status == PackageStatus.PENDING:
            return PackageCurrentStatus.UNDER_REVIEW
        if package_status == PackageStatus.ACTIVE:
            return PackageCurrentStatus.APPROVED
        if package_status == PackageStatus.CLOSED:
            return PackageCurrentStatus.CLOSED
        if package_status == PackageStatus.DISBURSED:
            return PackageCurrentStatus.ONGOING
        return PackageCurrentStatus.COMPLETED

    def _calculate_settlement(self, amount: float, roi_pct: float) -> float:
        """Calculate expected settlement amount dynamically in the service layer."""
        if not amount or amount <= 0:
            return 0.0
        return round(amount + (amount * (roi_pct / 100.0)), 2)
    
    def _parse_whats_included(self, raw_data: Optional[list]) -> List[WhatsIncludedItem]:
        """Parse raw stored JSON, dicts, or strings into List[WhatsIncludedItem]."""
        if not raw_data:
            return []

        parsed: List[WhatsIncludedItem] = []
        for entry in raw_data:
            if isinstance(entry, WhatsIncludedItem):
                parsed.append(entry)
            elif isinstance(entry, dict):
                item_name = entry.get("item") or entry.get("name") or entry.get("input") or "Item"
                amt = float(entry.get("amount", 0.0) or 0.0)
                parsed.append(WhatsIncludedItem(item=item_name, amount=amt))
            elif isinstance(entry, str):
                parsed.append(WhatsIncludedItem(item=entry, amount=0.0))
        return parsed

    async def create_package(self, user: User, payload: PackageCreate) -> Package:
        if user.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only Cooperatives can create investment packages.",
            )

        package_data = payload.model_dump(exclude={"whats_included", "farmers"})
        package_data["expected_payback_date"] = payload.end_date
        package_data["farming_cycle"] = payload.farming_cycle or (
            f"{payload.start_date.isoformat()} to {payload.end_date.isoformat()}"
        )
        package_data["whats_included"] = [
            item.model_dump() for item in payload.whats_included or []
        ]
        package = Package(cooperative_id=user.id, **package_data)
        self.db.add(package)
        await self.db.flush()

        farmer_ids = [entry.farmer_id for entry in payload.farmers]
        farmers_result = await self.db.execute(
            select(Farmer).where(
                Farmer.id.in_(farmer_ids), Farmer.cooperative_id == user.id
            )
        )
        farmers = {farmer.id: farmer for farmer in farmers_result.scalars().all()}
        if len(farmers) != len(set(farmer_ids)):
            await self.db.rollback()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Every selected farmer must belong to your cooperative.",
            )

        for allocation in payload.farmers:
            farmer = farmers[allocation.farmer_id]
            assignment = PackageFarmer(
                package_id=package.id,
                farmer_id=farmer.id,
                allocated_amount=allocation.allocated_amount,
                tenure_months=payload.tenure_months,
                expected_roi=payload.expected_roi,
                status=FarmerPackageStatus.PENDING,
            )
            self.db.add(assignment)
            farmer_user_id = getattr(farmer, "user_id", farmer.id)
            self.db.add(
                Disbursement(
                    package_id=package.id,
                    cooperative_id=user.id,
                    farmer_id=farmer_user_id,
                    recorded_by_id=user.id,
                    amount=allocation.allocated_amount,
                    transaction_reference=(
                        f"DSB-{str(package.id)[:4].upper()}-"
                        f"{str(farmer.id)[:4].upper()}-{uuid.uuid4().hex[:6].upper()}"
                    ),
                    status=DisbursementStatus.PENDING,
                    notes=f"Auto-generated pending disbursement for package '{package.title}'",
                )
            )

        admin_ids = (await self.db.execute(
            select(User.id).where(User.role == UserRole.ADMIN)
        )).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.db,
                admin_id,
                "New package submitted",
                f"{user.full_name} created package '{package.title}'.",
                "PACKAGE_CREATED",
                actor_id=user.id,
                entity_type="package",
                entity_id=package.id,
                link=f"/packages/{package.id}",
            )

        await self.db.commit()
        await self.db.refresh(package)
        return package

    async def list_pending_admin_reviews(
        self, user: User, page: int = 1, page_size: int = 12
    ) -> PaginatedPackageReviewResponse:
        base_query = select(Package.id).where(
            Package.review_status == PackageReviewStatus.PENDING_ADMIN
        )
        total = (await self.db.execute(
            select(func.count()).select_from(base_query.subquery())
        )).scalar() or 0
        package_ids = (await self.db.execute(
            base_query.order_by(Package.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )).scalars().all()
        items = [
            await self.get_package_details(user=user, package_id=package_id)
            for package_id in package_ids
        ]
        return PaginatedPackageReviewResponse(
            items=items,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def admin_review_package(
        self, user: User, package_id: uuid.UUID, payload: PackageAdminReview
    ) -> Package:
        if user.role != UserRole.ADMIN:
            raise HTTPException(status_code=403, detail="Admin privileges required.")
        package = await self.db.get(Package, package_id)
        if not package:
            raise HTTPException(status_code=404, detail="Investment package not found.")
        if package.review_status != PackageReviewStatus.PENDING_ADMIN:
            raise HTTPException(
                status_code=409,
                detail="This package is no longer awaiting admin review.",
            )

        package.review_note = payload.note
        if payload.action == PackageAdminAction.APPROVE:
            package.review_status = PackageReviewStatus.APPROVED
            package.status = self._approved_status_for_package(package)
            package.proposed_changes = None
        elif payload.action == PackageAdminAction.REJECT:
            package.review_status = PackageReviewStatus.REJECTED
            package.proposed_changes = None
        else:
            changes = payload.changes
            if changes is None:
                raise HTTPException(status_code=422, detail="Package edits are required.")
            await self._validate_proposed_farmers(package, changes)
            package.proposed_changes = changes.model_dump(mode="json")
            package.review_status = PackageReviewStatus.PENDING_COOPERATIVE

        notification_title = {
            PackageAdminAction.APPROVE: "Package approved",
            PackageAdminAction.REJECT: "Package rejected",
            PackageAdminAction.PROPOSE_EDITS: "Package edits need your review",
        }[payload.action]
        notification_message = {
            PackageAdminAction.APPROVE: f"Your package '{package.title}' was approved and is open for investment.",
            PackageAdminAction.REJECT: f"Your package '{package.title}' was rejected. Review the admin note.",
            PackageAdminAction.PROPOSE_EDITS: f"An admin proposed edits to package '{package.title}'. Review and respond to the proposal.",
        }[payload.action]
        add_notification(
            self.db,
            package.cooperative_id,
            notification_title,
            notification_message,
            "PACKAGE_REVIEWED",
            actor_id=user.id,
            entity_type="package",
            entity_id=package.id,
            link=f"/packages/{package.id}",
        )
        add_audit_log(
            self.db,
            actor=user,
            action=notification_title,
            description=f"{package.title}: {payload.action.value.replace('_', ' ').title()}",
            category="Package",
            entity_type="package",
            entity_id=package.id,
        )

        await self.db.commit()
        await self.db.refresh(package)
        return package

    async def cooperative_review_package(
        self, user: User, package_id: uuid.UUID, payload: PackageCooperativeReview
    ) -> Package:
        package = await self.db.get(Package, package_id)
        if not package:
            raise HTTPException(status_code=404, detail="Investment package not found.")
        if user.role != UserRole.COOPERATIVE or package.cooperative_id != user.id:
            raise HTTPException(status_code=403, detail="You cannot review this package.")
        if package.review_status != PackageReviewStatus.PENDING_COOPERATIVE:
            raise HTTPException(
                status_code=409,
                detail="This package has no pending admin edits to review.",
            )

        if payload.accept_edits:
            if not package.proposed_changes:
                raise HTTPException(status_code=409, detail="The package edit proposal is missing.")
            changes = PackageCreate.model_validate(package.proposed_changes)
            await self._apply_package_changes(package, changes, user)
            package.review_status = PackageReviewStatus.APPROVED
            package.status = self._approved_status_for_package(package)
            package.proposed_changes = None
            if payload.note:
                package.cooperative_note = payload.note
        else:
            package.review_status = PackageReviewStatus.REJECTED
            package.proposed_changes = None
            package.cooperative_note = payload.note

        admin_ids = (await self.db.execute(
            select(User.id).where(User.role == UserRole.ADMIN)
        )).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.db,
                admin_id,
                "Cooperative responded to package edits",
                f"{package.title} was {'accepted' if payload.accept_edits else 'rejected'} by the cooperative.",
                "PACKAGE_EDITS_RESPONDED",
                actor_id=user.id,
                entity_type="package",
                entity_id=package.id,
                link=f"/packages/{package.id}",
            )
        await self.db.commit()
        await self.db.refresh(package)
        return package

    async def _validate_proposed_farmers(
        self, package: Package, changes: PackageCreate
    ) -> None:
        farmer_ids = [allocation.farmer_id for allocation in changes.farmers]
        result = await self.db.execute(
            select(Farmer.id).where(
                Farmer.id.in_(farmer_ids),
                Farmer.cooperative_id == package.cooperative_id,
            )
        )
        if set(result.scalars().all()) != set(farmer_ids):
            raise HTTPException(
                status_code=400,
                detail="Every proposed farmer must belong to the package cooperative.",
            )

    async def _apply_package_changes(
        self, package: Package, changes: PackageCreate, actor: User
    ) -> None:
        await self._validate_proposed_farmers(package, changes)
        new_allocations = {allocation.farmer_id: allocation for allocation in changes.farmers}
        assignment_rows = (await self.db.execute(
            select(PackageFarmer).where(PackageFarmer.package_id == package.id)
        )).scalars().all()
        old_assignments = {row.farmer_id: row for row in assignment_rows}
        disbursement_rows = (await self.db.execute(
            select(Disbursement).where(Disbursement.package_id == package.id)
        )).scalars().all()
        disbursements = {row.farmer_id: row for row in disbursement_rows}

        for farmer_id in set(old_assignments) - set(new_allocations):
            disbursement = disbursements.get(farmer_id)
            if disbursement and disbursement.status != DisbursementStatus.PENDING:
                raise HTTPException(
                    status_code=409,
                    detail="A farmer with a non-pending disbursement cannot be removed from this package.",
                )
            await self.db.delete(old_assignments[farmer_id])
            if disbursement:
                await self.db.delete(disbursement)

        values = changes.model_dump(exclude={"farmers", "whats_included"})
        values["expected_payback_date"] = changes.end_date
        values["farming_cycle"] = changes.farming_cycle or (
            f"{changes.start_date.isoformat()} to {changes.end_date.isoformat()}"
        )
        values["whats_included"] = [item.model_dump() for item in changes.whats_included]
        for key, value in values.items():
            setattr(package, key, value)

        for farmer_id, allocation in new_allocations.items():
            assignment = old_assignments.get(farmer_id)
            if assignment:
                assignment.allocated_amount = allocation.allocated_amount
                assignment.tenure_months = changes.tenure_months
                assignment.expected_roi = changes.expected_roi
                continue
            assignment = PackageFarmer(
                package_id=package.id,
                farmer_id=farmer_id,
                allocated_amount=allocation.allocated_amount,
                tenure_months=changes.tenure_months,
                expected_roi=changes.expected_roi,
                status=FarmerPackageStatus.PENDING,
            )
            self.db.add(assignment)
            farmer = await self.db.get(Farmer, farmer_id)
            disbursement = Disbursement(
                package_id=package.id,
                cooperative_id=package.cooperative_id,
                farmer_id=farmer.id,
                recorded_by_id=actor.id,
                amount=allocation.allocated_amount,
                transaction_reference=(
                    f"DSB-{str(package.id)[:4].upper()}-"
                    f"{str(farmer.id)[:4].upper()}-{uuid.uuid4().hex[:6].upper()}"
                ),
                status=DisbursementStatus.PENDING,
                notes=f"Auto-generated pending disbursement for package '{changes.title}'",
            )
            self.db.add(disbursement)
        for farmer_id, allocation in new_allocations.items():
            if farmer_id in disbursements:
                disbursements[farmer_id].amount = allocation.allocated_amount
            elif farmer_id in old_assignments:
                farmer = await self.db.get(Farmer, farmer_id)
                self.db.add(
                    Disbursement(
                        package_id=package.id,
                        cooperative_id=package.cooperative_id,
                        farmer_id=farmer.id,
                        recorded_by_id=actor.id,
                        amount=allocation.allocated_amount,
                        transaction_reference=(
                            f"DSB-{str(package.id)[:4].upper()}-"
                            f"{str(farmer.id)[:4].upper()}-{uuid.uuid4().hex[:6].upper()}"
                        ),
                        status=DisbursementStatus.PENDING,
                        notes=f"Auto-generated pending disbursement for package '{changes.title}'",
                    )
                )

    async def assign_farmers(
        self, user: User, package_id: uuid.UUID, payload: AssignFarmerSchema
    ) -> List[PackageFarmer]:
        # 1. Verify Package Ownership
        result = await self.db.execute(select(Package).where(Package.id == package_id))
        package = result.scalars().first()

        if not package:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment package not found.",
            )

        if user.role != UserRole.COOPERATIVE or package.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not authorized to assign farmers to this package.",
            )

        if package.review_status != PackageReviewStatus.PENDING_ADMIN:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Farmers can only be changed before admin review.",
            )

        # 2. Fetch Farmer Profiles in Batch
        unique_farmer_ids = list(set(payload.farmer_ids))
        farmers_stmt = select(Farmer).where(Farmer.id.in_(unique_farmer_ids))
        farmers_res = await self.db.execute(farmers_stmt)
        farmers = list(farmers_res.scalars().all())

        if not farmers:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="None of the specified farmer profiles were found.",
            )

        farmer_map = {farmer.id: farmer for farmer in farmers}
        found_farmer_ids = list(farmer_map.keys())

        # 3. Filter Out Farmers Already Assigned to This Package
        existing_stmt = select(PackageFarmer.farmer_id).where(
            PackageFarmer.package_id == package_id,
            PackageFarmer.farmer_id.in_(found_farmer_ids),
        )
        existing_res = await self.db.execute(existing_stmt)
        already_assigned_ids = set(existing_res.scalars().all())

        new_farmer_ids = [fid for fid in found_farmer_ids if fid not in already_assigned_ids]

        if not new_farmer_ids:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="All selected farmers are already assigned to this package.",
            )

        # 4. Create PackageFarmer & Disbursement Records for Each Farmer
        new_assignment_ids = []

        for farmer_id in new_farmer_ids:
            farmer_record = farmer_map[farmer_id]
            farmer_user_id = getattr(farmer_record, "user_id", farmer_record.id)

            # Create assignment entry
            assignment = PackageFarmer(
                package_id=package_id,
                farmer_id=farmer_id,
                allocated_amount=package.fund_amount,
                tenure_months=package.tenure_months,
                expected_roi=package.expected_roi,
                status=FarmerPackageStatus.PENDING,
            )
            self.db.add(assignment)
            await self.db.flush()  # Populates assignment.id
            new_assignment_ids.append(assignment.id)

            # Auto-generate unique disbursement reference per farmer
            tx_ref = f"DSB-{str(package_id)[:4].upper()}-{str(farmer_id)[:4].upper()}-{uuid.uuid4().hex[:6].upper()}"

            disbursement = Disbursement(
                package_id=package_id,
                cooperative_id=package.cooperative_id,
                farmer_id=farmer_user_id,
                recorded_by_id=user.id,
                amount=float(package.fund_amount),
                transaction_reference=tx_ref,
                status=DisbursementStatus.PENDING,
                notes=f"Auto-generated pending disbursement for package '{package.title}'",
            )
            self.db.add(disbursement)

        # 5. Commit Bulk Database Operations
        await self.db.commit()

        # 6. Eager-load relationships for response serialization
        query = (
            select(PackageFarmer)
            .options(
                selectinload(PackageFarmer.farmer),
                selectinload(PackageFarmer.package),
            )
            .where(PackageFarmer.id.in_(new_assignment_ids))
        )
        res = await self.db.execute(query)
        return list(res.scalars().all())

    async def get_all_packages(
        self,
        user: User,
        category: Optional[PackageCategory] = None,
        package_type: Optional[PackageType] = None,
        status_filter: Optional[PackageStatus] = None,
        cooperative_id: Optional[uuid.UUID] = None,
    ) -> List[PackageRead]:
        await self.close_expired_packages(self.db)

        query = (
            select(Package)
            .options(
                selectinload(Package.cooperative).selectinload(User.cooperative_profile),
                selectinload(Package.disbursements),
                selectinload(Package.package_farmers),
                selectinload(Package.investments),
            )
        )

        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        elif user.role == UserRole.INVESTOR:
            query = query.where(
                Package.review_status == PackageReviewStatus.APPROVED,
                Package.status.in_(self.INVESTOR_VISIBLE_STATUSES),
            )
        elif cooperative_id:
            query = query.where(Package.cooperative_id == cooperative_id)

        if category:
            query = query.where(Package.category == category)
        if package_type:
            query = query.where(Package.package_type == package_type)
        if status_filter:
            query = query.where(Package.status == status_filter)

        query = query.order_by(Package.created_at.desc())

        result = await self.db.execute(query)
        packages = result.scalars().all()

        package_reads = []
        for pkg in packages:
            fund_amt = float(pkg.fund_amount or 0.0)
            roi_val = float(pkg.expected_roi or 0.0)
            settlement_amt = self._calculate_settlement(fund_amt, roi_val)

            coop_name = (
                pkg.cooperative.cooperative_profile.cooperative_name
                if pkg.cooperative and getattr(pkg.cooperative, "cooperative_profile", None)
                else getattr(pkg, "cooperative_name", None)
            )

            package_reads.append(
                PackageRead(
                    id=pkg.id,
                    cooperative_id=pkg.cooperative_id,
                    cooperative_name=coop_name,
                    title=pkg.title,
                    package_type=pkg.package_type,
                    category=pkg.category,
                    fund_amount=fund_amt,
                    start_date=pkg.start_date,
                    end_date=pkg.end_date,
                    funding_closes_on=pkg.funding_closes_on,
                    minimum_funding_target=float(pkg.minimum_funding_target),
                    maximum_investment=float(pkg.maximum_investment),
                    minimum_investment=float(pkg.minimum_investment),
                    expected_output=pkg.expected_output,
                    expected_return_min=float(pkg.expected_return_min),
                    expected_return_max=float(pkg.expected_return_max),
                    funding_plan=build_funding_plan(fund_amt, pkg.category),
                    farming_cycle=pkg.farming_cycle,
                    short_description=pkg.short_description,
                    tenure_months=pkg.tenure_months,
                    expected_payback_date=package_settlement_date(pkg),
                    expected_roi=roi_val,
                    cooperative_share=float(pkg.cooperative_share or 0.0),
                    expected_settlement_amount=settlement_amt,
                    farmers_count=len(
                        {assignment.farmer_id for assignment in pkg.package_farmers}
                    ),
                    investors_count=len(
                        {investment.investor_id for investment in pkg.investments}
                    ),
                    current_status=self._current_status(pkg.status, pkg.review_status),
                    whats_included=self._parse_whats_included(pkg.whats_included),
                    status=pkg.status,
                    review_status=pkg.review_status,
                    review_note=pkg.review_note,
                    cooperative_note=pkg.cooperative_note,
                    proposed_changes=pkg.proposed_changes,
                    created_at=pkg.created_at,
                )
            )

        return package_reads

    async def get_package_details(
        self, user: User, package_id: uuid.UUID
    ) -> PackageDetailRead:
        await self.close_expired_packages(self.db, package_id=package_id)

        query = (
            select(Package)
            .options(
                selectinload(Package.cooperative).selectinload(User.cooperative_profile),
                selectinload(Package.package_farmers).selectinload(PackageFarmer.farmer),
                selectinload(Package.investments).selectinload(Investment.investor),
                selectinload(Package.disbursements),
            )
            .where(Package.id == package_id)
        )
        result = await self.db.execute(query)
        package = result.scalars().first()

        if not package:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment package not found.",
            )

        if user.role == UserRole.COOPERATIVE and package.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. You can only view packages created by your cooperative.",
            )

        if (
            user.role == UserRole.INVESTOR
            and (
                package.review_status != PackageReviewStatus.APPROVED
                or package.status not in self.INVESTOR_VISIBLE_STATUSES
            )
        ):
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment package not found.",
            )

        # 1. Financial & Settlement Calculations
        fund_amount = float(package.fund_amount or 0.0)
        expected_roi = float(package.expected_roi or 0.0)
        expected_settlement_amount = self._calculate_settlement(fund_amount, expected_roi)

        total_invested = sum(float(inv.amount or 0.0) for inv in package.investments)
        total_disbursed = sum(
            float(pf.allocated_amount or 0.0)
            for pf in package.package_farmers
            if pf.status == FarmerPackageStatus.DISBURSED
        )
        remaining_balance = total_invested - total_disbursed

        farmers_count = len(package.package_farmers)
        investors_count = len(package.investments)

        # 2. Role-based List Filtering & Detailed Mapping
        user_role_str = (
            user.role.value if hasattr(user.role, "value") else str(user.role)
        ).upper()

        if user_role_str == "INVESTOR" or user.role == UserRole.INVESTOR:
            assigned_farmers = []
            investors = []
        else:
            assigned_farmers = []
            payout_dates = {}
            for disbursement in package.disbursements:
                if disbursement.status != DisbursementStatus.DISBURSED:
                    continue
                disbursed_at = disbursement.disbursement_date
                if not disbursed_at:
                    continue
                payout_date = disbursed_at.date()
                existing_date = payout_dates.get(disbursement.farmer_id)
                if existing_date is None or payout_date > existing_date:
                    payout_dates[disbursement.farmer_id] = payout_date

            for pf in package.package_farmers:
                tenure_months = int(pf.tenure_months or package.tenure_months or 0)
                payout_date = payout_dates.get(pf.farmer_id)
                farmer_obj = getattr(pf, "farmer", None)
                farmer_name = (
                    getattr(pf, "name", None)
                    or (
                        f"{getattr(farmer_obj, 'first_name', '')} {getattr(farmer_obj, 'last_name', '')}".strip()
                        if farmer_obj
                        else None
                    )
                    or getattr(farmer_obj, "full_name", "Farmer")
                )
                location = (
                    getattr(pf, "location", None)
                    or getattr(farmer_obj, "state", None)
                    or getattr(farmer_obj, "address", "N/A")
                )

                assigned_farmers.append(
                    PackageFarmerDetail(
                        id=pf.id,
                        package_id=pf.package_id,
                        farmer_id=pf.farmer_id,
                        name=farmer_name,
                        location=location,
                        allocated_amount=float(pf.allocated_amount or 0.0),
                        tenure_months=tenure_months,
                        expected_roi=float(pf.expected_roi or expected_roi),
                        photo=getattr(pf, "photo", getattr(farmer_obj, "photo", None)),
                        progress_stage=getattr(pf, "progress_stage", "Growing"),
                        progress_percentage=float(getattr(pf, "progress_percentage", 0.0)),
                        payout_date=payout_date,
                        payback_date=(
                            _add_months(payout_date, tenure_months)
                            if payout_date
                            else package_settlement_date(package, farmer_id=pf.farmer_id)
                        ),
                        status=pf.status,
                    )
                )

            investors = []
            for inv in package.investments:
                inv_amount = float(inv.amount or 0.0)
                inv_settlement = self._calculate_settlement(inv_amount, expected_roi)
                inv_user = getattr(inv, "investor", None)
                inv_name = (
                    getattr(inv_user, "full_name", None)
                    or f"{getattr(inv_user, 'first_name', '')} {getattr(inv_user, 'last_name', '')}".strip()
                    or getattr(inv_user, "email", "Investor")
                ) if inv_user else "Investor"

                investors.append(
                    PackageInvestorDetail(
                        id=inv.id,
                        investor_id=inv.investor_id,
                        investor_name=inv_name,
                        amount=inv_amount,
                        expected_settlement=inv_settlement,
                        created_at=inv.created_at,
                        payback_due_date=package_settlement_date(package),
                    )
                )

        coop_name = (
            package.cooperative.cooperative_profile.cooperative_name
            if package.cooperative and getattr(package.cooperative, "cooperative_profile", None)
            else getattr(package, "cooperative_name", None)
        )
        cooperative_profile = (
            getattr(package.cooperative, "cooperative_profile", None)
            if package.cooperative else None
        )
        cooperative_verification_status = (
            getattr(package.cooperative.verification_status, "value", package.cooperative.verification_status)
            if package.cooperative else None
        )
        verified_farmers_count = 0
        if package.cooperative:
            verified_farmers_count = (
                await self.db.execute(
                    select(func.count(Farmer.id)).where(
                        Farmer.cooperative_id == package.cooperative_id,
                        Farmer.verification_status == FarmerVerificationStatus.APPROVED,
                    )
                )
            ).scalar_one()

        whats_included = self._parse_whats_included(getattr(package, "whats_included", None))

        return PackageDetailRead(
            id=package.id,
            cooperative_id=package.cooperative_id,
            cooperative_name=coop_name,
            cooperative_verification_status=cooperative_verification_status,
            cooperative_verified=(cooperative_verification_status == "approved"),
            cooperative_year_established=(
                cooperative_profile.year_established if cooperative_profile else None
            ),
            verified_farmers_count=verified_farmers_count,
            title=package.title,
            package_type=package.package_type,
            category=package.category,
            farming_cycle=package.farming_cycle,
            short_description=package.short_description,
            fund_amount=fund_amount,
            start_date=package.start_date,
            end_date=package.end_date,
            funding_closes_on=package.funding_closes_on,
            minimum_funding_target=float(package.minimum_funding_target),
            maximum_investment=float(package.maximum_investment),
            minimum_investment=float(package.minimum_investment),
            expected_output=package.expected_output,
            expected_return_min=float(package.expected_return_min),
            expected_return_max=float(package.expected_return_max),
            funding_plan=build_funding_plan(fund_amount, package.category),
            tenure_months=package.tenure_months,
            expected_payback_date=package_settlement_date(package),
            expected_roi=expected_roi,
            cooperative_share=float(package.cooperative_share or 0.0),
            expected_settlement_amount=expected_settlement_amount,
            whats_included=whats_included,  # <-- Pass parsed items list
            farmers_count=farmers_count,
            investors_count=investors_count,
            current_status=self._current_status(
                package.status, package.review_status
            ),
            status=package.status,
            review_status=package.review_status,
            review_note=package.review_note,
            cooperative_note=package.cooperative_note,
            proposed_changes=package.proposed_changes,
            financial_summary=PackageFinancialSummary(
                total_money_invested=total_invested,
                total_disbursed_to_farmers=total_disbursed,
                remaining_balance=remaining_balance,
            ),
            farmers=assigned_farmers,
            assigned_farmers=assigned_farmers,
            investors=investors,
        )

    async def get_package_investors(
        self, user: User, package_id: uuid.UUID
    ) -> List[PackageInvestorResponse]:
        user_role_str = (
            user.role.value if hasattr(user.role, "value") else str(user.role)
        ).upper()
        if user_role_str == "INVESTOR" or user.role == UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. Investors cannot view investor details.",
            )

        pkg_res = await self.db.execute(
            select(Package)
            .options(selectinload(Package.disbursements))
            .where(Package.id == package_id)
        )
        package = pkg_res.scalars().first()

        if not package:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Investment package not found.",
            )

        if user.role == UserRole.COOPERATIVE and package.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Access denied. You can only view investors for your own packages.",
            )

        query = (
            select(Investment)
            .options(selectinload(Investment.investor))
            .where(Investment.package_id == package_id)
        )
        result = await self.db.execute(query)
        investments = result.scalars().all()

        return [
            PackageInvestorResponse(
                id=inv.id,
                investor_id=inv.investor_id,
                investor_name=f"{getattr(inv.investor, 'first_name', '') or ''} {getattr(inv.investor, 'last_name', '') or ''}".strip()
                or inv.investor.email,
                email=inv.investor.email,
                investor_type=getattr(inv.investor, "investor_type", None),
                amount=float(inv.amount),
                invested_at=inv.created_at,
                payback_due_date=package_settlement_date(package),
            )
            for inv in investments
        ]

    async def update_package(
        self, user: User, package_id: uuid.UUID, payload: PackageUpdate
    ) -> Package:
        package = await self.db.get(Package, package_id)

        if not package:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"No package with ID '{package_id}' was found.",
            )

        if user.role != UserRole.COOPERATIVE or package.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not authorized to update this package.",
            )

        if package.review_status != PackageReviewStatus.PENDING_ADMIN:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Packages can only be edited directly before admin review.",
            )

        update_data = payload.model_dump(exclude_unset=True)
        if "whats_included" in update_data and update_data["whats_included"] is not None:
            update_data["whats_included"] = [
                item.model_dump()
                for item in payload.whats_included or []
            ]

        target_type = update_data.get("package_type", package.package_type)
        target_amount = update_data.get("fund_amount", package.fund_amount)

        start_date = update_data.get("start_date", package.start_date)
        end_date = update_data.get("end_date", package.end_date)
        funding_closes_on = update_data.get(
            "funding_closes_on", package.funding_closes_on
        )
        if end_date <= start_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="end_date must be after start_date.",
            )
        if funding_closes_on >= start_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="funding_closes_on must be before start_date.",
            )
        minimum_investment = update_data.get(
            "minimum_investment", package.minimum_investment
        )
        maximum_investment = update_data.get(
            "maximum_investment", package.maximum_investment
        )
        minimum_funding_target = update_data.get(
            "minimum_funding_target", package.minimum_funding_target
        )
        expected_return_min = update_data.get(
            "expected_return_min", package.expected_return_min
        )
        expected_return_max = update_data.get(
            "expected_return_max", package.expected_return_max
        )
        if minimum_investment > maximum_investment:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="minimum_investment cannot exceed maximum_investment.",
            )
        if maximum_investment > target_amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="maximum_investment cannot exceed total package amount.",
            )
        if minimum_funding_target > target_amount:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="minimum_funding_target cannot exceed total package amount.",
            )
        if expected_return_min > expected_return_max:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="expected_return_min cannot exceed expected_return_max.",
            )
        if "end_date" in update_data and "expected_payback_date" not in update_data:
            update_data["expected_payback_date"] = end_date

        min_amounts = {
            PackageType.STARTER: 100.00,
            PackageType.GROWTH: 300.00,
            PackageType.COMMERCIAL: 500.00,
        }
        min_required = min_amounts.get(target_type, 0.0)
        if target_amount < min_required:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Fund amount for {target_type.value} must be at least ₦{min_required:,.2f}",
            )

        for key, value in update_data.items():
            setattr(package, key, value)

        investor_ids = (await self.db.execute(
            select(Investment.investor_id)
            .where(Investment.package_id == package.id)
            .distinct()
        )).scalars().all()
        if update_data:
            for investor_id in set(investor_ids) - {user.id}:
                add_notification(
                    self.db,
                    investor_id,
                    "Package updated",
                    f"Package '{package.title}' has been updated.",
                    "PACKAGE_UPDATED",
                    actor_id=user.id,
                    entity_type="package",
                    entity_id=package.id,
                    link=f"/packages/{package.id}",
                )

        await self.db.commit()
        await self.db.refresh(package)

        return package
