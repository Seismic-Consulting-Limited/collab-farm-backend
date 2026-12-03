import math
import uuid
from datetime import date
from typing import Dict, List, Optional, Union
from fastapi import HTTPException, UploadFile, status
from sqlalchemy import cast, func, or_, select, String
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.farmer_model import (
    Farm,
    Farmer,
    FarmerVerificationStatus,
    FarmingCategory,
    FarmStatus,
    Gender,
)
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.models.package_model import Package, PackageFarmer
from app.models.settlement_model import Settlement, SettlementStatus
from app.models.user_model import User, UserRole
from app.utils.settlement_dates import package_settlement_date
from app.schemas.farmer_schema import (
    FarmCreate,
    FarmStatusUpdate,
    FarmerInvestmentRead,
    FarmerInvestmentStatus,
    FarmerActivityRead,
    FarmerPerformanceSummary,
    FarmerRead,
    FarmerDirectoryItem,
    FarmerDirectoryMetrics,
    FarmerDirectoryResponse,
    PaginatedFarmerResponse,
)
from app.utils.cloudinary import upload_kyc_document
from app.services.notification_service import add_notification
from app.services.audit_log_service import add_audit_log


class FarmerService:
    def __init__(self, db: AsyncSession):
        self.db = db

    async def _has_active_investment(self, farmer_id: uuid.UUID) -> bool:
        # Helper to verify if a farmer is linked to any active investment
        stmt = (
            select(Investment.id)
            .join(PackageFarmer, Investment.package_id == PackageFarmer.package_id)
            .where(
                PackageFarmer.farmer_id == farmer_id,
                Investment.status == InvestmentStatus.ACTIVE,
            )
            .limit(1)
        )
        res = await self.db.execute(stmt)
        return res.scalar_one_or_none() is not None

    async def fetch_farmer_with_relations(self, farmer_id: uuid.UUID) -> Farmer:
        result = await self.db.execute(
            select(Farmer)
            .options(
                selectinload(Farmer.farms),
                selectinload(Farmer.cooperative).selectinload(
                    User.cooperative_profile
                ),
            )
            .where(Farmer.id == farmer_id)
        )
        farmer = result.scalars().first()
        if not farmer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Farmer profile with ID '{farmer_id}' not found.",
            )
        return farmer

    async def list_farmers_for_admin_review(
        self, page: int = 1, page_size: int = 12
    ) -> PaginatedFarmerResponse:
        base_query = select(Farmer).where(
            Farmer.verification_status == FarmerVerificationStatus.PENDING
        )
        total = (await self.db.execute(
            select(func.count()).select_from(base_query.subquery())
        )).scalar() or 0
        result = await self.db.execute(
            base_query.options(
                selectinload(Farmer.farms),
                selectinload(Farmer.cooperative).selectinload(
                    User.cooperative_profile
                ),
            )
            .order_by(Farmer.created_at.asc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        farmers = result.scalars().unique().all()
        return PaginatedFarmerResponse(
            items=[FarmerRead.model_validate(farmer) for farmer in farmers],
            total=total,
            page=page,
            page_size=page_size,
            total_pages=math.ceil(total / page_size) if total else 0,
        )

    async def review_farmer(
        self,
        farmer_id: uuid.UUID,
        approved: bool,
        admin: User,
        note: Optional[str] = None,
    ) -> Farmer:
        farmer = await self.db.get(Farmer, farmer_id)
        if not farmer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Farmer profile with ID '{farmer_id}' not found.",
            )
        farmer.verification_status = (
            FarmerVerificationStatus.APPROVED
            if approved else FarmerVerificationStatus.REJECTED
        )
        farmer.verification_note = note
        decision = "approved" if approved else "rejected"
        add_notification(
            self.db,
            farmer.cooperative_id,
            f"Farmer verification {decision}",
            f"{farmer.full_name}'s profile was {decision} by an admin."
            + (f" Note: {note}" if note else ""),
            "FARMER_VERIFICATION",
            actor_id=admin.id,
            entity_type="farmer",
            entity_id=farmer.id,
            link=f"/farmers/{farmer.id}",
        )
        add_audit_log(
            self.db,
            actor=admin,
            action=f"Verification {decision}",
            description=(
                f"{farmer.full_name} (Farmer): Submitted to "
                f"{'Verified' if approved else 'Rejected'}"
            ),
            category="User verification",
            entity_type="farmer",
            entity_id=farmer.id,
        )
        await self.db.commit()
        return await self.fetch_farmer_with_relations(farmer_id)

    async def get_directory(
        self,
        user: User,
        cooperative_id: Optional[uuid.UUID] = None,
        search: Optional[str] = None,
        crop_type: Optional[str] = None,
        status_filter: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> FarmerDirectoryResponse:
        if user.role == UserRole.COOPERATIVE:
            cooperative_id = user.id
        base_query = select(Farmer)

        if cooperative_id:
            base_query = base_query.where(
                Farmer.cooperative_id == cooperative_id
            )

        # --- 1. Top Bar Directory Metrics ---
        total_stmt = select(func.count()).select_from(base_query.subquery())
        verified_stmt = select(func.count()).select_from(
            base_query.where(
                Farmer.verification_status == FarmerVerificationStatus.APPROVED
            ).subquery()
        )
        pending_stmt = select(func.count()).select_from(
            base_query.where(
                Farmer.verification_status == FarmerVerificationStatus.PENDING
            ).subquery()
        )

        total_farmers = (await self.db.execute(total_stmt)).scalar() or 0
        verified_farmers = (await self.db.execute(verified_stmt)).scalar() or 0
        pending_verification = (await self.db.execute(pending_stmt)).scalar() or 0

        metrics = FarmerDirectoryMetrics(
            total_farmers=total_farmers,
            verified_farmers=verified_farmers,
            pending_verification=pending_verification,
            removed_farmers=0,
        )

        # --- 2. Filter & Search Logic ---
        filtered_query = base_query.options(selectinload(Farmer.farms))

        if status_filter:
            norm_status = status_filter.strip().upper()
            if norm_status == "VERIFIED":
                filtered_query = filtered_query.where(
                    Farmer.verification_status == FarmerVerificationStatus.APPROVED
                )
            elif norm_status in ["PENDING", "NOT_VERIFIED"]:
                filtered_query = filtered_query.where(
                    Farmer.verification_status == FarmerVerificationStatus.PENDING
                )
            elif norm_status == "REJECTED":
                filtered_query = filtered_query.where(
                    Farmer.verification_status == FarmerVerificationStatus.REJECTED
                )

        has_crop_filter = crop_type and crop_type.lower() != "all"
        has_search_filter = bool(search and search.strip())

        # Safely join farms ONCE if crop or search filters are active
        if has_crop_filter or has_search_filter:
            filtered_query = filtered_query.outerjoin(Farmer.farms)

        if has_crop_filter:
            norm_crop = crop_type.strip().lower().replace(" ", "_")
            filtered_query = filtered_query.where(
                or_(
                    cast(Farmer.farming_category, String).ilike(
                        f"%{norm_crop}%"),
                    cast(Farm.farming_category, String).ilike(
                        f"%{norm_crop}%"),
                    Farm.name.ilike(f"%{crop_type}%"),
                )
            )

        if has_search_filter:
            pattern = f"%{search.strip()}%"
            filtered_query = filtered_query.where(
                or_(
                    Farmer.full_name.ilike(pattern),
                    Farmer.nin.ilike(pattern),
                    Farmer.phone_number.ilike(pattern),
                    cast(Farmer.farming_category, String).ilike(pattern),
                    cast(Farm.farming_category, String).ilike(pattern),
                    Farm.name.ilike(pattern),
                )
            )

        # Get total matching record count
        count_stmt = select(func.count()).select_from(
            filtered_query.distinct().subquery()
        )
        total_filtered = (await self.db.execute(count_stmt)).scalar() or 0

        # --- 3. Pagination ---
        offset = (page - 1) * page_size
        paginated_query = (
            filtered_query.distinct()
            .order_by(Farmer.created_at.desc())
            .offset(offset)
            .limit(page_size)
        )

        result = await self.db.execute(paginated_query)
        farmers = result.scalars().unique().all()

        items = []
        for farmer in farmers:
            raw_cat = None
            if farmer.farming_category:
                raw_cat = farmer.farming_category
            elif farmer.farms and farmer.farms[0].farming_category:
                raw_cat = farmer.farms[0].farming_category

            category_val = "No Category"
            if raw_cat:
                str_cat = raw_cat.value if isinstance(
                    raw_cat, FarmingCategory) else str(raw_cat)
                category_val = str_cat.replace("_", " ").title()

            items.append(
                FarmerDirectoryItem(
                    id=farmer.id,
                    full_name=farmer.full_name,
                    photo=farmer.photo,
                    farming_category=category_val,
                    phone_number=farmer.phone_number,
                    date_added=farmer.date_added,
                    status={
                        FarmerVerificationStatus.APPROVED: "Verified",
                        FarmerVerificationStatus.PENDING: "Pending",
                        FarmerVerificationStatus.REJECTED: "Rejected",
                    }[farmer.verification_status],
                )
            )

        total_pages = (
            math.ceil(total_filtered / page_size) if page_size > 0 else 1
        )

        return FarmerDirectoryResponse(
            metrics=metrics,
            items=items,
            total=total_filtered,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
        )

    async def add_farmer(
        self,
        user: User,
        first_name: str,
        last_name: str,
        date_of_birth: date,
        email: str,
        nin: str,
        gender: Gender,
        years_of_experience: int,
        terms_accepted: bool,
        id_photo: UploadFile,
        phone_number: Optional[str] = None,
        account_number: Optional[str] = None,
        account_name: Optional[str] = None,
        bank_name: Optional[str] = None,
        farming_category: Optional[Union[FarmingCategory, str]] = None,
        photo: Optional[UploadFile] = None,
        additional_info: Optional[str] = None,
    ) -> Farmer:
        if user.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives are permitted to register farmers.",
            )

        if not (nin.isascii() and nin.isdigit() and len(nin) == 11):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="NIN must consist of exactly 11 numeric digits.",
            )
        if not terms_accepted:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="The farmer must accept the agreement terms.",
            )
        if years_of_experience < 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Years of experience cannot be negative.",
            )
        if date_of_birth >= date.today():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Date of birth must be in the past.",
            )
        if farming_category is None:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Farming category is required.",
            )

        if isinstance(farming_category, str):
            clean_cat = farming_category.strip().lower().replace(" ", "_")
            try:
                farming_category = FarmingCategory(clean_cat)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid farming category: '{farming_category}'",
                )

        photo_url = None
        if photo:
            photo_res = await upload_kyc_document(
                photo, "collabfarm/farmer_photos"
            )
            photo_url = photo_res.get("secure_url")
        id_photo_res = await upload_kyc_document(
            id_photo, "collabfarm/farmer_ids"
        )

        # Extract enum string values safely
        cat_val = (
            farming_category.value
            if hasattr(farming_category, "value")
            else farming_category
        )
        gender_val = gender.value if hasattr(gender, "value") else gender

        farmer = Farmer(
            cooperative_id=user.id,
            first_name=first_name,
            last_name=last_name,
            full_name=f"{first_name} {last_name}".strip(),
            date_of_birth=date_of_birth,
            email=email,
            nin=nin,
            phone_number=phone_number,
            account_number=account_number,
            account_name=account_name,
            bank_name=bank_name,
            gender=gender_val,
            farming_category=cat_val,
            photo=photo_url,
            id_photo=id_photo_res["secure_url"],
            years_of_experience=years_of_experience,
            terms_accepted=terms_accepted,
            additional_info=additional_info,
        )
        self.db.add(farmer)
        await self.db.flush()
        admin_ids = (await self.db.execute(
            select(User.id).where(User.role == UserRole.ADMIN)
        )).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.db,
                admin_id,
                "Farmer profile added",
                f"{farmer.full_name} was registered by your cooperative.",
                "FARMER_CREATED",
                actor_id=user.id,
                entity_type="farmer",
                entity_id=farmer.id,
                link=f"/farmers/{farmer.id}",
            )
        cat_label = str(getattr(cat_val, "value", cat_val) or "General").replace("_", " ").title()
        add_audit_log(
            self.db,
            actor=user,
            action="Farmer added",
            description=f"{farmer.full_name} added. Farming category: {cat_label}",
            category="Farmer",
            entity_type="farmer",
            entity_id=farmer.id,
        )
        await self.db.commit()
        return await self.fetch_farmer_with_relations(farmer.id)
    
    
    async def list_farmers(
        self,
        search: Optional[str] = None,
        farming_category: Optional[Union[FarmingCategory, str]] = None,
        cooperative_id: Optional[uuid.UUID] = None,
        page: int = 1,
        page_size: int = 12,
    ) -> PaginatedFarmerResponse:
        base_query = select(Farmer).options(
            selectinload(Farmer.farms),
            selectinload(Farmer.cooperative).selectinload(
                User.cooperative_profile
            ),
        )

        if cooperative_id:
            base_query = base_query.where(
                Farmer.cooperative_id == cooperative_id)

        has_cat_filter = bool(farming_category)
        has_search_filter = bool(search and search.strip())

        # Join farms once if filtering by category or searching
        if has_cat_filter or has_search_filter:
            base_query = base_query.outerjoin(Farmer.farms)

        if has_cat_filter:
            cat_str = (
                farming_category.value
                if isinstance(farming_category, FarmingCategory)
                else str(farming_category).strip().lower().replace(" ", "_")
            )
            base_query = base_query.where(
                or_(
                    cast(Farmer.farming_category, String).ilike(
                        f"%{cat_str}%"),
                    cast(Farm.farming_category, String).ilike(f"%{cat_str}%"),
                )
            )

        if has_search_filter:
            pattern = f"%{search.strip()}%"
            base_query = base_query.where(
                or_(
                    Farmer.full_name.ilike(pattern),
                    Farmer.phone_number.ilike(pattern),
                    Farmer.nin.ilike(pattern),
                )
            )

        count_stmt = select(func.count()).select_from(
            base_query.distinct().subquery()
        )
        total = (await self.db.execute(count_stmt)).scalar() or 0

        offset = (page - 1) * page_size
        query = (
            base_query.distinct()
            .order_by(Farmer.created_at.desc())
            .offset(offset)
            .limit(page_size)
        )
        result = await self.db.execute(query)
        farmers = result.scalars().unique().all()

        total_pages = math.ceil(total / page_size) if page_size > 0 else 1
        investments_by_farmer = await self._get_farmer_investments_by_ids(
            [farmer.id for farmer in farmers]
        )
        farmer_reads = [
            FarmerRead.model_validate(farmer).model_copy(
                update={
                    "farmer_investments": investments_by_farmer.get(farmer.id, [])
                }
            )
            for farmer in farmers
        ]

        return PaginatedFarmerResponse(
            items=farmer_reads,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
        )

    async def get_farmer_profile(
        self, farmer_id: uuid.UUID, user: Optional[User] = None
    ) -> FarmerRead:
        farmer = await self.fetch_farmer_with_relations(farmer_id)
        if user and user.role == UserRole.COOPERATIVE and farmer.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are not authorized to view this farmer's profile.",
            )
        investments = await self.get_farmer_investments(farmer_id)
        activities = await self._get_recent_farmer_activities(farmer)
        performance_summary = await self._get_farmer_performance_summary(farmer_id)
        return FarmerRead.model_validate(farmer).model_copy(
            update={
                "farmer_investments": investments,
                "performance_summary": performance_summary,
                "recent_activities": activities,
            }
        )

    async def _get_farmer_performance_summary(
        self, farmer_id: uuid.UUID
    ) -> FarmerPerformanceSummary:
        loan_rows = (
            await self.db.execute(
                select(Disbursement.amount, Package.expected_roi)
                .join(Package, Package.id == Disbursement.package_id)
                .where(
                    Disbursement.farmer_id == farmer_id,
                    Disbursement.status.in_(
                        [DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED]
                    ),
                )
            )
        ).all()

        borrowed = sum(float(amount or 0) for amount, _ in loan_rows)
        repayment_due = sum(
            float(amount or 0) * (1 + float(roi or 0) / 100)
            for amount, roi in loan_rows
        )
        repaid = float(
            await self.db.scalar(
                select(func.coalesce(func.sum(Settlement.amount_settled), 0)).where(
                    Settlement.farmer_id == farmer_id,
                    Settlement.status == SettlementStatus.SETTLED,
                )
            )
            or 0
        )

        return FarmerPerformanceSummary(
            total_loans_taken=len(loan_rows),
            total_amount_borrowed=round(borrowed, 2),
            total_amount_repaid=round(repaid, 2),
            repayment_rate=round(repaid / repayment_due * 100, 1)
            if repayment_due > 0
            else 0.0,
        )

    async def _get_recent_farmer_activities(
        self, farmer: Farmer, limit: int = 12
    ) -> List[FarmerActivityRead]:
        activities = [
            FarmerActivityRead(
                activity_type="farmer_registered",
                description="Farmer profile registered",
                occurred_at=farmer.created_at,
            )
        ]
        if farmer.updated_at and farmer.updated_at > farmer.created_at:
            activities.append(
                FarmerActivityRead(
                    activity_type="farmer_updated",
                    description="Farmer profile updated",
                    occurred_at=farmer.updated_at,
                )
            )

        farm_rows = (
            await self.db.execute(
                select(Farm)
                .where(Farm.farmer_id == farmer.id)
                .order_by(Farm.updated_at.desc())
                .limit(limit)
            )
        ).scalars().all()
        for farm in farm_rows:
            activities.append(
                FarmerActivityRead(
                    activity_type="farm_added",
                    description=f"Farm '{farm.name}' added",
                    occurred_at=farm.created_at,
                )
            )
            if farm.updated_at and farm.updated_at > farm.created_at:
                activities.append(
                    FarmerActivityRead(
                        activity_type="farm_updated",
                        description=f"Farm '{farm.name}' updated",
                        occurred_at=farm.updated_at,
                        status=str(getattr(farm.status, "value", farm.status)),
                    )
                )

        package_rows = (
            await self.db.execute(
                select(PackageFarmer, Package.title)
                .join(Package, Package.id == PackageFarmer.package_id)
                .where(PackageFarmer.farmer_id == farmer.id)
                .order_by(PackageFarmer.updated_at.desc())
                .limit(limit)
            )
        ).all()
        for assignment, package_title in package_rows:
            activities.append(
                FarmerActivityRead(
                    activity_type="package_assignment",
                    description=f"Added to package '{package_title}'",
                    occurred_at=assignment.updated_at or assignment.created_at,
                    status=str(getattr(assignment.status, "value", assignment.status)),
                    amount=float(assignment.allocated_amount or 0),
                )
            )

        disbursement_rows = (
            await self.db.execute(
                select(Disbursement, Package.title)
                .join(Package, Package.id == Disbursement.package_id)
                .where(Disbursement.farmer_id == farmer.id)
                .order_by(Disbursement.updated_at.desc())
                .limit(limit)
            )
        ).all()
        for disbursement, package_title in disbursement_rows:
            activities.append(
                FarmerActivityRead(
                    activity_type="disbursement",
                    description=f"Disbursement for package '{package_title}'",
                    occurred_at=disbursement.updated_at or disbursement.created_at,
                    status=str(getattr(disbursement.status, "value", disbursement.status)),
                    amount=float(disbursement.amount or 0),
                )
            )

        settlement_rows = (
            await self.db.execute(
                select(Settlement, Package.title)
                .join(Package, Package.id == Settlement.package_id)
                .where(Settlement.farmer_id == farmer.id)
                .order_by(Settlement.updated_at.desc())
                .limit(limit)
            )
        ).all()
        for settlement, package_title in settlement_rows:
            activities.append(
                FarmerActivityRead(
                    activity_type="settlement",
                    description=f"Settlement for package '{package_title}'",
                    occurred_at=settlement.updated_at or settlement.created_at,
                    status=str(getattr(settlement.status, "value", settlement.status)),
                    amount=float(settlement.amount_settled or 0),
                )
            )

        activities.sort(key=lambda activity: activity.occurred_at, reverse=True)
        return activities[:limit]

    async def get_farmer_investments(
        self, farmer_id: uuid.UUID, user: Optional[User] = None
    ) -> List[FarmerInvestmentRead]:
        if user and user.role == UserRole.COOPERATIVE:
            farmer = await self.fetch_farmer_with_relations(farmer_id)
            if farmer.cooperative_id != user.id:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="You are not authorized to view this farmer's investments.",
                )
        investments_by_farmer = await self._get_farmer_investments_by_ids(
            [farmer_id]
        )
        return investments_by_farmer.get(farmer_id, [])

    async def _get_farmer_investments_by_ids(
        self, farmer_ids: List[uuid.UUID]
    ) -> Dict[uuid.UUID, List[FarmerInvestmentRead]]:
        if not farmer_ids:
            return {}

        stmt = (
            select(Disbursement, Package)
            .join(Package, Package.id == Disbursement.package_id)
            .where(
                Disbursement.farmer_id.in_(farmer_ids),
                Disbursement.tranche_number.is_not(None),
            )
            .order_by(Disbursement.disbursement_date.desc())
        )
        result = await self.db.execute(stmt)
        rows = result.all()
        if not rows:
            return {}

        disbursement_ids = [disbursement.id for disbursement, _ in rows]
        settled_ids = set(
            (await self.db.execute(
                select(Settlement.disbursement_id).where(
                    Settlement.disbursement_id.in_(disbursement_ids),
                    Settlement.status == SettlementStatus.SETTLED,
                )
            )).scalars().all()
        )

        today = date.today()
        investments_by_farmer: Dict[uuid.UUID, List[FarmerInvestmentRead]] = {
            farmer_id: [] for farmer_id in farmer_ids
        }
        for disbursement, package in rows:
            amount = float(disbursement.amount or 0.0)
            roi = float(package.expected_roi or 0.0)
            due_date = package_settlement_date(package, [disbursement])

            if disbursement.id in settled_ids:
                investment_status = FarmerInvestmentStatus.REPAID
            elif (
                disbursement.status == DisbursementStatus.DISBURSED
                and due_date < today
            ):
                investment_status = FarmerInvestmentStatus.OVERDUE
            elif disbursement.status == DisbursementStatus.DISBURSED:
                investment_status = FarmerInvestmentStatus.DISBURSED
            else:
                investment_status = FarmerInvestmentStatus.IN_PROGRESS

            loan_date = (
                disbursement.disbursement_date
                if disbursement.status == DisbursementStatus.DISBURSED
                else None
            )
            investments_by_farmer.setdefault(disbursement.farmer_id, []).append(
                FarmerInvestmentRead(
                    loan_id=disbursement.loan_code,
                    package_id=package.id,
                    package_title=package.title,
                    loan_amount=amount,
                    repayment_amount=round(amount * (1 + roi / 100), 2),
                    loan_date=loan_date,
                    due_date=due_date,
                    status=investment_status,
                )
            )
        return investments_by_farmer

    async def update_farmer(
        self,
        farmer_id: uuid.UUID,
        user: User,
        full_name: Optional[str] = None,
        first_name: Optional[str] = None,
        last_name: Optional[str] = None,
        date_of_birth: Optional[date] = None,
        email: Optional[str] = None,
        nin: Optional[str] = None,
        phone_number: Optional[str] = None,
        account_number: Optional[str] = None,
        account_name: Optional[str] = None,
        bank_name: Optional[str] = None,
        gender: Optional[Gender] = None,
        farming_category: Optional[Union[FarmingCategory, str]] = None,
        additional_info: Optional[str] = None,
        photo: Optional[UploadFile] = None,
        id_photo: Optional[UploadFile] = None,
        years_of_experience: Optional[int] = None,
    ) -> Farmer:
        farmer = await self.db.get(Farmer, farmer_id)

        if not farmer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Farmer profile with ID '{farmer_id}' not found.",
            )

        if user.role != UserRole.COOPERATIVE or farmer.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are only authorized to modify farmers registered under your cooperative.",
            )

        if await self._has_active_investment(farmer_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot edit farmer profile while they have active investments.",
            )

        if nin is not None and not (nin.isascii() and nin.isdigit() and len(nin) == 11):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="NIN must consist of exactly 11 numeric digits.",
            )
        if date_of_birth is not None and date_of_birth >= date.today():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Date of birth must be in the past.",
            )

        if isinstance(farming_category, str):
            clean_cat = farming_category.strip().lower().replace(" ", "_")
            try:
                farming_category = FarmingCategory(clean_cat)
            except ValueError:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Invalid farming category: '{farming_category}'",
                )

        update_fields = {
            "nin": nin,
            "date_of_birth": date_of_birth,
            "email": email,
            "phone_number": phone_number,
            "account_number": account_number,
            "account_name": account_name,
            "bank_name": bank_name,
            "gender": gender,
            "farming_category": farming_category,
            "additional_info": additional_info,
            "years_of_experience": years_of_experience,
        }

        if first_name is not None:
            farmer.first_name = first_name
        if last_name is not None:
            farmer.last_name = last_name
        if first_name is not None or last_name is not None:
            farmer.full_name = f"{farmer.first_name or ''} {farmer.last_name or ''}".strip()
        elif full_name is not None:
            farmer.full_name = full_name

        previous_category = getattr(farmer.farming_category, "value", farmer.farming_category)
        for key, value in update_fields.items():
            if value is not None:
                setattr(farmer, key, value)

        if photo:
            photo_res = await upload_kyc_document(
                photo, "collabfarm/farmer_photos"
            )
            farmer.photo = photo_res["secure_url"]
        if id_photo:
            id_photo_res = await upload_kyc_document(
                id_photo, "collabfarm/farmer_ids"
            )
            farmer.id_photo = id_photo_res["secure_url"]

        new_category = getattr(farmer.farming_category, "value", farmer.farming_category)
        if previous_category != new_category and previous_category and new_category:
            desc = (
                f"Farming category: {str(previous_category).replace('_', ' ').title()} "
                f"to {str(new_category).replace('_', ' ').title()}"
            )
        else:
            desc = f"{farmer.full_name} profile details updated."
        add_audit_log(
            self.db,
            actor=user,
            action="Farmer details updated",
            description=desc,
            category="Farmer",
            entity_type="farmer",
            entity_id=farmer.id,
        )

        await self.db.commit()
        return await self.fetch_farmer_with_relations(farmer.id)

    async def delete_farmer(self, farmer_id: uuid.UUID, user: User) -> None:
        farmer = await self.db.get(Farmer, farmer_id)

        if not farmer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"Farmer profile with ID '{farmer_id}' not found.",
            )

        if user.role != UserRole.COOPERATIVE or farmer.cooperative_id != user.id:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You are only authorized to delete farmers registered under your cooperative.",
            )

        if await self._has_active_investment(farmer_id):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cannot delete farmer profile while they have active investments.",
            )

        await self.db.delete(farmer)
        await self.db.commit()
        return None

    async def add_farm_to_farmer(
        self, cooperative_id: uuid.UUID, farmer_id: uuid.UUID, farm_data: FarmCreate
    ) -> Farm:
        stmt = select(Farmer).where(
            Farmer.id == farmer_id, Farmer.cooperative_id == cooperative_id
        )
        res = await self.db.execute(stmt)
        farmer = res.scalar_one_or_none()

        if not farmer:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Farmer not found in this cooperative.",
            )

        status_val = (
            farm_data.status.value
            if hasattr(farm_data.status, "value")
            else farm_data.status
        )

        new_farm = Farm(
            farmer_id=farmer_id,
            name=farm_data.name,
            location=farm_data.location,
            size_in_hectares=farm_data.size_in_hectares,
            farming_category=farmer.farming_category or FarmingCategory.OTHERS,
            status=status_val,
        )
        self.db.add(new_farm)
        await self.db.commit()
        await self.db.refresh(new_farm)
        return new_farm

    async def update_farm_status(
        self,
        cooperative_id: uuid.UUID,
        farm_id: uuid.UUID,
        status_update: FarmStatusUpdate,
    ) -> Farm:
        stmt = (
            select(Farm)
            .join(Farmer, Farm.farmer_id == Farmer.id)
            .where(Farm.id == farm_id, Farmer.cooperative_id == cooperative_id)
        )
        res = await self.db.execute(stmt)
        farm = res.scalar_one_or_none()

        if not farm:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Farm record not found.",
            )

        farm.status = status_update.status
        await self.db.commit()
        await self.db.refresh(farm)
        return farm

    async def get_farmer_farms(
        self,
        cooperative_id: uuid.UUID,
        farmer_id: uuid.UUID,
        active_only: bool = False,
    ) -> List[Farm]:
        stmt = (
            select(Farm)
            .join(Farmer, Farm.farmer_id == Farmer.id)
            .where(
                Farm.farmer_id == farmer_id,
                Farmer.cooperative_id == cooperative_id,
            )
        )

        if active_only:
            stmt = stmt.where(Farm.status == FarmStatus.ACTIVE)

        res = await self.db.execute(stmt)
        return list(res.scalars().all())
