import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Optional, List, Tuple
from sqlalchemy import select, func, or_
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.settlement_model import Settlement, SettlementStatus
from app.models.disbursement_model import Disbursement, DisbursementStatus
from app.models.farmer_model import Farmer
from app.models.package_model import Package, PackageFarmer, PackageStatus
from app.models.cooperative_investment_model import Investment, InvestmentStatus
from app.models.user_model import User, UserRole
from app.models.wallet_model import (
    Transaction,
    TransactionStatus,
    TransactionType,
    Wallet,
)
from app.utils.settlement_dates import package_settlement_date
from app.schemas.settlement_schema import (
    SettlementMetricsResponse,
    SettlementDetailResponse,
    SettlementListItemResponse,
    FarmerSummarySchema,
    FarmerTrancheSettlementItem,
    SettlementFarmerBreakdownSchema,
    PackageSummarySchema,
    PackageSettlementSummarySchema,
    InvestorToSettleSchema,
    InvestorSettlementSchema,
    InvestorPayoutItemSchema,
    PackageInvestorPayoutResponse,
    SettlementInvestorPayoutResponse,
    SettlementReturnReportSchema,
    SettlementReceiptReviewSchema,
    InvestmentSettlementListItem,
    InvestmentSettlementDetailResponse,
    InvestmentSettlementReturnResponse,
    InvestmentSettlementReceiptReviewResponse,
    InvestmentInvestorPayoutResponse,
)
from app.services.notification_service import add_notification
from app.services.audit_log_service import add_audit_log


