
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import List, Optional

from fastapi import HTTPException, status
from sqlalchemy import func, select, or_
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.audit_log_model import AuditLog
from app.models.farmer_model import Farmer, Farm, FarmerVerificationStatus
from app.models.package_model import Package, PackageFarmer
from app.models.profile_model import CooperativeProfile
from app.models.user_model import User, UserRole
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.settlement_model import Settlement, SettlementStatus

from app.schemas.cooperative_dashboard_schema import (
    CooperativeDashboardResponse,
    CooperativeReportResponse,
    CooperativeAuditLogResponse,
    FarmingCategoryBreakdown,
    DashboardKpis,
    InvestmentStatusSummary,
    KpiCard,
    MonthlyRoiPoint,
    RecentFarmerItem,
)


class DashboardService:
    def __init__(self, db: AsyncSession):
        self.db = db

    def _validate_cooperative(self, user: User):
        if user.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="This resource is only available to Cooperative accounts.",
            )

    @staticmethod
    def _date_filters(start_date: Optional[date], end_date: Optional[date]):
        """Convert inclusive date filters into UTC datetime boundaries."""
        if start_date and end_date and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="start_date cannot be later than end_date.",
            )

        filters = []

        if start_date:
            start_datetime = datetime.combine(
                start_date, datetime.min.time(), tzinfo=timezone.utc
            )
            filters.append(start_datetime)

        if end_date:
            # Exclusive upper boundary includes the entire end date.
            end_datetime = datetime.combine(
                end_date + timedelta(days=1),
                datetime.min.time(),
                tzinfo=timezone.utc,
            )
            filters.append(end_datetime)

        return filters

    async def get_cooperative_dashboard(
        self, user: User
    ) -> CooperativeDashboardResponse:
        self._validate_cooperative(user)

        # Fetch Cooperative Profile Name
        coop_profile_res = await self.db.execute(
            select(CooperativeProfile).where(
                CooperativeProfile.user_id == user.id
            )
        )
        coop_profile = coop_profile_res.scalars().first()
        coop_name = (
            coop_profile.cooperative_name if coop_profile else "Cooperative"
        )

        thirty_days_ago = datetime.now(timezone.utc) - timedelta(days=30)

        # Farmers associated directly or through this cooperative's packages.
        coop_farmer_ids_stmt = select(Farmer.id).where(
            or_(
                Farmer.cooperative_id == user.id,
                Farmer.id.in_(
                    select(PackageFarmer.farmer_id)
                    .join(Package, PackageFarmer.package_id == Package.id)
                    .where(Package.cooperative_id == user.id)
                ),
            )
        )

        # 1. Total Farmers
        total_farmers = await self.db.scalar(
            select(func.count(func.distinct(Farmer.id))).where(
                Farmer.id.in_(coop_farmer_ids_stmt)
            )
        ) or 0

        farmers_added_30d = await self.db.scalar(
            select(func.count(func.distinct(Farmer.id))).where(
                Farmer.id.in_(coop_farmer_ids_stmt),
                Farmer.created_at >= thirty_days_ago,
            )
        ) or 0

        # 2. Verified Farmers
        verified_farmers = await self.db.scalar(
            select(func.count(func.distinct(Farmer.id))).where(
                Farmer.id.in_(coop_farmer_ids_stmt),
                Farmer.verification_status == FarmerVerificationStatus.APPROVED,
            )
        ) or 0

        verified_30d = await self.db.scalar(
            select(func.count(func.distinct(Farmer.id))).where(
                Farmer.id.in_(coop_farmer_ids_stmt),
                Farmer.verification_status == FarmerVerificationStatus.APPROVED,
                Farmer.created_at >= thirty_days_ago,
            )
        ) or 0

        # 3. Packages created by this cooperative
        total_packages_created = await self.db.scalar(
            select(func.count(Package.id)).where(
                Package.cooperative_id == user.id,
            )
        ) or 0

        packages_created_30d = await self.db.scalar(
            select(func.count(Package.id)).where(
                Package.cooperative_id == user.id,
                Package.created_at >= thirty_days_ago,
            )
        ) or 0

        # 4. Farm hectares
        total_hectares_stmt = (
            select(func.coalesce(func.sum(Farm.size_in_hectares), 0.0))
            .select_from(Farm)
            .where(Farm.farmer_id.in_(coop_farmer_ids_stmt))
        )
        total_hectares_res = await self.db.execute(total_hectares_stmt)
        total_hectares = float(total_hectares_res.scalar() or 0.0)

        hectares_30d_stmt = (
            select(func.coalesce(func.sum(Farm.size_in_hectares), 0.0))
            .select_from(Farm)
            .where(
                Farm.farmer_id.in_(coop_farmer_ids_stmt),
                Farm.created_at >= thirty_days_ago,
            )
        )
        hectares_30d_res = await self.db.execute(hectares_30d_stmt)
        hectares_added_30d = float(hectares_30d_res.scalar() or 0.0)

        # 5. Total funding
        total_funding_res = await self.db.execute(
            select(func.coalesce(func.sum(Investment.amount), 0.0))
            .join(Package, Investment.package_id == Package.id)
            .where(Package.cooperative_id == user.id)
        )
        total_funding = float(total_funding_res.scalar() or 0.0)

        # 6. Farming category breakdown
        cat_counts_res = await self.db.execute(
            select(
                func.coalesce(Farm.farming_category, Farmer.farming_category),
                func.count(func.distinct(Farmer.id)),
            )
            .outerjoin(Farm, Farmer.id == Farm.farmer_id)
            .where(Farmer.id.in_(coop_farmer_ids_stmt))
            .group_by(
                func.coalesce(Farm.farming_category, Farmer.farming_category)
            )
        )
        cat_counts = cat_counts_res.all()

        farming_category_breakdown: List[FarmingCategoryBreakdown] = []

        for cat, count in cat_counts:
            pct = (
                round((count / total_farmers * 100), 1)
                if total_farmers > 0
                else 0.0
            )
            raw_cat = cat.value if hasattr(cat, "value") else str(cat or "General")
            formatted_cat = raw_cat.replace("_", " ").title()

            farming_category_breakdown.append(
                FarmingCategoryBreakdown(
                    farming_category=formatted_cat,
                    count=count,
                    percentage=pct,
                )
            )

        # 7. Recent farmers
        recent_farmers_res = await self.db.execute(
            select(Farmer)
            .where(Farmer.id.in_(coop_farmer_ids_stmt))
            .order_by(Farmer.created_at.desc())
            .limit(5)
        )
        recent_farmer_records = recent_farmers_res.scalars().all()

        recent_farmers = []

        for farmer in recent_farmer_records:
            category_val = "General"

            if farmer.farming_category:
                raw_cat = (
                    farmer.farming_category.value
                    if hasattr(farmer.farming_category, "value")
                    else str(farmer.farming_category)
                )
                category_val = raw_cat.replace("_", " ").title()
            else:
                first_farm_res = await self.db.execute(
                    select(Farm.farming_category)
                    .where(Farm.farmer_id == farmer.id)
                    .limit(1)
                )
                farm_cat = first_farm_res.scalar()

                if farm_cat:
                    raw_cat = (
                        farm_cat.value
                        if hasattr(farm_cat, "value")
                        else str(farm_cat)
                    )
                    category_val = raw_cat.replace("_", " ").title()

            recent_farmers.append(
                RecentFarmerItem(
                    id=farmer.id,
                    name=farmer.full_name,
                    farming_category=category_val,
                    added_at=farmer.created_at,
                    status=(
                        farmer.verification_status.value
                        if hasattr(farmer.verification_status, "value")
                        else str(farmer.verification_status)
                    ),
                )
            )

        # 8. Investment summary
        investment_statuses = await self.db.execute(
            select(Investment.status, func.count(Investment.id))
            .join(Package, Investment.package_id == Package.id)
            .where(Package.cooperative_id == user.id)
            .group_by(Investment.status)
        )
        investment_status_map = dict(investment_statuses.all())

        inv_summary = InvestmentStatusSummary(
            active=investment_status_map.get(InvestmentStatus.ACTIVE, 0),
            repaid=investment_status_map.get(InvestmentStatus.REPAID, 0),
            overdue=investment_status_map.get(InvestmentStatus.OVERDUE, 0),
            pending=investment_status_map.get(InvestmentStatus.PENDING, 0),
        )

        # 9. Cumulative ROI from settled packages
        settled_package_res = await self.db.execute(
            select(
                Package.id,
                Package.cooperative_share,
                func.min(Settlement.date_settled),
            )
            .join(Settlement, Settlement.package_id == Package.id)
            .where(
                Package.cooperative_id == user.id,
                Settlement.status == SettlementStatus.SETTLED,
                Settlement.date_settled.is_not(None),
            )
            .group_by(Package.id, Package.cooperative_share)
        )

        roi_by_month = {}

        for _package_id, cooperative_share, settled_at in settled_package_res.all():
            month_key = (settled_at.year, settled_at.month)
            roi_by_month[month_key] = (
                roi_by_month.get(month_key, 0.0)
                + float(cooperative_share or 0.0)
            )

        now = datetime.now(timezone.utc)
        current_month_index = now.year * 12 + now.month - 1
        chart_months = []

        for offset in range(5, -1, -1):
            month_index = current_month_index - offset
            year, zero_based_month = divmod(month_index, 12)
            chart_months.append((year, zero_based_month + 1))

        cumulative_roi = sum(
            roi
            for (year, month), roi in roi_by_month.items()
            if (year, month) < chart_months[0]
        )

        accumulative_roi = []

        for year, month in chart_months:
            cumulative_roi += roi_by_month.get((year, month), 0.0)

            accumulative_roi.append(
                MonthlyRoiPoint(
                    month=datetime(year, month, 1).strftime("%b '%y"),
                    roi_percentage=round(cumulative_roi, 2),
                )
            )

        return CooperativeDashboardResponse(
            greeting_name=user.first_name or "Partner",
            cooperative_name=coop_name,
            kpis=DashboardKpis(
                total_farmers=KpiCard(
                    value=str(total_farmers),
                    badge_value=f"+{farmers_added_30d}",
                    subtext=f"↑ {farmers_added_30d} in the last 30 days.",
                ),
                verified_farmers=KpiCard(
                    value=str(verified_farmers),
                    badge_value=f"+{verified_30d}",
                    subtext=f"↑ {verified_30d} in the last 30 days.",
                ),
                total_packages_created=KpiCard(
                    value=str(total_packages_created),
                    badge_value=f"+{packages_created_30d}",
                    subtext=f"↑ {packages_created_30d} in the last 30 days.",
                ),
                total_farm_area=KpiCard(
                    value=f"{total_hectares:,.1f} ha",
                    subtext=f"↑ {hectares_added_30d:,.1f} in the last 30 days.",
                ),
                total_funding_received=KpiCard(
                    value=(
                        f"₦ {total_funding / 1_000_000:.1f} Million"
                        if total_funding >= 1_000_000
                        else f"₦ {total_funding:,.2f}"
                    ),
                    subtext="↑ across active packages.",
                ),
            ),
            accumulative_roi=accumulative_roi,
            farmers_by_farming_category=farming_category_breakdown,
            recent_farmers=recent_farmers,
            investment_summary=inv_summary,
        )

    async def get_cooperative_report(
        self,
        user: User,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> CooperativeReportResponse:
        self._validate_cooperative(user)

        date_bounds = self._date_filters(start_date, end_date)

        # Every report query is scoped to packages owned by this cooperative.
        package_filter = [Package.cooperative_id == user.id]

        investment_filters = [
            Investment.package_id.in_(
                select(Package.id).where(*package_filter)
            )
        ]

        settlement_filters = [
            Settlement.package_id.in_(
                select(Package.id).where(*package_filter)
            )
        ]

        if start_date:
            start_datetime = date_bounds[0]
            investment_filters.append(Investment.created_at >= start_datetime)
            settlement_filters.append(Settlement.created_at >= start_datetime)

        if end_date:
            end_datetime = date_bounds[-1]
            investment_filters.append(Investment.created_at < end_datetime)
            settlement_filters.append(Settlement.created_at < end_datetime)

        # Farmer IDs belonging to this cooperative directly or through its packages.
        farmer_ids_stmt = select(Farmer.id).where(
            or_(
                Farmer.cooperative_id == user.id,
                Farmer.id.in_(
                    select(PackageFarmer.farmer_id)
                    .join(Package, PackageFarmer.package_id == Package.id)
                    .where(Package.cooperative_id == user.id)
                ),
            )
        )

        farmer_filters = [Farmer.id.in_(farmer_ids_stmt)]

        if start_date:
            farmer_filters.append(Farmer.created_at >= date_bounds[0])

        if end_date:
            farmer_filters.append(Farmer.created_at < date_bounds[-1])

        # Total farmers in the selected period.
        total_farmers = await self.db.scalar(
            select(func.count(func.distinct(Farmer.id))).where(
                *farmer_filters
            )
        ) or 0

        verified_farmers = await self.db.scalar(
            select(func.count(func.distinct(Farmer.id))).where(
                *farmer_filters,
                Farmer.verification_status == FarmerVerificationStatus.APPROVED,
            )
        ) or 0

        # Packages created by the cooperative in the selected period.
        package_date_filters = list(package_filter)

        if start_date:
            package_date_filters.append(Package.created_at >= date_bounds[0])

        if end_date:
            package_date_filters.append(Package.created_at < date_bounds[-1])

        total_packages = await self.db.scalar(
            select(func.count(Package.id)).where(*package_date_filters)
        ) or 0

        # Investment totals and status counts.
        investment_result = await self.db.execute(
            select(
                func.count(Investment.id),
                func.coalesce(func.sum(Investment.amount), 0.0),
            ).where(*investment_filters)
        )
        total_investments, total_funding = investment_result.one()

        status_result = await self.db.execute(
            select(Investment.status, func.count(Investment.id))
            .where(*investment_filters)
            .group_by(Investment.status)
        )
        investment_statuses = dict(status_result.all())

        # Settlement totals: only SETTLED records contribute to settled amount.
        settlement_result = await self.db.execute(
            select(
                func.count(Settlement.id),
                func.coalesce(func.sum(Settlement.amount_settled), 0.0),
            ).where(
                *settlement_filters,
                Settlement.status == SettlementStatus.SETTLED,
            )
        )
        total_settlements, total_settled_amount = settlement_result.one()

        return CooperativeReportResponse(
            generated_at=datetime.now(timezone.utc),
            start_date=start_date,
            end_date=end_date,
            total_farmers=int(total_farmers),
            verified_farmers=int(verified_farmers),
            total_packages=int(total_packages),
            total_investments=int(total_investments or 0),
            total_funding=float(total_funding or 0.0),
            pending_investments=int(
                investment_statuses.get(InvestmentStatus.PENDING, 0)
            ),
            active_investments=int(
                investment_statuses.get(InvestmentStatus.ACTIVE, 0)
            ),
            repaid_investments=int(
                investment_statuses.get(InvestmentStatus.REPAID, 0)
            ),
            overdue_investments=int(
                investment_statuses.get(InvestmentStatus.OVERDUE, 0)
            ),
            total_settlements=int(total_settlements or 0),
            total_settled_amount=float(total_settled_amount or 0.0),
        )

    async def get_cooperative_audit_logs(
        self,
        user: User,
        page: int = 1,
        page_size: int = 20,
        search: Optional[str] = None,
        category: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> CooperativeAuditLogResponse:
        self._validate_cooperative(user)

        if page < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="page must be 1 or greater.",
            )

        if page_size < 1 or page_size > 100:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="page_size must be between 1 and 100.",
            )

        date_bounds = self._date_filters(start_date, end_date)

        # Only return audit entries performed by the signed-in cooperative.
        filters = [AuditLog.actor_id == user.id]

        if search:
            search_term = f"%{search.strip()}%"
            filters.append(
                or_(
                    AuditLog.action.ilike(search_term),
                    AuditLog.description.ilike(search_term),
                    AuditLog.category.ilike(search_term),
                    AuditLog.entity_type.ilike(search_term),
                )
            )

        if category:
            filters.append(AuditLog.category == category)

        if start_date:
            filters.append(AuditLog.created_at >= date_bounds[0])

        if end_date:
            filters.append(AuditLog.created_at < date_bounds[-1])

        total = await self.db.scalar(
            select(func.count(AuditLog.id)).where(*filters)
        ) or 0

        result = await self.db.execute(
            select(AuditLog)
            .where(*filters)
            .order_by(AuditLog.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )

        items = result.scalars().all()

        return CooperativeAuditLogResponse(
            total=int(total),
            page=page,
            page_size=page_size,
            items=items,
        )
