
import uuid
from datetime import date, datetime, time, timedelta, timezone
from math import ceil
from typing import List, Optional

from fastapi import HTTPException, status
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.audit_log_model import AuditLog
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.package_model import Package
from app.models.user_model import User, UserRole
from app.models.wallet_model import Wallet
from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.utils.settlement_dates import package_settlement_date

from app.schemas.investor_dashboard_schema import (
    FarmingCategoryAllocationItem,
    InvestorDashboardMetrics,
    InvestorDashboardResponse,
    OverdueReturnItem,
    PortfolioAllocation,
    RecentActivityItem,
    RecentInvestmentItem,
    InvestorReportResponse,
    InvestorAuditLogResponse,
)


class InvestorDashboardService:
    def __init__(self, db: AsyncSession):
        self.db = db

    # ---------------------------------------------------------
    # EXISTING DASHBOARD HELPERS
    # ---------------------------------------------------------

    def _get_due_date(self, inv: Investment):
        """Use the package date until disbursement, then package tenure."""
        if getattr(inv, "package", None):
            val = package_settlement_date(inv.package)

            if isinstance(val, date) and not isinstance(val, datetime):
                return datetime.combine(
                    val,
                    time.min,
                    tzinfo=timezone.utc,
                )

            return val

        return None

    def _get_farming_category(self, pkg: Optional[Package]) -> str:
        """Safely extract farming category/type from Package model."""
        if not pkg:
            return "General"

        for attr in [
            "farming_category",
            "category",
            "crop_type",
            "farming_type",
            "type",
        ]:
            val = getattr(pkg, attr, None)

            if val is not None:
                return val.value if hasattr(val, "value") else str(val)

        return "General"

    def _get_roi_percentage(self, pkg: Optional[Package]) -> float:
        """Safely extract ROI percentage from Package model variations."""
        if not pkg:
            return 0.0

        for attr in [
            "roi_percentage",
            "expected_roi_percentage",
            "roi",
            "expected_roi",
        ]:
            val = getattr(pkg, attr, None)

            if val is not None:
                try:
                    return float(val)
                except (ValueError, TypeError):
                    pass

        return 0.0

    def _get_expected_returns(
        self,
        inv: Investment,
        amount: float,
        roi_pct: float,
    ) -> float:
        """Safely extract expected returns from Investment or compute from ROI."""
        for attr in [
            "expected_returns",
            "expected_return",
            "total_return",
            "payout_amount",
        ]:
            val = getattr(inv, attr, None)

            if val is not None:
                try:
                    return float(val)
                except (ValueError, TypeError):
                    pass

        # The investor receives the package ROI after the cooperative share.
        cooperative_share = float(
            getattr(
                getattr(inv, "package", None),
                "cooperative_share",
                0.0,
            ) or 0.0
        )

        investor_roi = max(roi_pct - cooperative_share, 0.0)

        return amount * (1 + investor_roi / 100.0)

    def _is_past_due(self, inv: Investment, today: date) -> bool:
        if inv.status == InvestmentStatus.REPAID:
            return False

        due_date = self._get_due_date(inv)

        if isinstance(due_date, datetime):
            due_date = due_date.date()

        return due_date is not None and due_date < today

    def _extract_investor_names(self, user: User):
        """Defensively extract full_name and first_name from User or profiles."""
        full_name = (
            getattr(user, "company_name", None)
            or getattr(user, "full_name", None)
            or getattr(user, "name", None)
            or (
                f"{getattr(user, 'first_name', '')} "
                f"{getattr(user, 'last_name', '')}".strip()
                if getattr(user, "first_name", None)
                else None
            )
        )

        first_name = getattr(user, "first_name", None)

        profile = (
            getattr(user, "investor_profile", None)
            or getattr(user, "profile", None)
        )

        if profile and not full_name:
            full_name = (
                getattr(profile, "company_name", None)
                or getattr(profile, "full_name", None)
                or getattr(profile, "name", None)
                or getattr(profile, "first_name", None)
            )

        if profile and not first_name:
            first_name = getattr(profile, "first_name", None)

        if not full_name and getattr(user, "email", None):
            full_name = user.email.split("@")[0].capitalize()

        if full_name and not first_name:
            first_name = full_name.split()[0]

        return full_name or "Investor", first_name or "Investor"

    # ---------------------------------------------------------
    # EXISTING INVESTOR DASHBOARD
    # ---------------------------------------------------------

    async def get_dashboard_data(
        self,
        investor_id: uuid.UUID,
    ) -> InvestorDashboardResponse:

        # 1. Fetch investor and verify role
        user_stmt = select(User).where(User.id == investor_id)
        user_res = await self.db.execute(user_stmt)
        user = user_res.unique().scalar_one_or_none()

        if not user:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="User account not found.",
            )

        user_role_str = (
            user.role.value
            if hasattr(user.role, "value")
            else str(user.role)
        )

        if user_role_str.upper() != "INVESTOR":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Dashboard metrics are only available for Investor accounts.",
            )

        investor_name, first_name = self._extract_investor_names(user)

        # 2. Wallet metrics
        wallet_stmt = select(Wallet).where(
            Wallet.user_id == investor_id
        )

        wallet_res = await self.db.execute(wallet_stmt)
        wallet = wallet_res.unique().scalar_one_or_none()

        if wallet:
            available_balance = float(
                getattr(
                    wallet,
                    "available_balance",
                    getattr(wallet, "balance", getattr(wallet, "amount", 0.0)),
                ) or 0.0
            )

            locked_funds = float(
                getattr(
                    wallet,
                    "locked_balance",
                    getattr(wallet, "locked_funds", 0.0),
                ) or 0.0
            )
        else:
            available_balance = 0.0
            locked_funds = 0.0

        # 3. Investment metrics
        investments_stmt = (
            select(Investment)
            .options(
                selectinload(Investment.package).selectinload(
                    Package.disbursements
                ),
                selectinload(Investment.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
            )
            .where(Investment.investor_id == investor_id)
            .order_by(Investment.created_at.desc())
        )

        investments_res = await self.db.execute(investments_stmt)
        investor_investments = investments_res.unique().scalars().all()

        today = datetime.now(timezone.utc).date()

        total_invested_amount = sum(
            float(inv.amount or 0.0)
            for inv in investor_investments
        )

        investor_amount_by_package = {}

        for inv in investor_investments:
            investor_amount_by_package[inv.package_id] = (
                investor_amount_by_package.get(inv.package_id, 0.0)
                + float(inv.amount or 0.0)
            )

        package_ids = list(investor_amount_by_package)

        total_invested_by_package = {}
        disbursed_by_package = {}

        if package_ids:
            funding_rows = await self.db.execute(
                select(
                    Investment.package_id,
                    func.sum(Investment.amount),
                )
                .where(Investment.package_id.in_(package_ids))
                .group_by(Investment.package_id)
            )

            total_invested_by_package = {
                package_id: float(amount or 0.0)
                for package_id, amount in funding_rows.all()
            }

            disbursement_rows = await self.db.execute(
                select(
                    Disbursement.package_id,
                    func.sum(Disbursement.amount),
                )
                .where(
                    Disbursement.package_id.in_(package_ids),
                    Disbursement.tranche_number.is_not(None),
                    Disbursement.status.in_(
                        [
                            DisbursementStatus.DISBURSED,
                            DisbursementStatus.COMPLETED,
                        ]
                    ),
                )
                .group_by(Disbursement.package_id)
            )

            disbursed_by_package = {
                package_id: float(amount or 0.0)
                for package_id, amount in disbursement_rows.all()
            }

        disbursed_funds = sum(
            disbursed_by_package.get(package_id, 0.0)
            * investor_amount
            / total_invested_by_package[package_id]
            for package_id, investor_amount
            in investor_amount_by_package.items()
            if total_invested_by_package.get(package_id, 0.0) > 0
        )

        unsettled_investments = [
            inv
            for inv in investor_investments
            if inv.status != InvestmentStatus.REPAID
        ]

        total_expected_returns = sum(
            max(
                self._get_expected_returns(
                    inv,
                    float(inv.amount or 0.0),
                    self._get_roi_percentage(inv.package),
                )
                - float(inv.amount or 0.0),
                0.0,
            )
            for inv in unsettled_investments
        )

        overdue_investments = [
            inv
            for inv in unsettled_investments
            if self._is_past_due(inv, today)
        ]

        active_investments_count = sum(
            1
            for inv in investor_investments
            if inv.status == InvestmentStatus.ACTIVE
            and not self._is_past_due(inv, today)
        )

        overdue_investments_count = len(overdue_investments)

        # Keep legacy metric keys in sync while clients migrate.
        overdue_returns_count = overdue_investments_count

        metrics = InvestorDashboardMetrics(
            available_balance=available_balance,
            locked_funds=locked_funds,
            disbursed_funds=disbursed_funds,
            overdue_returns_count=overdue_returns_count,
            total_invested_amount=total_invested_amount,
            total_expected_returns=total_expected_returns,
            active_investments_count=active_investments_count,
            overdue_investments_count=overdue_investments_count,
        )

        # 4. Overdue returns list (limit 3)
        overdue_investments.sort(
            key=lambda inv: inv.created_at
        )

        overdue_investments = overdue_investments[:3]

        overdue_returns = [
            OverdueReturnItem(
                investment_id=inv.id,
                package_name=(
                    inv.package.title
                    if inv.package
                    else "Investment Package"
                ),
                cooperative_name=(
                    inv.package.cooperative.cooperative_profile.cooperative_name
                    if (
                        inv.package
                        and inv.package.cooperative
                        and getattr(
                            inv.package.cooperative,
                            "cooperative_profile",
                            None,
                        )
                    )
                    else "Cooperative"
                ),
                amount=float(
                    getattr(
                        inv,
                        "amount_invested",
                        getattr(inv, "amount", 0.0),
                    ) or 0.0
                ),
                due_date=self._get_due_date(inv),
            )
            for inv in overdue_investments
        ]

        # 5. Portfolio allocation by farming category
        active_inv_stmt = (
            select(Investment)
            .options(
                selectinload(Investment.package)
            )
            .where(
                Investment.investor_id == investor_id,
                Investment.status.in_(
                    [
                        InvestmentStatus.ACTIVE,
                        InvestmentStatus.OVERDUE,
                    ]
                ),
            )
        )

        active_inv_res = await self.db.execute(active_inv_stmt)
        active_investments = active_inv_res.unique().scalars().all()

        category_totals = {}

        for inv in active_investments:
            cat = self._get_farming_category(inv.package)

            inv_amount = float(
                getattr(
                    inv,
                    "amount_invested",
                    getattr(inv, "amount", 0.0),
                ) or 0.0
            )

            category_totals[cat] = (
                category_totals.get(cat, 0.0) + inv_amount
            )

        total_portfolio_value = sum(category_totals.values())

        category_breakdown: List[FarmingCategoryAllocationItem] = []

        if total_portfolio_value > 0:
            for cat_name, amt_val in category_totals.items():
                percentage = round(
                    (amt_val / total_portfolio_value) * 100,
                    1,
                )

                category_breakdown.append(
                    FarmingCategoryAllocationItem(
                        farming_category=cat_name,
                        amount=amt_val,
                        percentage=percentage,
                    )
                )

        portfolio_allocation = PortfolioAllocation(
            total_portfolio_value=total_portfolio_value,
            breakdown=category_breakdown,
        )

        # 6. Recent investments and activity feed (limit 5)
        recent_inv_stmt = (
            select(Investment)
            .options(
                selectinload(Investment.package),
                selectinload(Investment.package).selectinload(
                    Package.disbursements
                ),
                selectinload(Investment.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
            )
            .where(Investment.investor_id == investor_id)
            .order_by(Investment.created_at.desc())
            .limit(5)
        )

        recent_inv_res = await self.db.execute(recent_inv_stmt)
        recent_inv_list = recent_inv_res.unique().scalars().all()

        recent_investments = []
        recent_activities = []

        for inv in recent_inv_list:
            inv_amount = float(
                getattr(
                    inv,
                    "amount_invested",
                    getattr(inv, "amount", 0.0),
                ) or 0.0
            )

            roi_pct = self._get_roi_percentage(inv.package)

            expected_returns = self._get_expected_returns(
                inv,
                inv_amount,
                roi_pct,
            )

            pkg_title = (
                getattr(
                    inv.package,
                    "title",
                    getattr(inv.package, "name", "Investment Package"),
                )
                if inv.package
                else "Investment Package"
            )

            status_str = (
                inv.status.value
                if hasattr(inv.status, "value")
                else str(inv.status)
            )

            if self._is_past_due(inv, today):
                status_str = InvestmentStatus.OVERDUE.value

            recent_investments.append(
                RecentInvestmentItem(
                    id=inv.id,
                    package_name=pkg_title,
                    cooperative_name=(
                        inv.package.cooperative.cooperative_profile.cooperative_name
                        if (
                            inv.package
                            and inv.package.cooperative
                            and getattr(
                                inv.package.cooperative,
                                "cooperative_profile",
                                None,
                            )
                        )
                        else "Cooperative"
                    ),
                    farming_category=self._get_farming_category(
                        inv.package
                    ),
                    amount_invested=inv_amount,
                    expected_returns=expected_returns,
                    roi_percentage=roi_pct,
                    due_date=self._get_due_date(inv),
                    status=status_str,
                )
            )

            activity_title_map = {
                "PENDING": "Investment Pending Approval",
                "ACTIVE": "Fund Disbursed",
                "REPAID": "Return Received",
                "OVERDUE": "Return Overdue Alert",
            }

            recent_activities.append(
                RecentActivityItem(
                    id=inv.id,
                    title=activity_title_map.get(
                        status_str.upper(),
                        "Investment Update",
                    ),
                    description=pkg_title,
                    timestamp=(
                        getattr(inv, "updated_at", None)
                        or inv.created_at
                    ),
                    activity_type=status_str.lower(),
                )
            )

        return InvestorDashboardResponse(
            investor_name=investor_name,
            first_name=first_name,
            metrics=metrics,
            overdue_returns=overdue_returns,
            portfolio_allocation=portfolio_allocation,
            recent_investments=recent_investments,
            recent_activities=recent_activities,
        )

    # ---------------------------------------------------------
    # NEW: INVESTOR REPORT
    # ---------------------------------------------------------

    async def get_investor_report(
        self,
        user: User,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> InvestorReportResponse:

        if user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors can access investor reports.",
            )

        if start_date and end_date and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Start date cannot be after end date.",
            )

        filters = [
            Investment.investor_id == user.id
        ]

        if start_date:
            start_datetime = datetime.combine(
                start_date,
                time.min,
                tzinfo=timezone.utc,
            )

            filters.append(
                Investment.created_at >= start_datetime
            )

        if end_date:
            end_datetime = datetime.combine(
                end_date + timedelta(days=1),
                time.min,
                tzinfo=timezone.utc,
            )

            filters.append(
                Investment.created_at < end_datetime
            )

        # Total investment count and amount
        total_stmt = select(
            func.count(Investment.id),
            func.coalesce(func.sum(Investment.amount), 0.0),
        ).where(*filters)

        total_result = await self.db.execute(total_stmt)

        total_count, total_amount = total_result.one()

        # Investment count and amount grouped by status
        status_stmt = (
            select(
                Investment.status,
                func.count(Investment.id),
                func.coalesce(func.sum(Investment.amount), 0.0),
            )
            .where(*filters)
            .group_by(Investment.status)
        )

        status_result = await self.db.execute(status_stmt)

        status_totals = {
            investment_status: {
                "count": count,
                "amount": float(amount or 0.0),
            }
            for investment_status, count, amount
            in status_result.all()
        }

        def get_status_count(investment_status):
            data = status_totals.get(investment_status, {})
            return data.get("count", 0)

        def get_status_amount(investment_status):
            data = status_totals.get(investment_status, {})
            return data.get("amount", 0.0)

        return InvestorReportResponse(
            generated_at=datetime.now(timezone.utc),
            start_date=start_date,
            end_date=end_date,
            total_investments=total_count,
            total_invested_amount=float(total_amount or 0.0),
            pending_investments_count=get_status_count(
                InvestmentStatus.PENDING
            ),
            active_investments_count=get_status_count(
                InvestmentStatus.ACTIVE
            ),
            repaid_investments_count=get_status_count(
                InvestmentStatus.REPAID
            ),
            overdue_investments_count=get_status_count(
                InvestmentStatus.OVERDUE
            ),
            pending_amount=get_status_amount(
                InvestmentStatus.PENDING
            ),
            active_amount=get_status_amount(
                InvestmentStatus.ACTIVE
            ),
            repaid_amount=get_status_amount(
                InvestmentStatus.REPAID
            ),
            overdue_amount=get_status_amount(
                InvestmentStatus.OVERDUE
            ),
        )

    # ---------------------------------------------------------
    # NEW: INVESTOR AUDIT LOGS
    # ---------------------------------------------------------

    async def get_investor_audit_logs(
        self,
        user: User,
        page: int = 1,
        page_size: int = 20,
        search: Optional[str] = None,
        category: Optional[str] = None,
        start_date: Optional[date] = None,
        end_date: Optional[date] = None,
    ) -> InvestorAuditLogResponse:

        if user.role != UserRole.INVESTOR:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only investors can access audit logs.",
            )

        if page < 1:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Page must be greater than or equal to 1.",
            )

        if page_size < 1 or page_size > 100:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Page size must be between 1 and 100.",
            )

        if start_date and end_date and start_date > end_date:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Start date cannot be after end date.",
            )

        filters = [
            AuditLog.actor_id == user.id
        ]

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
            filters.append(
                AuditLog.category.ilike(category.strip())
            )

        if start_date:
            start_datetime = datetime.combine(
                start_date,
                time.min,
                tzinfo=timezone.utc,
            )

            filters.append(
                AuditLog.created_at >= start_datetime
            )

        if end_date:
            end_datetime = datetime.combine(
                end_date + timedelta(days=1),
                time.min,
                tzinfo=timezone.utc,
            )

            filters.append(
                AuditLog.created_at < end_datetime
            )

        # Count matching audit logs
        count_stmt = (
            select(func.count(AuditLog.id))
            .where(*filters)
        )

        count_result = await self.db.execute(count_stmt)
        total = count_result.scalar_one()

        # Retrieve the requested page
        logs_stmt = (
            select(AuditLog)
            .where(*filters)
            .order_by(AuditLog.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )

        logs_result = await self.db.execute(logs_stmt)
        logs = logs_result.scalars().all()

        total_pages = ceil(total / page_size) if total else 0

        return InvestorAuditLogResponse(
            items=logs,
            total=total,
            page=page,
            page_size=page_size,
            total_pages=total_pages,
        )