class SettlementService:
    def __init__(self, session: AsyncSession):
        self.session = session

    @staticmethod
    def _assert_settlement_role(user: User) -> None:
        if user.role not in {UserRole.ADMIN, UserRole.COOPERATIVE}:
            from fastapi import HTTPException, status

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins and cooperatives can access settlements.",
            )

    @staticmethod
    def _net_settlement_percentage(package: Package) -> float:
        return max(
            float(package.expected_roi or 0.0)
            - float(package.cooperative_share or 0.0),
            0.0,
        )

    @classmethod
    def _amount_due(cls, settlement: Settlement) -> Decimal:
        net_rate = Decimal(str(cls._net_settlement_percentage(settlement.package)))
        principal = Decimal(str(settlement.amount_settled or 0))
        return (principal * (Decimal("1") + net_rate / Decimal("100"))).quantize(
            Decimal("0.01")
        )

    @staticmethod
    def _settlement_due_date(settlement: Settlement):
        disbursements = [settlement.disbursement] if settlement.disbursement else []
        return package_settlement_date(
            settlement.package,
            disbursements=disbursements,
            farmer_id=settlement.farmer_id,
        )

    @classmethod
    def _display_status(cls, settlement: Settlement) -> SettlementStatus:
        if settlement.status in {
            SettlementStatus.ONGOING,
            SettlementStatus.PENDING,
            SettlementStatus.DISBURSED,
        }:
            due_date = cls._settlement_due_date(settlement)
            if due_date and due_date < datetime.now(timezone.utc).date():
                return SettlementStatus.OVERDUE
            return SettlementStatus.ONGOING
        return settlement.status

    @staticmethod
    def _calculate_growth_pct(current: Decimal, previous: Decimal) -> float:
        curr_val = float(current or 0)
        prev_val = float(previous or 0)
        if prev_val > 0:
            return round(((curr_val - prev_val) / prev_val) * 100.0, 2)
        if curr_val > 0:
            return 100.0
        return 0.0

    @staticmethod
    def _cooperative_display_name(package: Package) -> Optional[str]:
        coop = getattr(package, "cooperative", None)
        if not coop:
            return None
        profile = getattr(coop, "cooperative_profile", None)
        if profile and getattr(profile, "cooperative_name", None):
            return profile.cooperative_name
        first = getattr(coop, "first_name", "") or ""
        last = getattr(coop, "last_name", "") or ""
        full = f"{first} {last}".strip()
        return full or getattr(coop, "email", None)

    @staticmethod
    def _coop_share_amount(principal: Decimal, package: Package) -> Decimal:
        coop_rate = Decimal(str(float(package.cooperative_share or 0.0)))
        return (principal * coop_rate / Decimal("100")).quantize(Decimal("0.01"))

    @classmethod
    def _interest_amount(cls, principal: Decimal, package: Package) -> Decimal:
        net_rate = Decimal(str(cls._net_settlement_percentage(package)))
        return (principal * net_rate / Decimal("100")).quantize(Decimal("0.01"))

    @staticmethod
    def _payout_tx_ref(settlement_id: uuid.UUID, investment_id: uuid.UUID) -> str:
        return f"STL-PAY-{str(settlement_id)[:6].upper()}-{str(investment_id)[:6].upper()}"

    async def _get_admin_wallet_available_balance(self) -> float:
        from app.services.disbursement_service import DisbursementService

        balances = await DisbursementService(self.session)._get_wallet_balances()
        return balances["available_balance"]

    async def _load_paid_tx_refs(self, references: List[str]) -> set[str]:
        if not references:
            return set()
        rows = (
            await self.session.execute(
                select(Transaction.reference).where(
                    Transaction.reference.in_(references),
                    Transaction.type == TransactionType.RETURN,
                    Transaction.status == TransactionStatus.COMPLETED,
                )
            )
        ).scalars().all()
        return set(rows)

    @classmethod
    def _list_item(cls, settlement: Settlement) -> SettlementListItemResponse:
        package = settlement.package
        principal = Decimal(str(settlement.amount_settled or 0)).quantize(Decimal("0.01"))
        amount_due = cls._amount_due(settlement)
        interest_amt = (amount_due - principal).quantize(Decimal("0.01"))
        coop_share_pct = float(package.cooperative_share or 0.0)
        coop_share_amt = cls._coop_share_amount(principal, package)
        farmers_count = len(getattr(package, "package_farmers", None) or [])
        return SettlementListItemResponse(
            id=settlement.id,
            farmer=FarmerSummarySchema(
                id=settlement.farmer.id,
                full_name=settlement.farmer.full_name,
                farmer_code=settlement.farmer.farmer_code,
                avatar_url=settlement.farmer.photo,
            ),
            package=PackageSummarySchema(
                id=package.id,
                title=package.title,
                category=str(getattr(package.category, "value", package.category)),
                package_total_amount=float(package.fund_amount or 0),
            ),
            cooperative_name=cls._cooperative_display_name(package),
            farmers_count=farmers_count,
            principal_amount=principal,
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=coop_share_amt,
            interest_amount=interest_amt,
            amount_to_be_settled=amount_due,
            category=str(getattr(package.category, "value", package.category)),
            settlement_due_date=cls._settlement_due_date(settlement),
            date_settled=settlement.date_settled,
            status=cls._display_status(settlement),
            reference=settlement.reference,
            return_reported_at=settlement.return_reported_at,
            cooperative_returned=settlement.status
            in {SettlementStatus.REVIEWING, SettlementStatus.SETTLED},
            receipt_verified=(
                settlement.status == SettlementStatus.SETTLED
                and settlement.receipt_verified_by_id is not None
            ),
            investors_paid=settlement.investors_paid_at is not None,
            investors_paid_at=settlement.investors_paid_at,
            investors=cls._investor_settlements(settlement),
        )

    @classmethod
    def _investor_settlements(
        cls, settlement: Settlement, paid_refs: Optional[set[str]] = None
    ) -> list[InvestorSettlementSchema]:
        package = settlement.package
        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            return []
        farmer_share = Decimal(str(settlement.amount_settled or 0)) / package_amount
        net_roi_rate = Decimal(str(cls._net_settlement_percentage(package))) / Decimal("100")
        due_date = cls._settlement_due_date(settlement)
        investors = []
        include_repaid = settlement.status == SettlementStatus.SETTLED
        for investment in package.investments:
            if not include_repaid and investment.status == InvestmentStatus.REPAID:
                continue
            inv_amount = Decimal(str(investment.amount or 0)).quantize(Decimal("0.01"))
            principal_share = (inv_amount * farmer_share).quantize(Decimal("0.01"))
            interest_share = (principal_share * net_roi_rate).quantize(Decimal("0.01"))
            amount_due = (principal_share + interest_share).quantize(Decimal("0.01"))
            investor = investment.investor
            name = f"{investor.first_name or ''} {investor.last_name or ''}".strip()
            tx_ref = cls._payout_tx_ref(settlement.id, investment.id)
            is_paid = (
                settlement.investors_paid_at is not None
                or (paid_refs is not None and tx_ref in paid_refs)
            )
            investors.append(
                InvestorSettlementSchema(
                    investor_id=investment.investor_id,
                    investment_id=investment.id,
                    investor_name=name or investor.email,
                    amount_invested=inv_amount,
                    interest_amount=interest_share,
                    amount_to_be_settled=amount_due,
                    expected_settlement_date=due_date,
                    is_paid=is_paid,
                )
            )
        return investors

    @classmethod
    def _build_package_farmers_breakdown(
        cls, package: Package, settlements: List[Settlement]
    ) -> List[SettlementFarmerBreakdownSchema]:
        settlements_by_farmer: dict[uuid.UUID, List[Settlement]] = {}
        for stl in settlements:
            settlements_by_farmer.setdefault(stl.farmer_id, []).append(stl)

        farmers_map: dict[uuid.UUID, dict] = {}
        for pf in getattr(package, "package_farmers", None) or []:
            farmer = getattr(pf, "farmer", None)
            farmers_map[pf.farmer_id] = {
                "farmer_id": pf.farmer_id,
                "farmer_name": getattr(farmer, "full_name", None) or "Farmer",
                "farmer_code": getattr(farmer, "farmer_code", None),
                "avatar_url": getattr(farmer, "photo", None),
                "allocated_amount": Decimal(str(pf.allocated_amount or 0)).quantize(
                    Decimal("0.01")
                ),
            }
        for stl in settlements:
            if stl.farmer_id not in farmers_map:
                farmer = getattr(stl, "farmer", None)
                farmers_map[stl.farmer_id] = {
                    "farmer_id": stl.farmer_id,
                    "farmer_name": getattr(farmer, "full_name", None) or "Farmer",
                    "farmer_code": getattr(farmer, "farmer_code", None),
                    "avatar_url": getattr(farmer, "photo", None),
                    "allocated_amount": Decimal("0.00"),
                }

        results: List[SettlementFarmerBreakdownSchema] = []
        for fid, info in farmers_map.items():
            farmer_stls = sorted(
                settlements_by_farmer.get(fid, []),
                key=lambda s: (
                    getattr(s.disbursement, "tranche_number", None) or 0,
                    s.created_at,
                ),
            )
            disbursed_total = sum(
                (Decimal(str(s.amount_settled or 0)) for s in farmer_stls),
                Decimal("0.00"),
            ).quantize(Decimal("0.01"))
            base_amount = (
                disbursed_total if disbursed_total > 0 else info["allocated_amount"]
            )
            coop_share_amt = cls._coop_share_amount(base_amount, package)
            interest_amt = cls._interest_amount(base_amount, package)
            total_to_settle = (base_amount + interest_amt).quantize(Decimal("0.01"))

            tranche_items: List[FarmerTrancheSettlementItem] = []
            for s in farmer_stls:
                s_principal = Decimal(str(s.amount_settled or 0)).quantize(Decimal("0.01"))
                s_due = cls._amount_due(s)
                s_interest = (s_due - s_principal).quantize(Decimal("0.01"))
                tranche_items.append(
                    FarmerTrancheSettlementItem(
                        settlement_id=s.id,
                        reference=s.reference,
                        tranche_number=getattr(s.disbursement, "tranche_number", None),
                        tranche_name=getattr(s.disbursement, "tranche_name", None),
                        principal_amount=s_principal,
                        cooperative_share_amount=cls._coop_share_amount(
                            s_principal, package
                        ),
                        interest_amount=s_interest,
                        amount_to_be_settled=s_due,
                        status=cls._display_status(s),
                        settlement_due_date=cls._settlement_due_date(s),
                        return_reported_at=s.return_reported_at,
                        receipt_verified=(
                            s.status == SettlementStatus.SETTLED
                            and s.receipt_verified_by_id is not None
                        ),
                        date_settled=s.date_settled,
                        investors_paid=s.investors_paid_at is not None,
                        investors_paid_at=s.investors_paid_at,
                    )
                )

            if not farmer_stls:
                farmer_status = "PENDING_DISBURSEMENT"
            elif all(
                s.status == SettlementStatus.SETTLED and s.investors_paid_at is not None
                for s in farmer_stls
            ):
                farmer_status = "PAID_TO_INVESTOR"
            elif all(s.status == SettlementStatus.SETTLED for s in farmer_stls):
                farmer_status = "SETTLED"
            elif any(s.status == SettlementStatus.REVIEWING for s in farmer_stls):
                farmer_status = "REVIEWING"
            elif any(s.status == SettlementStatus.REJECTED for s in farmer_stls):
                farmer_status = "REJECTED"
            elif any(
                cls._display_status(s) == SettlementStatus.OVERDUE for s in farmer_stls
            ):
                farmer_status = "OVERDUE"
            else:
                farmer_status = "ONGOING"

            results.append(
                SettlementFarmerBreakdownSchema(
                    farmer_id=fid,
                    farmer_name=info["farmer_name"],
                    farmer_code=info["farmer_code"],
                    avatar_url=info["avatar_url"],
                    allocated_amount=info["allocated_amount"],
                    disbursed_amount=disbursed_total,
                    cooperative_share_amount=coop_share_amt,
                    interest_amount=interest_amt,
                    amount_to_be_settled=total_to_settle,
                    status=farmer_status,
                    settlements=tranche_items,
                )
            )
        return results

    @staticmethod
    def _package_settlement_summary(package: Package) -> dict:
        pending_investments = [
            investment
            for investment in package.investments
            if investment.status != InvestmentStatus.REPAID
        ]
        expected_roi_pct = float(package.expected_roi or 0.0)
        cooperative_share_pct = float(package.cooperative_share or 0.0)
        investor_roi_pct = max(expected_roi_pct - cooperative_share_pct, 0.0)
        expected_return_amount = sum(
            float(investment.amount or 0.0) * investor_roi_pct / 100
            for investment in pending_investments
        )
        expected_settlement_amount = sum(
            float(investment.amount or 0.0) * (1 + investor_roi_pct / 100)
            for investment in pending_investments
        )
        statuses = {investment.status for investment in pending_investments}
        if InvestmentStatus.PENDING in statuses:
            status = "Pending"
        elif InvestmentStatus.OVERDUE in statuses:
            status = "Overdue"
        elif pending_investments:
            status = "Active"
        else:
            status = "Settled"
        return {
            "package_total_amount": float(package.fund_amount or 0.0),
            "expected_return_percentage": investor_roi_pct,
            "expected_return_amount": round(expected_return_amount, 2),
            "expected_settlement_amount": round(expected_settlement_amount, 2),
            "investors_to_be_settled": len(
                {investment.investor_id for investment in pending_investments}
            ),
            "status": status,
        }

    @staticmethod
    def _package_investors_to_settle(package: Package) -> list[InvestorToSettleSchema]:
        expected_roi_pct = float(package.expected_roi or 0.0)
        cooperative_share_pct = float(package.cooperative_share or 0.0)
        investor_roi_pct = max(expected_roi_pct - cooperative_share_pct, 0.0)
        investors = []
        for investment in package.investments:
            if investment.status == InvestmentStatus.REPAID:
                continue
            amount = float(investment.amount or 0.0)
            investor = investment.investor
            investor_name = f"{investor.first_name or ''} {investor.last_name or ''}".strip()
            investors.append(
                InvestorToSettleSchema(
                    investor_id=investment.investor_id,
                    investor_name=investor_name or investor.email,
                    amount_invested=amount,
                    expected_return_amount=round(amount * investor_roi_pct / 100, 2),
                    expected_settlement_amount=round(
                        amount * (1 + investor_roi_pct / 100), 2
                    ),
                    status=str(getattr(investment.status, "value", investment.status)),
                )
            )
        return investors

    @staticmethod
    async def auto_create_settlement_on_disbursement(
        session: AsyncSession,
        farmer_id: uuid.UUID,
        package_id: uuid.UUID,
        disbursement_id: uuid.UUID,
        amount: Decimal,
        admin_user_id: Optional[uuid.UUID] = None,
    ) -> Settlement:
        """Automated trigger: Creates a Settlement tracking entry when funds are disbursed to a farmer."""
        reference = f"TX-{uuid.uuid4().hex[:10].upper()}"

        settlement = Settlement(
            farmer_id=farmer_id,
            package_id=package_id,
            disbursement_id=disbursement_id,
            recorded_by_id=admin_user_id,
            amount_settled=amount,
            reference=reference,
            status=SettlementStatus.ONGOING,
            date_settled=None,
        )
        session.add(settlement)
        await session.commit()
        await session.refresh(settlement)
        return settlement

    @staticmethod
    def _get_user_display_name(user: Optional[User]) -> str:
        if not user:
            return "System Automated"

        first = getattr(user, "first_name", "") or ""
        last = getattr(user, "last_name", "") or ""
        full_name = f"{first} {last}".strip()

        return full_name if full_name else getattr(user, "email", "Admin User")

    @staticmethod
    def _as_utc(value: Optional[datetime]) -> Optional[datetime]:
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value.astimezone(timezone.utc)

    def _settlement_query(self, user: User):
        self._assert_settlement_role(user)
        query = (
            select(Settlement)
            .join(Package, Package.id == Settlement.package_id)
            .options(
                selectinload(Settlement.farmer),
                selectinload(Settlement.package)
                .selectinload(Package.investments)
                .selectinload(Investment.investor),
                selectinload(Settlement.package).selectinload(Package.package_farmers),
                selectinload(Settlement.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
                selectinload(Settlement.disbursement),
            )
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        return query

    async def get_metrics(self, user: User) -> SettlementMetricsResponse:
        now = datetime.now(timezone.utc)
        first_day_this_month = now.replace(
            day=1, hour=0, minute=0, second=0, microsecond=0
        )
        if first_day_this_month.month == 1:
            first_day_last_month = first_day_this_month.replace(
                year=first_day_this_month.year - 1, month=12
            )
        else:
            first_day_last_month = first_day_this_month.replace(
                month=first_day_this_month.month - 1
            )

        settlements = (await self.session.execute(
            self._settlement_query(user)
        )).scalars().unique().all()
        settled = [row for row in settlements if row.status == SettlementStatus.SETTLED]
        pending = [row for row in settlements if row.status != SettlementStatus.SETTLED]
        total_settled = sum((self._amount_due(row) for row in settled), Decimal("0.00"))
        prior_total_settled = sum(
            (
                self._amount_due(row)
                for row in settled
                if (dt := self._as_utc(row.date_settled)) and dt < first_day_this_month
            ),
            Decimal("0.00"),
        )
        pending_amount = sum((self._amount_due(row) for row in pending), Decimal("0.00"))
        pending_count = len(pending)
        this_month_amount = sum(
            (
                self._amount_due(row)
                for row in settled
                if (dt := self._as_utc(row.date_settled)) and dt >= first_day_this_month
            ),
            Decimal("0.00"),
        )
        last_month_amount = sum(
            (
                self._amount_due(row)
                for row in settled
                if (dt := self._as_utc(row.date_settled))
                and first_day_last_month <= dt < first_day_this_month
            ),
            Decimal("0.00"),
        )
        total_count = len(settlements)

        return SettlementMetricsResponse(
            total_settled=total_settled,
            total_settled_growth_pct=self._calculate_growth_pct(
                total_settled, prior_total_settled
            ),
            pending_settlement_amount=pending_amount,
            pending_settlement_count=pending_count,
            this_month_amount=this_month_amount,
            this_month_growth_pct=self._calculate_growth_pct(
                this_month_amount, last_month_amount
            ),
            total_settlements_count=total_count,
        )

    async def get_settlements(
        self,
        user: User,
        search: Optional[str] = None,
        category: Optional[str] = None,
        status: Optional[SettlementStatus] = None,
        start_date: Optional[datetime] = None,
        end_date: Optional[datetime] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[SettlementListItemResponse], int]:
        query = self._settlement_query(user).join(
            Farmer, Settlement.farmer_id == Farmer.id
        )

        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Farmer.full_name.ilike(term),
                    Package.title.ilike(term),
                    Settlement.reference.ilike(term),
                )
            )

        if category and category.strip():
            query = query.where(Package.category.ilike(f"%{category.strip()}%"))

        if start_date:
            query = query.where(Settlement.created_at >= start_date)
        if end_date:
            query = query.where(Settlement.created_at <= end_date)

        if status in {
            SettlementStatus.ONGOING,
            SettlementStatus.PENDING,
            SettlementStatus.OVERDUE,
        }:
            query = query.where(
                Settlement.status.in_(
                    [SettlementStatus.ONGOING, SettlementStatus.PENDING, SettlementStatus.DISBURSED]
                )
            )
            all_rows = (await self.session.execute(
                query.order_by(Settlement.created_at.desc())
            )).scalars().unique().all()
            desired_status = (
                SettlementStatus.ONGOING
                if status == SettlementStatus.PENDING
                else status
            )
            matched_rows = [
                row
                for row in all_rows
                if self._display_status(row) == desired_status
            ]
            total = len(matched_rows)
            offset = (page - 1) * page_size
            return [
                self._list_item(row)
                for row in matched_rows[offset : offset + page_size]
            ], total
        elif status:
            query = query.where(Settlement.status == status)

        # Count total matches without eager-load options.
        count_stmt = select(func.count()).select_from(query.order_by(None).subquery())
        total = (await self.session.execute(count_stmt)).scalar_one()

        # Paginate results
        offset = (page - 1) * page_size
        query = query.order_by(Settlement.created_at.desc()).offset(
            offset).limit(page_size)

        result = await self.session.execute(query)
        settlements = result.scalars().unique().all()
        return [self._list_item(row) for row in settlements], total

    async def get_package_settlements(
        self,
        user: User,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[PackageSettlementSummarySchema], int]:
        self._assert_settlement_role(user)
        query = (
            select(Package)
            .join(Investment, Investment.package_id == Package.id)
            .join(User, User.id == Investment.investor_id)
            .where(Investment.status != InvestmentStatus.REPAID)
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Package.title.ilike(term),
                    Package.category.ilike(term),
                    User.first_name.ilike(term),
                    User.last_name.ilike(term),
                    User.email.ilike(term),
                )
            )

        count_query = select(func.count()).select_from(
            query.with_only_columns(Package.id).distinct().subquery()
        )
        total = (await self.session.execute(count_query)).scalar_one()
        query = (
            query.options(
                selectinload(Package.investments).selectinload(Investment.investor)
            )
            .distinct()
            .order_by(Package.created_at.desc())
            .offset((page - 1) * page_size)
            .limit(page_size)
        )
        packages = (await self.session.execute(query)).unique().scalars().all()

        items = []
        for package in packages:
            summary = self._package_settlement_summary(package)
            investors = self._package_investors_to_settle(package)
            items.append(
                PackageSettlementSummarySchema(
                    package_id=package.id,
                    package_name=package.title,
                    package_category=str(
                        getattr(package.category, "value", package.category)
                    ),
                    investors=investors,
                    **summary,
                )
            )
        return items, total

    async def get_settlement_detail(
        self, settlement_id: uuid.UUID, user: User
    ) -> SettlementDetailResponse:
        self._assert_settlement_role(user)
        query = (
            select(Settlement)
            .options(
                selectinload(Settlement.farmer),
                selectinload(Settlement.package)
                .selectinload(Package.investments)
                .selectinload(Investment.investor),
                selectinload(Settlement.package)
                .selectinload(Package.package_farmers)
                .selectinload(PackageFarmer.farmer),
                selectinload(Settlement.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
                selectinload(Settlement.recorded_by),
                selectinload(Settlement.returned_by),
                selectinload(Settlement.receipt_verified_by),
                selectinload(Settlement.investors_paid_by),
                selectinload(Settlement.disbursement),
            )
            .where(Settlement.id == settlement_id)
        )
        result = await self.session.execute(query)
        settlement = result.scalars().first()

        if not settlement:
            raise ValueError("Settlement record not found.")
        if (
            user.role == UserRole.COOPERATIVE
            and settlement.package.cooperative_id != user.id
        ):
            from fastapi import HTTPException, status

            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only view settlements for your cooperative.",
            )
        package = settlement.package
        principal = Decimal(str(settlement.amount_settled or 0)).quantize(Decimal("0.01"))
        net_percentage = self._net_settlement_percentage(package)
        amount_due = self._amount_due(settlement)
        return_amount = (amount_due - principal).quantize(Decimal("0.01"))
        coop_share_pct = float(package.cooperative_share or 0.0)
        coop_share_amt = self._coop_share_amount(principal, package)

        pkg_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                    selectinload(Settlement.package),
                )
                .where(Settlement.package_id == package.id)
            )
        ).scalars().unique().all()

        candidate_refs = [
            self._payout_tx_ref(settlement.id, inv.id)
            for inv in (package.investments or [])
        ]
        paid_refs = await self._load_paid_tx_refs(candidate_refs)

        receipt_verified = (
            settlement.status == SettlementStatus.SETTLED
            and settlement.receipt_verified_by_id is not None
        )
        investors_paid = settlement.investors_paid_at is not None

        package_summary = PackageSummarySchema(
            id=package.id,
            title=package.title,
            category=str(getattr(package.category, "value", package.category)),
            package_total_amount=float(package.fund_amount or 0),
        )

        return SettlementDetailResponse(
            id=settlement.id,
            farmer={
                "id": settlement.farmer.id,
                "full_name": settlement.farmer.full_name,
                "farmer_code": settlement.farmer.farmer_code,
                "avatar_url": settlement.farmer.photo,
            },
            package=package_summary,
            cooperative_name=self._cooperative_display_name(package),
            farmers_count=len(getattr(package, "package_farmers", None) or []),
            principal_amount=principal,
            expected_roi_percentage=float(package.expected_roi or 0.0),
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=coop_share_amt,
            amount_to_be_settled=amount_due,
            settlement_percentage=net_percentage,
            return_amount=return_amount,
            settlement_due_date=self._settlement_due_date(settlement),
            date_settled=settlement.date_settled,
            status=self._display_status(settlement),
            reference=settlement.reference,
            transaction_reference=settlement.reference,
            investors=self._investor_settlements(settlement, paid_refs=paid_refs),
            farmers=self._build_package_farmers_breakdown(package, list(pkg_settlements)),
            return_reported_at=settlement.return_reported_at,
            return_note=settlement.return_note,
            returned_by_name=(
                self._get_user_display_name(settlement.returned_by)
                if settlement.returned_by
                else None
            ),
            review_note=settlement.review_note,
            cooperative_returned=settlement.status
            in {SettlementStatus.REVIEWING, SettlementStatus.SETTLED},
            receipt_verified=receipt_verified,
            receipt_verified_by_name=(
                self._get_user_display_name(settlement.receipt_verified_by)
                if settlement.receipt_verified_by
                else None
            ),
            investors_paid=investors_paid,
            investors_paid_at=settlement.investors_paid_at,
            investors_paid_by_name=(
                self._get_user_display_name(settlement.investors_paid_by)
                if settlement.investors_paid_by
                else None
            ),
            can_report_return=(
                user.role == UserRole.COOPERATIVE
                and settlement.status
                in {
                    SettlementStatus.ONGOING,
                    SettlementStatus.PENDING,
                    SettlementStatus.DISBURSED,
                    SettlementStatus.REJECTED,
                }
            ),
            can_verify_receipt=(
                user.role == UserRole.ADMIN
                and settlement.status == SettlementStatus.REVIEWING
            ),
            can_pay_investors=(
                user.role == UserRole.ADMIN and receipt_verified and not investors_paid
            ),
        )

    async def report_return(
        self,
        settlement_id: uuid.UUID,
        payload: SettlementReturnReportSchema,
        actor: User,
    ) -> Settlement:
        self._assert_settlement_role(actor)
        if actor.role != UserRole.COOPERATIVE:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only cooperatives can report returned funds.")
        query = select(Settlement).options(selectinload(Settlement.package)).where(
            Settlement.id == settlement_id
        )
        result = await self.session.execute(query)
        settlement = result.scalars().first()

        if not settlement:
            raise ValueError("Settlement record not found.")

        if settlement.package.cooperative_id != actor.id:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="You cannot report funds for this cooperative.")
        if settlement.status == SettlementStatus.SETTLED:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This settlement is already settled.")
        if settlement.status == SettlementStatus.REVIEWING:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This return is already awaiting admin verification.")

        settlement.status = SettlementStatus.REVIEWING
        settlement.return_reported_at = datetime.now(timezone.utc)
        settlement.returned_by_id = actor.id
        settlement.return_note = payload.note
        settlement.review_note = None
        admin_ids = (await self.session.execute(
            select(User.id).where(User.role == UserRole.ADMIN)
        )).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Cooperative reported settlement return",
                f"{actor.full_name} reported funds returned for package '{settlement.package.title}'. Verify receipt.",
                "SETTLEMENT_RETURN_REPORTED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=settlement.id,
                link=f"/settlements/{settlement.id}",
            )

        await self.session.commit()
        await self.session.refresh(settlement)
        return settlement

    async def review_return_receipt(
        self,
        settlement_id: uuid.UUID,
        payload: SettlementReceiptReviewSchema,
        actor: User,
    ) -> Settlement:
        self._assert_settlement_role(actor)
        if actor.role != UserRole.ADMIN:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Only admins can verify receipt.")
        query = select(Settlement).options(
            selectinload(Settlement.package).selectinload(Package.disbursements),
            selectinload(Settlement.package)
            .selectinload(Package.investments)
            .selectinload(Investment.investor),
            selectinload(Settlement.disbursement),
        ).where(
            Settlement.id == settlement_id
        )
        settlement = (await self.session.execute(query)).scalars().first()
        if not settlement:
            raise ValueError("Settlement record not found.")
        if settlement.status != SettlementStatus.REVIEWING:
            from fastapi import HTTPException, status

            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail="This settlement has not been reported for receipt verification.")

        settlement.review_note = payload.note
        if payload.received:
            settlement.status = SettlementStatus.SETTLED
            settlement.date_settled = datetime.now(timezone.utc)
            settlement.receipt_verified_by_id = actor.id
            settlement.recorded_by_id = actor.id

            # Mark the linked disbursement as COMPLETED once its repayment is verified.
            if settlement.disbursement and settlement.disbursement.status == DisbursementStatus.DISBURSED:
                settlement.disbursement.status = DisbursementStatus.COMPLETED

            if payload.pay_investors_now:
                await self._credit_investors_for_settlement(settlement, actor)
        else:
            settlement.status = SettlementStatus.REJECTED
            settlement.date_settled = None
            settlement.receipt_verified_by_id = None

        recipients = {settlement.package.cooperative_id}
        recipients.update((await self.session.execute(
            select(Investment.investor_id)
            .where(Investment.package_id == settlement.package_id)
            .distinct()
        )).scalars().all())
        recipients.discard(actor.id)
        for recipient_id in recipients:
            add_notification(
                self.session,
                recipient_id,
                "Settlement receipt reviewed",
                f"Admin {'confirmed receipt' if payload.received else 'could not confirm receipt'} for '{settlement.package.title}'.",
                "SETTLEMENT_RECEIPT_REVIEWED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=settlement.id,
                link=f"/settlements/{settlement.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action=(
                "Settlement receipt verified"
                if payload.received
                else "Settlement receipt rejected"
            ),
            description=f"Settlement {settlement.reference} for '{settlement.package.title}'",
            category="Settlement",
            entity_type="settlement",
            entity_id=settlement.id,
        )

        await self.session.commit()
        await self.session.refresh(settlement)
        return settlement

    async def _get_or_create_investor_wallet(self, investor_id: uuid.UUID) -> Wallet:
        wallet = (
            await self.session.execute(
                select(Wallet).where(Wallet.user_id == investor_id)
            )
        ).scalars().first()
        if not wallet:
            wallet = Wallet(
                user_id=investor_id,
                available_balance=Decimal("0.00"),
                locked_funds=Decimal("0.00"),
                actively_distributed=Decimal("0.00"),
            )
            self.session.add(wallet)
            await self.session.flush()
        return wallet

    async def _credit_investors_for_settlement(
        self, settlement: Settlement, admin: User
    ) -> List[InvestorPayoutItemSchema]:
        from fastapi import HTTPException, status

        if (
            settlement.status != SettlementStatus.SETTLED
            or settlement.receipt_verified_by_id is None
        ):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Settlement receipt must be verified by an admin before paying investors.",
            )
        if settlement.investors_paid_at is not None:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Investors have already been paid for this settlement.",
            )

        package = settlement.package
        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Package fund amount is invalid for settlement payout calculation.",
            )

        farmer_share = Decimal(str(settlement.amount_settled or 0)) / package_amount
        net_roi_rate = Decimal(str(self._net_settlement_percentage(package))) / Decimal("100")

        eligible_investments = [
            inv for inv in (package.investments or []) if inv.status != InvestmentStatus.REPAID
        ]
        if not eligible_investments:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No active investor positions found to settle for this package.",
            )

        payout_items: List[InvestorPayoutItemSchema] = []
        now = datetime.now(timezone.utc)

        for investment in eligible_investments:
            inv_amount = Decimal(str(investment.amount or 0))
            principal_share = (inv_amount * farmer_share).quantize(Decimal("0.01"))
            interest_share = (principal_share * net_roi_rate).quantize(Decimal("0.01"))
            total_credit = (principal_share + interest_share).quantize(Decimal("0.01"))

            tx_ref = f"STL-PAY-{str(settlement.id)[:6].upper()}-{str(investment.id)[:6].upper()}"
            existing_tx = (
                await self.session.execute(
                    select(Transaction).where(Transaction.reference == tx_ref)
                )
            ).scalars().first()
            if existing_tx:
                continue

            wallet = await self._get_or_create_investor_wallet(investment.investor_id)
            current_available = Decimal(str(wallet.available_balance or 0))
            current_locked = Decimal(str(wallet.locked_funds or 0))

            new_available = (current_available + total_credit).quantize(Decimal("0.01"))
            new_locked = max(current_locked - principal_share, Decimal("0.00")).quantize(
                Decimal("0.01")
            )
            wallet.available_balance = new_available
            wallet.locked_funds = new_locked

            tx = Transaction(
                wallet_id=wallet.id,
                reference=tx_ref,
                amount=total_credit,
                description=(
                    f"Settled funds (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}'"
                ),
                type=TransactionType.RETURN,
                status=TransactionStatus.COMPLETED,
            )
            self.session.add(tx)
            await self.session.flush()

            add_notification(
                self.session,
                investment.investor_id,
                "Settled funds credited to wallet",
                (
                    f"₦{total_credit:,.2f} (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}' has been "
                    f"credited to your wallet and is ready for withdrawal."
                ),
                "SETTLEMENT_PAYOUT_CREDITED",
                actor_id=admin.id,
                entity_type="transaction",
                entity_id=tx.id,
                link="/wallet/overview",
            )

            investor = investment.investor
            investor_name = (
                self._get_user_display_name(investor)
                if investor
                else str(investment.investor_id)
            )
            payout_items.append(
                InvestorPayoutItemSchema(
                    investor_id=investment.investor_id,
                    investor_name=investor_name,
                    principal_amount=principal_share,
                    interest_amount=interest_share,
                    total_credited=total_credit,
                    new_available_balance=new_available,
                    transaction_reference=tx_ref,
                )
            )

        settlement.investors_paid_at = now
        settlement.investors_paid_by_id = admin.id
        await self.session.flush()

        # Once full package funds are disbursed AND every settlement is verified & paid to investors,
        # close out the package as COMPLETED and mark investments as REPAID.
        released_total = sum(
            float(d.amount or 0.0)
            for d in (package.disbursements or [])
            if d.status in {DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED}
        )
        package_settlements = (
            await self.session.execute(
                select(Settlement).where(Settlement.package_id == package.id)
            )
        ).scalars().all()
        if (
            package_settlements
            and released_total + 0.01 >= float(package.fund_amount or 0.0)
            and all(
                s.status == SettlementStatus.SETTLED and s.investors_paid_at is not None
                for s in package_settlements
            )
        ):
            package.status = PackageStatus.COMPLETED
            for inv in package.investments or []:
                if inv.status != InvestmentStatus.REPAID:
                    inv.status = InvestmentStatus.REPAID

        return payout_items

    async def get_settlements_ready_for_investor_payout(
        self,
        admin: User,
        search: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[SettlementListItemResponse], int]:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Admin privileges required.",
            )
        query = (
            self._settlement_query(admin)
            .join(Farmer, Settlement.farmer_id == Farmer.id)
            .where(
                Settlement.status == SettlementStatus.SETTLED,
                Settlement.receipt_verified_by_id.is_not(None),
                Settlement.investors_paid_at.is_(None),
            )
        )
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Farmer.full_name.ilike(term),
                    Package.title.ilike(term),
                    Settlement.reference.ilike(term),
                )
            )
        count_stmt = select(func.count()).select_from(query.order_by(None).subquery())
        total = int((await self.session.execute(count_stmt)).scalar_one())
        offset = (page - 1) * page_size
        rows = (
            await self.session.execute(
                query.order_by(Settlement.date_settled.desc())
                .offset(offset)
                .limit(page_size)
            )
        ).scalars().unique().all()
        return [self._list_item(row) for row in rows], total

    async def pay_investors_for_settlement(
        self, settlement_id: uuid.UUID, admin: User
    ) -> SettlementInvestorPayoutResponse:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can release settlement payouts to investors.",
            )
        query = (
            select(Settlement)
            .options(
                selectinload(Settlement.package).selectinload(Package.disbursements),
                selectinload(Settlement.package)
                .selectinload(Package.investments)
                .selectinload(Investment.investor),
                selectinload(Settlement.disbursement),
            )
            .where(Settlement.id == settlement_id)
        )
        settlement = (await self.session.execute(query)).scalars().first()
        if not settlement:
            raise ValueError("Settlement record not found.")

        payouts = await self._credit_investors_for_settlement(settlement, admin)
        await self.session.commit()
        await self.session.refresh(settlement)

        total_principal = sum((p.principal_amount for p in payouts), Decimal("0.00"))
        total_interest = sum((p.interest_amount for p in payouts), Decimal("0.00"))
        total_paid = sum((p.total_credited for p in payouts), Decimal("0.00"))
        admin_wallet_balance = await self._get_admin_wallet_available_balance()

        return SettlementInvestorPayoutResponse(
            status="success",
            message=(
                f"Credited ₦{total_paid:,.2f} (including ₦{total_interest:,.2f} interest) "
                f"to {len(payouts)} investor wallet(s) as settled funds."
            ),
            settlement_id=settlement.id,
            package_id=settlement.package_id,
            package_title=settlement.package.title,
            total_principal_paid=total_principal,
            total_interest_paid=total_interest,
            total_paid_to_investors=total_paid,
            investors_paid_count=len(payouts),
            investors_paid_at=settlement.investors_paid_at,
            admin_wallet_new_balance=admin_wallet_balance,
            payouts=payouts,
        )

    async def pay_investors_for_package(
        self, package_id: uuid.UUID, admin: User
    ) -> PackageInvestorPayoutResponse:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can release settlement payouts to investors.",
            )
        settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.package).selectinload(Package.disbursements),
                    selectinload(Settlement.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                    selectinload(Settlement.disbursement),
                )
                .where(
                    Settlement.package_id == package_id,
                    Settlement.status == SettlementStatus.SETTLED,
                    Settlement.receipt_verified_by_id.is_not(None),
                    Settlement.investors_paid_at.is_(None),
                )
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()

        if not settlements:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="No verified unpaid settlements found for this package.",
            )

        all_payouts: List[InvestorPayoutItemSchema] = []
        package_title = settlements[0].package.title
        for settlement in settlements:
            payouts = await self._credit_investors_for_settlement(settlement, admin)
            all_payouts.extend(payouts)

        await self.session.commit()

        total_principal = sum((p.principal_amount for p in all_payouts), Decimal("0.00"))
        total_interest = sum((p.interest_amount for p in all_payouts), Decimal("0.00"))
        total_paid = sum((p.total_credited for p in all_payouts), Decimal("0.00"))
        admin_wallet_balance = await self._get_admin_wallet_available_balance()

        return PackageInvestorPayoutResponse(
            status="success",
            message=(
                f"Credited ₦{total_paid:,.2f} across {len(settlements)} verified settlement(s) "
                f"to investor wallets as settled funds."
            ),
            package_id=package_id,
            package_title=package_title,
            settlements_paid_count=len(settlements),
            total_principal_paid=total_principal,
            total_interest_paid=total_interest,
            total_paid_to_investors=total_paid,
            admin_wallet_new_balance=admin_wallet_balance,
            payouts=all_payouts,
        )

    # ------------------------------------------------------------------
    # Investment-level Settlement Views & Actions (Admin & Cooperative)
    # ------------------------------------------------------------------

    def _build_investment_settlement_item(
        self,
        *,
        investment: Investment,
        pkg_settlements: List[Settlement],
        paid_refs: set[str],
        viewer: User,
    ) -> InvestmentSettlementListItem:
        package = investment.package
        investor = investment.investor
        inv_amount = Decimal(str(investment.amount or 0)).quantize(Decimal("0.01"))
        pkg_fund = Decimal(str(package.fund_amount or 0))
        expected_roi_pct = float(package.expected_roi or 0.0)
        coop_share_pct = float(package.cooperative_share or 0.0)
        investor_roi_pct = self._net_settlement_percentage(package)
        coop_share_amt = self._coop_share_amount(inv_amount, package)
        interest_amt = self._interest_amount(inv_amount, package)
        amount_to_be_settled = (inv_amount + interest_amt).quantize(Decimal("0.01"))

        tranche_disbursements = [
            d
            for d in (getattr(package, "disbursements", None) or [])
            if d.tranche_number is not None
        ]
        expected_date = package_settlement_date(
            package, disbursements=tranche_disbursements
        )

        farmers_set = {pf.farmer_id for pf in (getattr(package, "package_farmers", None) or [])}
        for s in pkg_settlements:
            farmers_set.add(s.farmer_id)
        farmers_count = len(farmers_set)

        net_roi_rate = Decimal(str(investor_roi_pct)) / Decimal("100")
        verified_payable = Decimal("0.00")
        already_paid = Decimal("0.00")
        verified_settlements: List[Settlement] = []
        has_reportable = False
        has_reviewing = False
        has_rejected = False
        latest_date_settled: Optional[datetime] = None

        for s in pkg_settlements:
            if s.status in {
                SettlementStatus.ONGOING,
                SettlementStatus.PENDING,
                SettlementStatus.DISBURSED,
                SettlementStatus.REJECTED,
            }:
                has_reportable = True
            if s.status == SettlementStatus.REVIEWING:
                has_reviewing = True
            if s.status == SettlementStatus.REJECTED:
                has_rejected = True
            if s.status == SettlementStatus.SETTLED and s.receipt_verified_by_id is not None:
                verified_settlements.append(s)
                if s.date_settled and (
                    latest_date_settled is None or s.date_settled > latest_date_settled
                ):
                    latest_date_settled = s.date_settled
                if pkg_fund > 0:
                    farmer_share = Decimal(str(s.amount_settled or 0)) / pkg_fund
                    p_share = (inv_amount * farmer_share).quantize(Decimal("0.01"))
                    i_share = (p_share * net_roi_rate).quantize(Decimal("0.01"))
                    credit = (p_share + i_share).quantize(Decimal("0.01"))
                else:
                    credit = Decimal("0.00")
                tx_ref = self._payout_tx_ref(s.id, investment.id)
                if tx_ref in paid_refs or s.investors_paid_at is not None:
                    already_paid = (already_paid + credit).quantize(Decimal("0.01"))
                else:
                    verified_payable = (verified_payable + credit).quantize(Decimal("0.01"))

        cooperative_returned = bool(pkg_settlements) and (
            has_reviewing or bool(verified_settlements)
        )
        cooperative_return_verified = (
            bool(verified_settlements) and not has_reviewing
        )
        investors_paid = (
            already_paid > Decimal("0.00")
            and verified_payable == Decimal("0.00")
            and (
                investment.status == InvestmentStatus.REPAID
                or (
                    bool(pkg_settlements)
                    and len(verified_settlements) == len(pkg_settlements)
                )
            )
        )

        if investors_paid:
            display_status = "PAID_TO_INVESTOR"
        elif verified_payable > Decimal("0.00"):
            display_status = "SETTLED"
        elif has_reviewing:
            display_status = "REVIEWING"
        elif has_rejected:
            display_status = "REJECTED"
        elif expected_date and expected_date < date.today():
            display_status = "OVERDUE"
        else:
            display_status = "ONGOING"

        ref = (
            pkg_settlements[0].reference
            if pkg_settlements
            else (investment.transaction_reference or f"INV-{str(investment.id)[:8].upper()}")
        )
        investor_name = (
            self._get_user_display_name(investor)
            if investor
            else str(investment.investor_id)
        )

        return InvestmentSettlementListItem(
            investment_id=investment.id,
            reference=ref,
            investor_id=investment.investor_id,
            investor_name=investor_name,
            investor_email=getattr(investor, "email", None),
            package=PackageSummarySchema(
                id=package.id,
                title=package.title,
                category=str(getattr(package.category, "value", package.category)),
                package_total_amount=float(package.fund_amount or 0),
            ),
            cooperative_id=package.cooperative_id,
            cooperative_name=self._cooperative_display_name(package),
            farmers_count=farmers_count,
            amount_invested=inv_amount,
            expected_roi_percentage=expected_roi_pct,
            cooperative_share_percentage=coop_share_pct,
            cooperative_share_amount=coop_share_amt,
            investor_roi_percentage=investor_roi_pct,
            interest_amount=interest_amt,
            amount_to_be_settled=amount_to_be_settled,
            verified_payable_amount=verified_payable,
            amount_already_paid_to_investor=already_paid,
            expected_settlement_date=expected_date,
            date_settled=latest_date_settled,
            status=display_status,
            cooperative_returned=cooperative_returned,
            cooperative_return_verified=cooperative_return_verified,
            investors_paid=investors_paid,
            can_report_return=(
                viewer.role == UserRole.COOPERATIVE and has_reportable
            ),
            can_verify_receipt=(
                viewer.role == UserRole.ADMIN and has_reviewing
            ),
            can_pay_investor=(
                viewer.role == UserRole.ADMIN and verified_payable > Decimal("0.00")
            ),
            settlement_ids=[s.id for s in pkg_settlements],
        )

    async def get_investment_settlements(
        self,
        *,
        user: User,
        search: Optional[str] = None,
        status_filter: Optional[str] = None,
        page: int = 1,
        page_size: int = 10,
    ) -> Tuple[List[InvestmentSettlementListItem], int]:
        self._assert_settlement_role(user)
        query = (
            select(Investment)
            .join(Package, Package.id == Investment.package_id)
            .join(User, User.id == Investment.investor_id)
            .options(
                selectinload(Investment.investor),
                selectinload(Investment.package)
                .selectinload(Package.package_farmers)
                .selectinload(PackageFarmer.farmer),
                selectinload(Investment.package).selectinload(Package.disbursements),
                selectinload(Investment.package)
                .selectinload(Package.cooperative)
                .selectinload(User.cooperative_profile),
            )
            .order_by(Investment.created_at.desc())
        )
        if user.role == UserRole.COOPERATIVE:
            query = query.where(Package.cooperative_id == user.id)
        if search and search.strip():
            term = f"%{search.strip()}%"
            query = query.where(
                or_(
                    Package.title.ilike(term),
                    User.first_name.ilike(term),
                    User.last_name.ilike(term),
                    User.email.ilike(term),
                    Investment.transaction_reference.ilike(term),
                )
            )

        investments = (await self.session.execute(query)).scalars().unique().all()
        if not investments:
            return [], 0

        package_ids = list({inv.package_id for inv in investments})
        all_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                    selectinload(Settlement.package),
                )
                .where(Settlement.package_id.in_(package_ids))
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()

        settlements_by_pkg: dict[uuid.UUID, List[Settlement]] = {}
        for s in all_settlements:
            settlements_by_pkg.setdefault(s.package_id, []).append(s)

        candidate_refs: List[str] = []
        for inv in investments:
            for s in settlements_by_pkg.get(inv.package_id, []):
                candidate_refs.append(self._payout_tx_ref(s.id, inv.id))
        paid_refs = await self._load_paid_tx_refs(candidate_refs)

        items = [
            self._build_investment_settlement_item(
                investment=inv,
                pkg_settlements=settlements_by_pkg.get(inv.package_id, []),
                paid_refs=paid_refs,
                viewer=user,
            )
            for inv in investments
        ]

        if status_filter and status_filter.strip():
            wanted = status_filter.strip().upper()
            items = [item for item in items if item.status.upper() == wanted]

        total = len(items)
        offset = (page - 1) * page_size
        return items[offset : offset + page_size], total

    async def _load_investment_for_settlement(
        self, investment_id: uuid.UUID, user: User
    ) -> Tuple[Investment, List[Settlement]]:
        from fastapi import HTTPException, status

        self._assert_settlement_role(user)
        investment = (
            await self.session.execute(
                select(Investment)
                .options(
                    selectinload(Investment.investor),
                    selectinload(Investment.package)
                    .selectinload(Package.package_farmers)
                    .selectinload(PackageFarmer.farmer),
                    selectinload(Investment.package).selectinload(Package.disbursements),
                    selectinload(Investment.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                    selectinload(Investment.package)
                    .selectinload(Package.cooperative)
                    .selectinload(User.cooperative_profile),
                )
                .where(Investment.id == investment_id)
            )
        ).scalars().first()
        if not investment:
            raise ValueError("Investment settlement record not found.")
        if (
            user.role == UserRole.COOPERATIVE
            and investment.package.cooperative_id != user.id
        ):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="You can only access settlements for your own cooperative.",
            )
        pkg_settlements = (
            await self.session.execute(
                select(Settlement)
                .options(
                    selectinload(Settlement.farmer),
                    selectinload(Settlement.disbursement),
                    selectinload(Settlement.package)
                    .selectinload(Package.disbursements),
                    selectinload(Settlement.package)
                    .selectinload(Package.investments)
                    .selectinload(Investment.investor),
                )
                .where(Settlement.package_id == investment.package_id)
                .order_by(Settlement.created_at.asc())
            )
        ).scalars().unique().all()
        return investment, list(pkg_settlements)

    async def get_investment_settlement_detail(
        self, investment_id: uuid.UUID, user: User
    ) -> InvestmentSettlementDetailResponse:
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, user
        )
        candidate_refs = [
            self._payout_tx_ref(s.id, investment.id) for s in pkg_settlements
        ]
        paid_refs = await self._load_paid_tx_refs(candidate_refs)
        base = self._build_investment_settlement_item(
            investment=investment,
            pkg_settlements=pkg_settlements,
            paid_refs=paid_refs,
            viewer=user,
        )
        farmers = self._build_package_farmers_breakdown(
            investment.package, pkg_settlements
        )
        return_notes = [s.return_note for s in pkg_settlements if s.return_note]
        review_notes = [s.review_note for s in pkg_settlements if s.review_note]
        admin_balance = (
            await self._get_admin_wallet_available_balance()
            if user.role == UserRole.ADMIN
            else None
        )
        return InvestmentSettlementDetailResponse(
            **base.model_dump(),
            farmers=farmers,
            return_notes=return_notes,
            review_notes=review_notes,
            admin_wallet_available_balance=admin_balance,
        )

    async def report_investment_return(
        self,
        investment_id: uuid.UUID,
        payload: SettlementReturnReportSchema,
        actor: User,
    ) -> InvestmentSettlementReturnResponse:
        from fastapi import HTTPException, status

        if actor.role != UserRole.COOPERATIVE:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only cooperatives can report returned settlement funds.",
            )
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, actor
        )
        reportable = [
            s
            for s in pkg_settlements
            if s.status
            in {
                SettlementStatus.ONGOING,
                SettlementStatus.PENDING,
                SettlementStatus.DISBURSED,
                SettlementStatus.REJECTED,
            }
        ]
        if not reportable:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No ongoing or rejected settlements are available to report for this investment.",
            )

        package = investment.package
        now = datetime.now(timezone.utc)
        principal_total = Decimal("0.00")
        coop_retained_total = Decimal("0.00")
        interest_total = Decimal("0.00")
        due_total = Decimal("0.00")

        for s in reportable:
            s.status = SettlementStatus.REVIEWING
            s.return_reported_at = now
            s.returned_by_id = actor.id
            s.return_note = payload.note
            s.review_note = None
            p = Decimal(str(s.amount_settled or 0)).quantize(Decimal("0.01"))
            due = self._amount_due(s)
            principal_total += p
            coop_retained_total += self._coop_share_amount(p, package)
            interest_total += (due - p).quantize(Decimal("0.01"))
            due_total += due

        admin_ids = (
            await self.session.execute(
                select(User.id).where(User.role == UserRole.ADMIN)
            )
        ).scalars().all()
        for admin_id in admin_ids:
            add_notification(
                self.session,
                admin_id,
                "Cooperative reported settlement return",
                (
                    f"{actor.full_name} reported ₦{due_total:,.2f} (cooperative share "
                    f"₦{coop_retained_total:,.2f} removed) returned for '{package.title}'. "
                    f"Verify receipt."
                ),
                "SETTLEMENT_RETURN_REPORTED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=reportable[0].id,
                link=f"/settlements/investments/{investment.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action="Cooperative reported settlement return",
            description=(
                f"Reported ₦{due_total:,.2f} (net of ₦{coop_retained_total:,.2f} coop share) "
                f"across {len(reportable)} settlement(s) for '{package.title}'"
            ),
            category="Settlement",
            entity_type="investment",
            entity_id=investment.id,
        )
        await self.session.commit()

        return InvestmentSettlementReturnResponse(
            status="success",
            message=(
                f"Reported return of ₦{due_total:,.2f} (cooperative share of "
                f"₦{coop_retained_total:,.2f} removed). Awaiting admin verification."
            ),
            investment_id=investment.id,
            package_id=package.id,
            package_title=package.title,
            settlements_reported_count=len(reportable),
            principal_returned=principal_total.quantize(Decimal("0.01")),
            cooperative_share_percentage=float(package.cooperative_share or 0.0),
            cooperative_share_retained=coop_retained_total.quantize(Decimal("0.01")),
            investor_roi_percentage=self._net_settlement_percentage(package),
            investor_interest_returned=interest_total.quantize(Decimal("0.01")),
            total_returned_to_admin=due_total.quantize(Decimal("0.01")),
            settlement_ids=[s.id for s in reportable],
        )

    async def review_investment_return_receipt(
        self,
        investment_id: uuid.UUID,
        payload: SettlementReceiptReviewSchema,
        actor: User,
    ) -> InvestmentSettlementReceiptReviewResponse:
        from fastapi import HTTPException, status

        if actor.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can verify settlement receipts.",
            )
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, actor
        )
        reviewing = [
            s for s in pkg_settlements if s.status == SettlementStatus.REVIEWING
        ]
        if not reviewing:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="No cooperative-reported settlements are awaiting receipt verification for this investment.",
            )

        package = investment.package
        now = datetime.now(timezone.utc)
        credited_to_admin = Decimal("0.00")

        for s in reviewing:
            s.review_note = payload.note
            if payload.received:
                s.status = SettlementStatus.SETTLED
                s.date_settled = now
                s.receipt_verified_by_id = actor.id
                s.recorded_by_id = actor.id
                if (
                    s.disbursement
                    and s.disbursement.status == DisbursementStatus.DISBURSED
                ):
                    s.disbursement.status = DisbursementStatus.COMPLETED
                credited_to_admin += self._amount_due(s)
                if payload.pay_investors_now:
                    await self._credit_investors_for_settlement(s, actor)
            else:
                s.status = SettlementStatus.REJECTED
                s.date_settled = None
                s.receipt_verified_by_id = None

        recipients = {package.cooperative_id}
        recipients.update(inv.investor_id for inv in (package.investments or []))
        recipients.discard(actor.id)
        for recipient_id in recipients:
            add_notification(
                self.session,
                recipient_id,
                "Settlement receipt reviewed",
                (
                    f"Admin {'confirmed receipt' if payload.received else 'could not confirm receipt'} "
                    f"for '{package.title}'."
                ),
                "SETTLEMENT_RECEIPT_REVIEWED",
                actor_id=actor.id,
                entity_type="settlement",
                entity_id=reviewing[0].id,
                link=f"/settlements/investments/{investment.id}",
            )
        add_audit_log(
            self.session,
            actor=actor,
            action=(
                "Settlement receipt verified"
                if payload.received
                else "Settlement receipt rejected"
            ),
            description=(
                f"{'Verified' if payload.received else 'Rejected'} {len(reviewing)} "
                f"settlement(s) totaling ₦{credited_to_admin:,.2f} for '{package.title}'"
            ),
            category="Settlement",
            entity_type="investment",
            entity_id=investment.id,
        )

        await self.session.commit()
        admin_balance = await self._get_admin_wallet_available_balance()

        return InvestmentSettlementReceiptReviewResponse(
            status="success",
            message=(
                f"Verified receipt of ₦{credited_to_admin:,.2f} across {len(reviewing)} settlement(s). "
                f"Admin balance updated to ₦{admin_balance:,.2f}."
                if payload.received
                else "Settlement receipt rejected. Cooperative has been notified."
            ),
            investment_id=investment.id,
            package_id=package.id,
            package_title=package.title,
            receipt_verified=payload.received,
            settlements_reviewed_count=len(reviewing),
            amount_credited_to_admin_wallet=credited_to_admin.quantize(Decimal("0.01")),
            admin_wallet_new_balance=admin_balance,
            investors_paid=bool(payload.received and payload.pay_investors_now),
            settlement_ids=[s.id for s in reviewing],
        )

    async def pay_investor_for_investment(
        self, investment_id: uuid.UUID, admin: User
    ) -> InvestmentInvestorPayoutResponse:
        from fastapi import HTTPException, status

        if admin.role != UserRole.ADMIN:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Only admins can pay out settled funds to investor wallets.",
            )
        investment, pkg_settlements = await self._load_investment_for_settlement(
            investment_id, admin
        )
        verified_settlements = [
            s
            for s in pkg_settlements
            if s.status == SettlementStatus.SETTLED
            and s.receipt_verified_by_id is not None
        ]
        if not verified_settlements:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Cooperative settlement return must be verified by an admin before paying the investor.",
            )

        package = investment.package
        package_amount = Decimal(str(package.fund_amount or 0))
        if package_amount <= 0:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Package fund amount is invalid for settlement payout calculation.",
            )

        candidate_refs = [
            self._payout_tx_ref(s.id, investment.id) for s in verified_settlements
        ]
        paid_refs = await self._load_paid_tx_refs(candidate_refs)
        unpaid_for_inv = [
            s
            for s in verified_settlements
            if self._payout_tx_ref(s.id, investment.id) not in paid_refs
            and s.investors_paid_at is None
        ]
        if not unpaid_for_inv:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="This investor has already been paid for all verified settlements on this investment.",
            )

        inv_amount = Decimal(str(investment.amount or 0)).quantize(Decimal("0.01"))
        net_roi_rate = Decimal(str(self._net_settlement_percentage(package))) / Decimal("100")
        wallet = await self._get_or_create_investor_wallet(investment.investor_id)
        now = datetime.now(timezone.utc)

        total_principal = Decimal("0.00")
        total_interest = Decimal("0.00")
        total_credited = Decimal("0.00")
        created_refs: List[str] = []

        for s in unpaid_for_inv:
            farmer_share = Decimal(str(s.amount_settled or 0)) / package_amount
            principal_share = (inv_amount * farmer_share).quantize(Decimal("0.01"))
            interest_share = (principal_share * net_roi_rate).quantize(Decimal("0.01"))
            credit = (principal_share + interest_share).quantize(Decimal("0.01"))
            tx_ref = self._payout_tx_ref(s.id, investment.id)

            current_available = Decimal(str(wallet.available_balance or 0))
            current_locked = Decimal(str(wallet.locked_funds or 0))
            wallet.available_balance = (current_available + credit).quantize(Decimal("0.01"))
            wallet.locked_funds = max(
                current_locked - principal_share, Decimal("0.00")
            ).quantize(Decimal("0.01"))

            tx = Transaction(
                wallet_id=wallet.id,
                reference=tx_ref,
                amount=credit,
                description=(
                    f"Settled funds (Principal ₦{principal_share:,.2f} + "
                    f"Interest ₦{interest_share:,.2f}) from '{package.title}'"
                ),
                type=TransactionType.RETURN,
                status=TransactionStatus.COMPLETED,
            )
            self.session.add(tx)
            await self.session.flush()

            total_principal += principal_share
            total_interest += interest_share
            total_credited += credit
            created_refs.append(tx_ref)
            paid_refs.add(tx_ref)

            # Check if every active investor on this package has now been paid for this settlement
            all_inv_refs = [
                self._payout_tx_ref(s.id, inv.id)
                for inv in (package.investments or [])
                if inv.status != InvestmentStatus.REPAID or inv.id == investment.id
            ]
            all_paid_for_s = await self._load_paid_tx_refs(all_inv_refs)
            if all(ref in all_paid_for_s for ref in all_inv_refs):
                s.investors_paid_at = now
                s.investors_paid_by_id = admin.id

        add_notification(
            self.session,
            investment.investor_id,
            "Settled funds credited to wallet",
            (
                f"₦{total_credited:,.2f} (Principal ₦{total_principal:,.2f} + "
                f"Interest ₦{total_interest:,.2f}) from '{package.title}' has been "
                f"credited to your wallet and is ready for withdrawal."
            ),
            "SETTLEMENT_PAYOUT_CREDITED",
            actor_id=admin.id,
            entity_type="investment",
            entity_id=investment.id,
            link="/wallet/overview",
        )
        add_audit_log(
            self.session,
            actor=admin,
            action="Investor settlement paid to wallet",
            description=(
                f"Paid ₦{total_credited:,.2f} (Principal ₦{total_principal:,.2f} + "
                f"Interest ₦{total_interest:,.2f}) to investor for '{package.title}'"
            ),
            category="Settlement",
            entity_type="investment",
            entity_id=investment.id,
        )

        await self.session.flush()

        # Close out package & investments if 100% disbursed and all settlements verified & paid
        released_total = sum(
            float(d.amount or 0.0)
            for d in (package.disbursements or [])
            if d.tranche_number is not None
            and d.status in {DisbursementStatus.DISBURSED, DisbursementStatus.COMPLETED}
        )
        if (
            pkg_settlements
            and released_total + 0.01 >= float(package.fund_amount or 0.0)
            and all(
                s.status == SettlementStatus.SETTLED and s.investors_paid_at is not None
                for s in pkg_settlements
            )
        ):
            package.status = PackageStatus.COMPLETED
            for inv in package.investments or []:
                if inv.status != InvestmentStatus.REPAID:
                    inv.status = InvestmentStatus.REPAID

        await self.session.commit()
        admin_balance = await self._get_admin_wallet_available_balance()
        investor_name = (
            self._get_user_display_name(investment.investor)
            if investment.investor
            else str(investment.investor_id)
        )

        return InvestmentInvestorPayoutResponse(
            status="success",
            message=(
                f"Moved ₦{total_credited:,.2f} (Principal ₦{total_principal:,.2f} + "
                f"Interest ₦{total_interest:,.2f}) to {investor_name}'s wallet."
            ),
            investment_id=investment.id,
            investor_id=investment.investor_id,
            investor_name=investor_name,
            package_id=package.id,
            package_title=package.title,
            settlements_paid_count=len(unpaid_for_inv),
            principal_paid=total_principal.quantize(Decimal("0.01")),
            interest_paid=total_interest.quantize(Decimal("0.01")),
            total_credited=total_credited.quantize(Decimal("0.01")),
            investor_new_available_balance=Decimal(
                str(wallet.available_balance or 0)
            ).quantize(Decimal("0.01")),
            admin_wallet_new_balance=admin_balance,
            transaction_references=created_refs,
        )
